#!/usr/bin/env python3
"""Recover OnAir GT USB passthrough to a running DSM VM (run on PVE host)."""
import argparse
import fcntl
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time

USB = pathlib.Path("/sys/bus/usb/devices")
RUN_DIR = pathlib.Path("/run")
LOADER = "/usr/local/onairgt/onairgt-dsm.sh"
DEFAULT_CONTAINER_SCRIPT = "/usr/local/onairgt/onairgt-dsm-container.sh"
PATH_PREFIX = "PATH=/usr/local/bin:/usr/syno/bin:/usr/syno/sbin:/usr/bin:/usr/sbin:/bin:/sbin; "
VID_PID = ("11ba", "1101")
VID_PID_STR = "11ba:1101"
SLOT_RE = re.compile(r"^usb(?:[0-9]|1[0-3])$")
CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class RecoveryError(RuntimeError):
    pass


def run(*args, timeout=90, check=True):
    return subprocess.run(
        args,
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
    )


def run_out(*args, timeout=90):
    return run(*args, timeout=timeout, check=True).stdout.strip()


def log(message):
    print(message, flush=True)


def guest(vmid, *args, allow_not_ready=False, timeout=70):
    raw = run_out("qm", "guest", "exec", str(vmid), "--timeout", str(timeout), "--", *args,
                  timeout=timeout + 20)
    result = json.loads(raw)
    if result.get("err-data"):
        print(result["err-data"], file=sys.stderr)
    if result.get("exited") != 1 or "exitcode" not in result:
        raise RecoveryError("guest command did not finish; do not retry while it may be running")
    code = result["exitcode"]
    if allow_not_ready and code != 0:
        return None
    if code != 0:
        raise RecoveryError(f"guest command failed ({code}): {args!r}")
    return result.get("out-data", "").strip()


def shell(vmid, script, *args, **kwargs):
    return guest(vmid, "/bin/sh", "-c", PATH_PREFIX + script, "sh", *args, **kwargs)


def wait_for_qga(vmid, timeout_sec):
    deadline = time.monotonic() + max(0, timeout_sec)
    while True:
        status = run_out("qm", "status", str(vmid))
        if status != "status: running":
            raise RecoveryError(f"VM {vmid} is not running ({status})")
        ping = run("qm", "agent", str(vmid), "ping", timeout=15, check=False)
        if ping.returncode == 0:
            return
        if time.monotonic() >= deadline:
            raise RecoveryError(f"QEMU Guest Agent did not respond within {timeout_sec}s")
        time.sleep(3)


def qm_config_lines(vmid, current=False):
    args = ["qm", "config", str(vmid)]
    if current:
        args += ["--current", "1"]
    return run_out(*args).splitlines()


def slot_config(vmid, slot, current=False):
    prefix = slot + ": "
    return next((line.split(": ", 1)[1] for line in qm_config_lines(vmid, current=current)
                 if line.startswith(prefix)), "")


def find_usb():
    hits = []
    for dev in USB.iterdir():
        try:
            if tuple((dev / attr).read_text().strip()
                     for attr in ("idVendor", "idProduct")) == VID_PID:
                hits.append(dev)
        except (FileNotFoundError, NotADirectoryError, OSError):
            continue
    if len(hits) != 1:
        raise RecoveryError(f"expected exactly one {VID_PID_STR} on this host (found {len(hits)})")
    return hits[0]


def lookup_usb_mapping(mapping_id):
    if not shutil.which("pvesh"):
        return None
    try:
        raw = run_out("pvesh", "get", f"/cluster/mapping/usb/{mapping_id}",
                      "--output-format", "json", timeout=15)
        data = json.loads(raw)
    except (subprocess.SubprocessError, ValueError):
        return None
    if isinstance(data, dict) and "data" in data:
        data = data["data"]
    return data


def _mapping_matches(data, location):
    if isinstance(data, dict):
        entries = data.get("map", [])
    elif isinstance(data, list):
        entries = data
    else:
        return False
    for entry in entries:
        if isinstance(entry, str):
            parts = dict(p.split("=", 1) for p in entry.split(",") if "=" in p)
            if parts.get("id", "").lower() == VID_PID_STR or parts.get("path") == location:
                return True
        elif isinstance(entry, dict):
            if str(entry.get("id", "")).lower() == VID_PID_STR or entry.get("path") == location:
                return True
    return False


