"""0.19.0: drive health (kimios_health). btrfs, lsblk, smartctl and journalctl are stood in for with what they
print on real computers; what is read from them, what counts as a problem and what is only said are the real code."""
import importlib.machinery
import importlib.util
import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "system_files/usr/libexec/kimios"
UNITS = REPO / "system_files/usr/lib/systemd/system"
sys.path.insert(0, str(LIB))
import kimios_health as H  # noqa: E402

LUKS = "/dev/mapper/luks-1"
CLEAN = "".join(f"[{LUKS}].{c}{' ' * 4}0\n" for c in H.COUNTERS)
LSBLK = {"blockdevices": [
    {"name": "sda", "type": "disk", "tran": "sata", "rm": False, "model": "M.2 512G", "serial": "", "size": "476.9G"},
    {"name": "zram0", "type": "disk", "tran": None, "rm": False, "model": None, "serial": None, "size": "8G"},
]}
USB = {"name": "sdb", "type": "disk", "tran": "usb", "rm": True, "model": "Flash", "serial": "A1", "size": "28.9G"}
ATA_OK = {"smart_status": {"passed": True}, "power_on_time": {"hours": 5120},
          "ata_smart_attributes": {"table": [{"id": 5, "name": "Reallocated_Sector_Ct", "raw": {"value": 0}},
                                             {"id": 199, "name": "UDMA_CRC_Error_Count", "raw": {"value": 0}}]}}
BORING = ("usb 1-1: device descriptor read/64, error -71\n"
          "mce: CPU3: Package temperature above threshold, cpu clock throttled (total events = 12)\n"
          "ata1: SATA link up 6.0 Gbps (SStatus 133 SControl 300)\n")
TRANSID = ("BTRFS error (device dm-0): parent transid verify failed on logical 65586610176 mirror 1 wanted 43028 "
           "found 43034")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.old = (H.STATE, H.MOUNTS, H.run)
        H.STATE, H.MOUNTS = root / "run/kimios-health/status.json", root / "proc/mounts"
        (root / "proc").mkdir()
        H.MOUNTS.write_text(f"composefs / overlay ro 0 0\n{LUKS} /sysroot btrfs ro 0 0\n{LUKS} /var btrfs rw 0 0\n"
                            f"{LUKS} /var/home btrfs rw 0 0\ntmpfs /tmp tmpfs rw 0 0\n")
        self.stats = {"/sysroot": (0, CLEAN)}
        self.lsblk = json.loads(json.dumps(LSBLK))
        self.smart = {"sda": ATA_OK}
        self.kernel = {"0": BORING, "-1": None}                 # None: there was no start before this one
        self.calls = []
        H.run = self.fake_run
        which = mock.patch.object(H.shutil, "which", lambda name: f"/usr/sbin/{name}")
        which.start()
        self.addCleanup(which.stop)

    def tearDown(self):
        H.STATE, H.MOUNTS, H.run = self.old
        self.tmp.cleanup()

    def fake_run(self, cmd, timeout=60):
        self.calls.append(cmd)
        if cmd[:3] == ["btrfs", "device", "stats"]:
            return self.stats.get(cmd[3], (1, f"ERROR: getting device info for {cmd[3]} failed: Permission denied"))
        if cmd[0] == "lsblk":
            return 0, json.dumps(self.lsblk)
        if cmd[0] == "smartctl":
            reading = self.smart.get(cmd[-1].rsplit("/", 1)[-1])
            return (0, json.dumps(reading)) if reading is not None else (2, "Smartctl open device failed")
        if cmd[0] == "journalctl":
            text = self.kernel[cmd[cmd.index("-b") + 1]]
            return (1, "Specifying boot ID or boot offset has no effect, no persistent journal was found.") \
                if text is None else (0, text)
        raise AssertionError(f"not expected: {cmd}")


class SoundTest(Base):
    def test_a_sound_computer_has_no_problems_and_says_what_it_looked_at(self):
        state = H.check()
        self.assertTrue(state["ok"])
        self.assertEqual((state["problems"], state["notes"]), ([], []))
        self.assertEqual(state["filesystems"], [{"device": LUKS, "mount": "/sysroot", "errors": {}}])   # once, not thrice
        self.assertEqual([d["name"] for d in state["drives"]], ["sda"])                 # zram is not a drive
        self.assertEqual((state["drives"][0]["state"], state["drives"][0]["hours_on"]), ("passed", 5120))
        self.assertEqual(state["kernel"], {"this_start": 0, "last_start": 0, "lines": []})
        asked = [c for c in self.calls if c[0] == "journalctl"]
        self.assertEqual([c[c.index("-b") + 1] for c in asked], ["0", "-1"])            # this start and the last
        self.assertTrue(all("-k" in c for c in asked))

    def test_a_place_the_service_may_not_enter_is_passed_over(self):
        self.stats = {"/var": (0, CLEAN)}                        # /sysroot refuses
        state = H.check()
        self.assertTrue(state["ok"])
        self.assertEqual(state["filesystems"][0]["mount"], "/var")
        self.stats = {}                                          # nowhere answers: said, never silently "no errors"
        state = H.check()
        self.assertIn("could not be asked", state["notes"][0])


