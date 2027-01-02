"""Private, same-device history. One bounded compressed stream per registered item."""

from contextlib import contextmanager
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
import zlib

LIMIT = 2 << 20
TOTAL = 16 << 20
MAX_ITEMS = 128
ID = re.compile(r"[0-9]{12}-[0-9a-f]{16}")


class Problem(Exception):
    pass


def require(condition, code="UNSAFE"):
    if not condition:
        raise Problem(code)


def directory(path, *, private=False, device=None):
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid())
    require(not st.st_mode & (0o077 if private else 0o022))
    require(device is None or st.st_dev == device)
    return st.st_dev


def read(path, limit=LIMIT, *, private=False):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.geteuid())
    require(not st.st_mode & (0o077 if private else 0o022))
    require(st.st_size <= limit, "LIMIT")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as src:
        require(os.path.samestat(st, os.fstat(src.fileno())))
        data = src.read(limit + 1)
        require(len(data) == st.st_size and os.fstat(src.fileno()).st_ctime_ns == st.st_ctime_ns, "CHANGED")
        return data


def sync(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def stage(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pgs-tmp-", delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            yield tmp
        finally:
            tmp.unlink(missing_ok=True)


def publish_new(tmp, target):
    # No transient second hard link: a power cut between link and unlink
    # would leave a two-link configuration that both consumers must refuse.
    import ctypes

    swap = ctypes.CDLL(None, use_errno=True).renameat2
    if swap(-100, os.fsencode(tmp), -100, os.fsencode(target), 1):  # RENAME_NOREPLACE
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def atomic(path, data):
    with stage(path, data) as tmp:
        tmp.replace(path)
        sync(path.parent)


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


@contextmanager
def locked(folder):
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class Store:
    def __init__(self, base, cid):
        self.path = base / "history-v1"
        self.device = directory(base, private=True)
        if not os.path.lexists(self.path):
            self.path.mkdir(mode=0o700)
            sync(base)
        directory(self.path, private=True, device=self.device)
        self.cleanup_interrupted()
        secret = self.path / "device.key"
        if not os.path.lexists(secret):
            require(not any(self.path.iterdir()), "MISMATCH")
            atomic(secret, os.urandom(32))
        key = read(secret, 32, private=True)
        require(len(key) == 32, "MISMATCH")
        self.key = hmac.digest(key, b"EScreen-history-v1:" + cid.encode(), "sha256")
        if not (self.path / "identity").exists():
            require(set(os.listdir(self.path)) == {"device.key"}, "MISMATCH")
            self.save("identity", {"format": 1})
        require(self.load("identity") == {"format": 1}, "MISMATCH")

    def cleanup_interrupted(self):
        # The parent lock excludes all other writers. Never recurse into unknown
        # trees, visible snapshots, private key files or the migration directory.
        changed = False
        for entry in self.path.iterdir():
            if re.fullmatch(r"\.pgs-tmp-[a-z0-9_]{8}", entry.name):
                st = entry.lstat()
                if stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid() and st.st_nlink == 1:
                    entry.unlink()
                    changed = True
            elif re.fullmatch(r"\.(creating-[a-z0-9_]{8}|removed-[0-9]{12}-[a-f0-9]{16})", entry.name):
                directory(entry, private=True, device=self.device)
                files = list(entry.iterdir())
                if any(
                    not re.fullmatch(r"(manifest|[0-9]{1,3}|\.pgs-tmp-[a-z0-9_]{8})", f.name)
                    or not stat.S_ISREG(f.lstat().st_mode)
                    for f in files
                ):
                    continue
                for f in files:
                    f.unlink()
                entry.rmdir()
                changed = True
        if changed:
            sync(self.path)

    def token(self, name, value):
        return hmac.digest(self.key, name.encode() + b"\0" + encode(value), "sha256").hex()

    def save(self, name, value, folder=None):
        atomic((folder or self.path) / name, encode([self.token(name, value), value]))

    def load(self, name, folder=None):
        try:
            tag, obj = json.loads(read((folder or self.path) / name, 256 << 10, private=True))
            require(isinstance(tag, str) and hmac.compare_digest(tag, self.token(name, obj)), "MISMATCH")
            return obj
        except (ValueError, TypeError, RecursionError) as exc:
            raise Problem("CORRUPT") from exc

    def ids(self):
        return sorted((x for x in os.listdir(self.path) if ID.fullmatch(x)), reverse=True)

    def folder(self, ident):
        require(isinstance(ident, str) and ID.fullmatch(ident), "BAD_INPUT")
        path = self.path / ident
        directory(path, private=True, device=self.device)
        return path

    def meta(self, ident):
        data = self.load("manifest", self.folder(ident))
        require(data["id"] == ident and data["format"] == 1, "MISMATCH")
        return data

    def content(self, meta, index, folder=None):
        item = meta["items"][index]
        path = (folder or self.folder(meta["id"])) / str(index)
        packed = read(path, LIMIT + 4096, private=True)
        require(len(packed) == item["bytes"], "CORRUPT")
        stream = zlib.decompressobj()
        try:
            raw = stream.decompress(packed, LIMIT + 1)
        except zlib.error as exc:
            raise Problem("CORRUPT") from exc
        require(
            stream.eof
            and not stream.unused_data
            and len(raw) == item["size"] <= LIMIT
            and digest(raw) == item["hash"],
            "CORRUPT",
        )
        return raw

    def verify(self, ident, folder=None):
        meta = self.meta(ident) if folder is None else self.load("manifest", folder)
        require(meta["id"] == ident and meta["format"] == 1, "MISMATCH")
        for index in range(len(meta["items"])):
            self.content(meta, index, folder)
        return meta

    def create(self, kind, name, items, capture, firmware, *, period=None, unchanged=None, upgrade=None):
        require(0 < len(items) <= MAX_ITEMS, "LIMIT" if items else "EMPTY")
        require(isinstance(name, str) and len(name) <= 48 and (not name or name.isprintable()), "BAD_INPUT")
        if (
            unchanged
            and firmware == unchanged["firmware"]
            and items == [i["key"] for i in unchanged["items"]]
        ):
            for item in unchanged["items"]:
                raw, version = capture(item["key"])
                if digest(raw) != item["hash"] or version != item["version"]:
                    break
            else:
                return None
        counter = self.path / "sequence"
        seq = (self.load("sequence") if counter.exists() else 0) + 1
        ident = f"{seq:012d}-" + os.urandom(8).hex()
        meta = dict(
            format=1,
            id=ident,
            kind=kind,
            name=name,
            created=int(time.time()),
            firmware=firmware,
            protected=upgrade is not None,
            period=period,
            items=[],
            bytes=0,
        )
        if upgrade is not None:
            meta["upgrade"] = upgrade
        with tempfile.TemporaryDirectory(dir=self.path, prefix=".creating-") as work:
            folder = Path(work)
            total = 0
            for index, key in enumerate(items):
                data, version = capture(key)
                require(data is not None, "CHANGED")
                total += len(data)
                require(len(data) <= LIMIT and total <= TOTAL, "LIMIT")
                require(shutil.disk_usage(folder).free >= len(data) + (4 << 20), "NO_SPACE")
                packed = zlib.compress(data, 3)
                atomic(folder / str(index), packed)
                meta["items"].append(
                    dict(key=key, hash=digest(data), version=version, bytes=len(packed), size=len(data))
                )
                meta["bytes"] += len(packed)
            # Do not publish a mix of different revisions after concurrent saves.
            for row in meta["items"]:
                raw, version = capture(row["key"])
                require(digest(raw) == row["hash"] and version == row["version"], "CHANGED")
            if unchanged and meta["items"] == unchanged["items"] and firmware == unchanged["firmware"]:
                return None
            self.save("manifest", meta, folder)
            self.verify(ident, folder)
            self.save("sequence", seq)
            folder.rename(self.path / ident)
            sync(self.path)
        return meta

    def remove(self, ident):
        meta = self.meta(ident)
        require(not meta["protected"], "PROTECTED")
        trash = self.path / (".removed-" + ident)
        self.folder(ident).rename(trash)
        sync(self.path)
        shutil.rmtree(trash)
        sync(self.path)
