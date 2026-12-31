"""EScreen 1.91 firmware channel v1. No application/package trust is consulted."""

import base64
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from storage import Problem, digest, encode, read, require

MODEL = "escreen-191-emmc"
LAYOUT = "emmc-191-r1-1376"
LIMITS = {"boot": 32 << 20, "rootfs": 1376 << 20}
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}")
HEX = re.compile("[0-9a-f]{64}")
DOMAIN = b"EScreen firmware channel v1\n"
KEY = Path("/etc/escreen-ota.pub")
CURRENT = Path("/etc/escreen-firmware.json")
MAX_FEED = 16384
BASE = "https://github.com/PhageStudioEscreen/sdk/releases/download/"
CHANNEL = BASE + "ota-191-stable/channel.json"


def decode(raw):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "BAD_MANIFEST")
        return result

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise Problem("BAD_MANIFEST") from None


def exact(obj, fields):
    require(type(obj) is dict and set(obj) == set(fields.split()), "BAD_MANIFEST")


def positive(n, maximum):
    require(type(n) is int and 0 < n <= maximum, "BAD_MANIFEST")


def version(value):
    require(type(value) is str and VERSION.fullmatch(value), "BAD_MANIFEST")
    return tuple(map(int, value.split(".")))


def current():
    # Unstamped development images can check and stage, never claim "up to date".
    if not os.path.lexists(CURRENT):
        return ""
    obj = decode(read(CURRENT, 4096))
    require(type(obj) is dict and obj.get("model") == MODEL, "WRONG_DEVICE")
    version(obj.get("version"))
    return obj["version"]


def validate(body, now, channel="stable"):
    exact(body, "format model layout channel sequence issued expires release")
    require(
        body["format"] == "escreen.ota.v1" and body["channel"] == channel,
        "BAD_MANIFEST",
    )
    require(body["model"] == MODEL and body["layout"] == LAYOUT, "WRONG_DEVICE")
    for key in ("issued", "expires", "sequence"):
        positive(body[key], 2**53 - 1)
    require(
        body["issued"] <= now < body["expires"] <= body["issued"] + 31 * 86400,
        "EXPIRED",
    )
    release = body["release"]
    if release is None:  # authenticated withdrawal
        return
    exact(release, "version notes boot_guard recovery backup images")
    version(release["version"])
    for key in ("boot_guard", "recovery", "backup"):
        positive(release[key], 1)
    require(
        type(release["notes"]) is str and len(release["notes"]) <= 160 and release["notes"].isprintable(),
        "BAD_MANIFEST",
    )
    exact(release["images"], "boot rootfs")
    for part, maximum in LIMITS.items():
        item = release["images"][part]
        exact(item, "bytes sha256 raw_bytes raw_sha256")
        positive(item["bytes"], maximum + (2 << 20))
        positive(item["raw_bytes"], maximum)
        require(item["raw_bytes"] % 512 == 0, "BAD_MANIFEST")
        for field in ("sha256", "raw_sha256"):
            require(type(item[field]) is str and HEX.fullmatch(item[field]), "BAD_MANIFEST")


def verify(raw, now, public, channel="stable"):
    require(len(raw) <= MAX_FEED, "BAD_MANIFEST")
    obj = decode(raw)
    exact(obj, "signed signature")
    try:
        message = DOMAIN + encode(obj["signed"])
        sig = base64.b64decode(obj["signature"], validate=True)
    except (ValueError, TypeError, RecursionError):
        raise Problem("BAD_MANIFEST") from None
    authenticate(message, sig, public)
    validate(obj["signed"], now, channel)
    return obj["signed"], digest(message)


def authenticate(message, sig, public):
    require(len(sig) == 64 and len(message) <= MAX_FEED, "BAD_SIGNATURE")
    # Only Ed25519 SubjectPublicKeyInfo, not a path, certificate chain or key from the feed.
    if not os.path.lexists(public):
        raise Problem("NO_KEY")
    key = read(public, 256)
    require(
        re.fullmatch(
            rb"-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA[A-Za-z0-9+/]{43}=\n"
            rb"-----END PUBLIC KEY-----\n?",
            key,
        ),
        "NO_KEY",
    )
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name, data in (("message", message), ("signature", sig), ("key", key)):
            (folder / name).write_bytes(data)
        result = subprocess.run(
            [
                "/usr/bin/openssl",
                "pkeyutl",
                "-verify",
                "-rawin",
                "-pubin",
                "-inkey",
                "key",
                "-in",
                "message",
                "-sigfile",
                "signature",
            ],
            cwd=folder,
            timeout=8,
            check=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        require(result.returncode == 0, "BAD_SIGNATURE")


def url(release, part):
    return BASE + "firmware-v" + release["version"] + "/" + MODEL + "-" + part + ".img.gz"