def slot_matches_device(value, location):
    if not value:
        return False
    tokens = [tok.strip() for tok in value.split(",") if tok.strip()]
    for tok in tokens:
        if "=" in tok:
            key, val = tok.split("=", 1)
            if key == "host":
                if val.lower() == VID_PID_STR or val == location:
                    return True
            elif key == "mapping":
                data = lookup_usb_mapping(val)
                if data is None:
                    return False
                return _mapping_matches(data, location)
        else:
            if tok.lower() == VID_PID_STR or tok == location:
                return True
    return False


def resolve_slot(vmid, requested_slot, location):
    usb_slots = {}
    for line in qm_config_lines(vmid, current=True):
        if ": " not in line:
            continue
        key, val = line.split(": ", 1)
        if SLOT_RE.fullmatch(key):
            usb_slots[key] = val.strip()

    if requested_slot == "auto":
        matches = [(k, v) for k, v in sorted(usb_slots.items())
                   if slot_matches_device(v, location)]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise RecoveryError(
                f"no VM {vmid} USB slot matches {VID_PID_STR} at {location} "
                f"(configured slots: {usb_slots or 'none'})"
            )
        raise RecoveryError(f"multiple USB slots match OnAir GT: {[m[0] for m in matches]}")

    if not SLOT_RE.fullmatch(requested_slot):
        raise RecoveryError(f"invalid USB slot: {requested_slot!r}")
    original = usb_slots.get(requested_slot, "")
    if not original:
        raise RecoveryError(f"VM {vmid} has no {requested_slot} configured")
    if not slot_matches_device(original, location):
        raise RecoveryError(
            f"slot {requested_slot} ({original!r}) does not match OnAir GT "
            f"({VID_PID_STR} at {location})"
        )
    return requested_slot, original


def reset_usb(dev):
    # Run USBDEVFS_RESET in a separate process with a bounded wait.
    # USB bus reset does NOT imply a VBUS power cut.
    run(sys.executable, "-c", """
import fcntl, os, pathlib, sys
p = pathlib.Path(sys.argv[1])
if ((p/'idVendor').read_text().strip(), (p/'idProduct').read_text().strip()) != ('11ba','1101'):
    raise RuntimeError('USB identity changed')
bus = int((p/'busnum').read_text())
dev = int((p/'devnum').read_text())
fd = os.open(f'/dev/bus/usb/{bus:03}/{dev:03}', os.O_WRONLY)
try:
    fcntl.ioctl(fd, 0x5514, 0)  # USBDEVFS_RESET
finally:
    os.close(fd)
""", str(dev), timeout=20)


def hub_port(location):
    if "." in location:
        return tuple(location.rsplit(".", 1))
    return tuple(location.split("-", 1))


def wait_host(location, timeout_sec=30):
    for _ in range(timeout_sec):
        try:
            dev = find_usb()
            if dev.name == location:
                return dev
        except RecoveryError:
            pass
        time.sleep(1)
    raise RecoveryError(f"tuner did not re-enumerate at original physical port {location}")


def wait_host_unbound(location, timeout_sec=15):
    for _ in range(timeout_sec):
        usbfs_held = False
        for interface in sorted(USB.glob(location + ":*")):
            drv = interface / "driver"
            if drv.is_symlink():
                driver_name = os.path.basename(os.readlink(drv))
                if driver_name == "usbfs":
                    usbfs_held = True
                    continue
                raise RecoveryError(
                    f"host interface still claimed by {driver_name}: {interface}; inspect lsusb -t"
                )
        if not usbfs_held:
            return
        time.sleep(1)
    raise RecoveryError(f"QEMU/usbfs did not release {location} within {timeout_sec}s")


def uhubctl_supports_exact():
    res = run("uhubctl", "-h", timeout=10, check=False)
    help_text = (res.stdout or "") + (res.stderr or "")
    return bool(re.search(r"(?:^|\s)-e\b", help_text))


