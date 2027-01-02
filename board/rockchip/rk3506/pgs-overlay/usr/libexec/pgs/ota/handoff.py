"""Manual O2 handoff. Confirm an already verified release; no arbitrary image, key or device arguments."""

import os
import subprocess
from pathlib import Path
import time

import manifest
import schedule
import transfer
import transaction as tx
import preserve
import upkeep
from storage import ID, Problem, require, locked, read, digest, atomic, encode


def artifact(folder, key, channel, timestamp, token, source, pulse=lambda: None):
    raw = read(folder / "verified.json", manifest.MAX_FEED, private=True)
    body, actual = manifest.verify(raw, timestamp, key, channel)
    require(token == actual and body["release"], "CHANGED")
    item = body["release"]
    require(manifest.version(item["version"]) > manifest.version(source), "DOWNGRADE")
    for part, info in item["images"].items():
        transfer.verify(folder / (part + ".gz"), info, pulse)
    return item


def configured():
    return any(
        p.read_text().strip() == "configured" for p in Path("/sys/class/udc").glob("*/state")
    ) or any(p.read_text().strip() == "1" for p in Path("/sys/class/power_supply").glob("*/online"))


def upgrade_backup(history, client, last, target, token, snapshot, groups):
    # Already holding the history, application and WLAN locks. A prior copy
    # belongs to this attempt only if all its inputs still match.
    store = history.store
    binding = store.token("ota-backup-v1", [client.current, target, token, snapshot])
    previous = None
    for ident in store.ids():
        try:
            meta = store.meta(ident)
        except (Problem, OSError):
            continue
        if meta.get("upgrade") != binding:
            continue
        if (meta["protected"] and (not last or ident != last.get("history"))
                and not os.path.lexists(client.folder / ("previous-" + ident))
                and not os.path.lexists(client.folder / (".retired-" + ident))):
            previous = store.verify(ident)
        break
    items = history.catalog.selection(groups)
    created = store.create("manual", "系统升级前 " + client.current + " → " + target, items,
                           history.catalog.capture, history.catalog.firmware(),
                           unchanged=previous, upgrade=binding)
    key = (created or previous)["id"]
    require(store.verify(key)["protected"], "BAD_BACKUP")
    return key


def arm(client, token, target, rescue):
    import service

    with locked(client.folder), tx.partition("misc", True) as misc:
        before = client.status()
        require(
            before.get("phase") == "verified"
            and before.get("token") == token
            and before.get("version") == target,
            "CHANGED",
        )
        last = tx.read_journal(misc)
        require(tx.chunk(misc, 32, tx.BCB) == bytes(32) and configured(), "NOT_READY")
        # Power may have failed between saving 'armed' and setting the BCB.
        # Allow only a fresh confirmation on the original, intact system.
        # A started Recovery or any other in-flight state remains exclusive.
        interrupted = bool(last and last["phase"] == "armed")
        if interrupted:
            ident = last.get("history")
            require(last.get("device") == tx.identity() and last.get("source") == client.current
                    and isinstance(ident, str) and ID.fullmatch(ident)
                    and not os.path.lexists(client.folder / ("previous-" + ident))
                    and not os.path.lexists(client.folder / (".retired-" + ident)), "BUSY")
        else:
            require(not last or last["phase"] in ("healthy", "rolled_back", "cancelled", "provisioned"), "BUSY")
        with tx.partition("boot") as boot:
            expected = tx.seal(boot)
            require(all(tx.chunk(misc, 512, i) == expected for i in tx.SEALS), "BAD_BOOT")
        with tx.partition("recovery") as fd:
            n = rescue["bytes"]
            require(
                0 < n <= tx.SIZES["recovery"] and tx.hash_stream(fd, n) == rescue["sha256"], "BAD_RECOVERY"
            )
        require(client.current and schedule.ready_clock(), "CLOCK")
        upkeep.check_space(client)
        item = artifact(client.folder, client.key, client.channel, int(time.time()), token, client.current)
        require(item["version"] == target, "CHANGED")
        home = Path("/userdata/pgs/backups")
        with locked(home):
            history = service.Service(Path("/"), (tx.MEDIA / "device/cid").read_text().strip().lower())
            require(not history.pending(), "BUSY")
            groups, invalid = history.catalog.available()
            require(not invalid and groups, "BAD_PROFILE")
            with history.catalog.guard(["sources", "wifi"]):
                snapshot = preserve.describe(Path("/"))
                # A late channel timeout must not leave another protected copy.
                _, body, fresh = client.fetch()
                require(fresh == token and configured(), "CHANGED")
                key = upgrade_backup(history, client, None if interrupted else last, target, token, snapshot, groups)
                upkeep.check_space(client)
                require(configured() and schedule.ready_clock(), "NOT_READY")
                accepted = int(time.time())
                require(body["issued"] <= accepted < body["expires"], "EXPIRED")
                job = dict(
                    revision=last["revision"] if last else 0,
                    source=client.current,
                    target=target,
                    token=token,
                    channel=client.channel,
                    accepted=accepted,
                    device=tx.identity(),
                    profile=snapshot,
                    history=key,
                    official=digest(read(Path("/") / preserve.KEY)),
                    attempts=0,
                )
                tx.save(misc, job, "armed")
                os.sync()
                tx.command(misc, tx.RECOVER)
                return {"status": "reboot_required", "target": target, "backup": key}


