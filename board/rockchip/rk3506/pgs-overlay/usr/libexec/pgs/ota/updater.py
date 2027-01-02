"""The online process stages updates. Only an independently keyed recovery writes images."""

import errno
import os
from pathlib import Path
import subprocess
import time
from time import sleep

import manifest
import schedule
import transfer
import upkeep
from storage import Problem, atomic, directory, encode, locked, read, require

DATA = Path("/userdata")
STATE = Path("/run/pgs-ota.json")
MODEL = b"PhageStudio EScreen 1.91"


def layout(disk, root_dev, data_dev):
    def field(path):
        return (disk / path).read_text().strip()

    require(field("device/type") == "MMC", "WRONG_DEVICE")
    names = ("uboot", "boot", "rootfs", "recovery", "misc", "userdata")
    require(
        {p.name for p in disk.glob("mmcblk0p*")} == {f"mmcblk0p{i}" for i in range(1, 7)},
        "LAYOUT",
    )
    pos = 4 * 2048
    for i, (name, mib) in enumerate(zip(names, (4, 32, 1376, 128, 12, None)), 1):
        part = f"mmcblk0p{i}/"
        require(
            f"PARTNAME={name}" in field(part + "uevent").splitlines() and int(field(part + "start")) == pos,
            "LAYOUT",
        )
        length = int(field(part + "size"))
        require(
            length == (mib * 2048 if mib else int(field("size")) - pos - 33) and length > 0,
            "LAYOUT",
        )
        if i in (3, 6):
            dev = root_dev if i == 3 else data_dev
            require(field(part + "dev") == f"{os.major(dev)}:{os.minor(dev)}", "LAYOUT")
        pos += length