def _hub_has_sibling_devices(hub, location):
    for entry in USB.iterdir():
        name = entry.name
        if name == location or ":" in name or name.startswith("usb"):
            continue
        if "-" not in name and "." not in name:
            continue
        other_hub, _ = hub_port(name)
        if other_hub == hub:
            return True
    return False


def uhubctl_can_auto_cycle(hub, port, location):
    if not shutil.which("uhubctl"):
        return False
    cmd = ["uhubctl"]
    if uhubctl_supports_exact():
        cmd.append("-e")
    cmd += ["-l", hub, "-p", port]
    res = run(*cmd, timeout=15, check=False)
    if res.returncode != 0:
        return False
    out = res.stdout or ""
    if "Current status for hub" not in out or f"Port {port}:" not in out:
        return False
    lower = out.lower()
    if "ganged" in lower or "no power switching" in lower:
        log(f"Skipping automatic uhubctl on {hub}:{port}: hub lacks per-port power switching")
        return False
    if "ppps" in lower or "per-port" in lower:
        return True
    if _hub_has_sibling_devices(hub, location):
        log(f"Skipping automatic uhubctl on {hub}:{port}: sibling devices present and PPPS unconfirmed")
        return False
    return True


def uhubctl_cycle(hub, port):
    cmd = ["uhubctl"]
    if uhubctl_supports_exact():
        cmd.append("-e")
    cmd += ["-l", hub, "-p", port, "-a", "cycle", "-d", "5"]
    run(*cmd, timeout=30)


def sysfs_port_disable_cycle(dev):
    # Resolve before writing 1 because disabling the port removes the device symlink.
    port_disable = (dev / "port" / "disable").resolve()
    if not port_disable.is_file():
        return False
    log(f"Kernel USB port disable cycle via {port_disable}")
    port_disable.write_text("1\n")
    try:
        time.sleep(3)
    finally:
        port_disable.write_text("0\n")
    return True


def sysfs_authorized_cycle(dev):
    auth = dev / "authorized"
    if not auth.is_file():
        return False
    log(f"Kernel USB authorized deauthorize/reauthorize cycle via {auth}")
    auth.write_text("0\n")
    try:
        time.sleep(2)
    finally:
        auth.write_text("1\n")
    return True


def reconnect_usb(dev, args):
    location = dev.name
    hub, port = hub_port(location)

    if args.power_cycle or args.reset_mode == "power-cycle":
        if args.power_cycle:
            if tuple(args.power_cycle) != (hub, port):
                raise RecoveryError(f"hub/port {args.power_cycle} does not match tuner location {location}")
            hub, port = args.power_cycle
        if not shutil.which("uhubctl"):
            raise RecoveryError("uhubctl not installed on PVE host")
        log(f"Explicit per-port power cycle {hub} port {port}")
        uhubctl_cycle(hub, port)
        return wait_host(location)

    if args.reset_mode == "auto":
        if uhubctl_can_auto_cycle(hub, port, location):
            try:
                log(f"Per-port VBUS power cycle {hub} port {port} via uhubctl")
                uhubctl_cycle(hub, port)
                return wait_host(location)
            except (subprocess.SubprocessError, RecoveryError, OSError) as exc:
                log(f"uhubctl cycle failed ({exc}); falling back to kernel USB port reset")
                dev = wait_host(location, timeout_sec=10)

        if sysfs_port_disable_cycle(dev):
            return wait_host(location)
        if sysfs_authorized_cycle(dev):
            dev = wait_host(location)
        log("Host USBDEVFS_RESET")
        reset_usb(dev)
        return wait_host(location)

    if args.reset_mode == "kernel":
        if sysfs_port_disable_cycle(dev):
            return wait_host(location)
        if sysfs_authorized_cycle(dev):
            dev = wait_host(location)
        log("Host USBDEVFS_RESET")
        reset_usb(dev)
        return wait_host(location)

    # "soft"
    log("Host USBDEVFS_RESET")
    reset_usb(dev)
    return wait_host(location)


def wait_guest_usb(vmid, present=True, timeout_sec=20):
    want = "1" if present else "0"
    shell(vmid, f'''
        i=0
        while [ "$i" -lt {int(timeout_sec)} ]; do
            found=0
            for d in /sys/bus/usb/devices/*; do
                [ -r "$d/idVendor" ] && [ -r "$d/idProduct" ] || continue
                if [ "$(cat "$d/idVendor")" = 11ba ] && [ "$(cat "$d/idProduct")" = 1101 ]; then
                    found=1
                    break
                fi
            done
            [ "$found" = "{want}" ] && exit 0
            sleep 1
            i=$((i + 1))
        done
        exit 1
    ''')


