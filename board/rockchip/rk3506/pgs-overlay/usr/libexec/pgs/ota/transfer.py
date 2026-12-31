"""Bounded curl pipes: fixed HTTPS origins, explicit PGS proxy, never persist redirects."""

from contextlib import contextmanager
import gzip
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import time
from urllib.parse import urlsplit
import zlib

import manifest
from storage import Problem, atomic, encode, read, require, sync

PROXY = Path("/userdata/pgs/system/proxy.json")
HOSTS = {
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
}
RESERVE = 128 << 20
BLOCK = 65536


def proxy():
    if not os.path.lexists(PROXY):
        return ""
    obj = manifest.decode(read(PROXY, 2048, private=True))
    require(
        type(obj) is dict and obj.get("schema_version") == 1 and type(obj.get("enabled")) is bool,
        "PROXY",
    )
    if not obj["enabled"]:
        return ""
    host, port, kind = (obj.get(k) for k in ("host", "port", "type"))
    require(
        type(host) is str
        and re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", host)
        and type(port) is int
        and 1 <= port <= 65535
        and type(kind) is int
        and kind in (0, 1, 2),
        "PROXY",
    )
    return ("socks5h" if kind == 1 else "http") + f"://{host}:{port}"


def check_exit(code):
    if code:
        raise Problem(
            {5: "PROXY", 6: "DNS", 28: "TIMEOUT", 35: "TLS", 60: "TLS", 77: "TLS"}.get(code, "NETWORK")
        )


def headers(stream):
    line = stream.readline(4097)
    if not line:
        return None, {}
    match = re.match(rb"HTTP/\S+ (\d{3})(?: |\r?\n)", line)
    require(match and len(line) <= 4096, "HTTP")
    result = {}
    for _ in range(96):
        line = stream.readline(8193)
        if line in (b"\n", b"\r\n"):
            return int(match[1]), result
        name, sep, value = line.partition(b":")
        require(sep and len(line) <= 8192, "HTTP")
        key = name.decode("latin1").lower()
        if key in (
            "location",
            "content-length",
            "content-range",
            "etag",
            "content-encoding",
        ):
            require(key not in result, "HTTP")
            result[key] = value.strip().decode("latin1")
    raise Problem("HTTP")