def trial():
    # Called only on provisioned devices. Never change the partition layout
    # or interpret an unrelated Rockchip message as a request to roll back.
    from updater import device

    client = device()
    with tx.partition("misc", True) as fd:
        job = tx.read_journal(fd)
        if not job or job["phase"] not in ("trial", "rollback"):
            return
        require(job["device"] == tx.identity() and client.current == job["target"], "WRONG_DEVICE")
        if job["phase"] == "rollback":
            # A reset between recording the two failed trials and setting BCB
            # can boot this trial again. Only complete that durable decision;
            # Recovery still verifies both original partitions before writing.
            require(job.get("attempts", 0) >= 2 and ID.fullmatch(job["history"]), "NOT_READY")
            with tx.partition("boot") as boot:
                expected = tx.seal(boot)
                require(all(tx.chunk(fd, 512, pos) == expected for pos in tx.SEALS), "BAD_BOOT")
            tx.command(fd, tx.RECOVER)
            os.sync()
            os.execl("/sbin/reboot", "reboot")
            return
        job["attempts"] += 1
        tx.save(fd, job, "trial")
        for _ in range(60):
            if (
                Path("/run/pgs-session/foreground-ready").is_file()
                and Path("/run/dbus/system_bus_socket").is_socket()
                and Path("/run/pgs-watchdog.pid").exists()
                and Path("/sys/class/drm/card0-DSI-1/enabled").read_text().strip() == "enabled"
                and os.access("/etc", os.W_OK)
            ):
                # A healthy journal must always have a durable matching receipt.
                # A receipt on its own cannot authorize removal of the fallback.
                atomic(
                    client.folder / "result.json",
                    encode(
                        dict(
                            status="healthy",
                            version=client.current,
                            history=job["history"],
                            attempts=job["attempts"],
                        )
                    ),
                )
                tx.save(fd, job, "healthy")
                return
            time.sleep(1)
        if job["attempts"] >= 2:
            tx.save(fd, job, "rollback")
            tx.command(fd, tx.RECOVER)
        os.sync()
        os.execl("/sbin/reboot", "reboot")


def recovery_config(channel):
    path = Path("/etc/escreen-recovery.json")
    if not path.exists():
        return None
    obj = manifest.decode(read(path, 1024))
    if (
        not isinstance(obj, dict)
        or obj.get("channel") != channel
        or not isinstance(obj.get("sha256"), str)
        or not manifest.HEX.fullmatch(obj["sha256"])
        or type(obj.get("bytes")) is not int
        or not 0 < obj["bytes"] <= tx.SIZES["recovery"]
    ):
        return None
    return obj


def confirm(client, req):
    require(
        set(req) == {"op", "token", "confirm"}
        and isinstance(req["token"], str)
        and manifest.HEX.fullmatch(req["token"])
        and type(req["confirm"]) is str,
        "BAD_INPUT",
    )
    rescue = recovery_config(client.channel)
    require(rescue and client.current, "NOT_PROVISIONED")
    status = client.status()
    require(
        status["phase"] == "verified"
        and status["token"] == req["token"]
        and status["version"] == req["confirm"],
        "CHANGED",
    )
    try:
        arm(client, req["token"], req["confirm"], rescue)
        os.sync()
        # A successful BusyBox return is a reboot request, not an install receipt.
        subprocess.run(["/sbin/reboot"], check=True, timeout=8)
        return client.save("rebooting")
    except (OSError, subprocess.SubprocessError) as exc:
        # Do not re-arm on an uncertain reboot. BCB remains authoritative.
        raise Problem("UNKNOWN") from exc
