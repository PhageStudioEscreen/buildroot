#!/usr/bin/env python3
"""Check the installed backup entry points in the final ext4 image, without mounting."""

from pathlib import Path
import re
import subprocess
import sys

OVERLAY = Path(__file__).resolve().parent / "pgs-overlay"
HOOKS = ("etc/init.d/S07pgs-restore", "etc/init.d/S98pgs-backup", "usr/bin/pgs-backup")
MODULES = tuple("usr/libexec/pgs/history/" + m + ".py" for m in ("storage", "catalog", "schedule", "service"))


def query(image, command):
    result = subprocess.run(["debugfs", "-R", command, image], capture_output=True, timeout=20, check=True)
    if any(line and not line.startswith(b"debugfs ") for line in result.stderr.splitlines()):
        raise ValueError("Cannot inspect " + command)
    return result.stdout


def check(image):
    for name in (*HOOKS, *MODULES):
        stat = query(image, "stat /" + name)
        mode = re.search(rb"Mode:\s+([0-7]+)", stat)
        if (
            not mode
            or b"Type: regular" not in stat
            or not re.search(rb"User:\s+0\b", stat)
            or int(mode[1], 8) & 0o022
            or (name in HOOKS and not int(mode[1], 8) & 0o100)
        ):
            raise ValueError("Incorrect backup file permissions: " + name)
        if query(image, "cat /" + name) != (OVERLAY / name).read_bytes():
            raise ValueError("Outdated backup file: " + name)
    if b"__pycache__" in query(image, "ls -p /usr/libexec/pgs/history"):
        raise ValueError("Unexpected host bytecode")
    if b"/pgs/" in query(image, "ls -p /userdata"):
        raise ValueError("Do not include private data in the firmware")
    print("PGS backup service: verified entry points and modules")


if __name__ == "__main__":
    path = Path(sys.argv[1])
    try:
        check((path / "rootfs.ext4" if path.is_dir() else path).resolve(strict=True))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"PGS backup: {error}")
