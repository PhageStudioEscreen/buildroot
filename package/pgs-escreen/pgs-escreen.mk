################################################################################
#
# pgs-escreen
#
# The project is built with CMake (see escreen/CMakeLists.txt). This package
# drives that build through the project's thin Makefile wrapper, which simply
# forwards the compiler, staging directory and install prefix to CMake.
#
################################################################################

PGS_ESCREEN_VERSION := 1.0.0
PGS_ESCREEN_SITE_METHOD := local
PGS_ESCREEN_SITE = $(CURDIR)/../../escreen
PGS_ESCREEN_INSTALL_TARGET := YES
PGS_ESCREEN_DEPENDENCIES += host-cmake libdrm libpng libinput libxkbcommon \
	libglib2 cjson ffmpeg dbus jpeg python3 openssl ca-certificates

# Buildroot's local-site rsync does NOT honour the project's .gitignore, so
# any build tree left behind in the escreen source directory (e.g. a manual
# `make` / `pgs` build in the workspace) would be synced into the package
# build dir and pollute CMake's cache (stale source paths, refs to deleted
# files like the removed img_bg.c -> build error). Exclude the known build
# output directories from the rsync.
PGS_ESCREEN_SOURCE_EXCLUDES = \
	--exclude build --exclude build-sim --exclude build-asan --exclude .sim-run \
	--exclude .git --exclude __pycache__ --exclude .venv --exclude .aws \
	--exclude .codex --exclude .agents --exclude '.env*' --exclude '*.key'
PGS_ESCREEN_OVERRIDE_SRCDIR_RSYNC_EXCLUSIONS = \
	$(PGS_ESCREEN_SOURCE_EXCLUDES) --exclude /apps --exclude /dist

# The generic local-source sync only adds files. Mirror the app inputs so
# deleted controllers and obsolete packaged defaults cannot reappear on rebuild.
define PGS_ESCREEN_SYNC_APPS
	rsync -a --delete $(PGS_ESCREEN_SOURCE_EXCLUDES) \
		"$(SRCDIR)/apps/" "$(@D)/apps/"
endef
PGS_ESCREEN_POST_RSYNC_HOOKS += PGS_ESCREEN_SYNC_APPS

# Arguments forwarded to the escreen Makefile wrapper (and thence to CMake).
PGS_ESCREEN_MAKE_ARGS = \
	CMAKE="$(HOST_DIR)/bin/cmake" \
	CC="$(TARGET_CC)" \
	STAGING_DIR="$(STAGING_DIR)" \
	PGS_BUILD_SETTINGSD=ON \
	PREFIX="/usr"

define PGS_ESCREEN_BUILD_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) $(PGS_ESCREEN_MAKE_ARGS)
endef

define PGS_ESCREEN_CLEAN_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) clean $(PGS_ESCREEN_MAKE_ARGS)
endef

# Replace only the selected bundles in Buildroot's generated target, not
# /usr/lib as a whole. Never prune versioned core slots: another installed
# application can still depend on one not present in this incremental build.
define PGS_ESCREEN_INSTALL_TARGET_CMDS
	set -e; \
	stage=$$(mktemp -d "$(@D)/image.XXXXXXXX"); \
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) install $(PGS_ESCREEN_MAKE_ARGS) DESTDIR="$$stage"; \
	test -x "$$stage/usr/sbin/pgs-settingsd"; \
	test -x "$$stage/etc/init.d/S31pgs-settingsd"; \
	test -s "$$stage/etc/dbus-1/system.d/com.pgs.Settings1.conf"; \
	test -s "$$stage/etc/pgs/defaults.json" && test -s "$$stage/etc/pgs/hardware.json" || exit 1; \
	backup=; \
	for bundle in "$$stage"/usr/lib/pgs/apps/*; do \
		test -s "$$bundle/info.json"; \
		id=$${bundle##*/}; \
		dst="$(TARGET_DIR)/usr/lib/pgs/apps/$$id"; \
		test ! -L "$$dst"; \
		mkdir -p "$$dst"; \
		rsync -a --delete "$$bundle/" "$$dst/"; \
		legacy="$(TARGET_DIR)/usr/share/pgs/apps/$$id"; \
		if [ "$$id" = menu ]; then legacy="$(TARGET_DIR)/usr/share/pgs/menu"; fi; \
		oldbin="$(TARGET_DIR)/usr/bin/pgs_$$id"; \
		if [ -f "$$legacy/info.json" ] || [ -f "$$oldbin" ]; then \
			if [ -z "$$backup" ]; then backup=$$(mktemp -d "$(@D)/legacy.XXXXXXXX"); fi; \
			if [ -f "$$legacy/info.json" ]; then mv "$$legacy" "$$backup/$$id"; fi; \
			if [ -f "$$oldbin" ]; then mv "$$oldbin" "$$backup/"; fi; \
		fi; \
	done; \
	rsync -a --exclude /usr/lib/pgs/apps/ "$$stage/" "$(TARGET_DIR)/"; \
	for old in "$(TARGET_DIR)"/usr/lib/libpgs_core_*.so; do \
		[ -f "$$old" ] || continue; \
		needed=$$($(TARGET_READELF) -d "$(TARGET_DIR)"/usr/lib/pgs/apps/*/pgs_*) || continue; \
		if printf '%s\n' "$$needed" | grep -Fq "[$${old##*/}]"; then continue; fi; \
		if [ -z "$$backup" ]; then backup=$$(mktemp -d "$(@D)/legacy.XXXXXXXX"); fi; \
		mv "$$old" "$$backup/"; \
	done; \
	rm -rf "$$stage"
endef

define PGS_ESCREEN_INSTALL_INIT_SYSV
	$(INSTALL) -m 0755 -D package/pgs-escreen/S32escreen \
		$(TARGET_DIR)/etc/init.d/S32escreen
endef

$(eval $(generic-package))
