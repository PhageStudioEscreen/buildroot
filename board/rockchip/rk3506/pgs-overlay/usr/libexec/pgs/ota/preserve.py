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


def _inventory(root, pulse):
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
    return rows


def describe(root, pulse=lambda: None):
    return digest(encode(_inventory(root, pulse)))


def copy(root, target, *, restore=False):
    if not restore:
        # The user may have removed every optional application.
        (target / APPS).mkdir(parents=True, exist_ok=True)
    for rel in paths(root):
        src = root / rel
        dst = target / rel
        require(dst.parent.resolve().is_relative_to(target.resolve()) and not dst.is_symlink(), "BAD_PROFILE")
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


def restore(profile, target, expected, pulse=lambda: None):
    """Only on the freshly verified, offline target image, never the live old root."""
    saved = _inventory(profile, pulse)
    require(digest(encode(saved)) == expected, "BAD_PROFILE")
    wanted = {name: (mode, value) for name, mode, value in saved}
    del saved
    # A new desktop may need a new runtime. Include it in readback verification
    # without dropping the older slots used by personal apps and their backups.
    for name, mode, value in _inventory(target, pulse):
        if name == LIBS or name.startswith(LIBS + "/") or name == "etc/wpa_supplicant.conf":
            wanted.setdefault(name, (mode, value))

    # Do not silently undo an uninstall just because a package is preinstalled
    # on new devices. Only prune a clean factory slot + its exact D-Bus link.
    for rel in list(paths(target)):
        if not rel.startswith(APPS + "/") or rel in wanted:
            continue
        app = target / rel
        name = "com.pgsapp." + app.name + ".service"
        link = target / SERVICES / name
        require(
            not app.name.startswith(".")
            and app.resolve() == app
            and not os.path.lexists(app / ".pgs-origin.json")
            and (app / name).is_file()
            and link.parent.resolve() == link.parent
            and link.is_symlink()
            and os.readlink(link) == "../../../lib/pgs/apps/" + app.name + "/" + name,
            "BAD_FACTORY_SLOT",
        )
        link.unlink()
        shutil.rmtree(app)
    copy(profile, target, restore=True)
    for name, mode, value in _inventory(target, pulse):
        require(wanted.pop(name, None) == (mode, value), "RESTORE_FAILED")
    require(not wanted, "RESTORE_FAILED")