class ProblemTest(Base):
    def test_lost_writes_counted_by_btrfs_are_a_problem_in_words(self):
        self.stats["/sysroot"] = (0, CLEAN.replace("generation_errs    0", "generation_errs    6")
                                  .replace("flush_io_errs    0", "flush_io_errs    2"))
        state = H.check()
        self.assertFalse(state["ok"])
        self.assertEqual(state["filesystems"][0]["errors"], {LUKS: {"flush_io_errs": 2, "generation_errs": 6}})
        text = " | ".join(state["problems"])
        self.assertIn(f"{LUKS} has counted 6 blocks from the wrong time", text)
        self.assertIn("2 flushes the drive did not confirm", text)

    def test_what_a_drive_says_about_itself(self):
        failing = {"smart_status": {"passed": False},
                   "ata_smart_attributes": {"table": [{"id": 197, "raw": {"value": 8}}, {"id": 198, "raw": {"value": 3}},
                                                      {"id": 5, "raw": {"value": 40}}, {"id": 199, "raw": {"value": 17}}]}}
        self.smart["sda"] = failing
        state = H.check()
        self.assertEqual(state["drives"][0]["state"], "failing")
        self.assertEqual(len(state["problems"]), 3)              # failing, 8 waiting, 3 unreadable
        self.assertIn("sda reports that it is failing", state["problems"][0])
        notes = " | ".join(state["notes"])
        self.assertIn("replaced 40 worn sectors", notes)         # wear and link errors are said, not held against it
        self.assertIn("17 errors on the link", notes)

    def test_an_nvme_drive(self):
        self.lsblk["blockdevices"][0].update(name="nvme0n1", tran="nvme")
        self.smart = {"nvme0n1": {"smart_status": {"passed": True}, "nvme_smart_health_information_log":
                                  {"critical_warning": 4, "media_errors": 12, "percentage_used": 103}}}
        state = H.check()
        self.assertFalse(state["ok"])
        self.assertIn("critical warning (NVMe, code 4)", state["problems"][0])
        self.assertIn("12 errors in what it stores", state["problems"][1])
        self.assertEqual(state["drives"][0]["worn_percent"], 103)
        self.assertIn("used all the writes", state["notes"][0])

    def test_a_plugged_in_drive_is_said_not_held_against_the_computer(self):
        self.lsblk["blockdevices"].append(USB)
        self.smart["sdb"] = {"smart_status": {"passed": False}}
        state = H.check()
        self.assertTrue(state["ok"])
        self.assertIn("sdb reports that it is failing", state["notes"][0])
        self.assertEqual([(d["name"], d["internal"]) for d in state["drives"]], [("sda", True), ("sdb", False)])
        del self.smart["sdb"]                                    # most USB sticks do not answer at all
        state = H.check()
        self.assertEqual((state["ok"], state["notes"], state["drives"][1]["state"]), (True, [], "unknown"))

    def test_the_kernel_log_of_this_start_and_of_the_one_before(self):
        self.kernel["0"] = BORING + (
            "ata1.00: exception Emask 0x0 SAct 0x7fffffff SErr 0x0 action 0x6 frozen\n"
            "ata1.00: failed command: WRITE FPDMA QUEUED\n"
            "BTRFS warning (device dm-0): csum failed root 5 ino 257 off 4096 csum 0x1 expected csum 0x2 mirror 1\n"
            "mce: [Hardware Error]: Machine check events logged\n"
            "I/O error, dev sdb, sector 2048 op 0x0:(READ) flags 0x80700 phys_seg 1 prio class 2\n")
        self.kernel["-1"] = TRANSID + "\nBTRFS: error (device dm-0) in btrfs_commit_transaction:2535: errno=-5 IO failure\n"
        state = H.check()
        self.assertEqual((state["kernel"]["this_start"], state["kernel"]["last_start"]), (4, 2))
        self.assertIn("4 drive, file-system or hardware errors since the computer started", state["problems"][0])
        self.assertIn("exception Emask", state["problems"][0])                   # the first one is quoted
        self.assertIn("2 drive, file-system or hardware errors before the last shutdown", state["problems"][1])
        self.assertIn("IO failure", state["problems"][1])                        # and the last before the shutdown
        self.assertEqual(len(state["notes"]), 1)                                 # the USB stick's read error
        self.assertIn("USB drive is pulled out", state["notes"][0])
        self.assertNotIn("throttled", json.dumps(state))                         # heat is not a fault

    def test_without_smartctl_the_rest_is_still_checked(self):
        with mock.patch.object(H.shutil, "which", lambda name: None):
            state = H.check()
        self.assertTrue(state["ok"])
        self.assertEqual(state["drives"][0]["state"], "unknown")
        self.assertIn("smartctl is not installed", state["notes"][0])
        self.assertFalse([c for c in self.calls if c[0] == "smartctl"])


