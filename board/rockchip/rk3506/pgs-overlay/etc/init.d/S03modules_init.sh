#!/bin/sh
#
# Modules init
#


# modprobe takes module names, not file names: basename must strip the .ko suffix
start() {
	find /lib/modules/$(uname -r)/kernel/ -name "*.ko" | xargs -I {} sh -c 'modprobe $(basename {} .ko)'
}

stop() {
	find /lib/modules/$(uname -r)/kernel/ -name "*.ko" | xargs -I {} sh -c 'modprobe -r $(basename {} .ko)'
}

case "$1" in
	start)
		start
		;;
	#stop)
	#	stop
	#	;;
	*)
		echo "Usage: $0 {start|stop|restart}"
		exit 1
esac

exit $?
