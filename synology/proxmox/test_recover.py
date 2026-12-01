#!/usr/bin/env python3
"""Unit and integration tests for Proxmox OnAir GT recovery and DSM container helper."""
import importlib.util
import json
import os
import pathlib
import stat
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
RECOVER_PATH = HERE / "onairgt-recover.py"
RECONNECT_SH = HERE / "onairgt-reconnect.sh"
HOOK_SH = HERE / "onairgt-hookscript.sh"
DSM_CONTAINER_SH = HERE.parent / "pkg" / "onairgt-dsm-container.sh"


def load_recover_module():
    spec = importlib.util.spec_from_file_location("onairgt_recover", RECOVER_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


recover_mod = load_recover_module()


def make_fake_usb_tree(root: pathlib.Path, location="3-1", with_port_disable=True,
                       with_authorized=True, driver=None, siblings=()):
    dev = root / location
    dev.mkdir(parents=True)
    (dev / "idVendor").write_text("11ba\n")
    (dev / "idProduct").write_text("1101\n")
    (dev / "busnum").write_text("3\n")
    (dev / "devnum").write_text("4\n")

    if with_port_disable:
        real_port = root / f"real-port-{location}"
        real_port.mkdir()
        (real_port / "disable").write_text("0\n")
        (dev / "port").symlink_to(real_port)

    if with_authorized:
        (dev / "authorized").write_text("1\n")

    iface = root / f"{location}:1.0"
    iface.mkdir()
    if driver is not None:
        drv_target = root / "drivers" / driver
        drv_target.mkdir(parents=True, exist_ok=True)
        (iface / "driver").symlink_to(drv_target)

    for sib in siblings:
        sdev = root / sib
        sdev.mkdir()
        (sdev / "idVendor").write_text("1234\n")
        (sdev / "idProduct").write_text("5678\n")
    return dev


class TestSlotResolution(unittest.TestCase):
    def test_slot_matches_vid_pid_and_port(self):
        self.assertTrue(recover_mod.slot_matches_device("host=11ba:1101,usb3=0", "3-1"))
        self.assertTrue(recover_mod.slot_matches_device("11ba:1101", "3-1"))
        self.assertTrue(recover_mod.slot_matches_device("host=3-1,usb3=1", "3-1"))
        self.assertTrue(recover_mod.slot_matches_device("3-1", "3-1"))
        self.assertFalse(recover_mod.slot_matches_device("host=046d:c52b", "3-1"))
        self.assertFalse(recover_mod.slot_matches_device("host=3-2", "3-1"))

    def test_slot_matches_pve_mapping(self):
        mapping_payload = {"map": ["node=pve,path=3-1,id=11ba:1101"]}
        with mock.patch.object(recover_mod, "lookup_usb_mapping", return_value=mapping_payload):
            self.assertTrue(recover_mod.slot_matches_device("mapping=onairgt,usb3=0", "3-1"))

        wrong_mapping = {"map": ["node=pve,path=3-2,id=046d:c52b"]}
        with mock.patch.object(recover_mod, "lookup_usb_mapping", return_value=wrong_mapping):
            self.assertFalse(recover_mod.slot_matches_device("mapping=other", "3-1"))

    def test_resolve_slot_auto_and_explicit(self):
        cfg = [
            "boot: order=sata0",
            "usb0: host=046d:c52b",
            "usb1: host=3-1,usb3=0",
        ]
        with mock.patch.object(recover_mod, "qm_config_lines", return_value=cfg):
            slot, original = recover_mod.resolve_slot(100, "auto", "3-1")
            self.assertEqual((slot, original), ("usb1", "host=3-1,usb3=0"))

            with self.assertRaises(recover_mod.RecoveryError):
                recover_mod.resolve_slot(100, "usb0", "3-1")


class TestUsbReconnect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.usb_root = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_auto_mode_uses_uhubctl_when_ppps_confirmed(self):
        dev = make_fake_usb_tree(self.usb_root, "3-1")
        args = SimpleNamespace(reset_mode="auto", power_cycle=None)
        uhub_status = SimpleNamespace(
            returncode=0,
            stdout="Current status for hub 3 [1d6b:0002], 4 ports, ppps\n  Port 1: 0503 power\n",
            stderr="",
        )
        calls = []

        def fake_run(*cmd, **kwargs):
            calls.append(cmd)
            if cmd[:2] == ("uhubctl", "-h"):
                return SimpleNamespace(returncode=0, stdout="-e exact\n", stderr="")
            if "-a" in cmd:
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return uhub_status

        with mock.patch.object(recover_mod, "USB", self.usb_root), \
             mock.patch.object(recover_mod.shutil, "which", return_value="/usr/sbin/uhubctl"), \
             mock.patch.object(recover_mod, "run", side_effect=fake_run), \
             mock.patch.object(recover_mod, "wait_host", return_value=dev):
            out = recover_mod.reconnect_usb(dev, args)
        self.assertEqual(out, dev)
        self.assertTrue(any("-a" in c and "cycle" in c for c in calls))

    def test_auto_mode_skips_ganged_or_sibling_uhubctl_and_uses_port_disable(self):
        dev = make_fake_usb_tree(self.usb_root, "3-1", with_port_disable=True, siblings=("3-2",))
        port_disable_real = (dev / "port" / "disable").resolve()
        writes = []
        orig_write_text = pathlib.Path.write_text

        def track_write(self_path, data, *a, **kw):
            if self_path == port_disable_real:
                writes.append(data)
            return orig_write_text(self_path, data, *a, **kw)

        args = SimpleNamespace(reset_mode="auto", power_cycle=None)
        uhub_ambiguous = SimpleNamespace(
            returncode=0,
            stdout="Current status for hub 3 [1d6b:0002], 4 ports\n  Port 1: 0503 power\n",
            stderr="",
        )

        def fake_run(*cmd, **kwargs):
            if cmd[:2] == ("uhubctl", "-h"):
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return uhub_ambiguous

        with mock.patch.object(recover_mod, "USB", self.usb_root), \
             mock.patch.object(recover_mod.shutil, "which", return_value="/usr/sbin/uhubctl"), \
             mock.patch.object(recover_mod, "run", side_effect=fake_run), \
             mock.patch.object(recover_mod.time, "sleep"), \
             mock.patch.object(pathlib.Path, "write_text", autospec=True, side_effect=track_write), \
             mock.patch.object(recover_mod, "wait_host", return_value=dev):
            recover_mod.reconnect_usb(dev, args)

        self.assertEqual(writes, ["1\n", "0\n"])

    def test_port_disable_always_restores_zero_on_sleep_error(self):
        dev = make_fake_usb_tree(self.usb_root, "3-1", with_port_disable=True)
        port_disable_real = (dev / "port" / "disable").resolve()
        with mock.patch.object(recover_mod.time, "sleep", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                recover_mod.sysfs_port_disable_cycle(dev)
        self.assertEqual(port_disable_real.read_text(), "0\n")

    def test_fallback_to_authorized_and_reset_usb_when_no_port_disable(self):
        dev = make_fake_usb_tree(self.usb_root, "3-1", with_port_disable=False, with_authorized=True)
        args = SimpleNamespace(reset_mode="kernel", power_cycle=None)
        auth_writes = []
        orig_write_text = pathlib.Path.write_text

        def track_auth(self_path, data, *a, **kw):
            if self_path == dev / "authorized":
                auth_writes.append(data)
            return orig_write_text(self_path, data, *a, **kw)

        with mock.patch.object(recover_mod, "USB", self.usb_root), \
             mock.patch.object(recover_mod.time, "sleep"), \
             mock.patch.object(pathlib.Path, "write_text", autospec=True, side_effect=track_auth), \
             mock.patch.object(recover_mod, "wait_host", return_value=dev), \
             mock.patch.object(recover_mod, "reset_usb") as mock_reset:
            recover_mod.reconnect_usb(dev, args)

        self.assertEqual(auth_writes, ["0\n", "1\n"])
        mock_reset.assert_called_once_with(dev)

    def test_power_cycle_allowed_in_ensure_mode_and_checks_port(self):
        dev = make_fake_usb_tree(self.usb_root, "3-1")
        args = SimpleNamespace(reset_mode="auto", power_cycle=["3", "2"])
        with self.assertRaises(recover_mod.RecoveryError):
            recover_mod.reconnect_usb(dev, args)

        # CLI allows --ensure --power-cycle 3 1 together
        parsed = recover_mod.build_parser().parse_args(["--ensure", "--power-cycle", "3", "1"])
        self.assertTrue(parsed.ensure)
        self.assertEqual(parsed.power_cycle, ["3", "1"])

    def test_wait_host_unbound_waits_usbfs_and_rejects_kernel_driver(self):
        dev = make_fake_usb_tree(self.usb_root, "3-1", driver="usbfs")
        iface_drv = self.usb_root / "3-1:1.0" / "driver"
        calls = {"n": 0}

        def fake_sleep(_sec):
            calls["n"] += 1
            if calls["n"] >= 2 and iface_drv.is_symlink():
                iface_drv.unlink()

        with mock.patch.object(recover_mod, "USB", self.usb_root), \
             mock.patch.object(recover_mod.time, "sleep", side_effect=fake_sleep):
            recover_mod.wait_host_unbound(dev.name, timeout_sec=5)
        self.assertEqual(calls["n"], 2)

        dev2 = make_fake_usb_tree(self.usb_root, "3-2", driver="dvb_usb_onairgt")
        with mock.patch.object(recover_mod, "USB", self.usb_root):
            with self.assertRaises(recover_mod.RecoveryError):
                recover_mod.wait_host_unbound(dev2.name, timeout_sec=2)


class TestRecoveryFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.dev = make_fake_usb_tree(self.root, "3-1")

    def tearDown(self):
        self.tmp.cleanup()

    def _base_args(self, **overrides):
        defaults = dict(
            vmid=100,
            slot="auto",
            containers=[],
            no_container=False,
            recover=False,
            ensure=True,
            reset_mode="auto",
            power_cycle=None,
            wait_qga=10,
            wait_docker=10,
            dsm_container_script="/usr/local/onairgt/onairgt-dsm-container.sh",
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_wait_for_qga_retries_then_succeeds(self):
        pings = [
            SimpleNamespace(returncode=1, stdout="", stderr=""),
            SimpleNamespace(returncode=0, stdout="", stderr=""),
        ]
        with mock.patch.object(recover_mod, "run_out", return_value="status: running"), \
             mock.patch.object(recover_mod, "run", side_effect=pings), \
             mock.patch.object(recover_mod.time, "sleep"):
            recover_mod.wait_for_qga(100, 30)

    def test_wait_for_qga_fails_if_vm_stopped(self):
        with mock.patch.object(recover_mod, "run_out", return_value="status: stopped"):
            with self.assertRaises(recover_mod.RecoveryError):
                recover_mod.wait_for_qga(100, 30)

    def test_ensure_ready_skips_usb_reset(self):
        args = self._base_args()
        with mock.patch.object(recover_mod, "USB", self.root), \
             mock.patch.object(recover_mod, "wait_for_qga"), \
             mock.patch.object(recover_mod, "qm_config_lines", return_value=["usb0: host=11ba:1101"]), \
             mock.patch.object(recover_mod, "shell", return_value=""), \
             mock.patch.object(recover_mod, "guest", return_value="11111111-1111-1111-1111-111111111111"), \
             mock.patch.object(recover_mod, "ensure_guest_ready", return_value=True), \
             mock.patch.object(recover_mod, "reconnect_usb") as mock_reconnect:
            recover_mod.recover(args)
        mock_reconnect.assert_not_called()

    def test_recover_full_flow_and_rollback_on_failure(self):
        args = self._base_args(recover=True, ensure=False)
        slot_state = {"val": "host=11ba:1101"}
        qm_calls = []

        def fake_run(*cmd, **kwargs):
            qm_calls.append(cmd)
            if cmd[:3] == ("qm", "set", "100"):
                if "--delete" in cmd:
                    slot_state["val"] = ""
                else:
                    slot_state["val"] = cmd[-1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_cfg(_vmid, current=False):
            return [f"usb0: {slot_state['val']}"] if slot_state["val"] else []

        with tempfile.TemporaryDirectory() as run_dir:
            run_path = pathlib.Path(run_dir)
            old_stamp = run_path / "onairgt-100-usb0-oldboot"
            old_stamp.touch()
            with mock.patch.object(recover_mod, "USB", self.root), \
                 mock.patch.object(recover_mod, "RUN_DIR", run_path), \
                 mock.patch.object(recover_mod, "wait_for_qga"), \
                 mock.patch.object(recover_mod, "qm_config_lines", side_effect=fake_cfg), \
                 mock.patch.object(recover_mod, "shell", return_value=""), \
                 mock.patch.object(recover_mod, "guest", return_value="11111111-1111-1111-1111-111111111111"), \
                 mock.patch.object(recover_mod, "stop_guest_stack"), \
                 mock.patch.object(recover_mod, "wait_guest_usb"), \
                 mock.patch.object(recover_mod, "wait_host", return_value=self.dev), \
                 mock.patch.object(recover_mod, "wait_host_unbound"), \
                 mock.patch.object(recover_mod, "reconnect_usb", side_effect=RuntimeError("reset boom")), \
                 mock.patch.object(recover_mod, "run", side_effect=fake_run):
                with self.assertRaisesRegex(RuntimeError, "reset boom"):
                    recover_mod.recover(args)

            self.assertFalse(old_stamp.exists())
            self.assertTrue((run_path / "onairgt-100-usb0-11111111-1111-1111-1111-111111111111").exists())

        self.assertEqual(slot_state["val"], "host=11ba:1101")
        self.assertIn(("qm", "set", "100", "--delete", "usb0"), qm_calls)
        self.assertIn(("qm", "set", "100", "--usb0", "host=11ba:1101"), qm_calls)

    def test_ensure_loads_driver_when_not_loaded_before_reset(self):
        args = self._base_args(recover=False, ensure=True)

        def fake_shell(vmid, script, *sargs, **kwargs):
            if "test ! -d /sys/module/dvb_usb_onairgt" in script:
                return ""
            if "start" in script:
                return ""
            return ""

        def fake_guest(vmid, *gargs, **kwargs):
            if gargs == ("/bin/cat", "/proc/sys/kernel/random/boot_id"):
                return "11111111-1111-1111-1111-111111111111"
            if len(gargs) >= 2 and gargs[1] == "ready":
                return ""
            return ""

        with tempfile.TemporaryDirectory() as run_dir:
            with mock.patch.object(recover_mod, "USB", self.root), \
                 mock.patch.object(recover_mod, "RUN_DIR", pathlib.Path(run_dir)), \
                 mock.patch.object(recover_mod, "wait_for_qga"), \
                 mock.patch.object(recover_mod, "qm_config_lines", return_value=["usb0: host=11ba:1101"]), \
                 mock.patch.object(recover_mod, "shell", side_effect=fake_shell), \
                 mock.patch.object(recover_mod, "guest", side_effect=fake_guest), \
                 mock.patch.object(recover_mod, "ensure_guest_ready", return_value=False), \
                 mock.patch.object(recover_mod, "start_guest_stack") as mock_start, \
                 mock.patch.object(recover_mod, "reconnect_usb") as mock_reconnect:
                recover_mod.recover(args)

        mock_start.assert_called_once()
        mock_reconnect.assert_not_called()

    def test_recover_happy_path_starts_guest_stack(self):
        args = self._base_args(recover=True, ensure=False)
        slot_state = {"val": "host=11ba:1101"}

        def fake_run(*cmd, **kwargs):
            if cmd[:3] == ("qm", "set", "100"):
                slot_state["val"] = "" if "--delete" in cmd else cmd[-1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_cfg(_vmid, current=False):
            return [f"usb0: {slot_state['val']}"] if slot_state["val"] else []

        with tempfile.TemporaryDirectory() as run_dir:
            with mock.patch.object(recover_mod, "USB", self.root), \
                 mock.patch.object(recover_mod, "RUN_DIR", pathlib.Path(run_dir)), \
                 mock.patch.object(recover_mod, "wait_for_qga"), \
                 mock.patch.object(recover_mod, "qm_config_lines", side_effect=fake_cfg), \
                 mock.patch.object(recover_mod, "shell", return_value=""), \
                 mock.patch.object(recover_mod, "guest", return_value="11111111-1111-1111-1111-111111111111"), \
                 mock.patch.object(recover_mod, "stop_guest_stack") as mock_stop, \
                 mock.patch.object(recover_mod, "wait_guest_usb") as mock_wguest, \
                 mock.patch.object(recover_mod, "wait_host", return_value=self.dev), \
                 mock.patch.object(recover_mod, "wait_host_unbound") as mock_unbound, \
                 mock.patch.object(recover_mod, "reconnect_usb", return_value=self.dev) as mock_reconn, \
                 mock.patch.object(recover_mod, "start_guest_stack") as mock_start, \
                 mock.patch.object(recover_mod, "run", side_effect=fake_run):
                recover_mod.recover(args)

        mock_stop.assert_called_once()
        mock_unbound.assert_called_once_with("3-1")
        mock_reconn.assert_called_once()
        mock_start.assert_called_once()
        self.assertEqual(mock_wguest.call_count, 2)
        self.assertEqual(slot_state["val"], "host=11ba:1101")


class TestShellScripts(unittest.TestCase):
    def test_dsm_container_script_autodiscover_and_restart_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            bindir = t / "bin"
            bindir.mkdir()
            state_dir = t / "state"
            state_dir.mkdir()
            (state_dir / "tvheadend.running").write_text("true")
            (state_dir / "tvheadend.fe").write_text("missing")
            (state_dir / "stopped_dvb.running").write_text("false")
            (state_dir / "stopped_dvb.fe").write_text("missing")
            (state_dir / "nginx.running").write_text("true")

            fe_path = t / "fake-fe0"
            fe_path.write_text("placeholder")

            # Fake loader script
            loader = t / "onairgt-dsm.sh"
            loader.write_text(f"""#!/bin/sh
case "$1" in
ready) exit 0 ;;
frontend) echo "{fe_path}" ;;
start|stop|status) exit 0 ;;
esac
""")
            loader.chmod(0o755)

            # Copy onairgt-dsm-container.sh into tmp and adjust test -c via PATH wrapper
            docker_log = t / "docker.log"
            docker_bin = bindir / "docker"
            docker_bin.write_text(f"""#!/bin/sh
echo "$*" >> "{docker_log}"
cmd=$1
shift
case "$cmd" in
info) exit 0 ;;
ps)
    echo "cid1"
    echo "cid2"
    echo "cid3"
    ;;
inspect)
    if [ "$1" = "--format" ]; then
        cid=$3
        case "$cid" in
        cid1) echo "/tvheadend|/dev/dvb /dev/dvb ||" ;;
        cid2) echo "/stopped_dvb||/dev/dvb:/dev/dvb|" ;;
        cid3) echo "/nginx||/var/www:/var/www|" ;;
        esac
        exit 0
    fi
    if [ "$1" = "-f" ]; then
        c=$3
        cat "{state_dir}/$c.running" 2>/dev/null || exit 1
        exit 0
    fi
    [ -f "{state_dir}/$1.running" ] || exit 1
    ;;
start)
    echo "true" > "{state_dir}/$1.running"
    echo "live" > "{state_dir}/$1.fe"
    ;;
restart)
    # skip -t 20
    while [ "$1" = "-t" ]; do shift 2; done
    echo "true" > "{state_dir}/$1.running"
    echo "live" > "{state_dir}/$1.fe"
    ;;
exec)
    c=$1
    shift
    # Check if container has live fe
    [ "$(cat "{state_dir}/$c.fe" 2>/dev/null)" = "live" ]
    ;;
esac
""")
            docker_bin.chmod(0o755)

            # Wrap sh helper copy with fake `id -u` = 0 and fake `[ -c "$fe" ]` check
            id_bin = bindir / "id"
            id_bin.write_text("#!/bin/sh\necho 0\n")
            id_bin.chmod(0o755)

            # Test `list` subcommand directly on real script
            env = os.environ.copy()
            env["PATH"] = f"{bindir}:{env['PATH']}"
            env["ONAIRGT_LOADER"] = str(loader)
            res_list = subprocess.run(
                ["sh", str(DSM_CONTAINER_SH), "list"],
                env=env, text=True, capture_output=True, check=True,
            )
            self.assertEqual(res_list.stdout.splitlines(), ["tvheadend", "stopped_dvb"])

            # Patch [ -c "$fe" ] in temp copy since non-root cannot mknod a real char device
            patched = t / "onairgt-dsm-container.sh"
            patched.write_text(
                DSM_CONTAINER_SH.read_text().replace('[ -c "$fe" ]', '[ -e "$fe" ]')
            )
            patched.chmod(0o755)

            res_start = subprocess.run(
                ["sh", str(patched), "start"],
                env=env, text=True, capture_output=True, check=True,
            )
            log_text = docker_log.read_text()
            self.assertIn("restart -t 20 tvheadend", log_text)
            self.assertIn("start stopped_dvb", log_text)
            self.assertNotIn("nginx", log_text)
            self.assertIn("verified", res_start.stdout)

    def test_proxmox_reconnect_sh_defaults_and_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            conf = t / "conf"
            conf.write_text(
                'VMID=105\nUSB_SLOT=usb2\nCONTAINERS="tv1,tv2"\n'
                'RESET_MODE=kernel\nWAIT_QGA=90\nWAIT_DOCKER=45\n'
            )
            stub_py = t / "stub_python"
            stub_py.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
            stub_py.chmod(0o755)

            env = os.environ.copy()
            env["ONAIRGT_PROXMOX_CONF"] = str(conf)
            env["ONAIRGT_PYTHON"] = str(stub_py)

            res = subprocess.run(
                ["sh", str(RECONNECT_SH)],
                env=env, text=True, capture_output=True, check=True,
            )
            lines = res.stdout.splitlines()
            self.assertEqual(lines[0], str(RECOVER_PATH))
            self.assertIn("--recover", lines)
            self.assertIn("--vmid", lines)
            self.assertIn("105", lines)
            self.assertIn("usb2", lines)
            self.assertIn("tv1", lines)
            self.assertIn("tv2", lines)
            self.assertIn("kernel", lines)

            # --ensure and --no-container override defaults
            res2 = subprocess.run(
                ["sh", str(RECONNECT_SH), "--ensure", "--no-container"],
                env=env, text=True, capture_output=True, check=True,
            )
            lines2 = res2.stdout.splitlines()
            self.assertIn("--ensure", lines2)
            self.assertNotIn("--recover", lines2)
            self.assertIn("--no-container", lines2)
            self.assertNotIn("tv1", lines2)

    def test_proxmox_hookscript_phases(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            bindir = t / "bin"
            bindir.mkdir()
            calls_log = t / "hook.log"
            reconn = t / "onairgt-reconnect.sh"
            reconn.write_text('#!/bin/sh\necho "RECONN $*" >> "' + str(calls_log) + '"\n')
            reconn.chmod(0o755)

            conf = t / "conf"
            conf.write_text(f'HOOK_MODE=ensure\nRECONNECT_SCRIPT="{reconn}"\n')

            sysrun = bindir / "systemd-run"
            sysrun.write_text('#!/bin/sh\necho "SYSRUN $*" >> "' + str(calls_log) + '"\n')
            sysrun.chmod(0o755)
            sysctl = bindir / "systemctl"
            sysctl.write_text('#!/bin/sh\nexit 0\n')
            sysctl.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{bindir}:{env['PATH']}"
            env["ONAIRGT_PROXMOX_CONF"] = str(conf)

            # pre-start must do nothing
            subprocess.run(["sh", str(HOOK_SH), "100", "pre-start"], env=env, check=True)
            self.assertFalse(calls_log.exists())

            # post-start schedules non-blocking systemd-run
            subprocess.run(["sh", str(HOOK_SH), "100", "post-start"], env=env, check=True)
            out = calls_log.read_text()
            self.assertIn("SYSRUN --no-block", out)
            self.assertIn("--unit=onairgt-boot-100", out)
            self.assertIn(f"{reconn} --vmid 100 --ensure", out)


if __name__ == "__main__":
    unittest.main()
