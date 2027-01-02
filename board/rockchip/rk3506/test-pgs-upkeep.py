"""No devices, network, reboots or published credentials: ordinary files only."""
from contextlib import contextmanager, nullcontext
import hashlib
import os
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

lib = Path(__file__).resolve().parent / "pgs-overlay/usr/libexec/pgs"
sys.path[:0] = [str(lib / "ota"), str(lib / "history")]
import handoff
import service
import storage
import transaction as tx
import transfer
import upkeep
import updater


class Maintenance(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = self.root = Path(tmp.name)
        pgs = root / "userdata/pgs"
        for name in ("apps", "system", "cache", "backups", "ota-v1"):
            (pgs / name).mkdir(parents=True)
        self.config = pgs / "system/settings.json"
        self.config.write_bytes(b'{"schema_version":1,"revision":2}')
        (root / "etc").mkdir()
        (root / "etc/escreen-firmware.json").write_bytes(b'{"version":"0.9.6"}')
        media = root / "media"
        (media / "device").mkdir(parents=True)
        (media / "device/cid").write_text("b" * 32)
        self.client = updater.Updater(pgs / "ota-v1", root / "status", "0.9.6", root / "unused")
        self.history = service.Service(root, "b" * 32)
        self.store = self.history.store
        self.key = self.history.create(["system"], "previous")["id"]
        self.history.request(dict(op="protect", id=self.key, value=True))
        self.files = {}
        for part, size in (("boot", 4096), ("rootfs", 65536), ("misc", 12 * tx.MIB), ("recovery", 4096)):
            f = tempfile.TemporaryFile()
            self.addCleanup(f.close)
            f.truncate(size)
            self.files[part] = f.fileno()

        @contextmanager
        def partition(name, write=False):
            self.assertTrue(not write or name == "misc")
            yield self.files[name]

        for ctx in (patch.object(tx, "partition", partition), patch.object(tx, "MEDIA", media),
                    patch.dict(tx.SIZES, boot=4096, rootfs=65536)):
            ctx.start()
            self.addCleanup(ctx.stop)
        os.pwrite(self.files["boot"], struct.pack(">II", 0xD00DFEED, 512), 0)
        self.misc = self.files["misc"]
        for pos in tx.SEALS:
            tx.store(self.misc, pos, tx.seal(self.files["boot"]))
        self.job = dict(history=self.key, source="0.9.5", target="0.9.6", device=tx.identity())
        self.base = self.client.folder
        self.prev = self.base / ("previous-" + self.key)
        (self.prev / "profile").mkdir(parents=True)
        for name in ("boot", "rootfs"):
            data = b"x" * tx.SIZES[name]
            self.job[name] = hashlib.sha256(data).hexdigest()
            (self.prev / (name + ".old")).write_bytes(data)
        tx.save(self.misc, self.job, "healthy")
        storage.atomic(self.base / "result.json", storage.encode(
            dict(history=self.key, status="healthy", version="0.9.6")))
        for name in (*upkeep.CACHE, "channel.json", "other"):
            (self.base / name).write_bytes(b"keep")
        self.client.save("current")

    def release(self, token):
        return self.client.request(dict(op="release", token=token))

    def test_release_preserves_user_data_checkpoint_and_history(self):
        plan = self.client.request({"op": "storage"})
        self.assertTrue(self.prev.is_dir())
        self.assertTrue(plan["archivable"])
        self.assertTrue(self.release(plan["token"])["cleaned"])
        for name in upkeep.CACHE:
            self.assertFalse((self.base / name).exists())
        self.assertFalse(self.prev.exists())
        for name in ("channel.json", "other"):
            self.assertEqual((self.base / name).read_bytes(), b"keep")
        self.assertTrue(self.config.is_file())
        self.assertTrue(self.store.verify(self.key)["protected"])
        self.assertEqual(tx.read_journal(self.misc), self.job)
        with self.assertRaisesRegex(storage.Problem, "NO_PREVIOUS"):
            self.release(plan["token"])

    def test_stale_review_and_unrelated_operations(self):
        token = upkeep.review(self.client)["token"]
        with storage.locked(self.base), self.assertRaises(BlockingIOError):
            self.release(token)
        (self.base / "boot.gz").write_bytes(b"new download")
        with self.assertRaisesRegex(storage.Problem, "CHANGED"):
            self.release(token)
        self.assertTrue(self.prev.is_dir())
        self.assertEqual((self.base / "boot.gz").read_bytes(), b"new download")

    def test_no_cleanup_on_trial_wrong_device_pending_request_or_unprotected_backup(self):
        token = upkeep.review(self.client)["token"]
        for phase in ("trial", "rollback", "armed", "writing", "rolled_back"):
            tx.save(self.misc, self.job, phase)
            with self.assertRaisesRegex(storage.Problem, "NOT_READY"):
                self.release(token)
        tx.save(self.misc, self.job, "healthy")
        tx.command(self.misc, tx.RECOVER)
        with self.assertRaisesRegex(storage.Problem, "NOT_READY"):
            self.release(token)
        tx.command(self.misc, bytes(32))
        with patch.object(tx, "identity", return_value="unknown"), self.assertRaisesRegex(storage.Problem, "NOT_READY"):
            self.release(token)
        self.history.request(dict(op="protect", id=self.key, value=False))
        with self.assertRaisesRegex(storage.Problem, "BAD_BACKUP"):
            self.release(token)
        self.assertTrue(self.prev.exists())

    def test_changed_boot_or_restore_job_protects_originals(self):
        token = upkeep.review(self.client)["token"]
        tx.store(self.misc, tx.SEALS[0], bytes(512))
        with self.assertRaisesRegex(storage.Problem, "BAD_BOOT"):
            self.release(token)
        tx.store(self.misc, tx.SEALS[0], tx.seal(self.files["boot"]))
        self.store.save("restore", {"status": "queued"})
        with self.assertRaisesRegex(storage.Problem, "BUSY"):
            self.release(token)
        self.assertTrue((self.prev / "boot.old").exists())
        self.assertTrue((self.base / "rootfs.gz").exists())

    def test_profile_budget_includes_sparse_files_and_real_cache_allocation(self):
        apps = self.root / upkeep.preserve.APPS
        (apps / ".previous-clock").mkdir(parents=True)
        (self.root / upkeep.preserve.LIBS).mkdir()
        initial = upkeep.working_bytes(self.root)
        with (apps / ".previous-clock/data").open("wb") as f:
            f.truncate(150 * tx.MIB)
        self.assertGreater(upkeep.working_bytes(self.root), initial + 40 * tx.MIB)
        images = {name: {"bytes": 2 * tx.MIB} for name in upkeep.PARTS}
        (self.base / "boot.gz").write_bytes(bytes(2 * tx.MIB))
        with (self.base / "rootfs.gz").open("wb") as f:
            f.truncate(2 * tx.MIB)
        online = upkeep.capacity(self.client, images)["required_mib"]
        offline = upkeep.capacity(self.client, images, offline=True)["required_mib"]
        self.assertEqual(offline - online, 2)

    def test_no_cleanup_through_link(self):
        (self.prev / "profile/injected").symlink_to(self.config)
        with self.assertRaisesRegex(storage.Problem, "UNSAFE"):
            upkeep.review(self.client)
        self.assertTrue(self.config.is_file())

    def test_power_loss_requires_new_review(self):
        ticket = upkeep.review(self.client)["token"]
        with patch.object(upkeep.shutil, "rmtree", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            self.release(ticket)
        with self.assertRaisesRegex(storage.Problem, "CHANGED"):
            self.release(ticket)
        new = upkeep.review(self.client)
        self.assertFalse(new["archivable"])
        self.assertTrue(self.release(new["token"])["cleaned"])

    def test_duplicate_snapshot_requires_same_request_profile_and_contents(self):
        def backup(token="ticket", profile="profile", target="0.9.7", last=None):
            return handoff.upgrade_backup(self.history, self.client, last, target, token, profile, ["system"])
        first = backup()
        self.assertTrue(self.store.verify(first)["protected"])
        self.assertEqual(first, backup())
        self.config.write_bytes(b'{"schema_version":1,"revision":3}')
        second = backup()
        self.assertNotEqual(first, second)
        self.assertNotEqual(second, backup(last={"history": second}))
        self.assertNotEqual(backup(), backup(token="renewed"))
        self.assertNotEqual(backup(), backup(profile="changed"))
        self.assertNotEqual(backup(), backup(target="0.9.8"))

    def test_last_network_failure_and_retry_after_snapshot(self):
        token = "a" * 64
        self.client.save("verified", version="0.9.7", token=token, installable=True)
        rescue = dict(bytes=4096, sha256=hashlib.sha256(bytes(4096)).hexdigest())
        def rooted(name):
            return self.root / name.lstrip("/")

        with (patch.object(handoff, "Path", side_effect=rooted),
              patch.object(handoff, "configured", return_value=True),
              patch.object(handoff.schedule, "ready_clock", return_value=True),
              patch.object(handoff, "artifact", return_value={"version": "0.9.7"}),
              patch.object(handoff.preserve, "describe", return_value="p" * 64),
              patch.object(service, "Service",
                           return_value=self.history),
              patch.object(self.history.catalog, "guard", return_value=nullcontext()),
              patch.object(transfer.shutil, "disk_usage", return_value=SimpleNamespace(free=2**32)),
              patch.object(self.client, "fetch", side_effect=storage.Problem("TIMEOUT")) as fetch):
            for _ in range(2):
                with self.assertRaisesRegex(storage.Problem, "TIMEOUT"):
                    handoff.arm(self.client, token, "0.9.7", rescue)
            self.assertEqual(self.store.ids(), [self.key])
            fetch.side_effect = None
            # An authorization can expire while saving a large profile.
            fetch.return_value = (None, {"issued": 0, "expires": 1}, token)
            with self.assertRaisesRegex(storage.Problem, "EXPIRED"):
                handoff.arm(self.client, token, "0.9.7", rescue)
            self.assertEqual(len(self.store.ids()), 2)
            self.assertEqual(tx.read_journal(self.misc), self.job)
            self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), bytes(32))
            fetch.return_value = (None, {"issued": 0, "expires": 4102444800}, token)
            for _ in range(2):
                with patch.object(handoff, "read", side_effect=storage.Problem("CHANGED")):
                    with self.assertRaisesRegex(storage.Problem, "CHANGED"):
                        handoff.arm(self.client, token, "0.9.7", rescue)
                self.assertEqual(len(self.store.ids()), 2)
                self.assertEqual(tx.read_journal(self.misc), self.job)
                self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), bytes(32))
            with patch.object(handoff, "read", return_value=b"test official identity"), patch("os.sync"):
                with patch.object(tx, "command", side_effect=OSError("cut before BCB")), self.assertRaises(OSError):
                    handoff.arm(self.client, token, "0.9.7", rescue)
                self.assertEqual(tx.read_journal(self.misc)["phase"], "armed")
                self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), bytes(32))
                tx.command(self.misc, tx.RECOVER)
                with self.assertRaisesRegex(storage.Problem, "BUSY|NOT_READY"):
                    handoff.arm(self.client, token, "0.9.7", rescue)
                tx.command(self.misc, bytes(32))
                # Fresh, fully revalidated user consent, not background replay.
                with patch.object(tx, "identity", return_value="other"), self.assertRaises(storage.Problem):
                    handoff.arm(self.client, token, "0.9.7", rescue)
                handoff.arm(self.client, token, "0.9.7", rescue)
            self.assertEqual(len(self.store.ids()), 2)
            self.assertEqual(tx.read_journal(self.misc)["history"], self.store.ids()[0])
            self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), tx.RECOVER)

    def test_interrupted_trial_rollback_only_resumes_its_own_boot_request(self):
        job = dict(self.job, attempts=2)
        tx.save(self.misc, job, "rollback")
        with (patch.object(updater, "device", return_value=self.client),
              patch.object(os, "sync"), patch.object(os, "execl") as reboot):
            os.pwrite(self.misc, b"unrelated", tx.BCB)
            with self.assertRaises(storage.Problem):
                handoff.trial()
            reboot.assert_not_called()
            self.assertEqual(tx.chunk(self.misc, 9, tx.BCB), b"unrelated")
            os.pwrite(self.misc, bytes(32), tx.BCB)
            handoff.trial()
            reboot.assert_called_once_with("/sbin/reboot", "reboot")
            self.assertEqual(tx.chunk(self.misc, 32, tx.BCB), tx.RECOVER)
            self.assertEqual(tx.read_journal(self.misc), job)

    def test_receipt_failure_never_commits_healthy(self):
        # A failed write or cut at the receipt boundary must be recoverable.
        job = dict(self.job, attempts=0)
        tx.save(self.misc, job, "trial")
        (self.base / "result.json").unlink()
        with (patch.object(updater, "device", return_value=self.client),
              patch.object(handoff, "Path") as path, patch.object(os, "access", return_value=True)):
            path.return_value.read_text.return_value = "enabled"
            with patch.object(handoff, "atomic", side_effect=OSError("power loss")), self.assertRaises(OSError):
                handoff.trial()
            self.assertEqual(tx.read_journal(self.misc)["phase"], "trial")
            with self.assertRaisesRegex(storage.Problem, "NOT_READY"):
                upkeep.review(self.client)
            handoff.trial()
            self.assertEqual(tx.read_journal(self.misc)["phase"], "healthy")
            self.assertTrue(upkeep.review(self.client)["archivable"])

    def test_space_before_download_confirm_and_offline_import(self):
        with patch.dict(tx.SIZES, boot=32*tx.MIB, rootfs=1376*tx.MIB):
            token = "a" * 64
            self.client.save("available", token=token, total=166*tx.MIB)
            free = SimpleNamespace(free=420 * tx.MIB)
            with patch.object(transfer.shutil, "disk_usage", return_value=free):
                row = self.client.status()
                self.assertEqual(row["required_mib"], 1830)
                with self.assertRaisesRegex(storage.Problem, "NO_SPACE"), patch("os.fork") as fork:
                    self.client.request(dict(op="download", token=token))
                fork.assert_not_called()
                self.client.save("verified", version="0.9.7", token=token, installable=True)
                self.assertFalse(self.client.status()["installable"])
                self.assertEqual(self.client.status()["missing_mib"], 1244)
                free.free = 1664 * tx.MIB
                self.assertTrue(self.client.status()["installable"])
                images = dict(boot={"bytes": 5 * tx.MIB}, rootfs={"bytes": 161 * tx.MIB})
                with self.assertRaisesRegex(storage.Problem, "NO_SPACE"):
                    upkeep.check_space(self.client, images, offline=True)
                free.free = 1830 * tx.MIB
                upkeep.check_space(self.client, images, offline=True)


if __name__ == "__main__":
    unittest.main()