@contextmanager
def response(url, start=0, etag="", *, feed=False):
    via = proxy()
    for _ in range(4):
        parsed = urlsplit(url)
        require(
            parsed.scheme == "https"
            and parsed.netloc in HOSTS
            and not re.search(r"[\x00-\x20\x7f\\]", url),
            "REDIRECT",
        )
        args = [
            "/usr/bin/curl",
            "-q",
            "-s",
            "--proto",
            "=https",
            "--globoff",
            "--suppress-connect-headers",
            "--dump-header",
            "-",
            "--connect-timeout",
            "8",
            "--max-time",
            "16" if feed else "3600",
            "--speed-limit",
            "1",
            "--speed-time",
            "25",
            "--proxy",
            via,
            "--header",
            "Accept-Encoding: identity",
            "-A",
            "EScreen-OTA/1",
        ]
        if start:
            args.extend(["-H", f"Range: bytes={start}-", "-H", "If-Range: " + etag])
        with subprocess.Popen(
            args + ["--", url],
            env={"PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as p:
            try:
                status, h = headers(p.stdout)
                if not status:
                    check_exit(p.wait())
                    raise Problem("NETWORK")
                if status in (301, 302, 303, 307, 308):
                    url = h.get("location", "")
                    continue
                if status == 404:
                    raise Problem("NO_CHANNEL" if feed else "NO_ASSET")
                require(
                    status in (200, 206) and h.get("content-encoding", "identity") == "identity",
                    "HTTP",
                )
                yield status, h, p.stdout
                check_exit(p.wait(timeout=5))
                return
            finally:
                if p.poll() is None:
                    p.kill()
    raise Problem("REDIRECT")


def channel():
    with response(manifest.CHANNEL, feed=True) as (status, _, src):
        require(status == 200, "HTTP")
        data = src.read(manifest.MAX_FEED + 1)
        require(len(data) <= manifest.MAX_FEED, "BAD_MANIFEST")
    return data


def size(path):
    if not os.path.lexists(path):
        return 0
    s = path.lstat()
    require(
        stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == os.geteuid() and not s.st_mode & 0o077
    )
    return s.st_size


def space(folder, remaining):
    require(shutil.disk_usage(folder).free >= RESERVE + remaining, "NO_SPACE")


def verify(path, image, pulse=lambda: None):
    # No extraction to disk, and never decompress unauthenticated input.
    require(size(path) == image["bytes"], "INCOMPLETE")
    checksum = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(BLOCK), b""):
            checksum.update(chunk)
            pulse()
    require(checksum.hexdigest() == image["sha256"], "CORRUPT")
    checksum, length = hashlib.sha256(), 0
    try:
        with gzip.open(path, "rb") as f:
            for chunk in iter(lambda: f.read(BLOCK), b""):
                length += len(chunk)
                require(length <= image["raw_bytes"], "CORRUPT")
                checksum.update(chunk)
                pulse()
    except (EOFError, gzip.BadGzipFile, zlib.error):
        raise Problem("CORRUPT") from None
    require(
        length == image["raw_bytes"] and checksum.hexdigest() == image["raw_sha256"],
        "CORRUPT",
    )


def download(folder, release, part, progress):
    image = release["images"][part]
    total = image["bytes"]
    path, meta = folder / (part + ".gz"), folder / (part + ".json")
    old = manifest.decode(read(meta, 1024, private=True)) if os.path.lexists(meta) else {}
    start = size(path)
    require(type(old) is dict, "CORRUPT")
    tag = old.get("etag", "")
    if old.get("sha256") != image["sha256"] or start > total:
        start = 0
    if start < total:
        if not re.fullmatch(r'"[!-~]{1,160}"', tag):
            start = 0  # no strong validator, restart rather than append unknown data
        space(folder, total - size(path))
        with response(manifest.url(release, part), start, tag) as (status, h, src):
            new = h.get("etag", "")
            if status == 206:
                if not (
                    start
                    and new == tag
                    and h.get("content-range") == f"bytes {start}-{total - 1}/{total}"
                    and h.get("content-length") == str(total - start)
                ):
                    # Never append a mismatched response. Discard only the
                    # stale validator so the next explicit attempt starts at 0.
                    meta.unlink(missing_ok=True)
                    raise Problem("BAD_RANGE")
            else:
                require("content-range" not in h, "BAD_RANGE")
                start = 0
            require(h.get("content-length") == str(total - start), "BAD_RANGE")
            if not re.fullmatch(r'"[!-~]{1,160}"', new):
                new = ""
            flags = os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | (os.O_APPEND if start else os.O_TRUNC)
            with os.fdopen(os.open(path, flags, 0o600), "wb", buffering=0) as f:
                require(os.fstat(f.fileno()).st_size == start)
                os.fsync(f.fileno())
                atomic(meta, encode(dict(sha256=image["sha256"], etag=new)))
                done, last = start, start
                began = time.monotonic()
                progress(done, 0)
                while done < total:
                    chunk = src.read(min(BLOCK, total - done))
                    if not chunk:
                        break
                    require(f.write(chunk) == len(chunk), "NO_SPACE")
                    done += len(chunk)
                    if done - last >= 1 << 20:
                        space(folder, total - done)
                        last = done
                    elapsed = time.monotonic() - began
                    progress(done, int((done - start) / elapsed) if elapsed >= 0.5 else 0)
                os.fsync(f.fileno())
                require(not src.read(1), "BAD_RANGE")
    if size(path) == total:
        progress(total, 0, True)
    try:
        verify(path, image)
    except Problem as exc:
        if str(exc) == "CORRUPT":
            path.unlink()
            sync(folder)
        raise
