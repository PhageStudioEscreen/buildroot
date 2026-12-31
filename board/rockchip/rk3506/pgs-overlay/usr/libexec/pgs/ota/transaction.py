"""Shared transaction journal for the 1.91 compact layout. Never address the entire disk."""

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import stat
import struct

import manifest
from storage import require, encode, digest

MIB = 1024 * 1024
BCB = 16 * 1024
RECOVER = b"boot-recovery".ljust(32, b"\0")
SEALS = (MIB, 2 * MIB)
JOURNAL = (3 * MIB, 4 * MIB)
MAGIC = b"PGSTXN01"
CAP = 4096
BLOCK = 256 * 1024
PART = {"boot": 2, "rootfs": 3, "recovery": 4, "misc": 5, "userdata": 6}
SIZES = {"boot": 32 * MIB, "rootfs": 1376 * MIB, "misc": 12 * MIB, "recovery": 128 * MIB}
MEDIA = Path("/sys/block/mmcblk0")
BASE = Path("/userdata/pgs/ota-v1")


def identity():
    return digest((MEDIA / "device/cid").read_bytes().strip())


def dev(name):
    return Path("/dev") / f"mmcblk0p{PART[name]}"


@contextmanager
def partition(name, write=False):
    require(not write or name in ("boot", "rootfs", "misc"), "FORBIDDEN")
    path = dev(name)
    flags = os.O_RDWR if write else os.O_RDONLY
    if write and name != "misc":
        # Recovery PID 1 runs the only program allowed to change boot/rootfs.
        require(os.getppid() == 1 and Path("/init").samefile("/proc/1/exe"), "NOT_RECOVERY")
        flags |= os.O_EXCL
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        s = os.fstat(fd)
        require(stat.S_ISBLK(s.st_mode) and s.st_rdev == os.makedev(179, PART[name]), "BAD_DEVICE")
        require(os.lseek(fd, 0, os.SEEK_END) == SIZES[name], "BAD_SIZE")
        if name == "misc":
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def chunk(fd, n, offset):
    data = os.pread(fd, n, offset)
    require(len(data) == n, "SHORT_READ")
    return data


def store(fd, position, data):
    require(
        (position in JOURNAL and len(data) == CAP) or (position in (BCB, *SEALS) and len(data) == 512),
        "BAD_OFFSET",
    )
    require(os.pwrite(fd, data, position) == len(data), "SHORT_WRITE")
    os.fsync(fd)
    require(chunk(fd, len(data), position) == data, "READBACK")


def command(fd, value):
    require(value in (bytes(32), RECOVER), "BAD_COMMAND")
    old = chunk(fd, 512, BCB)
    require(old[:32] in (bytes(32), RECOVER), "OTHER_REQUEST")
    store(fd, BCB, value + old[32:])


def seal(fd):
    header = chunk(fd, 4096, 0)
    magic, size = struct.unpack_from(">II", header)
    require(magic == 0xD00DFEED and 40 <= size < 4096 and size % 512 == 0, "BAD_FIT")
    return (b"PGSOK001" + hashlib.sha256(header[:size]).digest()).ljust(512, b"\0")


def read_journal(fd):
    valid = []
    for offset in JOURNAL:
        raw = chunk(fd, CAP, offset)
        if raw == bytes(CAP):
            continue
        data = raw[40:].rstrip(b"\0")
        if raw[:8] == MAGIC and raw[8:40] == hashlib.sha256(data).digest():
            valid.append(manifest.decode(data))
    if not valid:
        require(all(chunk(fd, CAP, n) == bytes(CAP) for n in JOURNAL), "BAD_JOURNAL")
        return None
    require(
        len(valid) == 1 or valid[0] == valid[1] or valid[0]["revision"] != valid[1]["revision"],
        "BAD_JOURNAL",
    )
    return max(valid, key=lambda x: x["revision"])


def save(fd, job, phase):
    job.update(phase=phase, revision=job.get("revision", 0) + 1)
    data = encode(job)
    require(len(data) <= CAP - 40, "JOURNAL_FULL")
    raw = (MAGIC + hashlib.sha256(data).digest() + data).ljust(CAP, b"\0")
    for n in JOURNAL:
        store(fd, n, raw)


def hash_stream(fd, size, pulse=lambda: None):
    h = hashlib.sha256()
    for pos in range(0, size, BLOCK):
        h.update(chunk(fd, min(BLOCK, size - pos), pos))
        pulse()
    return h.hexdigest()


def resume_seals(misc, job, phase):
    with partition("boot") as boot:
        expected = seal(boot)
    for pos in SEALS:
        store(misc, pos, expected)
    save(misc, job, phase)
    command(misc, bytes(32))
