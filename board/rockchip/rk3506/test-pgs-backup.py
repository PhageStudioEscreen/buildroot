"""In-memory policy and disposable storage; never invoke the live boot hook."""

from pathlib import Path
import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "pgs-overlay/usr/libexec/pgs/history"))
if os.getenv("PGS_TEST_TOOLS"):
    sys.path.insert(1, os.environ["PGS_TEST_TOOLS"])

from service import run  # noqa: E402
from storage import LIMIT, Problem, locked  # noqa: E402


class Backups(unittest.TestCase):
    cid = "1" * 32

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.umask, os.umask(0o077))
        self.root = Path(tmp.name)
        self.pgs = self.root / "userdata/pgs"
        for name in ("apps", "cache", "backups", "system"):
            (self.pgs / name).mkdir(parents=True)
        self.base = self.pgs / "backups/history-v1"
        self.one = self.write("userdata/pgs/apps/pomodoro/config.json", b'{"focus":25}')
        self.two = self.write("userdata/pgs/apps/keyboard/current", b"app:default")
        self.save = self.write("userdata/pgs/apps/nes/saves/user/test.srm", b"x" * 4096)
        self.wlan = self.write("etc/wpa_supplicant.conf", b"synthetic network")
        self.write("userdata/pgs/apps/pomodoro/account.json", b"excluded")
        self.write("userdata/pgs/system/settings.json", b'{"schema_version":1,"revision":1}')
        self.legacy = self.write("userdata/pgs/backups/boardduet-v1-wlan", b"legacy")
        (self.root / "run").mkdir()
        (self.root / "etc/pgs").mkdir()
        for name in ("pomodoro", "keyboard", "nes"):
            self.write(
                "usr/lib/pgs/apps/" + name + "/info.json",
                json.dumps({"id": name, "version": "0.1.0"}).encode(),
            )

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def call(self, op, **params):
        return run(self.root, self.cid, dict(op=op, **params))

    def listing(self):
        return self.call("list", before="")

    def create(self, groups=None):
        return self.call("create", name="自定义备份", groups=groups or ["app.pomodoro"])["id"]

    def queue(self, ident, index=0):
        view = self.call("preview", id=ident, index=index)
        return self.call("queue", id=ident, index=index, token=view["token"], confirm=view["key"])

    def boot(self):
        run(self.root, self.cid, boot=True)
        return self.listing()["restore"]

    def test_versions_one_file_restore_and_undo(self):
        v1 = self.create(["app.keyboard", "app.pomodoro", "saves", "wifi"])
        self.one.write_bytes(b'{"focus":30}')
        self.two.write_bytes(b"data:theme")
        v2 = self.create()
        self.assertNotEqual(v1, v2)
        result = self.call("verify", id=v1)
        self.assertEqual(
            [i["key"] for i in result["items"]],
            ["app.keyboard", "app.pomodoro", "save:user:test.srm", "wifi"],
        )
        for response in (result, self.listing()):
            self.assertNotIn("synthetic", str(response))
            self.assertNotIn("excluded", str(response))
        self.assertEqual(self.queue(v1, 1)["status"], "queued")
        self.assertEqual(self.one.read_bytes(), b'{"focus":30}')
        with self.assertRaisesRegex(Problem, "PROTECTED"):
            self.call("delete", id=v1, confirm=v1)
        result = self.boot()
        self.assertEqual(result["status"], "restored")
        self.assertEqual(self.one.read_bytes(), b'{"focus":25}')
        self.assertEqual(self.two.read_bytes(), b"data:theme")
        self.queue(result["undo"])
        self.assertEqual(self.boot()["status"], "restored")
        self.assertEqual(self.one.read_bytes(), b'{"focus":30}')
        self.assertTrue({v1, v2} <= {v["id"] for v in self.listing()["rows"]})
        self.assertEqual(self.legacy.read_bytes(), b"legacy")
        self.assertEqual((self.base / v1).stat().st_mode & 0o777, 0o700)
        for p in (self.base / v1).iterdir():
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)

    def test_preview_and_boot_recheck(self):
        ident = self.create()
        self.one.write_bytes(b"{}")
        view = self.call("preview", id=ident, index=0)
        self.one.write_bytes(b'{"focus":5}')
        with self.assertRaisesRegex(Problem, "CHANGED"):
            self.call("queue", id=ident, index=0, token=view["token"], confirm=view["key"])
        self.queue(ident)
        self.one.write_bytes(b'{"focus":8}')
        self.assertEqual(self.boot()["error"], "CHANGED")
        self.assertEqual(self.one.read_bytes(), b'{"focus":8}')
        self.one.write_bytes(b'{"focus":5}')
        self.boot()
        self.assertEqual(self.one.read_bytes(), b'{"focus":5}')

    def test_lost_receipt_after_replace_is_idempotent(self):
        ident = self.create()
        self.one.write_bytes(b"{}")
        self.queue(ident)
        from storage import Store

        save = Store.save

        def lose(store, name, value, *args):
            if name == "restore" and value["status"] == "restored":
                raise OSError("simulated shutdown")
            return save(store, name, value, *args)

        with patch.object(Store, "save", lose), self.assertRaises(OSError):
            self.boot()
        self.assertEqual(self.one.read_bytes(), b'{"focus":25}')
        self.assertEqual(self.boot()["status"], "restored")
        self.assertEqual(len(self.listing()["rows"]), 2)

    def test_bad_content_and_foreign_identity(self):
        ident = self.create()
        with self.assertRaisesRegex(Problem, "MISMATCH"):
            run(self.root, "2" * 32, dict(op="list", before=""))
        self.one.write_bytes(b"{}")
        self.queue(ident)
        (self.base / ident / "0").write_bytes(b"broken")
        self.assertEqual(self.boot()["error"], "CORRUPT")
        self.assertEqual(self.one.read_bytes(), b"{}")
        (self.base / ident / "manifest").write_bytes(b"broken")
        self.assertEqual(self.listing()["rows"][0]["kind"], "damaged")

    def test_sticky_runtime_wireless_lock(self):
        run_dir = self.root/"run"
        run_dir.chmod(0o1777)
        self.create(["wifi"])
        lock = run_dir/"pgs-wlan0.lock"
        lock.unlink()
        lock.symlink_to(self.wlan)
        with self.assertRaises(OSError):
            self.create(["wifi"])
        lock.unlink()
        os.link(self.wlan,lock)
        with self.assertRaises(Problem):
            self.create(["wifi"])
        lock.unlink()
        run_dir.chmod(0o777)
        with self.assertRaises(Problem):
            self.create(["wifi"])

    def test_lock_delete_cancel(self):
        ident = self.create(["saves"])
        self.save.unlink()
        self.queue(ident)
        self.call("cancel", id=ident)
        self.boot()
        self.assertFalse(self.save.exists())
        self.queue(ident)
        self.assertEqual(self.boot()["status"], "restored")
        self.assertEqual(self.save.read_bytes(), b"x" * 4096)
        self.call("protect", id=ident, value=True)
        with self.assertRaisesRegex(Problem, "PROTECTED"):
            self.call("delete", id=ident, confirm=ident)
        self.call("protect", id=ident, value=False)
        self.call("delete", id=ident, confirm=ident)
        self.assertEqual(self.listing()["rows"], [])

    def test_limits_and_private_directories(self):
        self.listing()
        with locked(self.pgs / "backups"), self.assertRaises(BlockingIOError):
            self.create()
        with self.assertRaisesRegex(Problem, "BAD_INPUT"):
            self.create(["../etc"])
        with self.assertRaisesRegex(Problem, "BAD_INPUT"):
            self.call("verify", id="../../other")
        self.one.write_bytes(b"x" * (LIMIT + 1))
        with self.assertRaisesRegex(Problem, "LIMIT"):
            self.create()
        self.one.unlink()
        self.one.symlink_to(self.wlan)
        with self.assertRaisesRegex(Problem, "UNSAFE"):
            self.create()
        self.assertFalse(self.listing()["rows"])
        self.base.chmod(0o755)
        with self.assertRaisesRegex(Problem, "UNSAFE"):
            self.listing()

    def test_bad_space_or_changed_during_creation(self):
        ident = self.create()
        with (
            patch("storage.shutil.disk_usage", return_value=type("Usage", (), {"free": 5})),
            self.assertRaisesRegex(Problem, "NO_SPACE"),
        ):
            self.create()
        from catalog import Catalog

        capture = Catalog.capture

        def race(c, k):
            result = capture(c, k)
            self.one.write_bytes(b"{}")
            return result

        with patch.object(Catalog, "capture", race), self.assertRaisesRegex(Problem, "CHANGED"):
            self.create()
        self.assertEqual([r["id"] for r in self.listing()["rows"]], [ident])

    def configure(self, **changes):
        current = self.listing()["schedule"]
        req = {k: current[k] for k in ("enabled", "days", "minute", "keep", "token")}
        from datetime import datetime

        with patch("schedule.datetime") as clock:
            clock.now.return_value = datetime(2026, 10, 1)
            self.call("configure", **dict(req, **changes))

    def tick(self, date):
        from service import Service
        from schedule import perform
        from datetime import datetime

        perform(Service(self.root, self.cid), datetime.fromisoformat(date))

    def test_off_catchup_clock_rewind_and_unchanged(self):
        self.tick("2026-12-01")
        self.assertFalse(self.listing()["rows"])
        self.configure(enabled=True, days=[1, 4], minute=600)
        self.tick("2026-12-01T11:00")
        self.assertEqual(len(self.listing()["rows"]), 1)
        self.one.write_bytes(b'{"focus":55}')
        self.tick("2026-12-01T19:00")
        self.tick("2026-11-26")
        self.assertEqual(len(self.listing()["rows"]), 1)
        self.tick("2026-12-18T13:00")
        self.assertEqual(len(self.listing()["rows"]), 2)
        self.tick("2026-12-22T09:00")
        self.assertEqual(self.listing()["schedule"]["last"], "2026-12-18")
        self.tick("2026-12-22T10:00")
        self.assertEqual(self.listing()["schedule"]["result"], "unchanged")
        self.assertEqual(len(self.listing()["rows"]), 2)

    def test_scheduler_before_first_window_or_busy(self):
        self.configure(enabled=True, days=[3], minute=600)
        self.tick("2026-10-01T09:59")
        self.assertFalse(self.listing()["rows"])
        with patch("schedule.ready_clock", return_value=False):
            run(self.root, self.cid, tick=True)
        with patch("schedule.ready_clock", return_value=True), patch("schedule.idle", return_value=False):
            run(self.root, self.cid, tick=True)
        self.assertFalse(self.listing()["rows"])
        self.tick("2026-10-01T10:00")
        self.assertEqual(len(self.listing()["rows"]), 1)

    def test_pending_backup_remains_protected_across_schedule(self):
        self.configure(enabled=True, keep=1)
        self.tick("2026-12-01")
        ident = self.listing()["rows"][0]["id"]
        self.one.write_bytes(b"{}")
        view = self.call("verify", id=ident)
        index = next(i for i, v in enumerate(view["items"]) if v["key"] == "app.pomodoro")
        self.queue(ident, index)
        self.tick("2026-12-02")
        self.assertEqual([row["id"] for row in self.listing()["rows"]], [ident])
        self.write("etc/escreen-firmware.json", b'{"version":"0.9.3"}')
        self.assertEqual(self.boot()["error"], "CHANGED")
        self.assertEqual(self.one.read_bytes(), b"{}")

    def test_no_replace_if_another_writer_created_the_destination(self):
        from storage import publish_new

        tmp = self.write("userdata/pgs/apps/pomodoro/tmp", b"test")
        with self.assertRaises(FileExistsError):
            publish_new(tmp, self.one)
        self.assertEqual(self.one.read_bytes(), b'{"focus":25}')
        self.assertTrue(tmp.exists())

    def test_retention_protection_and_failed_backup(self):
        self.configure(enabled=True, keep=2)
        self.tick("2026-11-10")
        protected = self.listing()["rows"][0]["id"]
        self.call("protect", id=protected, value=True)
        manual = self.create()
        for n in (11, 12, 13):
            self.one.write_bytes(json.dumps({"focus": n}).encode())
            self.tick(f"2026-11-{n}")
        self.assertEqual(len(self.listing()["rows"]), 4)
        self.configure(keep=1)
        self.one.write_bytes(b'{"focus":14}')
        with (
            patch("storage.shutil.disk_usage", return_value=type("Usage", (), {"free": 1})),
            self.assertRaisesRegex(Problem, "NO_SPACE"),
        ):
            self.tick("2026-11-14")
        self.assertEqual(len(self.listing()["rows"]), 4)
        self.tick("2026-11-14")
        rows = self.listing()["rows"]
        self.assertEqual(len(rows), 3)
        self.assertTrue({protected, manual} <= {r["id"] for r in rows})
        self.configure(enabled=False)
        self.tick("2027-01-01")
        self.assertEqual(rows, self.listing()["rows"])

    def test_tick_under_actual_enabled_policy(self):
        self.configure(enabled=True, minute=0)
        from datetime import datetime

        with (
            patch("schedule.ready_clock", return_value=True),
            patch("schedule.idle", return_value=True),
            patch("service.datetime") as clock,
        ):
            clock.now.return_value = datetime(2026, 12, 31, 12)
            run(self.root, self.cid, tick=True)
            run(self.root, self.cid, tick=True)
        rows = self.listing()["rows"]
        self.assertEqual(len(rows), 1)
        keys = [x["key"] for x in self.call("verify", id=rows[0]["id"])["items"]]
        self.assertNotIn("wifi", keys)
        self.assertNotIn("sources", keys)
        self.assertIn("system", keys)
        self.assertIn("save:user:test.srm", keys)

    def test_abandoned_staging_never_becomes_a_backup(self):
        self.base.mkdir(mode=0o700)
        (self.base / ".pgs-tmp-abcdefgh").write_bytes(b"first key interrupted")
        self.assertFalse(self.listing()["rows"])
        ok = self.create()
        stale = self.base / ".creating-abcd0123"
        stale.mkdir(mode=0o700)
        (stale / "0").write_bytes(b"interrupted")
        untouched = self.base / ".creating-unknown"
        untouched.mkdir()
        (untouched / "foreign").write_bytes(b"other")
        self.assertEqual([row["id"] for row in self.listing()["rows"]], [ok])
        self.assertFalse(stale.exists())
        self.assertTrue((untouched / "foreign").is_file())

    def test_auto_after_interrupted_policy_commit(self):
        self.configure(enabled=True, keep=1)
        from storage import Store

        save = Store.save

        def interrupt(store, name, obj, *args):
            if name == "schedule":
                raise OSError("simulated power cut")
            return save(store, name, obj, *args)

        with patch.object(Store, "save", interrupt), self.assertRaises(OSError):
            self.tick("2026-12-10")
        before = self.listing()["rows"]
        self.assertEqual(len(before), 1)
        self.tick("2026-12-10")
        self.assertEqual(before, self.listing()["rows"])
        self.assertEqual(self.listing()["schedule"]["lastSuccess"], before[0]["created"])

    def test_undo_failure_preserves_live_and_original(self):
        ident = self.create()
        self.one.write_bytes(b"{}")
        self.queue(ident)
        with patch("storage.shutil.disk_usage", return_value=type("Usage", (), {"free": 1})):
            self.assertEqual(self.boot()["error"], "NO_SPACE")
        self.assertEqual(self.one.read_bytes(), b"{}")
        self.assertEqual(self.call("verify", id=ident)["items"][0]["key"], "app.pomodoro")
        self.assertEqual(len(self.listing()["rows"]), 1)

    def test_schedule_validation_and_stale_edit(self):
        initial = self.listing()["schedule"]["token"]
        for change in (dict(days=[]), dict(days=[1, 1]), dict(keep=0), dict(keep=31), dict(minute=1440)):
            with self.assertRaisesRegex(Problem, "BAD_INPUT"):
                self.configure(**change)
        self.configure(enabled=True)
        with self.assertRaisesRegex(Problem, "CHANGED"):
            self.configure(token=initial)
        self.assertTrue(self.listing()["schedule"]["enabled"])

    @unittest.skipUnless(os.getenv("PGS_TEST_TOOLS"), "PGS tool directory not supplied")
    def test_sources_require_same_official_key_and_empty_target(self):
        key = self.write(
            "usr/lib/pgs/tools/pgs_pkg/official.pub",
            (Path(os.environ["PGS_TEST_TOOLS"]) / "pgs_pkg/official.pub").read_bytes(),
        )
        path = self.write("etc/pgs/sources.json", b'{"official_enabled":false,"sources":[]}')
        ident = self.create(["sources"])
        path.write_bytes(b'{"sources":[]}')
        with self.assertRaisesRegex(Problem, "TRUST_EXISTS"):
            self.queue(ident)
        path.unlink()
        self.queue(ident)
        self.assertEqual(self.boot()["status"], "restored")
        self.assertFalse(json.loads(path.read_bytes())["official_enabled"])
        key.write_bytes(b"another")
        with self.assertRaisesRegex(Problem, "INCOMPATIBLE"):
            self.queue(ident)


if __name__ == "__main__":
    unittest.main()