def guest_has_script(vmid, script_path):
    return shell(vmid, 'test -x "$1"', script_path, allow_not_ready=True) is not None


def _dsm_container_cmd(vmid, args, action, allow_not_ready=False):
    quoted_containers = " ".join(shlex.quote(c) for c in args.containers)
    cmd = (
        f"ONAIRGT_DOCKER_WAIT_SEC={int(args.wait_docker)} "
        f"{shlex.quote(args.dsm_container_script)} {action}"
    )
    if quoted_containers:
        cmd += " " + quoted_containers
    out = shell(vmid, cmd, allow_not_ready=allow_not_ready,
                timeout=max(70, args.wait_docker + 60))
    if out:
        log(out)
    return out


def _inline_wait_docker(vmid, wait_sec):
    return shell(vmid, f'''
        command -v docker >/dev/null 2>&1 || exit 1
        i=0
        while [ "$i" -lt {int(wait_sec)} ]; do
            docker info >/dev/null 2>&1 && exit 0
            sleep 1
            i=$((i + 1))
        done
        docker info >/dev/null 2>&1
    ''', allow_not_ready=True, timeout=max(70, wait_sec + 30)) is not None


def _inline_find_containers(vmid, explicit_containers):
    if explicit_containers:
        return list(explicit_containers)
    out = shell(vmid, '''
        for cid in $(docker ps -aq 2>/dev/null); do
            info=$(docker inspect --format '{{.Name}}|{{range .HostConfig.Devices}}{{.PathOnHost}} {{.PathInContainer}} {{end}}|{{range .HostConfig.Binds}}{{.}} {{end}}|{{range .Mounts}}{{.Source}} {{.Destination}} {{end}}' "$cid" 2>/dev/null) || continue
            case "$info" in
            *"/dev/dvb"*)
                name=${info%%|*}
                printf '%s\n' "${name#/}"
                ;;
            esac
        done
    ''')
    return [line.strip() for line in out.splitlines() if line.strip()]


def _inline_start_containers(vmid, args):
    if args.no_container:
        return
    if not _inline_wait_docker(vmid, args.wait_docker):
        if args.containers:
            raise RecoveryError(f"Docker not ready in guest within {args.wait_docker}s")
        log("Docker not available in guest; DVB driver ready (skipping container start)")
        return
    targets = _inline_find_containers(vmid, args.containers)
    if not targets:
        log("No /dev/dvb containers detected in Container Manager")
        return
    for container in targets:
        shell(vmid, '''
            c=$1
            docker inspect "$c" >/dev/null 2>&1 || exit 1
            fe=""
            for d in /dev/dvb/adapter*/frontend0; do
                [ -c "$d" ] && { fe=$d; break; }
            done
            [ -n "$fe" ] || exit 1
            running=$(docker inspect -f '{{.State.Running}}' "$c")
            need_restart=0
            if [ "$running" = true ]; then
                if ! docker exec "$c" sh -c 'test -c "$1"' _ "$fe" >/dev/null 2>&1; then
                    need_restart=1
                else
                    hmm=$(stat -Lc '%t:%T' "$fe" 2>/dev/null || true)
                    cmm=$(docker exec "$c" sh -c 'stat -Lc "%t:%T" "$1" 2>/dev/null || true' _ "$fe" 2>/dev/null || true)
                    if [ -n "$hmm" ] && [ -n "$cmm" ] && [ "$hmm" != "$cmm" ]; then
                        need_restart=1
                    fi
                fi
                if [ "$need_restart" = 1 ]; then
                    docker restart -t 20 "$c" >/dev/null || exit 1
                fi
            else
                docker start "$c" >/dev/null || exit 1
            fi
            i=0
            while [ "$i" -lt 15 ]; do
                if docker exec "$c" sh -c 'test -c "$1"' _ "$fe" >/dev/null 2>&1; then
                    exit 0
                fi
                sleep 1
                i=$((i + 1))
            done
            exit 1
        ''', container)
        log(f"Verified DVB frontend inside container {container}")