def device():
    require(
        os.geteuid() == 0 and Path("/proc/device-tree/model").read_bytes().rstrip(b"\0") == MODEL,
        "WRONG_DEVICE",
    )
    require(
        subprocess.run(
            ["/etc/init.d/S06escreen-data", "status"],
            timeout=5,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode
        == 0,
        "STORAGE",
    )
    dev = directory(DATA)
    layout(Path("/sys/block/mmcblk0"), Path("/").stat().st_dev, dev)
    directory(DATA / "pgs", private=True, device=dev)
    folder = DATA / "pgs/ota-v1"
    folder.mkdir(mode=0o700, exist_ok=True)
    directory(folder, private=True, device=dev)
    return Updater(folder, STATE, manifest.current(), manifest.KEY)


def error(exc):
    if isinstance(exc, Problem):
        return str(exc)
    if isinstance(exc, BlockingIOError):
        return "BUSY"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "TIMEOUT"
    if isinstance(exc, OSError):
        return "NO_SPACE" if exc.errno == errno.ENOSPC else "STORAGE"
    return "UNKNOWN"


class Updater:
    def __init__(self, folder, state, current, key, channel="stable"):
        self.channel = channel
        self.folder, self.state, self.current, self.key = folder, state, current, key
        self.checkpoint = folder / "channel.json"

    def save(self, phase, **extra):
        row = dict(phase=phase, current=self.current, **extra)
        atomic(self.state, encode(row))
        return row

    def status(self):
        if not os.path.lexists(self.state):
            return dict(phase="idle", current=self.current)
        # An atomic replacement can race lstat/open while the worker reports progress.
        try:
            row = manifest.decode(read(self.state, 4096, private=True))
        except Problem:
            row = manifest.decode(read(self.state, 4096, private=True))
        if row["phase"] in ("checking", "downloading", "verifying"):
            try:
                with locked(self.folder):
                    # A writer may have finished between the read and the lock.
                    if read(self.state, 4096, private=True) == encode(row):
                        return self.save("error", code="INTERRUPTED")
            except BlockingIOError:
                pass
        if row.get("expires", float("inf")) <= time.time():
            return dict(phase="error", current=self.current, code="EXPIRED")
        return upkeep.decorate(self, row)

    def fetch(self):
        now = int(time.time())
        require(now >= 1704067200, "CLOCK")
        raw = transfer.channel()
        body, token = manifest.verify(raw, int(time.time()), self.key, self.channel)
        old = None
        if os.path.lexists(self.checkpoint):
            old = manifest.decode(read(self.checkpoint, 1024, private=True))
            require(
                body["sequence"] > old["sequence"]
                or (body["sequence"] == old["sequence"] and old["token"] == token),
                "REPLAY",
            )
        # A withdrawn or superseded entry must not leave a previous candidate
        # marked ready, even if the user has not yet requested the replacement.
        if old is None or old["token"] != token:
            (self.folder / "verified.json").unlink(missing_ok=True)
            atomic(self.checkpoint, encode(dict(sequence=body["sequence"], token=token)))
        return raw, body, token

    def run(self, expected=None):
        # Only a user-confirmed download is resumable. Keep the worker lock;
        # each attempt checks the signed channel again before opening a part.
        waits = iter((2, 5, 10, 20, 30, 45) if expected else ())
        while True:
            try:
                return self._attempt(expected)
            except Exception as exc:
                reason = error(exc)
                delay = next(waits, None)
                if not delay or reason not in ("DNS", "NETWORK", "TIMEOUT", "INCOMPLETE"):
                    return self.save("error", code=reason)
                self.save("checking", retry_after=delay, code=reason)
                sleep(delay)

    def _attempt(self, expected):
        raw, body, token = self.fetch()
        release = body["release"]
        if expected:
            require(expected == token and release, "CHANGED")
        info = dict(checked=int(time.time()), expires=body["expires"])
        if release is None:
            return self.save("withdrawn", **info)
        target = release["version"]
        if self.current and manifest.version(target) <= manifest.version(self.current):
            require(not expected, "CHANGED")
            return self.save("current", **info)
        images = release["images"]
        total = sum(i["bytes"] for i in images.values())
        info.update(version=target, notes=release["notes"], total=total, token=token)
        marker = self.folder / "verified.json"
        if not expected:
            # After reboot the signed receipt is not proof of current bytes.
            # An explicit download request will verify cached files again.
            sizes = {k: v["bytes"] for k, v in images.items()}
            return upkeep.decorate(self, self.save("available", download_bytes=sizes, **info))
        require(schedule.ready_clock(), "CLOCK")
        # The confirmation is for this exact signed release. Invalidate the
        # previous staging marker before reusing either of the two files.
        upkeep.check_space(self, images)
        marker.unlink(missing_ok=True)
        base = 0
        last = 0
        for part in manifest.LIMITS:

            def progress(done, speed, verifying=False, part=part, base=base):
                nonlocal last
                now = time.monotonic()
                if verifying or now - last >= 1:
                    last = now
                    self.save(
                        "verifying" if verifying else "downloading",
                        part=part,
                        done=base + done,
                        speed=speed,
                        **info,
                    )

            transfer.download(self.folder, release, part, progress)
            base += images[part]["bytes"]
        # Do not mark a withdrawn or superseded candidate ready.
        require(self.fetch()[2] == token, "CHANGED")
        atomic(marker, raw)
        import handoff

        completed = self.save(
            "verified",
            done=total,
            installable=bool(self.current and handoff.recovery_config(self.channel)),
            **info,
        )
        return upkeep.decorate(self, completed)

    def request(self, req):
        require(type(req) is dict, "BAD_INPUT")
        if req == {"op": "storage"}:
            return upkeep.review(self)
        if req.get("op") == "release" and set(req) == {"op", "token"}:
            return upkeep.release(self, req["token"])
        if req == {"op": "status"}:
            return self.status()
        if req.get("op") == "install":
            import handoff

            return handoff.confirm(self, req)
        check = req == {"op": "check"}
        require(
            check
            or (
                set(req) == {"op", "token"}
                and req["op"] == "download"
                and type(req["token"]) is str
                and manifest.HEX.fullmatch(req["token"])
            ),
            "BAD_INPUT",
        )
        with locked(self.folder):
            if not check:
                before = (
                    manifest.decode(read(self.state, 4096, private=True)) if self.state.exists() else {}
                )
                require(
                    before.get("phase") == "available" and before.get("token") == req["token"],
                    "CHANGED",
                )
                require(not upkeep.decorate(self, before)["missing_mib"], "NO_SPACE")
            row = self.save("checking")
            if check:
                return self.run()
            # No resident daemon. The child inherits the same flock until exit;
            # redirect all pipes before network I/O so closing Setting is safe.
            if os.fork():
                return row
            try:
                os.setsid()
                with open(os.devnull, "r+b") as null:
                    for fd in range(3):
                        os.dup2(null.fileno(), fd)
                self.run(req["token"])
            finally:
                os._exit(0)
