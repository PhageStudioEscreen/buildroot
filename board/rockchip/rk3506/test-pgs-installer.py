"""Cross-repository tests with ordinary files and synthetic firmware only."""

import gzip
import hashlib
import importlib.util
import io
import os
import struct
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

here = Path(__file__).parent.resolve()
lib = here / "pgs-overlay/usr/libexec/pgs"
sys.path[:0] = [str(lib / "ota"), str(lib / "history")]
import transaction as tx
from storage import Problem

recipe = (
    Path(os.environ.get("ESCREEN_RECOVERY", here.parents[4] / "sdk-distribution/scripts/firmware/recovery"))
    / "install.py"
)


@unittest.skipUnless(recipe.is_file(), "set ESCREEN_RECOVERY to the SDK release recipe")
class Offline(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("offline_test", recipe)
        cls.worker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.worker)

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.data = struct.pack(">II", 0xD00DFEED, 1536).ljust(512 * 1024, b"x")
        self.devices = {}
        for name in ("rootfs", "boot", "misc"):
            f = tempfile.TemporaryFile()
            self.addCleanup(f.close)
            f.truncate(12 * tx.MIB if name == "misc" else len(self.data))
            self.devices[name] = f.fileno()

        @contextmanager
        def fake(name, write=False):
            self.assertIn(name, self.devices)
            yield self.devices[name]

        for p in (
            patch.object(tx, "partition", fake),
            patch.dict(tx.SIZES, boot=len(self.data), rootfs=len(self.data)),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.misc = self.devices["misc"]
        tx.command(self.misc, tx.RECOVER)

    def test_short_write(self):
        with patch.object(os, "pwrite", return_value=1), self.assertRaisesRegex(Problem, "SHORT_WRITE"):
            self.worker.write_and_check(
                self.devices["rootfs"],
                io.BytesIO(self.data),
                len(self.data),
                hashlib.sha256(self.data).hexdigest(),
            )

    def test_verified_stream_and_extra_bytes(self):
        for corrupt in (True, False):
            with gzip.GzipFile(
                fileobj=io.BytesIO(gzip.compress(self.data + (b"!" if corrupt else b"")))
            ) as src:
                if corrupt:
                    with self.assertRaisesRegex(Problem, "BAD_IMAGE"):
                        self.worker.write_and_check(
                            self.devices["boot"], src, len(self.data), hashlib.sha256(self.data).hexdigest()
                        )
                else:
                    self.worker.write_and_check(
                        self.devices["boot"], src, len(self.data), hashlib.sha256(self.data).hexdigest()
                    )
            self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), tx.RECOVER)

    def test_partial_install_then_emergency(self):
        job = {}
        for part in ("rootfs", "boot"):
            os.pwrite(self.devices[part], self.data, 0)
            job[part] = self.worker.backup_partition(part, self.folder)
            os.pwrite(self.devices[part], b"changed", 0)
        tx.save(self.misc, job, "writing")
        with (
            patch.object(self.worker, "write_and_check", side_effect=OSError("power cut")),
            self.assertRaises(OSError),
        ):
            self.worker.emergency(self.misc, job, self.folder)
        self.assertEqual(tx.read_journal(self.misc)["phase"], "rollback")
        self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), tx.RECOVER)
        self.worker.emergency(self.misc, tx.read_journal(self.misc), self.folder)
        self.assertEqual(tx.read_journal(self.misc)["phase"], "rolled_back")
        for part in ("rootfs", "boot"):
            self.assertEqual(tx.chunk(self.devices[part], len(self.data), 0), self.data)
        self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), bytes(32))
        self.assertTrue(all(tx.chunk(self.misc, 512, p) == tx.seal(self.devices["boot"]) for p in tx.SEALS))

    def test_corrupt_backup_prevents_both_writes(self):
        job = {}
        for part in ("rootfs", "boot"):
            job[part] = self.worker.backup_partition(part, self.folder)
            os.pwrite(self.devices[part], self.data, 0)
        (self.folder / "boot.old").write_bytes(self.data)
        with self.assertRaisesRegex(Problem, "BAD_BACKUP"):
            self.worker.emergency(self.misc, job, self.folder)
        for part in ("rootfs", "boot"):
            self.assertEqual(tx.chunk(self.devices[part], len(self.data), 0), self.data)


if __name__ == "__main__":
    unittest.main()