def _inline_stop_guest(vmid, args):
    if not args.no_container and _inline_wait_docker(vmid, 5):
        targets = _inline_find_containers(vmid, args.containers)
        for container in targets:
            shell(vmid, '''
                if [ "$(docker inspect -f "{{.State.Running}}" "$1" 2>/dev/null)" = true ]; then
                    docker stop -t 20 "$1" >/dev/null || exit 1
                fi
            ''', container)
    shell(vmid, f'''
        {LOADER} stop || exit 1
        test ! -d /sys/module/dvb_usb_onairgt
    ''')


def ensure_guest_ready(vmid, args, has_cscript):
    if args.no_container:
        return guest(vmid, LOADER, "ready", allow_not_ready=True) is not None
    if has_cscript:
        if _dsm_container_cmd(vmid, args, "check", allow_not_ready=True) is not None:
            return True
        if guest(vmid, LOADER, "ready", allow_not_ready=True) is not None:
            _dsm_container_cmd(vmid, args, "start")
            return True
        return False
    if guest(vmid, LOADER, "ready", allow_not_ready=True) is not None:
        _inline_start_containers(vmid, args)
        return True
    return False


def start_guest_stack(vmid, args, has_cscript):
    if args.no_container:
        guest(vmid, LOADER, "start")
        guest(vmid, LOADER, "ready")
        return
    if has_cscript:
        _dsm_container_cmd(vmid, args, "start")
    else:
        guest(vmid, LOADER, "start")
        _inline_start_containers(vmid, args)


def stop_guest_stack(vmid, args, has_cscript):
    if not args.no_container and has_cscript:
        _dsm_container_cmd(vmid, args, "stop")
    else:
        _inline_stop_guest(vmid, args)


def cleanup_old_stamps(vmid, slot, current_stamp):
    for path in RUN_DIR.glob(f"onairgt-{vmid}-{slot}-*"):
        if path != current_stamp:
            try:
                path.unlink()
            except OSError:
                pass


def recover(args):
    vmid = args.vmid
    wait_for_qga(vmid, args.wait_qga)
    dev = find_usb()
    location = dev.name
    slot, original = resolve_slot(vmid, args.slot, location)
    if slot_config(vmid, slot) != original:
        raise RecoveryError(f"pending USB config on {slot}; resolve it first")
    log(f"Target VM {vmid}, USB slot {slot}: {original} (host {location})")

    shell(vmid, 'test "$(id -u)" = 0 && test -x ' + LOADER +
          ' && grep -q "^ready)" ' + LOADER)
    has_cscript = guest_has_script(vmid, args.dsm_container_script)

    boot = guest(vmid, "/bin/cat", "/proc/sys/kernel/random/boot_id")
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", boot):
        raise RecoveryError("invalid guest boot ID")
    stamp = RUN_DIR / f"onairgt-{vmid}-{slot}-{boot}"

    if not args.recover:
        if ensure_guest_ready(vmid, args, has_cscript):
            log("DVB and container ready; no USB reset needed")
            return
        not_loaded = shell(vmid, 'test ! -d /sys/module/dvb_usb_onairgt',
                           allow_not_ready=True) is not None
        if not_loaded:
            log("Driver not loaded yet; trying guest driver start before USB reset")
            if shell(vmid, f"{LOADER} start", allow_not_ready=True) is not None:
                if guest(vmid, LOADER, "ready", allow_not_ready=True) is not None:
                    start_guest_stack(vmid, args, has_cscript)
                    log("DVB loaded and container ready; no USB reset needed")
                    return
        if stamp.exists():
            raise RecoveryError(
                "one automatic USB reset already attempted this guest boot; "
                "diagnose then run with --recover"
            )

    if args.power_cycle and tuple(args.power_cycle) != hub_port(location):
        raise RecoveryError(
            f"hub/port {args.power_cycle} does not match tuner location {location}"
        )

    # Stop DVB consumers before unloading. Never detach an unresponsive guest.
    stop_guest_stack(vmid, args, has_cscript)
    cleanup_old_stamps(vmid, slot, stamp)
    stamp.touch()

    detached = False
    try:
        log("Hot-unplugging only " + slot)
        run("qm", "set", str(vmid), "--delete", slot)
        if slot_config(vmid, slot, current=True) or slot_config(vmid, slot):
            raise RecoveryError(
                "USB unplug not applied live; check PVE hotplug support and pending config"
            )
        detached = True

        wait_guest_usb(vmid, present=False, timeout_sec=20)
        dev = wait_host(location)
        wait_host_unbound(location)

        dev = reconnect_usb(dev, args)

        log(f"Restoring original PVE mapping {slot}: {original}")
        run("qm", "set", str(vmid), "--" + slot, original)
        if slot_config(vmid, slot, current=True) != original or slot_config(vmid, slot) != original:
            raise RecoveryError("USB reattach pending; inspect qm pending")
        detached = False
    except subprocess.TimeoutExpired:
        log(f"Timeout; inspect qm config/pending before restoring {slot}: {original}")
        raise
    except BaseException:
        if detached:
            try:
                if not slot_config(vmid, slot, True) and not slot_config(vmid, slot):
                    log("Restoring original USB configuration after failure")
                    run("qm", "set", str(vmid), "--" + slot, original)
            except Exception as exc:
                print(f"Rollback failed: {exc}", file=sys.stderr)
        log(f"Inspect qm config {vmid} --current 1 and qm pending {vmid}; original {slot}: {original}")
        raise

    wait_guest_usb(vmid, present=True, timeout_sec=20)
    start_guest_stack(vmid, args, has_cscript)
    log("Recovery complete (DVB nodes and Container Manager verified)")


