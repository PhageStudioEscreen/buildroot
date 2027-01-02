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

    def test_cancel_interrupted_before_bcb_clear_requires_both_original_seals(self):
        job = dict(device="board", history="000000000001-" + "a" * 16, target="0.9.7")
        tx.save(self.misc, job, "cancelled")
        os.pwrite(self.devices["boot"], self.data, 0)
        with patch.object(tx, "identity", return_value="board"), patch.object(tx, "BASE", self.folder):
            tx.store(self.misc, tx.SEALS[0], tx.seal(self.devices["boot"]))
            with self.assertRaisesRegex(Problem, "BAD_SEAL"):
                self.worker.install(self.misc, tx.read_journal(self.misc))
            self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), tx.RECOVER)
            tx.store(self.misc, tx.SEALS[1], tx.seal(self.devices["boot"]))
            self.worker.install(self.misc, tx.read_journal(self.misc))
            self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), bytes(32))
            self.assertEqual(tx.read_journal(self.misc), job)

    def test_full_diagnostic_volume_cannot_block_cancellation_or_rollback(self):
        for phase in ("armed", "writing"):
            job = dict(device="board", history="000000000001-" + "a" * 16, channel="stable",
                       accepted=1, token="bad", source="0.9.6")
            backup = self.folder / ("previous-" + job["history"])
            if phase == "writing":
                backup.mkdir()
                for part in ("rootfs", "boot"):
                    os.pwrite(self.devices[part], self.data, 0)
                    job[part] = self.worker.backup_partition(part, backup)
                    os.pwrite(self.devices[part], b"overwritten", 0)
            tx.command(self.misc, tx.RECOVER)
            tx.save(self.misc, job, phase)
            with (patch.object(tx, "identity", return_value="board"), patch.object(tx, "BASE", self.folder),
                  patch.object(Path, "read_text", return_value="stable"),
                  patch.object(self.worker.handoff, "artifact", side_effect=Problem("CORRUPT")),
                  patch.object(self.worker, "atomic", side_effect=OSError(28, "no space"))):
                self.worker.install(self.misc, tx.read_journal(self.misc))
            self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), bytes(32))
            expected = "rolled_back" if phase == "writing" else "cancelled"
            self.assertEqual(tx.read_journal(self.misc)["phase"], expected)
            if phase == "writing":
                for part in ("rootfs", "boot"):
                    self.assertEqual(tx.chunk(self.devices[part], len(self.data), 0), self.data)

    def test_failed_staging_does_not_strand_a_partial_partition(self):
        job = dict(device="board", history="000000000001-" + "a" * 16, channel="stable",
                   source="0.9.6", target="0.9.7", profile="profile", official=hashlib.sha256(b"key").hexdigest())
        tx.save(self.misc, job, "armed")
        backup = self.folder / ("previous-" + job["history"])
        other = self.folder / "previous-other"
        other.mkdir()
        (other / "boot.old").write_bytes(b"keep")

        @contextmanager
        def mount(*args):
            yield

        def fail(part, folder):
            (folder / (part + ".partial")).write_bytes(self.data)
            raise OSError(28, "user volume full")

        w = self.worker
        with (patch.object(w, "mounted", mount), patch.object(w.transfer, "space"),
              patch.object(w, "read", side_effect=[b'{"version":"0.9.6"}', b"key"]),
              patch.object(w, "system_rescue", return_value={}), patch.object(w, "verify_rescue"),
              patch.object(w.preserve, "describe", return_value="profile"), patch.object(w.preserve, "copy"),
              patch.object(w, "backup_partition", side_effect=fail), self.assertRaises(OSError)):
            w.stage(self.misc, job, backup)
        self.assertFalse(backup.exists())
        self.assertEqual((other / "boot.old").read_bytes(), b"keep")
        self.assertEqual(tx.read_journal(self.misc)["phase"], "armed")

        # One journal copy can already say writing even if save() raises.
        # Never discard the validated pair once publication has started.
        write = tx.store
        def cut(fd, pos, data):
            if pos == tx.JOURNAL[1]:
                raise OSError("power loss")
            write(fd, pos, data)
        with (patch.object(w, "mounted", mount), patch.object(w.transfer, "space"),
              patch.object(w, "read", side_effect=[b'{"version":"0.9.6"}', b"key"]),
              patch.object(w, "system_rescue", return_value={}), patch.object(w, "verify_rescue"),
              patch.object(w.preserve, "describe", return_value="profile"), patch.object(w.preserve, "copy"),
              patch.object(tx, "store", cut), patch.object(os, "sync"), self.assertRaises(OSError)):
            w.stage(self.misc, job, backup)
        self.assertEqual(tx.read_journal(self.misc)["phase"], "writing")
        for part in ("rootfs", "boot"):
            self.assertEqual(hashlib.sha256((backup / (part + ".old")).read_bytes()).hexdigest(), job[part])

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
