#!/bin/sh
# rfkill numbering is not stable across probes. Never unblock unrelated radios.
case "$1" in
    start|restart)
        for radio in /sys/class/rfkill/rfkill*; do
            [ -r "$radio/type" ] || continue
            read -r type < "$radio/type" || continue
            case "$type" in
                bluetooth|wlan) echo 1 > "$radio/state" || echo "Cannot unblock $type" >&2 ;;
            esac
        done
        ;;
    stop) : ;;
    *) echo "Usage: $0 {start|stop|restart}" >&2; exit 1 ;;
esac
