"""Local calendar periods, not elapsed 24 h intervals. No cloud or PC clock."""

from datetime import datetime, timedelta
import os
from pathlib import Path
import re
import subprocess
import time

from storage import Problem, atomic, require

DEFAULT = dict(enabled=False, days=list(range(7)), minute=0, keep=3)


def policy(store):
    return store.load("schedule") if os.path.lexists(store.path / "schedule") else dict(DEFAULT)


def configure(store, req):
    days = req["days"]
    require(
        type(req["enabled"]) is bool
        and type(req["keep"]) is int
        and 1 <= req["keep"] <= 30
        and type(req["minute"]) is int
        and 0 <= req["minute"] < 1440
        and isinstance(days, list)
        and 1 <= len(days) <= 7
        and all(type(x) is int and 0 <= x <= 6 for x in days)
        and len(set(days)) == len(days),
        "BAD_INPUT",
    )
    old = policy(store)
    require(store.token("schedule-edit", old) == req["token"], "CHANGED")
    updated = dict(old, days=sorted(days), minute=req["minute"], keep=req["keep"], enabled=req["enabled"])
    if updated["enabled"] and (
        not old["enabled"] or updated["days"] != old["days"] or updated["minute"] != old["minute"]
    ):
        updated["start"] = datetime.now().date().isoformat()
    store.save("schedule", updated)
    return {"status": "saved"}


def due(cfg, now):
    # Monday = 0. A jump ahead produces only the most recent missed occurrence.
    for n in range(8):
        d = now.date() - timedelta(days=n)
        if d.weekday() in cfg["days"] and (n or 60 * now.hour + now.minute >= cfg["minute"]):
            return d.isoformat()
    raise Problem("INVALID_CONFIG")


def ready_clock():
    # A previous NTP lock on this boot remains useful after losing WLAN.
    marker = Path("/run/pgs-backup-time")
    offset = int(time.time() - time.clock_gettime(time.CLOCK_BOOTTIME))
    try:
        if abs(offset - int(marker.read_text())) < 90:
            return True
    except (OSError, ValueError):
        pass
    try:
        query = subprocess.run(
            ["/usr/bin/ntpq", "-n", "-c", "rv 0 leap,stratum", "127.0.0.1"],
            capture_output=True,
            timeout=4,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if (
        query.returncode
        or not re.search(r"\bleap=00\b", query.stdout)
        or not re.search(r"\bstratum=([1-9]|1[0-5])\b", query.stdout)
    ):
        return False
    atomic(marker, str(offset).encode())
    return True


def idle():
    # Conservative first profile: sustained external power indication and display asleep.
    def matches(pattern, value):
        for path in Path("/sys/class").glob(pattern):
            try:
                if path.read_text().strip() == value:
                    return True
            except OSError:
                pass
        return False

    return (
        time.clock_gettime(time.CLOCK_BOOTTIME) >= 180
        and (matches("udc/*/state", "configured") or matches("power_supply/*/online", "1"))
        and matches("backlight/*/brightness", "0")
        and Path("/run/pgs-session/foreground-ready").exists()
    )


def next_window(cfg, now):
    if not cfg["enabled"]:
        return ""
    for n in range(-7, 8):
        d = now.date() + timedelta(days=n)
        if (
            d.weekday() in cfg["days"]
            and d.isoformat() >= cfg.get("start", "")
            and d.isoformat() > cfg.get("last", "")
        ):
            if n < 0 or (n == 0 and 60 * now.hour + now.minute >= cfg["minute"]):
                return "due"
            return d.isoformat()
    return "clock"


def status(store):
    cfg = policy(store)
    fields = {k: cfg[k] for k in (*DEFAULT, "last", "attempt", "result", "lastSuccess") if k in cfg}
    return dict(fields, token=store.token("schedule-edit", cfg), next=next_window(cfg, datetime.now()))


def perform(service, now):
    store = service.store
    cfg = policy(store)
    if not cfg["enabled"] or service.pending():
        return
    period = due(cfg, now)
    if period < cfg.get("start", "") or period <= cfg.get("last", ""):
        return
    history = []
    for ident in store.ids():
        try:
            row = store.meta(ident)
        except (OSError, Problem):
            continue
        if row["kind"] == "auto":
            history.append(row)
    latest = history[0] if history else None
    # The manifest was committed but power may have failed before the policy update.
    if latest and period <= latest["period"]:
        store.verify(latest["id"])
        cfg.update(last=latest["period"], lastSuccess=latest["created"], result="saved")
        store.save("schedule", cfg)
        return
    groups = [key for key in service.groups if key not in ("wifi", "sources")]
    cfg["attempt"] = int(now.timestamp())
    try:
        if latest:
            try:
                store.verify(latest["id"])
            except (OSError, Problem):
                latest = None
        saved = service.create(groups, "", kind="auto", period=period, unchanged=latest)
        cfg.update(last=max(period, cfg.get("last", "")), result="unchanged")
        if saved:
            cfg.update(lastSuccess=saved["created"], result="saved")
        store.save("schedule", cfg)
    except Exception:
        cfg["result"] = "failed"
        store.save("schedule", cfg)
        raise
    if not saved:
        return
    # A failed, partial or unchanged run never triggers pruning. Neither do policy edits.
    store.verify(saved["id"])
    keep_old = cfg["keep"] - 1
    for row in history:
        if row["protected"]:
            continue
        try:
            store.verify(row["id"])
            if keep_old:
                keep_old -= 1
                continue
            store.remove(row["id"])
        except (OSError, Problem):
            cfg["result"] = "cleanup_pending"
            store.save("schedule", cfg)
            break
