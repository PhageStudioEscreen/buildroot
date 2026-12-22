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
	libglib2 cjson ffmpeg dbus jpeg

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

define PGS_ESCREEN_INSTALL_TARGET_CMDS
	set -e; \
	stage=$$(mktemp -d "$(@D)/image.XXXXXXXX"); \
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) install $(PGS_ESCREEN_MAKE_ARGS) DESTDIR="$$stage"; \
	test -x "$$stage/usr/sbin/pgs-settingsd"; \
	test -x "$$stage/etc/init.d/S31pgs-settingsd"; \
	test -s "$$stage/etc/dbus-1/system.d/com.pgs.Settings1.conf"; \
	test -s "$$stage/etc/pgs/defaults.json" && test -s "$$stage/etc/pgs/hardware.json" || exit 1; \
	rsync -a "$$stage/" "$(TARGET_DIR)/"; \
	rm -rf "$$stage"
endef

define PGS_ESCREEN_INSTALL_INIT_SYSV
	$(INSTALL) -m 0755 -D package/pgs-escreen/S32escreen \
		$(TARGET_DIR)/etc/init.d/S32escreen
endef

$(eval $(generic-package))
