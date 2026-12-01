#!/bin/sh
# OnAir GT DVB driver + Synology Container Manager helper (POSIX /bin/sh).
#
# usage: onairgt-dsm-container.sh start|stop|restart|status|check|list [container...]
#
# Ensures the OnAir GT DVB driver and /dev/dvb nodes are ready, waits for
# Docker / Container Manager, detects containers mounting /dev/dvb (or uses
# explicit names / DVB_CONTAINERS in onairgt.conf), and starts or restarts them
# if /dev/dvb/adapterN/frontend0 is missing or stale inside the container.
PATH=${PATH:+$PATH:}/usr/local/bin:/usr/syno/bin:/usr/syno/sbin:/sbin:/usr/sbin:/bin:/usr/bin
DIR=$(cd "$(dirname "$0")" && pwd)
LOADER=${ONAIRGT_LOADER:-"$DIR/onairgt-dsm.sh"}
TAG=onairgt-dsm-container

DVB_CONTAINERS=""
DVB_WAIT_SEC=30
DOCKER_WAIT_SEC=120
# shellcheck disable=SC1091
[ -f "$DIR/onairgt.conf" ] && . "$DIR/onairgt.conf"

# Allow environment overrides (used by Proxmox QGA / automation)
[ -n "${ONAIRGT_DVB_CONTAINERS:-}" ] && DVB_CONTAINERS=$ONAIRGT_DVB_CONTAINERS
[ -n "${ONAIRGT_DVB_WAIT_SEC:-}" ] && DVB_WAIT_SEC=$ONAIRGT_DVB_WAIT_SEC
[ -n "${ONAIRGT_DOCKER_WAIT_SEC:-}" ] && DOCKER_WAIT_SEC=$ONAIRGT_DOCKER_WAIT_SEC

LOCK_HELD=""

say() { echo "$TAG: $*"; logger -t "$TAG" "$*" 2>/dev/null || true; }
warn() { echo "$TAG: WARNING: $*" >&2; logger -t "$TAG" "WARNING: $*" 2>/dev/null || true; }
die() { echo "$TAG: ERROR: $*" >&2; logger -t "$TAG" "ERROR: $*" 2>/dev/null || true; exit 1; }

release_lock() {
	if [ -n "$LOCK_HELD" ] && [ -d "$LOCK_HELD" ]; then
		rm -f "$LOCK_HELD/pid" 2>/dev/null || true
		rmdir "$LOCK_HELD" 2>/dev/null || true
	fi
	LOCK_HELD=""
}

acquire_lock() {
	base="/run"
	[ -d "$base" ] && [ -w "$base" ] || base="/tmp"
	lockdir="$base/onairgt-dsm-container.lock"
	waited=0
	while ! mkdir "$lockdir" 2>/dev/null; do
		if [ -r "$lockdir/pid" ]; then
			pid=$(cat "$lockdir/pid" 2>/dev/null || true)
			if [ -n "$pid" ] && ! kill -0 "$pid" 2>/dev/null; then
				warn "removing stale lock held by dead PID $pid"
				rm -f "$lockdir/pid" 2>/dev/null || true
				rmdir "$lockdir" 2>/dev/null || true
				continue
			fi
		fi
		[ "$waited" -ge 30 ] && die "timed out waiting for lock $lockdir"
		sleep 1
		waited=$((waited + 1))
	done
	printf '%s\n' "$$" > "$lockdir/pid"
	LOCK_HELD=$lockdir
	trap 'release_lock' EXIT INT TERM HUP
}

docker_available() {
	command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1
}

wait_docker() {
	command -v docker >/dev/null 2>&1 || return 1
	i=0
	while [ "$i" -lt "$DOCKER_WAIT_SEC" ]; do
		if docker info >/dev/null 2>&1; then
			return 0
		fi
		sleep 1
		i=$((i + 1))
	done
	docker info >/dev/null 2>&1
}

