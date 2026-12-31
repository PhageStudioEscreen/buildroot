#!/usr/bin/env python3
"""Exercise S05 in a temporary tree. The fake feeder opens only /dev/null."""

from pathlib import Path
import subprocess
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
MODEL = b"PhageStudio EScreen 1.91\x00"


class Watchdog(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        self.script = root / "S05"
        src = (HERE / "pgs-overlay/etc/init.d/S05pgs-watchdog").read_text()
        for path in ("/dev/watchdog0", "/sys/", "/run/", "/sbin/watchdog", "/proc/device-tree/model"):
            src = src.replace(path, str(root) + path)
        self.script.write_text(src)
        self.script.chmod(0o700)
        self.owner = root / "run/pgs-watchdog.pid"
        self.model = root / "proc/device-tree/model"
        for d in (
            "run",
            "sbin",
            "dev",
            "sys/bus/platform/devices/ff260000.watchdog",
            "sys/bus/platform/drivers/dw_wdt",
            "sys/class/watchdog/watchdog0",
            "proc/device-tree",
        ):
            (root / d).mkdir(parents=True, exist_ok=True)
        self.model.write_bytes(MODEL)
        counter = root / "sys/bus/platform/devices/ff260000.watchdog"
        (root / "sys/class/watchdog/watchdog0/device").symlink_to(counter)
        self.driver = counter / "driver"
        self.driver.symlink_to(root / "sys/bus/platform/drivers/dw_wdt")
        (root / "dev/watchdog0").symlink_to("/dev/null")
        self.feeder = root / "sbin/watchdog"
        fake = r"""
#include <fcntl.h>
#include <string.h>
#include <unistd.h>
int main(int argc, char **argv) {
    if (argc != 7 || strcmp(argv[1], "-F") || strcmp(argv[2], "-T") ||
        strcmp(argv[3],"30") || strcmp(argv[4],"-t") || strcmp(argv[5],"5")) return 2;
    int fd = open("/dev/null", O_WRONLY);
    if (fd < 0 || dup2(fd,3)!=3) return 1;
    for(;;) pause();
}
"""
        subprocess.run(
            ["cc", "-Wall", "-Werror", "-o", self.feeder, "-x", "c", "-"], input=fake, text=True, check=True
        )
        self.addCleanup(self.stop_fixture)

    def invoke(self, operation):
        return subprocess.run([self.script, operation], capture_output=True, text=True, timeout=5)

    def stop_fixture(self):
        if self.owner.exists():
            self.invoke("stop")

    def test_single_verified_owner_and_stop(self):
        self.assertNotEqual(self.invoke("status").returncode, 0)
        self.assertEqual(self.invoke("start").returncode, 0)
        self.assertIn("WDT0 active", self.invoke("status").stdout)
        original = self.owner.read_text()
        self.assertEqual(self.invoke("start").returncode, 0)
        self.assertEqual(original, self.owner.read_text())
        self.assertEqual(self.invoke("stop").returncode, 0)
        self.assertNotEqual(self.invoke("status").returncode, 0)

    def test_other_panel_and_wrong_driver(self):
        self.model.write_bytes(b"PhageStudio EScreen 2.29\x00")
        self.assertEqual(self.invoke("start").returncode, 0)
        self.assertFalse(self.owner.exists())
        self.model.write_bytes(MODEL)
        self.driver.unlink()
        self.assertEqual(self.invoke("start").returncode, 0)
        self.assertFalse(self.owner.exists())

    def test_stale_pid_is_not_ownership(self):
        # No real process is addressed by the synthetic PID.
        self.owner.write_text("99999999\n")
        self.assertNotEqual(self.invoke("status").returncode, 0)
        self.assertEqual(self.invoke("stop").returncode, 0)
        self.assertFalse(self.owner.exists())


if __name__ == "__main__":
    unittest.main()
