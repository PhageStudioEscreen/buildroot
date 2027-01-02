#!/usr/bin/env python3
"""Host-only boot regressions. All devices, leases and service calls are fixtures."""
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

OVERLAY = Path(__file__).resolve().parent / "pgs-overlay"


class InitTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name)
        self.bin = root / "bin"
        for directory in ["bin", "run/pgs-session", "usr/libexec/pgs", "tmp", "etc/init.d", "sys/class/net"]:
            (root / directory).mkdir(parents=True, exist_ok=True)
        for tool in "awk cat chmod flock grep mkdir mktemp mv rm sed sleep touch tr".split():
            (self.bin / tool).symlink_to(shutil.which(tool))
        self.env = dict(PATH=str(self.bin), FIX=str(root), LC_ALL="C")
        for tool in ["ip", "ifconfig", "start-stop-daemon", "wpa_cli", "logger"]:
            self.fake("bin/" + tool, 'echo "${0##*/} $*" >> "$FIX/log"')
        self.fake("bin/modprobe", "exit 0")
        self.fake("bin/stat", "echo 0")
        self.fake("bin/ip", '''echo "ip $*" >> "$FIX/log"
case "$*" in
    "-j -4 addr show") cat "$FIX/links" ;;
    "-4 addr show dev usb0") if [ -e "$FIX/usb" ]; then echo "inet 10.80.83.100/24"; fi ;;
    "address add 10.80.83.100/24 dev usb0") touch "$FIX/usb" ;;
esac''')
        self.fake("etc/init.d/S06escreen-data", '[ -f "$FIX/data" ]')
        self.fake("etc/init.d/S04swap", 'echo "swap $1" >> "$FIX/log"')
        self.fake("usr/libexec/pgs/dhcp", 'echo "dhcp $*" >> "$FIX/log"')
        for name in ["S60netdevice", "S91smb", "S33pgs-late"]:
            self.install("etc/init.d/" + name)
        for name in ["resolver", "lease", "wlan-event", "wlan-static"]:
            self.install("usr/libexec/pgs/" + name)
        (root / "log").touch()
        (root / "links").write_text("[]")

    def fake(self, name, body):
        path = self.root / name
        if path.is_symlink():
            path.unlink()
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)

    def install(self, name):
        text = (OVERLAY / name).read_text()
        # Rewrite each prefix once: /var/run must not become /var/<fixture>/run.
        prefixes = ("/usr/bin/pgs-backup", "/userdata/", "/usr/sbin/pgs-radio", "/usr/libexec/pgs",
                    "/etc/", "/sys/class/net/", "/dev/input/", "/dev/dri/", "/var/", "/run/", "/tmp/")
        text = re.sub("|".join(map(re.escape, prefixes)), lambda m: str(self.root) + m[0], text)
        dest = self.root / name
        dest.write_text(text)
        dest.chmod(0o755)

    def invoke(self, name, *args, success=True, **env):
        path = self.root / ("etc/init.d" if name.startswith("S") else "usr/libexec/pgs") / name
        result = subprocess.run([path, *args], env={**self.env, **env}, timeout=4, capture_output=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)

    def log(self):
        return (self.root / "log").read_text()

    def test_module_indexes_use_buildroot_tool_on_final_tree(self):
        hook = OVERLAY.parent / "index-pgs-modules.sh"
        target = self.root / "image"
        tree = target / "usr/lib/modules/6.1.99"
        tree.mkdir(parents=True)
        (target / "lib").symlink_to("usr/lib")
        (tree / "modules.order").write_text("kernel/drivers/uart-hid.ko\n")
        (tree / "modules.dep").write_text("stale\n")
        host = self.root / "host"
        (host / "sbin").mkdir(parents=True)
        self.fake("host/sbin/depmod", '''set -eu
test "$1" = -b && test "$2" = "$FIX/image" && test "$3" = 6.1.99 || exit 1
echo generated > "$2/lib/modules/$3/modules.dep"
if [ -z "${SKIP_ALIAS:-}" ]; then echo generated > "$2/lib/modules/$3/modules.alias"; fi''')
        env = dict(self.env, HOST_DIR=str(host))
        missing = subprocess.run([hook, target], env=dict(env, SKIP_ALIAS="1"), capture_output=True)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn(b"modules.alias", missing.stderr)
        (tree / "modules.dep").write_text("stale\n")
        subprocess.run([hook, target], env=env, check=True)
        self.assertEqual((tree / "modules.dep").read_text(), "generated\n")
        self.assertEqual((tree / "modules.alias").read_text(), "generated\n")

    def test_restore_only_after_user_storage(self):
        self.install("etc/init.d/S07pgs-restore")
        (self.root/"usr/bin").mkdir()
        self.fake("usr/bin/pgs-backup", 'echo "$1" >> "$FIX/log"')
        self.invoke("S07pgs-restore", "start")
        history = self.root/"userdata/pgs/backups/history-v1"
        history.mkdir(parents=True)
        (history/"restore").touch()
        self.invoke("S07pgs-restore", "start")
        self.assertFalse(self.log())
        (self.root/"data").touch()
        self.invoke("S07pgs-restore", "start")
        self.invoke("S07pgs-restore", "stop")
        self.assertEqual(self.log(), "--boot\n")

    def test_single_periodic_backup_worker(self):
        self.install("etc/init.d/S98pgs-backup")
        (self.root/"usr/bin").mkdir()
        self.fake("usr/bin/pgs-backup", 'echo "$1" >> "$FIX/log"')
        self.fake("bin/sleep", '/bin/sleep 0.05')
        history = self.root/"userdata/pgs/backups/history-v1"
        history.mkdir(parents=True)
        self.invoke("S98pgs-backup", "start")
        try:
            token = self.root/"run/pgs-backup.active"
            pid = token.read_text()
            self.invoke("S98pgs-backup", "start")
            self.assertEqual(pid, token.read_text())
            time.sleep(.15)
            self.assertFalse(self.log())
            (history/"schedule").touch()
            for _ in range(80):
                if self.log(): break
                time.sleep(.025)
            self.assertIn("--tick", self.log())
        finally:
            self.invoke("S98pgs-backup", "stop")
        time.sleep(.15)
        final = self.log()
        time.sleep(.15)
        self.assertEqual(self.log(), final)

    def test_factory_timezone_after_incremental_build(self):
        board = OVERLAY.parent
        config = board.parents[2] / "configs/rockchip_rk3506_pgs_defconfig"
        root = self.root
        (root / "THIS_IS_NOT_YOUR_ROOT_FILESYSTEM").touch()
        (root / "etc/wpa_supplicant.conf").touch()
        self.fake("etc/init.d/S10udev", "udevadm settle --timeout=10")
        self.fake("usr/libexec/pgs/wait-input", "exit 0")
        (root / "usr/share/udhcpc").mkdir(parents=True)
        self.fake("usr/share/udhcpc/default.script", "# /usr/libexec/pgs/lease")
        zones = root / "usr/share/zoneinfo"
        for name in ("Asia/Shanghai", "Asia/Tokyo", "Etc/UTC"):
            (zones / name).parent.mkdir(parents=True, exist_ok=True)
            (zones / name).write_text(name)
        local = root / "etc/localtime"
        local.symlink_to("../usr/share/zoneinfo/Etc/UTC")
        (root / "etc/timezone").write_text("Etc/UTC\n")
        for _ in range(2):
            subprocess.run(["sh", board / "post-build-pgs.sh", root], check=True,
                           env={"BR2_CONFIG": str(config), "PATH": "/usr/bin:/bin"})
            self.assertTrue(local.samefile(zones / "Asia/Shanghai"))
            self.assertEqual((root / "etc/timezone").read_text(), "Asia/Shanghai\n")

    def test_both_inputs_before_release(self):
        self.install("usr/libexec/pgs/wait-input")
        base = self.root / "dev/input/by-path"
        base.mkdir(parents=True)
        (self.root / "dev/dri").mkdir()
        (self.root / "dev/dri/card0").touch()
        (base / "platform-ff0d0000.serial-event-mouse").touch()
        self.fake("bin/sleep", 'echo wait >> "$FIX/log"')
        self.invoke("wait-input")
        self.assertEqual(len(self.log().splitlines()), 40)
        (base / "platform-ff0d0000.serial-event-kbd").touch()
        self.invoke("wait-input")
        self.assertEqual(len(self.log().splitlines()), 40)

    def test_late_usb(self):
        self.invoke("S60netdevice", "start")
        self.invoke("S91smb", "start")
        self.assertNotIn("smbd", self.log())
        usb = self.root / "sys/class/net/usb0"
        usb.mkdir()
        (usb / "address").write_text("02:00:00:00:00:01\n")
        self.invoke("S60netdevice", "add", "usb0", success=False)
        self.assertNotIn("smbd", self.log())
        (self.root / "data").touch()
        self.invoke("S60netdevice", "add", "usb0")
        self.assertIn("smbd -- -D", self.log())
        for name in ("log", "lock", "cache", "run"):
            self.assertTrue((self.root / "var" / name / "samba").is_dir())
        self.assertEqual(self.log().count("address add"), 1)
        self.invoke("S91smb", "stop")
        self.invoke("S60netdevice", "add", "usb0")
        self.assertEqual(self.log().count("smbd -- -D"), 1)

    def test_route_metrics_and_dns(self):
        self.fake("usr/libexec/pgs/ntp-online", 'echo ntp >> "$FIX/ntp-events"')
        for iface, n in [("eth0", 1), ("wlan0", 2)]:
            self.invoke("lease", "bound", interface=iface, ip=f"192.0.{n}.7", router=f"192.0.{n}.1",
                        subnet="255.255.255.0", dns=f"192.0.{n}.53")
        self.assertIn("dev eth0 proto dhcp metric 100", self.log())
        self.assertIn("dev wlan0 proto dhcp metric 600", self.log())
        dns = self.root / "tmp/resolv.conf"
        self.assertEqual(len(dns.read_text().splitlines()), 2)
        self.invoke("lease", "deconfig", interface="wlan0")
        self.assertEqual(dns.read_text(), "nameserver 192.0.1.53 # eth0\n")
        events = self.root / "ntp-events"
        for _ in range(30):
            if events.exists() and len(events.read_text().splitlines()) >= 2:
                break
            time.sleep(0.02)
        self.assertEqual(events.read_text().splitlines(), ["ntp", "ntp"])

    def test_ntp_refresh_only_when_stranded(self):
        refresh = runpy.run_path(str(OVERLAY / "usr/libexec/pgs/ntp-online"))["refresh"]
        scope = refresh.__globals__
        stamp = self.root / "retry"
        with patch.dict(scope, LOCK=stamp), patch.object(subprocess, "run") as restart, \
             patch.object(subprocess, "check_output") as query:
            with patch.dict(scope, managed=lambda: None):
                refresh()
                query.assert_not_called()
            with patch.dict(scope, managed=lambda: 12):
                for status in ("leap=00, stratum=3", "leap=11, stratum=3", "unknown"):
                    query.return_value = status
                    refresh()
                restart.assert_not_called()
                query.return_value = "leap=11, stratum=16"
                refresh()
                refresh()
                restart.assert_called_once()
                self.assertEqual(restart.call_args.args[0], ["/etc/init.d/S99zntp", "restart"])

    def test_saved_network(self):
        self.fake("bin/wpa_cli", 'echo "wpa_state=COMPLETED"; echo "id_str=$TAG"')
        auto = self.root / "run/pgs-wlan0.auto"
        auto.touch()
        for tag in ["pgs1:psk:0", "pgs1:psk:1", "pgs1:psk:1"]:
            self.invoke("wlan-event", "wlan0", "CONNECTED", TAG=tag)
        self.assertEqual(self.log(), "dhcp wlan0 start\n")
        self.invoke("wlan-event", "wlan0", "DISCONNECTED")
        self.assertIn("dhcp wlan0 stop", self.log())
        tag = "pgs1:psk:1:192.0.2.2:192.0.2.1:255.255.255.0:192.0.2.53"
        self.invoke("wlan-event", "wlan0", "CONNECTED", TAG=tag)
        self.assertIn("ip addr add 192.0.2.2/24 dev wlan0", self.log())
        self.assertIn("via 192.0.2.1 dev wlan0 metric 600", self.log())
        self.assertEqual(self.log().count("dhcp wlan0 start"), 1)
        self.invoke("wlan-event", "wlan0", "DISCONNECTED")
        self.assertIn("addr del 192.0.2.2/24 dev wlan0", self.log())
        auto.unlink()
        self.invoke("wlan-event", "wlan0", "CONNECTED", TAG=tag)
        self.invoke("wlan-static", tag.replace("192.0.2.1:", "192.0.3.1:"), success=False)
        (self.root / "links").write_text('[{"ifname":"eth0","addr_info":[{"local":"192.0.2.3","prefixlen":24}]}]')
        self.invoke("wlan-static", tag, success=False)
        self.assertEqual(self.log().count("addr add"), 1)

    def test_wlan_init(self):
        self.install("etc/init.d/S99wpa-supplicant")
        init = self.root / "etc/init.d/S99wpa-supplicant"
        init.write_text(init.read_text().replace("/sbin/wpa_supplicant", str(self.bin / "wpa_supplicant")))
        self.fake("bin/wpa_supplicant", 'echo "supplicant $*" >> "$FIX/log"')
        self.fake("bin/wpa_cli", 'if [ "$2" = wlan0 ] && [ -f "$FIX/managed" ]; then echo PONG; fi')
        (self.root / "etc/wpa_supplicant.conf").touch()
        self.invoke("S99wpa-supplicant", "start")
        self.assertFalse(self.log())
        (self.root / "sys/class/net/wlan0").mkdir()
        (self.root / "managed").touch()
        self.invoke("S99wpa-supplicant", "add")
        self.assertFalse(self.log())
        (self.root / "managed").unlink()
        self.invoke("S99wpa-supplicant", "add")
        self.assertIn("supplicant -B -qq -P", self.log())
        self.assertNotIn("dhcp", self.log())
        self.invoke("S99wpa-supplicant", "stop")
        self.assertNotIn("dhcp", self.log())
        self.assertNotIn("eth0", self.log())
        self.invoke("S99wpa-supplicant", "add")
        self.assertEqual(self.log().count("supplicant -B"), 1)

    def test_bluez_recovery_respects_stop(self):
        self.install("etc/init.d/S40bluetoothd")
        self.fake("bin/ls", 'echo "drwx------ 2 0 0"')
        self.fake("bin/pidof", 'test -f "$FIX/live"')
        self.invoke("S40bluetoothd", "recover")
        self.assertFalse(self.log())
        self.invoke("S40bluetoothd", "start")
        (self.root / "live").touch()
        self.invoke("S40bluetoothd", "recover")
        self.assertEqual(self.log().count("start-stop-daemon"), 1)
        (self.root / "live").unlink()
        self.invoke("S40bluetoothd", "recover")
        self.assertEqual(self.log().count("start-stop-daemon"), 2)
        self.invoke("S40bluetoothd", "stop")
        self.invoke("S40bluetoothd", "recover")
        self.assertEqual(self.log().count("start-stop-daemon"), 2)

    def test_audio_waits_for_foreground_and_bluez(self):
        self.install("etc/init.d/S90bluealsa")
        init = self.root / "etc/init.d/S90bluealsa"
        init.write_text(init.read_text().replace("/bin/bluealsa", str(self.bin / "bluealsa"))
                        .replace("sleep 1", "sleep 0.1"))
        self.fake("bin/dbus-send", 'if [ -f "$FIX/bluez" ]; then echo "boolean true"; fi')
        self.fake("bin/pidof", "exit 1")
        self.fake("bin/bluealsa", 'echo "audio $*" >> "$FIX/log"')
        self.invoke("S90bluealsa", "start")
        self.invoke("S90bluealsa", "start")
        time.sleep(0.25)
        self.assertFalse(self.log())
        (self.root / "run/pgs-session/foreground-ready").touch()
        time.sleep(0.25)
        self.assertFalse(self.log())
        (self.root / "bluez").touch()
        time.sleep(0.35)
        self.assertEqual(self.log(), "audio -p a2dp-source\n")
        self.invoke("S90bluealsa", "stop")

    def test_deferred_start_stop(self):
        self.invoke("S33pgs-late", "start")
        self.invoke("S33pgs-late", "start")
        self.assertFalse(self.log())
        ready = self.root / "run/pgs-session/foreground-ready"
        ready.touch()
        time.sleep(0.5)
        self.assertEqual(self.log(), "swap prepare\n")
        self.invoke("S33pgs-late", "stop")
        ready.unlink()
        self.invoke("S33pgs-late", "start")
        self.invoke("S33pgs-late", "stop")
        ready.touch()
        time.sleep(0.5)
        self.assertEqual(self.log(), "swap prepare\n")


if __name__ == "__main__":
    unittest.main()
