"""Same-device migration of specific mutable files and installed application slots.
Never extract a general archive or import scripts, device nodes, links or a new trust root.
"""

import hashlib
import os
import re
import shutil
import stat

from storage import digest, encode, require

APPS = "usr/lib/pgs/apps"
LIBS = "usr/lib/pgs/libs"
KEY = "usr/lib/pgs/tools/pgs_pkg/official.pub"
SERVICES = "usr/share/dbus-1/services"
STATIC = ("etc/wpa_supplicant.conf", "etc/pgs/sources.json", "etc/.usb_config", "etc/.usb0_macaddr")
SLOT = re.compile(r"(?:\.(?:previous|original)-)?([a-zA-Z_][a-zA-Z0-9_]{0,99})")


def paths(root):
    for key in STATIC:
        if os.path.lexists(root / key):
            yield key
    for p in sorted((root / "etc/pgs").glob("dev-*")):
        if re.fullmatch(r"dev-[0-9a-f]{24}\.(?:json|pub)", p.name):
            yield str(p.relative_to(root))
    for p in sorted((root / "etc/ssh").glob("ssh_host_*")):
        if re.fullmatch(r"ssh_host_[a-z0-9]+_key(?:\.pub)?", p.name):
            yield str(p.relative_to(root))
    for entry in sorted((root / APPS).iterdir()):
        m = SLOT.fullmatch(entry.name)
        require(m and entry.is_dir() and not entry.is_symlink(), "BAD_SLOT")
        if m[1] == "menu":
            require(entry.name == "menu", "BAD_SLOT")
            continue
        # Keep the user's installed set, including preinstalled apps with
        # protected development and rollback copies. The desktop comes from the candidate.
        yield APPS + "/" + entry.name
    yield LIBS


def describe(root, pulse=lambda: None):
    rows = []
    for rel in paths(root):
        path = root / rel
        nodes = [path]
        while nodes:
            f = nodes.pop()
            s = f.lstat()
            require(
                s.st_uid == 0 and not s.st_mode & 0o6000 and s.st_dev == root.stat().st_dev, "BAD_PROFILE"
            )
            if stat.S_ISDIR(s.st_mode):
                nodes.extend(sorted(f.iterdir()))
                value = "dir"
            else:
                require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1, "BAD_PROFILE")
                h = hashlib.sha256()
                with f.open("rb") as src:
                    for b in iter(lambda: src.read(262144), b""):
                        h.update(b)
                        pulse()
                value = h.hexdigest()
            rows.append([str(f.relative_to(root)), stat.S_IMODE(s.st_mode), value])
            require(len(rows) <= 8192, "PROFILE_LIMIT")
    return digest(encode(rows))


def copy(root, target, *, restore=False):
    for rel in paths(root):
        src = root / rel
        dst = target / rel
        require(
            dst.parent.resolve().is_relative_to(target.resolve()) and not dst.is_symlink(), "BAD_PROFILE"
        )
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            if dst.exists():
                require(restore and dst.is_dir(), "BAD_PROFILE")
                if rel != LIBS:
                    shutil.rmtree(dst)
            shutil.copytree(src, dst, dirs_exist_ok=rel == LIBS)
        else:
            require(
                not dst.exists() or (restore and dst.is_file() and dst.stat().st_nlink == 1), "BAD_PROFILE"
            )
            if dst.exists():
                dst.unlink()
            shutil.copy2(src, dst)
        if restore and rel.startswith(APPS + "/") and not src.name.startswith("."):
            name = "com.pgsapp." + src.name + ".service"
            service = target / SERVICES / name
            link = "../../../lib/pgs/apps/" + src.name + "/" + name
            require((dst / name).is_file(), "BAD_SERVICE")
            if os.path.lexists(service):
                require(service.is_symlink() and os.readlink(service) == link, "BAD_SERVICE")
            else:
                service.symlink_to(link)
    os.sync()
