#!/bin/bash
#
# Usage:
# parse_defconfig.sh <defconfig> [output config path]

set -e

parse_includes()
{
	sed -n "/^#include /s/.*\"\(.*\)\"/\1/p" $@
}

extract_config()
{
	for config in $(parse_includes $@); do
		CONFIG="configs/$config"
		if [ ! -r "$BUILDROOT_DIR/$CONFIG" ]; then
			CONFIG="configs/rockchip/$config"
		fi
		extract_config $CONFIG
	done
	echo "$1"
}

SCRIPT_DIR="$(realpath "$(dirname "$0")")"
BUILDROOT_DIR="$(dirname "$SCRIPT_DIR")"
cd "$BUILDROOT_DIR"

BOARD="$(basename "${1%_defconfig}")"
if [ -r "$1" ]; then
	DEFCONFIG="$1"

	# Unknown board
	echo "$DEFCONFIG" | grep -q "_defconfig$" || unset BOARD
else
	DEFCONFIG="configs/${BOARD}_defconfig"
	if [ ! -r "$DEFCONFIG" ]; then
		echo "Unable to locate defconfig: $@"
		exit 1
	fi
fi

export KCONFIG_CONFIG="${2:-$BUILDROOT_DIR/output/$BOARD/.config}"

echo "Parsing defconfig: $DEFCONFIG"

# Force override: remove old .config to ensure defconfig takes full effect
if [ -f "$KCONFIG_CONFIG" ]; then
	echo "Removing old config: $KCONFIG_CONFIG"
	rm -f "$KCONFIG_CONFIG"
fi

# Also remove .config.orig to avoid diff warning in mk-buildroot.sh
KCONFIG_CONFIG_DIR="$(dirname "$KCONFIG_CONFIG")"
if [ -f "$KCONFIG_CONFIG_DIR/.config.orig" ]; then
	echo "Removing old config.orig: $KCONFIG_CONFIG_DIR/.config.orig"
	rm -f "$KCONFIG_CONFIG_DIR/.config.orig"
fi

"$SCRIPT_DIR/merge_config.sh" -m -O "$(dirname $KCONFIG_CONFIG)" \
	$(extract_config "$DEFCONFIG")

sed -i "s~\(^BR2_DEFCONFIG=\).*~\1\"$(realpath "$DEFCONFIG")\"~" \
	"$KCONFIG_CONFIG"