def parse_containers(raw_items):
    if not raw_items:
        return []
    result = []
    for item in raw_items:
        for part in item.split(","):
            name = part.strip()
            if not name or name == "auto":
                continue
            if not CONTAINER_RE.fullmatch(name):
                raise ValueError(f"invalid container name: {name!r}")
            if name not in result:
                result.append(name)
    return result


def build_parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--vmid", type=int, default=100)
    p.add_argument("--slot", default="auto",
                   help="PVE USB slot (auto or usb0..usb13; default: auto)")
    p.add_argument("--container", action="append", default=None,
                   help="Container name (repeatable or comma-separated; default: auto-detect /dev/dvb)")
    p.add_argument("--no-container", action="store_true",
                   help="Manage only driver and /dev/dvb, skip Container Manager")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--recover", action="store_true",
                      help="force physical-like USB reconnect and restart consumers")
    mode.add_argument("--ensure", action="store_true",
                      help="only reset if frontend is missing or wedged (default)")
    p.add_argument("--reset-mode", choices=("auto", "power-cycle", "kernel", "soft"),
                   default="auto",
                   help="USB reconnect method (default: auto)")
    p.add_argument("--power-cycle", nargs=2, metavar=("HUB", "PORT"),
                   help="explicit uhubctl per-port VBUS cycle on verified HUB PORT")
    p.add_argument("--wait-qga", type=int, default=180,
                   help="seconds to wait for QEMU Guest Agent (default: 180)")
    p.add_argument("--wait-docker", type=int, default=120,
                   help="seconds to wait for Synology Container Manager (default: 120)")
    p.add_argument("--dsm-container-script", default=DEFAULT_CONTAINER_SCRIPT,
                   help=f"guest helper path (default: {DEFAULT_CONTAINER_SCRIPT})")
    return p


def main(argv=None):
    p = build_parser()
    args = p.parse_args(argv)
    if os.geteuid() != 0:
        p.error("run as root on the PVE node")
    if not 100 <= args.vmid <= 999999999:
        p.error("invalid VM ID")
    if args.slot != "auto" and not SLOT_RE.fullmatch(args.slot):
        p.error("invalid USB slot (use auto or usb0..usb13)")
    try:
        args.containers = parse_containers(args.container)
    except ValueError as exc:
        p.error(str(exc))

    try:
        lock_dir = RUN_DIR / "lock"
        lock_dir.mkdir(parents=True, exist_ok=True)
        with open(lock_dir / f"onairgt-{args.vmid}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            recover(args)
    except (OSError, ValueError, subprocess.SubprocessError, RecoveryError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