class CommandTest(Base):
    def test_check_is_for_root_writes_the_record_and_never_fails_the_unit(self):
        with mock.patch("os.geteuid", return_value=1000), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(H.main(["check"]), 1)
        self.assertIn("sudo kimios-health check", err.getvalue())
        self.assertFalse(H.STATE.exists())
        self.kernel["0"] = TRANSID + "\n"
        with mock.patch("os.geteuid", return_value=0), redirect_stdout(io.StringIO()) as out, \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(H.main(["check"]), 0)               # a problem is reported, not a failed unit
        self.assertIn("Drive health: PROBLEMS", out.getvalue())
        self.assertIn("Copy what matters to another drive now", out.getvalue())
        self.assertIn("sda: M.2 512G 476.9G, SMART passed", out.getvalue())
        self.assertTrue(err.getvalue().startswith("<3>kimi-health: the kernel has logged 1 "))   # an error in the journal
        self.assertEqual(H.STATE.stat().st_mode & 0o777, 0o644)  # anyone, and KimiLM, reads it
        self.assertFalse(json.loads(H.STATE.read_text())["ok"])

    def test_status_is_for_anyone_and_says_when_there_is_a_problem(self):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(H.main(["status"]), 0)
        self.assertIn("not checked yet", out.getvalue())
        H.save(H.check())
        with mock.patch("os.geteuid", return_value=1000), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(H.main([]), 0)
        self.assertIn("no problems found, checked 0 min ago", out.getvalue())
        state = H.check()
        state.update(ok=False, problems=["sda reports that it is failing (SMART)"], checked=int(time.time()) - 10 * 3600)
        H.save(state)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(H.main(["status"]), 3)              # scripts can tell
        self.assertIn("checked 10 h ago (an old reading", out.getvalue())
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(H.main(["status", "--json"]), 3)
        self.assertEqual(json.loads(out.getvalue())["problems"], ["sda reports that it is failing (SMART)"])
        with redirect_stderr(io.StringIO()) as err:
            self.assertEqual(H.main(["mend"]), 2)
        self.assertIn("kimios-health status | check", err.getvalue())


class ShippedTest(unittest.TestCase):
    def test_the_check_runs_at_start_up_before_the_swap_file_and_every_six_hours(self):
        unit = (UNITS / "kimi-health.service").read_text()
        self.assertIn("ExecStart=/usr/libexec/kimios/kimi-health check", unit)
        self.assertIn("Before=kimi-swap.service", unit)
        self.assertIn("RuntimeDirectoryPreserve=yes", unit)      # the record stays after the check has ended
        self.assertNotIn("PrivateDevices", unit)                 # smartctl talks to the drives
        self.assertIn("OnUnitActiveSec=6h", (UNITS / "kimi-health.timer").read_text())
        build = (REPO / "build_files/build.sh").read_text()
        self.assertIn("systemctl enable kimi-health.service kimi-health.timer", build)
        self.assertIn("smartmontools", build)
        self.assertIn("/usr/bin/kimios-health", build)
        self.assertIn("/usr/libexec/kimios/kimi-health", build)
        self.assertTrue((LIB / "kimi-health").stat().st_mode & 0o111)

    def test_a_computer_that_stopped_answering_can_be_restarted_without_cutting_the_drive_off(self):
        conf = (REPO / "system_files/usr/lib/sysctl.d/60-kimios-sysrq.conf").read_text()
        values = [ln.split("=")[1].strip() for ln in conf.splitlines() if ln.startswith("kernel.sysrq")]
        self.assertEqual(values, ["244"])
        self.assertEqual(int(values[0]), 4 + 16 + 32 + 64 + 128)  # keyboard, sync, read-only, end programs, restart

    def test_agents_see_the_drive_health_in_the_system_status(self):
        loader = importlib.machinery.SourceFileLoader("kimios_mcp", str(LIB / "kimios-mcp"))
        spec = importlib.util.spec_from_loader("kimios_mcp", loader)
        mcp = importlib.util.module_from_spec(spec)
        loader.exec_module(mcp)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with mock.patch.object(mcp, "ROOT", root):
                self.assertIsNone(mcp.tool_system_status()["drive_health"])     # not checked yet
            (root / "run/kimios-health").mkdir(parents=True)
            (root / "run/kimios-health/status.json").write_text(json.dumps(
                {"ok": False, "checked": int(time.time()) - 600, "problems": ["sda reports that it is failing (SMART)"],
                 "notes": [], "drives": [], "filesystems": []}))
            with mock.patch.object(mcp, "ROOT", root):
                health = mcp.tool_system_status()["drive_health"]
        self.assertEqual((health["ok"], health["problems"]), (False, ["sda reports that it is failing (SMART)"]))
        self.assertIn(health["checked_minutes_ago"], (9, 10))
        self.assertIn("copy what matters to another drive now", health["advice"])
        self.assertIn("drive health", mcp.TOOLS["system_status"][1])
        self.assertEqual(mcp.VERSION, "0.19.0")
        plugin = json.loads((REPO / "system_files/usr/share/kimilm/plugins/kimios/plugin.json").read_text())
        self.assertEqual(plugin["version"], "0.19.0")


if __name__ == "__main__":
    unittest.main()
