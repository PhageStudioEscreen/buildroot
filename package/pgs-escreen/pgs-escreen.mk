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
PGS_ESCREEN_SITE = $(TOPDIR)/../../escreen
PGS_ESCREEN_INSTALL_TARGET := YES
PGS_ESCREEN_DEPENDENCIES += host-cmake libdrm libpng libinput libxkbcommon \
	libglib2 cjson ffmpeg dbus jpeg alsa-lib freetype python3 openssl ca-certificates

# The generic local rsync uses -u, which skips files restored with an older
# timestamp, and leaves deleted sources behind. Mirror only build inputs here;
# the final /* exclusion also protects Buildroot stamps and the CMake cache.
PGS_ESCREEN_OVERRIDE_SRCDIR_RSYNC_EXCLUSIONS = --exclude='/*'

define PGS_ESCREEN_SYNC_SOURCE
	rsync -rlpc --delete --chmod=u=rwX,go=rX \
		--exclude=.git --exclude=__pycache__ --exclude=node_modules \
		--exclude=.venv --exclude=.aws --exclude=.codex --exclude=.agents \
		--exclude='.env*' --exclude='*.key' --exclude=build --exclude='build-*' \
		--include=/Makefile --include=/CMakeLists.txt --include=/preinstall.json --include=/release.json \
		--include=/lv_conf.h --include=/cmake/ --include=/apps/ --include=/lvgl/ \
		--include=/modules/ --include=/services/ --include=/utils/ --include=/xkb/ \
		--include=/tools/ --include=/tools/pgs-pkg --include=/tools/pgs_pkg/ \
		--include=/tools/developer_registry.py --include=/tools/ci/ \
		--include=/tools/ci/release_manifest.py --exclude='/tools/ci/*' \
		--include=/developers/ --include=/developers/registry.json --exclude='/developers/*' \
		--exclude='/tools/*' --exclude='/*' "$(SRCDIR)/" "$(@D)/"
endef
PGS_ESCREEN_POST_RSYNC_HOOKS += PGS_ESCREEN_SYNC_SOURCE

# Arguments forwarded to the escreen Makefile wrapper (and thence to CMake).
PGS_ESCREEN_MAKE_ARGS = \
	CMAKE="$(HOST_DIR)/bin/cmake" \
	CC="$(TARGET_CC)" \
	STAGING_DIR="$(STAGING_DIR)" \
	PGS_BUILD_SETTINGSD=ON PGS_PREINSTALL=ON PGS_APPS= \
	PREFIX="/usr"

define PGS_ESCREEN_BUILD_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) build $(PGS_ESCREEN_MAKE_ARGS)
endef

define PGS_ESCREEN_CLEAN_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) clean $(PGS_ESCREEN_MAKE_ARGS)
endef

# Use a fresh staging tree even on incremental builds. Never run the
# install command against a device or copy anything from its userdata.
define PGS_ESCREEN_INSTALL_TARGET_CMDS
	set -e; \
	stage=$$(mktemp -d "$(@D)/image.XXXXXXXX"); \
	trap 'rm -rf "$$stage"' EXIT; \
	$(TARGET_MAKE_ENV) DESTDIR="$$stage" $(HOST_DIR)/bin/cmake --install "$(@D)/build"; \
	$(SHELL) $(PGS_ESCREEN_PKGDIR)/install-image.sh "$$stage" "$(TARGET_DIR)" \
		"$(@D)" "$(TARGET_READELF)"
endef

# Buildroot compiles these with the target Python version at target-finalize.
# The startup hook only enables urllib SOCKS5 for opted-in desktop sessions.
define PGS_ESCREEN_INSTALL_PROXY
	$(INSTALL) -D -m 0644 $(@D)/services/settingsd/proxy/pgs_proxy.py \
		$(TARGET_DIR)/usr/lib/python$(PYTHON3_VERSION_MAJOR)/site-packages/pgs_proxy.py
	$(INSTALL) -D -m 0644 $(@D)/services/settingsd/proxy/pgs_proxy.pth \
		$(TARGET_DIR)/usr/lib/python$(PYTHON3_VERSION_MAJOR)/site-packages/pgs_proxy.pth
endef
PGS_ESCREEN_POST_INSTALL_TARGET_HOOKS += PGS_ESCREEN_INSTALL_PROXY

define PGS_ESCREEN_INSTALL_INIT_SYSV
	$(INSTALL) -m 0755 -D package/pgs-escreen/S32escreen \
		$(TARGET_DIR)/etc/init.d/S32escreen
endef

$(eval $(generic-package))

# A local checkout changes independently of Buildroot's package version.
# Recheck the working tree on every image build, letting CMake reuse objects.
# pkg-generic normally makes the rsync stamp an order-only prerequisite.
.PHONY: pgs-escreen-refresh
$(PGS_ESCREEN_TARGET_RSYNC): pgs-escreen-refresh
$(PGS_ESCREEN_TARGET_CONFIGURE): $(PGS_ESCREEN_TARGET_RSYNC)
