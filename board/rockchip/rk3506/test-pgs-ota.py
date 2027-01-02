"""Offline O1 regression. Isolated key, simulated eMMC, HTTPS loopback, no live partitions."""

import base64
from contextlib import contextmanager
import copy
import gzip
import http.server
import io
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

lib = Path(__file__).resolve().parent / "pgs-overlay/usr/libexec/pgs"
sys.path[:0] = [str(lib / "ota"), str(lib / "history")]
import manifest
import transfer
import updater
from storage import Problem, atomic, digest, encode, locked


def openssl(*args):
    return subprocess.check_output(["openssl", *args], stderr=subprocess.DEVNULL)


class Cases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.pub = root / "firmware.pub"
        self.key = root / "firmware.key"
        openssl("genpkey", "-algorithm", "ED25519", "-out", self.key)
        openssl("pkey", "-in", self.key, "-pubout", "-out", self.pub)
        self.pub.chmod(0o644)
        self.folder = root / "cache"
        self.folder.mkdir(mode=0o700)
        self.u = updater.Updater(self.folder, root / "progress", "0.9.2", self.pub)
        self.blobs = {}
        images = {}
        for k in manifest.LIMITS:
            raw = os.urandom(131072)
            data = gzip.compress(raw)
            images[k] = dict(
                bytes=len(data), sha256=digest(data), raw_bytes=len(raw), raw_sha256=digest(raw)
            )
            self.blobs[k] = data
        now = int(time.time())
        self.body = dict(
            format="escreen.ota.v1",
            model=manifest.MODEL,
            layout=manifest.LAYOUT,
            channel="stable",
            sequence=25,
            issued=now - 1,
            expires=now + 3000,
            release=dict(
                version="0.9.3", notes="仅用于测试", images=images, boot_guard=1, recovery=1, backup=1
            ),
        )
        self.raw = self.sign(self.body)
        for p in (
            patch.object(transfer, "PROXY", root / "proxy.json"),
            patch.object(updater.schedule, "ready_clock", return_value=True),
        ):
            p.start()
            self.addCleanup(p.stop)

    def sign(self, body):
        m = self.root / "body"
        m.write_bytes(manifest.DOMAIN + encode(body))
        sig = openssl("pkeyutl", "-sign", "-rawin", "-in", m, "-inkey", self.key)
        return encode(dict(signed=body, signature=base64.b64encode(sig).decode()))

    def check(self, feed=None):
        with patch.object(transfer, "channel", return_value=feed or self.raw):
            return self.u.request({"op": "check"})

    def test_exact_device(self):
        d = self.root
        (d / "device").mkdir()
        (d / "device/type").write_text("MMC")
        (d / "size").write_text("7634944")
        pos = 8192
        for i, (name, n) in enumerate(
            zip(
                ("uboot", "boot", "rootfs", "recovery", "misc", "userdata"),
                (8192, 65536, 2818048, 262144, 24576, 4448223),
            ),
            1,
        ):
            p = d / f"mmcblk0p{i}"
            p.mkdir()
            for k, v in dict(dev=f"179:{i}", uevent="PARTNAME=" + name, size=n, start=pos).items():
                (p / k).write_text(str(v))
            pos += n

        def check():
            updater.layout(d, os.makedev(179, 3), os.makedev(179, 6))

        check()
        (d / "mmcblk0p5/start").write_text("0")
        with self.assertRaisesRegex(Problem, "LAYOUT"):
            check()
        (d / "mmcblk0p7").mkdir()
        with self.assertRaisesRegex(Problem, "LAYOUT"):
            check()

    def test_identity_and_replay(self):
        self.assertEqual(self.check()["phase"], "available")
        self.assertEqual(self.check(self.raw.replace(b"0.9.3", b"0.9.4"))["code"], "BAD_SIGNATURE")
        self.assertEqual(self.check(self.sign(dict(self.body, sequence=24)))["code"], "REPLAY")
        self.assertEqual(self.check(self.sign(dict(self.body, release=None)))["code"], "REPLAY")
        self.assertEqual(
            self.check(self.sign(dict(self.body, release=None, sequence=26)))["phase"], "withdrawn"
        )
        self.assertEqual(self.check()["code"], "REPLAY")
        self.pub.unlink()
        self.assertEqual(self.check()["code"], "NO_KEY")

    def test_policy(self):
        for k, v, error in (
            ("expires", 1, "EXPIRED"),
            ("layout", "old", "WRONG_DEVICE"),
            ("model", "other", "WRONG_DEVICE"),
            ("sequence", True, "BAD_MANIFEST"),
            ("channel", "dev", "BAD_MANIFEST"),
        ):
            self.assertEqual(self.check(self.sign(dict(self.body, **{k: v})))["code"], error)
        for key, value in (("bytes", 0), ("raw_bytes", 1377 << 20), ("sha256", None)):
            obj = copy.deepcopy(self.body)
            obj["release"]["images"]["rootfs"][key] = value
            self.assertEqual(self.check(self.sign(obj))["code"], "BAD_MANIFEST")
        self.assertEqual(self.check(b'{"signed":{},"signed":{}}')["code"], "BAD_MANIFEST")
        self.u.current = "0.9.4"
        self.assertEqual(self.check()["phase"], "current")
        self.u.current = ""
        self.assertEqual(self.check()["phase"], "available")

    def test_unconfirmed_inputs(self):
        for req in (
            {"op": "check", "url": "file:///x"},
            {"op": "install"},
            {"op": "download"},
            {"op": "status", "file": "x"},
        ):
            with self.assertRaisesRegex(Problem, "BAD_INPUT"):
                self.u.request(req)
        with self.assertRaisesRegex(Problem, "CHANGED"):
            self.u.request({"op": "download", "token": "0" * 64})
        with locked(self.folder):
            with self.assertRaises(BlockingIOError):
                self.check()
            self.u.save("downloading")
            self.assertEqual(self.u.status()["phase"], "downloading")
        self.assertEqual(self.u.status()["code"], "INTERRUPTED")

    def test_preconditions(self):
        token = self.check()["token"]
        with patch.object(transfer, "channel", return_value=self.raw):
            with patch.object(updater.schedule, "ready_clock", return_value=False):
                self.assertEqual(self.u.run(token)["code"], "CLOCK")
            with patch.object(transfer, "RESERVE", 1 << 60):
                self.assertEqual(self.u.run(token)["code"], "NO_SPACE")
        with patch.object(
            transfer, "channel", return_value=self.sign(dict(self.body, sequence=26, release=None))
        ):
            self.assertEqual(self.u.run(token)["code"], "CHANGED")
        self.assertFalse((self.folder / "boot.gz").exists())

    def test_proxy(self):
        self.assertEqual(transfer.proxy(), "")
        for kind, scheme in [(0, "http"), (1, "socks5h"), (2, "http")]:
            proxy = dict(schema_version=1, revision=1, enabled=True, type=kind, host="proxy.lan", port=1080)
            atomic(transfer.PROXY, encode(proxy))
            self.assertEqual(transfer.proxy(), scheme + "://proxy.lan:1080")
        atomic(transfer.PROXY, encode(dict(proxy, host="x@other")))
        with self.assertRaisesRegex(Problem, "PROXY"):
            transfer.proxy()

    def test_reject_unexpected_redirect(self):
        for url in [
            "http://github.com/x",
            "https://user@github.com/x",
            "https://example.org/x",
            "file:///tmp/data",
        ]:
            with self.assertRaisesRegex(Problem, "REDIRECT"), transfer.response(url):
                pass

    def test_resume_and_corruption(self):
        full = self.blobs["boot"]
        img = self.body["release"]["images"]["boot"]
        path = self.folder / "boot.gz"
        atomic(path, full[:73])
        atomic(self.folder / "boot.json", encode(dict(sha256=img["sha256"], etag='"stable"')))

        def transfer_with(code, data, tag='"stable"', interval="broken"):
            @contextmanager
            def response(url, start, etag):
                self.assertEqual((start, etag), (73, '"stable"'))
                h = {"etag": tag, "content-length": str(len(data))}
                if code == 206:
                    h["content-range"] = interval
                yield code, h, io.BytesIO(data)

            with patch.object(transfer, "response", response):
                transfer.download(self.folder, self.body["release"], "boot", lambda *a: None)

        for tag, interval in [
            ('"stable"', "broken"),
            ('"changed"', f"bytes 73-{len(full) - 1}/{len(full)}"),
        ]:
            with self.assertRaisesRegex(Problem, "BAD_RANGE"):
                transfer_with(206, full[73:], tag, interval)
            self.assertEqual(path.read_bytes(), full[:73])
            self.assertFalse((self.folder / "boot.json").exists())
            atomic(self.folder / "boot.json", encode(dict(sha256=img["sha256"], etag='"stable"')))
        transfer_with(200, full)
        self.assertEqual(path.read_bytes(), full)
        atomic(path, bytes(len(full)))
        with self.assertRaisesRegex(Problem, "CORRUPT"):
            transfer.download(self.folder, self.body["release"], "boot", lambda *a: None)
        self.assertFalse(path.exists())
        atomic(path, full)
        with self.assertRaisesRegex(Problem, "CORRUPT"):
            transfer.verify(path, dict(img, raw_sha256="0" * 64))

    def test_detached_and_revoked(self):
        token = self.check()["token"]
        for part, blob in self.blobs.items():
            atomic(self.folder / (part + ".gz"), blob)
            atomic(self.folder / (part + ".json"), encode(dict(sha256=digest(blob), etag='"x"')))
        with patch.object(transfer, "channel", return_value=self.raw):
            r = self.u.request({"op": "download", "token": token})
            self.assertEqual(r["phase"], "checking")
            pid, rc = os.wait()
            self.assertEqual(rc, 0)
        self.assertEqual(self.u.status()["phase"], "verified")
        self.assertEqual((self.folder / "verified.json").read_bytes(), self.raw)
        self.assertEqual(
            self.check(self.sign(dict(self.body, release=None, sequence=27)))["phase"], "withdrawn"
        )
        self.assertFalse((self.folder / "verified.json").exists())

    def test_change_before_publish(self):
        token = self.check()["token"]
        for part, blob in self.blobs.items():
            atomic(self.folder / (part + ".gz"), blob)
            atomic(self.folder / (part + ".json"), encode(dict(sha256=digest(blob), etag='"x"')))
        revocation = self.sign(dict(self.body, sequence=28, release=None))
        with patch.object(transfer, "channel", side_effect=[self.raw, revocation]):
            self.assertEqual(self.u.run(token)["code"], "CHANGED")
        self.assertFalse((self.folder / "verified.json").exists())

    def test_download_retries_only_transient_errors_and_rechecks_consent(self):
        token = self.check()["token"]
        withdrawn = self.sign(dict(self.body, sequence=26, release=None))
        with (
            patch.object(transfer, "channel", side_effect=[self.raw, withdrawn]),
            patch.object(transfer, "download", side_effect=Problem("TIMEOUT")) as download,
            patch.object(updater, "sleep") as pause,
        ):
            self.assertEqual(self.u.run(token)["code"], "CHANGED")
            pause.assert_called_once()
            download.assert_called_once()
        self.assertFalse((self.folder / "verified.json").exists())

    def test_bounded_retries_and_no_replay_of_other_operations(self):
        token = self.check()["token"]
        for reason in ("TLS", "CORRUPT", "BAD_RANGE", "BAD_SIGNATURE", "NO_SPACE"):
            with patch.object(transfer, "channel", side_effect=Problem(reason)), patch.object(updater, "sleep") as pause:
                self.assertEqual(self.u.run(token)["code"], reason)
                pause.assert_not_called()
        with patch.object(transfer, "channel", side_effect=Problem("DNS")), patch.object(updater, "sleep") as pause:
            self.assertEqual(self.u.run()["code"], "DNS")
            pause.assert_not_called()
            self.assertEqual(self.u.run(token)["code"], "DNS")
            self.assertGreater(pause.call_count, 0)
            self.assertLessEqual(pause.call_count, 8)

    def test_https_download(self):
        cert = self.root / "tls.crt"
        tls = self.root / "tls.key"
        openssl(
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            tls,
            "-out",
            cert,
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-days",
            "1",
        )
        requests = []
        blobs = self.blobs
        raw = self.raw

        interrupted = False

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                nonlocal interrupted
                requests.append(self.headers.get("Range"))
                data = (
                    raw
                    if self.path.endswith("channel.json")
                    else blobs["rootfs" if "rootfs" in self.path else "boot"]
                )
                etag = '"fixed"'
                if self.headers.get("Range") == "bytes=1234-" and self.headers.get("If-Range") == etag:
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes 1234-{len(data) - 1}/{len(data)}")
                    data = data[1234:]
                else:
                    self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("ETag", etag)
                self.end_headers()
                if data == blobs["rootfs"] and not interrupted:
                    interrupted = True
                    self.wfile.write(data[:1234])
                    self.close_connection = True
                    return
                self.wfile.write(data)

        with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(cert, tls)
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            host = "127.0.0.1:" + str(server.server_port)
            url = "https://" + host + "/"
            popen = subprocess.Popen

            def launch(args, **kwargs):
                if args[0] == "/usr/bin/curl":
                    args = args[:2] + ["--cacert", str(cert)] + args[2:]
                return popen(args, **kwargs)

            try:
                with (
                    patch.object(manifest, "BASE", url),
                    patch.object(manifest, "CHANNEL", url + "channel.json"),
                    patch.object(transfer, "HOSTS", {host}),
                    patch.object(subprocess, "Popen", launch),
                ):
                    row = self.u.request(dict(op="check"))
                    self.assertEqual(row["phase"], "available", row)
                    with patch.object(updater, "sleep") as pause:
                        result = self.u.run(row["token"])
                    self.assertEqual(result["phase"], "verified", result)
                    pause.assert_called_once()
                    self.assertEqual(requests, [None, None, None, None, None, "bytes=1234-", None])
                    self.assertEqual((self.folder / "verified.json").read_bytes(), raw)
                    self.assertEqual((self.folder / "rootfs.gz").read_bytes(), blobs["rootfs"])
            finally:
                server.shutdown()
                thread.join()


if __name__ == "__main__":
    unittest.main()
