"""O2 fault injection. Regular files only, no actual eMMC, reboot or installed keys."""

from contextlib import contextmanager
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

lib = Path(__file__).resolve().parent / "pgs-overlay/usr/libexec/pgs"
sys.path[:0] = [str(lib / "ota"), str(lib / "history")]
import transaction as tx
import handoff
import preserve
import updater
from storage import Problem


class Journal(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.misc = tempfile.TemporaryFile()
        self.addCleanup(self.misc.close)
        self.misc.truncate(tx.SIZES["misc"])
        self.fd = self.misc.fileno()

    def test_no_whole_disk_access(self):
        for forbidden in ("uboot", "recovery", "userdata", "anything"):
            with self.assertRaisesRegex(Problem, "FORBIDDEN"), tx.partition(forbidden, True):
                pass
        for p in (0, 2048, tx.BCB + 512, tx.JOURNAL[0] + tx.CAP):
            with self.assertRaisesRegex(Problem, "BAD_OFFSET"):
                tx.store(self.fd, p, bytes(512))

    def test_journal_interrupted(self):
        os.pwrite(self.fd, b"vendor", 2048)
        self.assertIsNone(tx.read_journal(self.fd))
        job = {"target": "0.9.4"}
        tx.save(self.fd, job, "armed")
        copy = tx.chunk(self.fd, tx.CAP, tx.JOURNAL[1])
        tx.save(self.fd, job, "writing")
        os.pwrite(self.fd, copy, tx.JOURNAL[1])
        self.assertEqual(tx.read_journal(self.fd)["phase"], "writing")
        os.pwrite(self.fd, b"!", tx.JOURNAL[0] + 20)
        self.assertEqual(tx.read_journal(self.fd)["phase"], "armed")
        os.pwrite(self.fd, b"!", tx.JOURNAL[1] + 20)
        with self.assertRaisesRegex(Problem, "BAD_JOURNAL"):
            tx.read_journal(self.fd)
        self.assertEqual(tx.chunk(self.fd, 6, 2048), b"vendor")

    def test_other_bcb(self):
        os.pwrite(self.fd, b"other", tx.BCB)
        with self.assertRaisesRegex(Problem, "OTHER_REQUEST"):
            tx.command(self.fd, tx.RECOVER)
        self.assertEqual(tx.chunk(self.fd, 5, tx.BCB), b"other")

    def test_seal_order(self):
        tx.command(self.fd, tx.RECOVER)
        os.pwrite(self.fd, b"reserved", tx.BCB + 32)
        with tempfile.TemporaryFile() as f:
            f.write(struct.pack(">II", 0xD00DFEED, 1536).ljust(4096, b"."))
            f.flush()

            @contextmanager
            def boot(name):
                self.assertEqual(name, "boot")
                yield f.fileno()

            with patch.object(tx, "partition", boot):
                saved = tx.store

                def fail(fd, pos, data):
                    if pos == tx.SEALS[1]:
                        raise OSError("power loss")
                    saved(fd, pos, data)

                with patch.object(tx, "store", fail), self.assertRaises(OSError):
                    tx.resume_seals(self.fd, {}, "trial")
                self.assertEqual(tx.chunk(self.fd, 32, tx.BCB), tx.RECOVER)
                self.assertIsNone(tx.read_journal(self.fd))
                tx.resume_seals(self.fd, {}, "trial")
                self.assertEqual(tx.read_journal(self.fd)["phase"], "trial")
                self.assertEqual(tx.chunk(self.fd, 40, tx.BCB), bytes(32) + b"reserved")
                self.assertTrue(all(tx.chunk(self.fd, 512, n) == tx.seal(f.fileno()) for n in tx.SEALS))

    def test_downgrade_and_swap(self):
        (self.root / "verified.json").write_bytes(b"test")
        (self.root / "verified.json").chmod(0o600)
        with patch("manifest.verify", return_value=({"release": {"version": "0.9.3"}}, "pin")):
            with self.assertRaisesRegex(Problem, "DOWNGRADE"):
                handoff.artifact(self.root, None, "stable", 0, "pin", "0.9.4")
            with self.assertRaisesRegex(Problem, "CHANGED"):
                handoff.artifact(self.root, None, "stable", 0, "other", "0.9.2")

    def test_install_confirmation(self):
        u = updater.Updater(self.root, self.root / "status", "0.9.3", None)
        token = "1" * 64
        req = dict(op="install", token=token, confirm="0.9.4")
        with (
            patch("handoff.recovery_config", return_value={"channel": "stable"}),
            patch("handoff.arm") as arm,
            patch("handoff.subprocess.run") as reboot,
        ):
            u.save("verified", version="0.9.4", token=token)
            for bad in [dict(req, confirm="0.9.5"), dict(req, token="2" * 64), dict(req, path="x")]:
                with self.assertRaises(Problem):
                    u.request(bad)
            arm.assert_not_called()
            reboot.assert_not_called()
            self.assertEqual(u.request(req)["phase"], "rebooting")
            with self.assertRaises(Problem):
                u.request(req)
            arm.assert_called_once()
            reboot.assert_called_once()

    def test_preservation(self):
        old = self.root / "old"
        new = self.root / "new"
        saved = self.root / "save"
        for r in old, new, saved:
            r.mkdir()
        for path in (preserve.SERVICES, preserve.APPS, preserve.LIBS):
            (new / path).mkdir(parents=True)
        for slot in ("clock", ".original-clock", ".previous-clock"):
            folder = old / preserve.APPS / slot
            folder.mkdir(parents=True)
            (folder / "com.pgsapp.clock.service").write_text(slot)
        (old / preserve.LIBS).mkdir()
        (old / "etc/pgs").mkdir(parents=True)
        (old / "etc/pgs/sources.json").write_text("synthetic")
        (old / "etc/passwd").write_text("excluded")
        with patch("preserve.os.sync"), patch("preserve.os.geteuid", return_value=os.geteuid()):
            preserve.copy(old, saved)
            preserve.copy(saved, new, restore=True)
        self.assertFalse((new / "etc/passwd").exists())
        self.assertEqual((new / preserve.SERVICES / "com.pgsapp.clock.service").read_text(), "clock")
        self.assertEqual(
            (new / preserve.APPS / ".previous-clock/com.pgsapp.clock.service").read_text(),
            ".previous-clock",
        )
        self.assertEqual((new / "etc/pgs/sources.json").read_text(), "synthetic")
        (old / preserve.APPS / "malformed").symlink_to(old / "etc")
        with self.assertRaises(Problem):
            list(preserve.paths(old))


if __name__ == "__main__":
    unittest.main()
