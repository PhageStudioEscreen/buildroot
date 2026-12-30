#!/usr/bin/env python3
"""Offline post-image check for PGS. Also accepts an unpacked ext4 rootfs."""
import hashlib
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_store(root, reference=None):
    certs = root / "etc/ssl/certs"
    sources = root / "usr/share/ca-certificates"
    bundle = certs / "ca-certificates.crt"
    require(bundle.is_file() and not bundle.is_symlink(), "missing CA bundle")
    require(bundle.stat().st_mode & 4, "CA bundle is not world readable")
    data = bundle.read_bytes()
    if reference is not None:
        require(data == reference.read_bytes(), "CA bundle changed after Buildroot finalization")

    # Buildroot concatenates these public roots in LC_COLLATE=C path order.
    roots = sorted(sources.rglob("*.crt"))
    require(roots and all(p.is_file() and not p.is_symlink() and p.stat().st_mode & 4
                          for p in roots), "missing or unreadable public roots")
    require(data == b"".join(p.read_bytes() for p in roots), "bundle differs from public roots")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cafile=str(bundle))
    require(ctx.cert_store_stats()["x509_ca"] == len(roots), "invalid or duplicate CA entries")

    # Check each hash against the subject, including collisions (.0, .1, ...).
    # A populated bundle alone does not prove OpenSSL's default CApath works.
    expected = set(roots)
    indexed = set()
    for link in certs.iterdir():
        if not re.fullmatch(r"[0-9a-f]{8}\.[0-9]+", link.name):
            continue
        target = link.resolve(strict=True)
        require(link.is_symlink() and target in expected and target not in indexed,
                f"unexpected CA link {link.name}")
        subject = subprocess.check_output(["openssl", "x509", "-in", str(target),
                                           "-noout", "-subject_hash"], text=True).strip()
        number = int(link.suffix[1:])
        require(link.stem == subject and (not number or (certs / f"{subject}.{number-1}").is_symlink()),
                f"wrong subject hash or gap at {link.name}")
        indexed.add(target)
    require(indexed == expected, "missing OpenSSL subject hash links")
    return len(roots), hashlib.sha256(data).hexdigest()


def check_image(path):
    post_image = path.is_dir()
    image = (path / "rootfs.ext4" if post_image else path).resolve(strict=True)
    reference = None
    if post_image and os.environ.get("BUILD_DIR"):
        reference = Path(os.environ["BUILD_DIR"]) / "ca-certificates.crt"
    with tempfile.TemporaryDirectory(prefix="pgs-https-") as tmp:
        root = Path(tmp).resolve()
        # Inspect the packed filesystem, not target/. Rockchip also processes
        # an intermediate copy before creating the final image. Never mount it.
        for folder in ("etc/ssl/certs", "usr/share/ca-certificates"):
            parent = Path(folder).parent
            (root / parent).mkdir(parents=True, exist_ok=True)
            # Unprivileged rdump may report chown warnings. debugfs can also
            # return zero on a missing path, so check the extracted data below.
            subprocess.run(["debugfs", "-R", f"rdump /{folder} {parent}", str(image)],
                           cwd=root, check=True, capture_output=True)
        count, digest = check_store(root, reference)
    print(f"PGS HTTPS: {image.name}: {count} public roots and hash links, SHA256 {digest}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: check-pgs-https.py <images-directory | rootfs.ext4>")
    try:
        check_image(Path(sys.argv[1]))
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        sys.exit(f"PGS HTTPS: {exc}")
