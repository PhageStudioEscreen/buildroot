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

# Wait for the board's UART input rather than unrelated storage/network probes.
udev=$target/etc/init.d/S10udev
sed -i 's!udevadm settle --timeout=.*!/usr/libexec/pgs/wait-input!' "$udev"
grep -q '/usr/libexec/pgs/wait-input' "$udev"
test -x "$target/usr/libexec/pgs/wait-input"
mkdir -p "$target/usr/libexec/pgs"
if [ -f "$target/etc/init.d/S11alsa-utils" ]; then
    mv "$target/etc/init.d/S11alsa-utils" "$target/usr/libexec/pgs/alsa-init"
fi

# Both init and Settings use BusyBox's default hook. Keep the vendor handler
# (including DHCPv6 and extension hooks) for links not managed by PGS.
hook=$target/usr/share/udhcpc/default.script
if ! grep -q '/usr/libexec/pgs/lease' "$hook"; then
    sed -i '/^case "\$ACTION" in$/i\
if [ -z "$ipv6" ] \&\& { [ "$interface" = eth0 ] || [ "$interface" = wlan0 ]; }; then\
    /usr/libexec/pgs/lease "$ACTION" || exit 1\
else
/^HOOK_DIR=/i fi' "$hook"
fi
grep -q '/usr/libexec/pgs/lease' "$hook"
sh -n "$hook"

# Changing BR2_TARGET_LOCALTIME alone does not invalidate tzdata's install
# stamp. Reconcile only the image tree, never a running device's preference.
zone=$(sed -n 's/^BR2_TARGET_LOCALTIME="\([^"]*\)"$/\1/p' "${BR2_CONFIG:?}")
case "$zone" in
    Asia/Shanghai|Asia/Tokyo|Etc/UTC) ;;
    *) echo "Unsupported PGS timezone: $zone" >&2; exit 1 ;;
esac
for name in Asia/Shanghai Asia/Tokyo Etc/UTC; do
    test -s "$target/usr/share/zoneinfo/$name" || { echo "Missing time zone: $name" >&2; exit 1; }
done
ln -sfn "../usr/share/zoneinfo/$zone" "$target/etc/localtime"
rm -f "$target/etc/timezone"
printf '%s\n' "$zone" > "$target/etc/timezone"

# Keep the sntp CLI but avoid a second, blocking clock setter before networking.
rm -f "$target/etc/init.d/S48sntp"
if [ -f "$target/etc/init.d/S49ntp" ]; then
    mv "$target/etc/init.d/S49ntp" "$target/etc/init.d/S99zntp"
fi
chmod 0600 "$target/etc/wpa_supplicant.conf"
