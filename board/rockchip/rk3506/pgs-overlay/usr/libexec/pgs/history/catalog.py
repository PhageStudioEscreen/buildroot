"""Device-owned allowlist. No arbitrary application directories, accounts or package binaries."""

import contextlib
import fcntl
import json
import os
import re
import stat

from storage import MAX_ITEMS, Problem, digest, directory, read, require, sync

PGS = "userdata/pgs/"
FILES = {
    "system": PGS + "system/settings.json",
    "clock": PGS + "system/clock.json",
    "proxy": PGS + "system/proxy.json",
    "wifi": "etc/wpa_supplicant.conf",
    "sources": "etc/pgs/sources.json",
}
# Only known preference files, never account state, local catalog caches or token storage.
for app in ("menu", "keyboard", "pomodoro", "quota", "nes", "flappybird", "sushi", "helloworld"):
    leaf = "current" if app in ("keyboard", "nes") else "config.json"
    FILES["app." + app] = PGS + "apps/" + app + "/" + leaf
GROUPS = (*FILES, "saves")
SAVE = re.compile(r"save:(bundle|user|external):([^/\\\x00-\x1f]{1,160}\.srm)")
WLAN_FACTORY = "6f8fea10094091e6292c9ae4735b8b5f881daabce0c30f7362dbfc9471a809e4"


def parse(raw):
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise Problem("INVALID_CONFIG") from exc
    require(isinstance(obj, dict), "INVALID_CONFIG")
    return obj


class Catalog:
    def __init__(self, root):
        self.root = root
        self.data_dev = directory(root / "userdata")
        self.system_dev = root.stat().st_dev
        for name in ("pgs", "pgs/backups", "pgs/cache", "pgs/apps", "pgs/system"):
            directory(root / "userdata" / name, private=True, device=self.data_dev)

    def file(self, key):
        if key in FILES:
            return self.root / FILES[key]
        match = SAVE.fullmatch(key)
        require(match and match[2].isprintable(), "BAD_INPUT")
        return self.root / PGS / "apps/nes/saves" / match[1] / match[2]

    def parent(self, path, create=False):
        rel = path.relative_to(self.root)
        dev = self.data_dev if rel.parts[0] == "userdata" else self.system_dev
        current = self.root
        for part in rel.parts[:-1]:
            current /= part
            if not os.path.lexists(current):
                if not create:
                    return False
                current.mkdir(mode=0o700)
                sync(current.parent)
            directory(current, device=dev)
        return True

    def optional(self, path):
        if not self.parent(path) or not os.path.lexists(path):
            return None
        return read(path)

    def firmware(self):
        raw = self.optional(self.root / "etc/escreen-firmware.json")
        if not raw:
            return ""
        version = parse(raw).get("version", "")
        require(isinstance(version, str) and re.fullmatch(r"[0-9.]{1,32}", version), "INVALID_CONFIG")
        return version

    def app_version(self, key):
        app = "nes" if key.startswith("save:") else key[4:]
        info = self.optional(self.root / "usr/lib/pgs/apps" / app / "info.json")
        if info is None:
            return ""
        obj = parse(info)
        require(
            obj.get("id") == app
            and isinstance(obj.get("version"), str)
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-dev)?", obj["version"]),
            "INVALID_CONFIG",
        )
        return obj["version"]

    def capture(self, key):
        path = self.file(key)
        data = self.optional(path)
        if key.startswith(("app.", "save:")):
            version = self.app_version(key)
        elif key == "sources":
            pub = self.optional(self.root / "usr/lib/pgs/tools/pgs_pkg/official.pub")
            require(pub, "UNSUPPORTED")
            version = digest(pub)
        else:
            version = "1"
        if data is not None and path.suffix == ".json":
            obj = parse(data)
            if key in ("system", "clock", "proxy"):
                require(obj.get("schema_version") == 1, "INVALID_CONFIG")
        return data, version

    def available(self):
        groups, invalid = [], []
        for key in GROUPS:
            try:
                if self.selection([key]):
                    groups.append(key)
            except (OSError, Problem):
                invalid.append(key)
        return groups, invalid

    def selection(self, groups):
        require(
            isinstance(groups, list)
            and 0 < len(groups) <= len(GROUPS)
            and all(x in GROUPS for x in groups)
            and len(set(groups)) == len(groups),
            "BAD_INPUT",
        )
        keys = []
        for key in groups:
            if key == "saves":
                for category in ("bundle", "user", "external"):
                    folder = self.root / PGS / "apps/nes/saves" / category
                    if not self.parent(folder / "entry"):
                        continue
                    for entry in folder.iterdir():
                        if entry.name.endswith(".srm"):
                            name = "save:" + category + ":" + entry.name
                            self.file(name)
                            keys.append(name)
                            require(len(keys) <= MAX_ITEMS, "LIMIT")
            else:
                data = self.optional(self.file(key))
                if data is None or (key == "wifi" and digest(data) == WLAN_FACTORY):
                    continue
                keys.append(key)
        return sorted(keys)

    @contextlib.contextmanager
    def guard(self, keys, candidate=None):
        with contextlib.ExitStack() as stack:
            if "wifi" in keys:
                for name in ("pgs-radio/wlan.lock", "pgs-wlan0.lock"):
                    path = self.root / "run" / name
                    if path.parent.is_dir():
                        # Legacy 1.91 mounts /run as root-owned sticky tmpfs.
                        # Only the direct, fixed lock name may use that exception.
                        parent = path.parent.lstat()
                        if name == "pgs-wlan0.lock" and parent.st_mode & stat.S_ISVTX:
                            require(stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.geteuid())
                        else:
                            directory(path.parent)
                        fd = os.open(path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                        stack.callback(os.close, fd)
                        info = os.fstat(fd)
                        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                                and info.st_uid == os.geteuid() and info.st_dev == parent.st_dev)
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        require(os.path.samestat(info, path.lstat()))
            if "sources" in keys or any(k.startswith(("app.", "save:")) for k in keys):
                lock = self.root / PGS / "cache/.lock"
                if os.path.lexists(lock):
                    read(lock, 4096)
                if "sources" in keys:
                    from pgs_pkg.client import Client

                    client = Client(self.root)
                    if candidate is not None:
                        client.config = candidate
                    stack.enter_context(client.locked())
                else:
                    fd = os.open(lock, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                    stack.callback(os.close, fd)
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