# Print container names one per line.
discover_containers() {
	if [ $# -gt 0 ]; then
		for c in "$@"; do
			[ -n "$c" ] && printf '%s\n' "$c"
		done
		return 0
	fi
	if [ -n "$DVB_CONTAINERS" ]; then
		for c in $(printf '%s' "$DVB_CONTAINERS" | tr ',' ' '); do
			[ -n "$c" ] && printf '%s\n' "$c"
		done
		return 0
	fi
	docker_available || return 0
	for cid in $(docker ps -aq 2>/dev/null); do
		info=$(docker inspect --format '{{.Name}}|{{range .HostConfig.Devices}}{{.PathOnHost}} {{.PathInContainer}} {{end}}|{{range .HostConfig.Binds}}{{.}} {{end}}|{{range .Mounts}}{{.Source}} {{.Destination}} {{end}}' "$cid" 2>/dev/null) || continue
		case "$info" in
		*"/dev/dvb"*)
			name=${info%%|*}
			name=${name#/}
			[ -n "$name" ] && printf '%s\n' "$name"
			;;
		esac
	done
}

# Compare host vs container major:minor when stat -Lc is supported on both sides.
majmin_matches() {
	c=$1
	fe=$2
	host_mm=$(stat -Lc '%t:%T' "$fe" 2>/dev/null || true)
	[ -n "$host_mm" ] || return 0
	cont_mm=$(docker exec "$c" sh -c 'stat -Lc "%t:%T" "$1" 2>/dev/null || true' _ "$fe" 2>/dev/null || true)
	[ -n "$cont_mm" ] || return 0
	[ "$host_mm" = "$cont_mm" ]
}

container_has_live_fe() {
	c=$1
	fe=$2
	[ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null || true)" = "true" ] || return 1
	docker exec "$c" sh -c 'test -c "$1"' _ "$fe" >/dev/null 2>&1 || return 1
	majmin_matches "$c" "$fe"
}

wait_dvb_ready() {
	if ! "$LOADER" ready >/dev/null 2>&1; then
		"$LOADER" start || return 1
	fi
	i=0
	while [ "$i" -lt "$DVB_WAIT_SEC" ]; do
		if "$LOADER" ready >/dev/null 2>&1; then
			fe=$("$LOADER" frontend 2>/dev/null || true)
			if [ -n "$fe" ] && [ -c "$fe" ]; then
				printf '%s\n' "$fe"
				return 0
			fi
		fi
		sleep 1
		i=$((i + 1))
	done
	return 1
}

cmd_start() {
	[ "$(id -u)" = 0 ] || die "run as root"
	acquire_lock
	fe=$(wait_dvb_ready) || die "OnAir GT DVB frontend not ready after ${DVB_WAIT_SEC}s"
	say "DVB frontend ready at $fe"

	explicit=0
	[ $# -gt 0 ] || [ -n "$DVB_CONTAINERS" ] && explicit=1

	if ! wait_docker; then
		if [ "$explicit" = 1 ]; then
			die "Docker / Container Manager not ready after ${DOCKER_WAIT_SEC}s"
		fi
		warn "Docker / Container Manager not available; skipping container start"
		return 0
	fi

	targets=$(discover_containers "$@")
	if [ -z "$targets" ]; then
		warn "no Container Manager container mounts /dev/dvb; set DVB_CONTAINERS if using privileged mode"
		return 0
	fi

	old_ifs=$IFS
	IFS='
'
	for c in $targets; do
		IFS=$old_ifs
		[ -n "$c" ] || continue
		if ! docker inspect "$c" >/dev/null 2>&1; then
			die "container '$c' does not exist"
		fi
		running=$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null || true)
		if [ "$running" = "true" ]; then
			if container_has_live_fe "$c" "$fe"; then
				say "container '$c' already running with live $fe"
				continue
			fi
			say "container '$c' running without live $fe; restarting"
			docker restart -t 20 "$c" >/dev/null || die "failed to restart container '$c'"
		else
			say "starting container '$c'"
			docker start "$c" >/dev/null || die "failed to start container '$c'"
		fi

		ok=0
		i=0
		while [ "$i" -lt 15 ]; do
			if container_has_live_fe "$c" "$fe"; then
				ok=1
				break
			fi
			sleep 1
			i=$((i + 1))
		done
		[ "$ok" = 1 ] || die "container '$c' started but $fe is missing or stale inside it"
		say "verified $fe inside container '$c'"
	done
	IFS=$old_ifs
}

cmd_stop() {
	[ "$(id -u)" = 0 ] || die "run as root"
	acquire_lock
	if docker_available; then
		targets=$(discover_containers "$@")
		old_ifs=$IFS
		IFS='
'
		for c in $targets; do
			IFS=$old_ifs
			[ -n "$c" ] || continue
			running=$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null || true)
			if [ "$running" = "true" ]; then
				say "stopping container '$c'"
				docker stop -t 20 "$c" >/dev/null || die "failed to stop container '$c'"
			fi
		done
		IFS=$old_ifs
	fi
	"$LOADER" stop || die "failed to unload OnAir GT kernel modules"
	[ ! -d /sys/module/dvb_usb_onairgt ] || die "dvb_usb_onairgt still loaded"
}

cmd_restart() {
	cmd_stop "$@"
	cmd_start "$@"
}

cmd_check() {
	"$LOADER" ready >/dev/null 2>&1 || return 1
	fe=$("$LOADER" frontend 2>/dev/null || true)
	[ -n "$fe" ] && [ -c "$fe" ] || return 1
	explicit=0
	[ $# -gt 0 ] || [ -n "$DVB_CONTAINERS" ] && explicit=1
	if ! docker_available; then
		[ "$explicit" = 0 ] && return 0
		return 1
	fi
	targets=$(discover_containers "$@")
	[ -n "$targets" ] || return 0
	old_ifs=$IFS
	IFS='
'
	for c in $targets; do
		IFS=$old_ifs
		[ -n "$c" ] || continue
		container_has_live_fe "$c" "$fe" || return 1
	done
	IFS=$old_ifs
	return 0
}

cmd_list() {
	discover_containers "$@"
}

cmd_status() {
	"$LOADER" status || true
	fe=$("$LOADER" frontend 2>/dev/null || true)
	echo "frontend: ${fe:-none}"
	if ! docker_available; then
		echo "docker: unavailable"
		return 0
	fi
	targets=$(discover_containers "$@")
	if [ -z "$targets" ]; then
		echo "containers: none detected"
		return 0
	fi
	old_ifs=$IFS
	IFS='
'
	for c in $targets; do
		IFS=$old_ifs
		[ -n "$c" ] || continue
		running=$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null || echo "missing")
		live="no"
		if [ -n "$fe" ] && container_has_live_fe "$c" "$fe"; then
			live="yes"
		fi
		echo "  container $c: running=$running dvb_live=$live"
	done
	IFS=$old_ifs
}

ACTION=${1:-}
[ -n "$ACTION" ] || { echo "usage: $0 start|stop|restart|status|check|list [container...]" >&2; exit 1; }
shift

case "$ACTION" in
start)   cmd_start "$@" ;;
stop)    cmd_stop "$@" ;;
restart) cmd_restart "$@" ;;
status)  cmd_status "$@" ;;
check)   cmd_check "$@" ;;
list)    cmd_list "$@" ;;
*)       echo "usage: $0 start|stop|restart|status|check|list [container...]" >&2; exit 1 ;;
esac
