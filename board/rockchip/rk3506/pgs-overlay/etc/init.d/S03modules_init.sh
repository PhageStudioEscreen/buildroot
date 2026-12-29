#!/bin/sh
# rcS sources .sh files. Only board inputs and the USB PHY are on the
# critical path. eudev coldplug loads devices by modalias and modprobe
# resolves dependencies; don't initialize every optional/self-test module.
case "$1" in
    start)
        for module in uart-hid-of phy-rockchip-inno-usb2 dwc2; do
            modprobe "$module" || echo "Early module unavailable: $module" >&2
        done
        ;;
    stop) : ;;
    *) echo "Usage: $0 {start|stop}" >&2; exit 1 ;;
esac
