#!/bin/sh
# Rockchip installs modules into its separate post-rootfs copy, after
# target-finalize. Run on the actual image tree, not Buildroot's base target.
set -eu
target=${1:?missing image tree}
set -- "$target"/lib/modules/*/modules.order
if [ "$#" -ne 1 ] || [ ! -s "$1" ]; then
    echo "Expected one installed PGS kernel module tree" >&2
    exit 1
fi
tree=${1%/*}
# modules_install only warns when the build container has no system depmod.
# Always regenerate from the shipped .ko files with Buildroot's host tool.
"${HOST_DIR:?}/sbin/depmod" -b "$target" "${tree##*/}"
for index in modules.dep modules.alias; do
    if [ ! -s "$tree/$index" ]; then
        echo "Missing kernel module index: $tree/$index" >&2
        exit 1
    fi
done
