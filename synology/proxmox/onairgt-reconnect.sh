#!/bin/sh
# Run OnAir GT USB physical-like reconnect and Synology DSM Container Manager startup.
# Reads defaults from /etc/default/onairgt-proxmox (or ONAIRGT_PROXMOX_CONF).
# Default mode when invoked directly without --ensure/--recover is --recover.
set -eu

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
CONF=${ONAIRGT_PROXMOX_CONF:-/etc/default/onairgt-proxmox}

VMID=100
USB_SLOT=auto
CONTAINERS=""
RESET_MODE=auto
POWER_CYCLE_HUB=""
POWER_CYCLE_PORT=""
WAIT_QGA=180
WAIT_DOCKER=120
RECOVER_SCRIPT=""
DSM_CONTAINER_SCRIPT=/usr/local/onairgt/onairgt-dsm-container.sh

if [ -r "$CONF" ]; then
	# shellcheck disable=SC1090
	. "$CONF"
fi

if [ -n "$RECOVER_SCRIPT" ] && [ -r "$RECOVER_SCRIPT" ]; then
	RECOVER_PY=$RECOVER_SCRIPT
elif [ -r "$SCRIPT_DIR/onairgt-recover.py" ]; then
	RECOVER_PY="$SCRIPT_DIR/onairgt-recover.py"
else
	RECOVER_PY=/usr/local/sbin/onairgt-recover.py
fi

[ -r "$RECOVER_PY" ] || { echo "ERROR: cannot find onairgt-recover.py at $RECOVER_PY" >&2; exit 1; }

has_mode=0
has_vmid=0
has_slot=0
has_reset_mode=0
has_power_cycle=0
has_wait_qga=0
has_wait_docker=0
has_dsm_cscript=0
has_container=0

prev=""
for arg in "$@"; do
	if [ -n "$prev" ]; then
		case "$prev" in
		--vmid) has_vmid=1 ;;
		--slot) has_slot=1 ;;
		--reset-mode) has_reset_mode=1 ;;
		--power-cycle)
			if [ "$has_power_cycle" = 0 ]; then
				has_power_cycle=1
				continue
			fi
			;;
		--wait-qga) has_wait_qga=1 ;;
		--wait-docker) has_wait_docker=1 ;;
		--dsm-container-script) has_dsm_cscript=1 ;;
		--container) has_container=1 ;;
		esac
		prev=""
		continue
	fi
	case "$arg" in
	--recover|--ensure) has_mode=1 ;;
	--no-container|--container=*) has_container=1 ;;
	--vmid=*) has_vmid=1 ;;
	--slot=*) has_slot=1 ;;
	--reset-mode=*) has_reset_mode=1 ;;
	--wait-qga=*) has_wait_qga=1 ;;
	--wait-docker=*) has_wait_docker=1 ;;
	--dsm-container-script=*) has_dsm_cscript=1 ;;
	--vmid|--slot|--reset-mode|--power-cycle|--wait-qga|--wait-docker|--dsm-container-script|--container)
		prev=$arg
		;;
	esac
done

set -- "$@"
if [ "$has_vmid" = 0 ]; then
	set -- --vmid "$VMID" "$@"
fi
if [ "$has_slot" = 0 ]; then
	set -- --slot "$USB_SLOT" "$@"
fi
if [ "$has_reset_mode" = 0 ] && [ -n "$RESET_MODE" ]; then
	set -- --reset-mode "$RESET_MODE" "$@"
fi
if [ "$has_power_cycle" = 0 ] && [ -n "$POWER_CYCLE_HUB" ] && [ -n "$POWER_CYCLE_PORT" ]; then
	set -- --power-cycle "$POWER_CYCLE_HUB" "$POWER_CYCLE_PORT" "$@"
fi
if [ "$has_wait_qga" = 0 ]; then
	set -- --wait-qga "$WAIT_QGA" "$@"
fi
if [ "$has_wait_docker" = 0 ]; then
	set -- --wait-docker "$WAIT_DOCKER" "$@"
fi
if [ "$has_dsm_cscript" = 0 ] && [ -n "$DSM_CONTAINER_SCRIPT" ]; then
	set -- --dsm-container-script "$DSM_CONTAINER_SCRIPT" "$@"
fi
if [ "$has_container" = 0 ] && [ -n "$CONTAINERS" ]; then
	for c in $(printf '%s' "$CONTAINERS" | tr ',' ' '); do
		[ -n "$c" ] && set -- --container "$c" "$@"
	done
fi
if [ "$has_mode" = 0 ]; then
	set -- --recover "$@"
fi

PYTHON_BIN=${ONAIRGT_PYTHON:-python3}
exec "$PYTHON_BIN" "$RECOVER_PY" "$@"
