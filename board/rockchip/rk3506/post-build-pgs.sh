#!/bin/sh
# Run before the SDK copies the Buildroot target for module/font installation.
set -eu
target=${1:?missing target directory}
[ -f "$target/THIS_IS_NOT_YOUR_ROOT_FILESYSTEM" ] || {
	echo "Not a Buildroot target directory: $target" >&2
	exit 1
}

# Never ship the legacy Samba account database or pre-generated SSH keys.
# S50sshd generates SSH host keys on the device.
rm -f "$target/etc/samba/smbpasswd" "$target"/etc/ssh/ssh_host_*_key \
	"$target"/etc/ssh/ssh_host_*_key.pub "$target/etc/escreen-profile"
# Incremental rockchip-test installs can also copy their own deploy archive.
rm -f "$target"/rockchip-test/rockchip-test-*.tar
# Keep the manual test suite, never source programs from the user's disk at boot.
rm -f "$target/etc/init.d/S99-auto-reboot"
