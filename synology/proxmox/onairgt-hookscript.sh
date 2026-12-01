#!/bin/sh
# Proxmox VE VM hookscript for OnAir GT USB recovery and DSM Container startup.
# Install to /var/lib/vz/snippets/onairgt-hookscript.sh and attach via:
#   qm set <VMID> --hookscript local:snippets/onairgt-hookscript.sh
set -eu

VMID=${1:-}
PHASE=${2:-}

[ -n "$VMID" ] && [ -n "$PHASE" ] || exit 0
[ "$PHASE" = "post-start" ] || exit 0

PATH=${PATH:+$PATH:}/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
CONF=${ONAIRGT_PROXMOX_CONF:-/etc/default/onairgt-proxmox}

HOOK_MODE=ensure
RECONNECT_SCRIPT=""
if [ -r "$CONF" ]; then
	# shellcheck disable=SC1090
	. "$CONF"
fi

case "$HOOK_MODE" in
ensure|recover) ;;
*) HOOK_MODE=ensure ;;
esac

if [ -n "$RECONNECT_SCRIPT" ] && [ -x "$RECONNECT_SCRIPT" ]; then
	RECONNECT=$RECONNECT_SCRIPT
elif [ -x /usr/local/sbin/onairgt-reconnect.sh ]; then
	RECONNECT=/usr/local/sbin/onairgt-reconnect.sh
elif [ -x "$SCRIPT_DIR/onairgt-reconnect.sh" ]; then
	RECONNECT="$SCRIPT_DIR/onairgt-reconnect.sh"
else
	logger -t onairgt-hookscript "ERROR: onairgt-reconnect.sh not found for VM $VMID" 2>/dev/null || true
	exit 0
fi

if command -v systemd-run >/dev/null 2>&1; then
	unit="onairgt-boot-${VMID}"
	systemctl reset-failed "${unit}.service" >/dev/null 2>&1 || true
	systemd-run --no-block --collect --unit="$unit" \
		--description="OnAir GT USB recovery for VM ${VMID}" \
		"$RECONNECT" --vmid "$VMID" "--${HOOK_MODE}" >/dev/null 2>&1 || true
	logger -t onairgt-hookscript "scheduled $unit ($HOOK_MODE) for VM $VMID" 2>/dev/null || true
else
	nohup "$RECONNECT" --vmid "$VMID" "--${HOOK_MODE}" </dev/null >>"/var/log/onairgt-hook-${VMID}.log" 2>&1 &
	logger -t onairgt-hookscript "spawned background recovery ($HOOK_MODE) for VM $VMID" 2>/dev/null || true
fi

exit 0
