################################################################################
#
# pgs-escreen
#
################################################################################

PGS_ESCREEN_VERSION := 1.0.0
PGS_ESCREEN_SITE_METHOD := local
PGS_ESCREEN_SITE = $(CURDIR)/../../escreen
PGS_ESCREEN_INSTALL_TARGET := YES
PGS_ESCREEN_DEPENDENCIES += libdrm libpng libinput libxkbcommon cjson ffmpeg dbus jpeg

define PGS_ESCREEN_BUILD_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) CC=$(TARGET_CC) CXX=$(TARGET_CXX) -C $(@D)
endef

define PGS_ESCREEN_CLEAN_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) clean
endef

define PGS_ESCREEN_INSTALL_TARGET_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) install
endef

define PGS_ESCREEN_UNINSTALL_TARGET_CMDS
	$(TARGET_MAKE_ENV) $(MAKE) -C $(@D) uninstall
endef

define PGS_ESCREEN_INSTALL_INIT_SYSV
	$(INSTALL) -m 0755 -D package/pgs-escreen/S32escreen \
		$(TARGET_DIR)/etc/init.d/S32escreen
endef

$(eval $(generic-package))
