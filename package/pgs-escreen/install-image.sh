#!/bin/sh
# Install only into Buildroot's generated tree. Record ownership outside the
# package directory so pgs-escreen-dirclean cannot orphan disabled bundles.
set -eu
stage=$1
target=$2
work=$3
readelf=$4
apps=$target/usr/lib/pgs/apps
bundles=$stage/usr/lib/pgs/apps
registry=$(dirname "$work")/.pgs-escreen-apps

test -f "$target/THIS_IS_NOT_YOUR_ROOT_FILESYSTEM"
test -x "$stage/usr/sbin/pgs-settingsd"
test -x "$stage/usr/sbin/pgs-session"
test -x "$stage/usr/sbin/pgs-radio"
test -x "$stage/etc/init.d/S41pgs-radio"
test -x "$stage/etc/init.d/S31pgs-settingsd"
test -s "$stage/etc/dbus-1/system.d/com.pgs.Settings1.conf"
test -s "$stage/etc/pgs/defaults.json"
test -s "$stage/etc/pgs/hardware.json"
test -x "$bundles/menu/pgs_menu"
test ! -L "$apps"

backup=
archive() {
    if [ -z "$backup" ]; then backup=$(mktemp -d "$work/legacy.XXXXXXXX"); fi
    mv "$1" "$backup/$2"
}

# Preflight all bundles before modifying a previously usable image tree.
for bundle in "$bundles"/*; do
    id=${bundle##*/}
    test -s "$bundle/info.json"
    test -x "$bundle/pgs_$id"
    test -L "$stage/usr/share/dbus-1/services/com.pgsapp.$id.service"
    test ! -L "$apps/$id"
done

for bundle in "$bundles"/*; do
    id=${bundle##*/}
    mkdir -p "$apps/$id"
    rsync -a --delete "$bundle/" "$apps/$id/"
    legacy="$target/usr/share/pgs/apps/$id"
    if [ "$id" = menu ]; then legacy="$target/usr/share/pgs/menu"; fi
    if [ -f "$legacy/info.json" ]; then archive "$legacy" "$id"; fi
    if [ -f "$target/usr/bin/pgs_$id" ]; then archive "$target/usr/bin/pgs_$id" "pgs_$id"; fi
done

# On the first upgrade only, recognize old SDK bundles by the source ID,
# executable and canonical D-Bus link. Never prune unrelated registrations.
for old in "$apps"/*; do
    id=${old##*/}
    [ ! -d "$bundles/$id" ] || continue
    [ -d "$old" ] && [ ! -L "$old" ] || continue
    service=com.pgsapp.$id.service
    link=$target/usr/share/dbus-1/services/$service
    expected=../../../lib/pgs/apps/$id/$service
    if [ -f "$registry" ]; then
        grep -Fxq -- "$id" "$registry" || continue
    else
        [ -f "$work/apps/$id/base/info.json" ] && [ -x "$old/pgs_$id" ] &&
            [ ! -e "$old/.pgs-origin.json" ] && [ "$(readlink "$link")" = "$expected" ] || continue
    fi
    archive "$old" "disabled-$id"
    if [ "$(readlink "$link" || :)" = "$expected" ]; then rm -f "$link"; fi
done

rsync -a --exclude /usr/lib/pgs/apps/ "$stage/" "$target/"
# Old Python modules must not survive a rename in the package manager.
rsync -a --delete "$stage/usr/lib/pgs/tools/pgs_pkg/" "$target/usr/lib/pgs/tools/pgs_pkg/"
# Retain all versioned core slots. Migrate only unreferenced legacy flat libraries.
for old in "$target"/usr/lib/libpgs_core_*.so; do
    [ -f "$old" ] || continue
    needed=$("$readelf" -d "$apps"/*/pgs_*) || continue
    if printf '%s\n' "$needed" | grep -Fq "[${old##*/}]"; then continue; fi
    archive "$old" "${old##*/}"
done

for bundle in "$bundles"/*; do echo "${bundle##*/}"; done > "$registry.new"
mv "$registry.new" "$registry"
