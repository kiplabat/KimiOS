"""0.18.0: virtual memory on the drive (kimios_swap). The programs that need root (btrfs, mkswap, swapon, swapoff)
are stood in for; sizes, decisions, the files written and the commands asked for are the real code.
0.19.0: off unless switched on, and left off while kimi-health has a problem on record."""
import importlib.machinery
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "system_files/usr/libexec/kimios"
sys.path.insert(0, str(LIB))
import kimios_swap as S  # noqa: E402

GB = 2**30
MB = 2**20


class Base(unittest.TestCase):
    kind = "btrfs"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.old = (S.CONF, S.DIR, S.FILE, S.STATE, S.MEMINFO, S.SWAPS, S.MOUNTS, S.run, S.free_space, S.LEAST,
                    S.KEEP_FREE, S.HEALTH)
        S.CONF, S.DIR = root / "etc/kimios/swap.conf", root / "var/swap"
        S.FILE, S.STATE = S.DIR / "swapfile", root / "run/kimios-swap/status.json"
        S.HEALTH = root / "run/kimios-health/status.json"
        S.CONF.parent.mkdir(parents=True)
        S.CONF.write_text("size=auto\n")              # 0.19.0: switched on by choice; these tests made the choice
        S.MEMINFO, S.SWAPS, S.MOUNTS = root / "proc/meminfo", root / "proc/swaps", root / "proc/mounts"
        (root / "proc").mkdir()
        (root / "var").mkdir()
        S.MEMINFO.write_text("MemTotal:       33300000 kB\nMemAvailable:   20000000 kB\n")
        self.zram = "/dev/zram0                              partition\t8388604\t\t1024\t\t100\n"
        S.SWAPS.write_text("Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n" + self.zram)
        S.MOUNTS.write_text(f"/dev/mapper/luks-1 / {self.kind} rw 0 0\n/dev/mapper/luks-1 {root / 'var'} {self.kind} rw 0 0\n")
        self.free = 200 * GB
        S.free_space = lambda path: self.free
        self.calls, self.fail = [], {}
        S.run = self.fake_run

    def tearDown(self):
        (S.CONF, S.DIR, S.FILE, S.STATE, S.MEMINFO, S.SWAPS, S.MOUNTS, S.run, S.free_space, S.LEAST,
         S.KEEP_FREE, S.HEALTH) = self.old
        self.tmp.cleanup()

    def fake_run(self, cmd):
        """What btrfs, mkswap, swapon and swapoff would do, as far as the code can see it."""
        self.calls.append(cmd)
        name = cmd[0] if cmd[0] != "btrfs" else f"btrfs {cmd[1]} {cmd[2]}"
        if name in self.fail:
            return 1, self.fail[name]
        if name == "btrfs subvolume create":
            Path(cmd[3]).mkdir(parents=True)
        elif name == "btrfs filesystem mkswapfile":
            size = int(cmd[cmd.index("--size") + 1].rstrip("m")) * MB
            with open(cmd[-1], "wb") as f:
                f.truncate(size)
        elif name == "swapon":
            size = Path(cmd[-1]).stat().st_size // 1024
            with S.SWAPS.open("a") as f:
                f.write(f"{cmd[-1]}                 file\t\t{size}\t\t0\t\t{cmd[cmd.index('--priority') + 1]}\n")
        elif name == "swapoff":
            S.SWAPS.write_text("".join(ln + "\n" for ln in S.SWAPS.read_text().splitlines() if not ln.startswith(cmd[-1])))
        elif name == "selinuxenabled":
            return 1, ""
        return 0, ""

    def names(self):
        return [c[0] if c[0] != "btrfs" else f"btrfs {c[1]} {c[2]}" for c in self.calls if c[0] != "selinuxenabled"]


class SizeTest(unittest.TestCase):
    def test_sizes_are_read(self):
        self.assertEqual(S.parse_size("16G"), 16 * GB)
        self.assertEqual(S.parse_size("16"), 16 * GB)
        self.assertEqual(S.parse_size("8192m"), 8 * GB)
        self.assertEqual(S.parse_size("1.5gb"), int(1.5 * GB))
        self.assertIsNone(S.parse_size("auto"))
        self.assertIsNone(S.parse_size(None))
        for off in ("off", "0", "none"):
            self.assertEqual(S.parse_size(off), 0)
        with self.assertRaises(ValueError):
            S.parse_size("plenty")

    def test_auto_follows_memory_and_the_drive(self):
        ram = 31 * GB
        self.assertEqual(S.wanted("auto", ram, 200 * GB)[0], 31 * GB)          # as much as memory
        self.assertEqual(S.wanted("auto", 64 * GB, 500 * GB)[0], 32 * GB)      # at most 32 GB
        self.assertEqual(S.wanted("auto", ram, 60 * GB)[0], 15 * GB)           # at most a quarter of the free space
        self.assertEqual(S.wanted("auto", ram, 24 * GB)[0], 4 * GB)            # and 20 GB stay free
        size, why = S.wanted("auto", ram, 21 * GB)                             # too little room: none
        self.assertEqual(size, 0)
        self.assertIn("too little", why)
        # the file already there gives its space back if it is made again: the size does not creep down
        self.assertEqual(S.wanted("auto", ram, 169 * GB, have=31 * GB)[0], 31 * GB)
        self.assertEqual(S.wanted("16G", ram, 200 * GB)[0], 16 * GB)
        self.assertEqual(S.wanted("off", ram, 200 * GB)[0], 0)
        size, why = S.wanted("64G", ram, 60 * GB)                              # more than the drive has
        self.assertEqual(size, 0)
        self.assertIn("60 GB free", why)


class BtrfsTest(Base):
    def test_the_file_is_made_once_and_switched_on_after_the_compressed_memory(self):
        state = S.ensure()
        self.assertEqual(self.names(), ["btrfs subvolume create", "btrfs filesystem mkswapfile", "swapon"])
        make = self.calls[1]
        self.assertEqual(make[make.index("--size") + 1], f"{31 * 1024}m")       # 33,300,000 kB of memory: 31 GB
        self.assertIn("clear", make)
        self.assertEqual(self.calls[-1], ["swapon", "--priority", "10", str(S.FILE)])
        self.assertTrue(state["on"])
        self.assertEqual((state["size_gb"], state["compressed_gb"], state["drive_gb"]), (31.0, 8.0, 31.0))
        self.assertEqual(json.loads(S.STATE.read_text())["on"], True)
        self.assertEqual(S.STATE.stat().st_mode & 0o777, 0o644)                 # KimiLM reads it without privilege
        priorities = {a["kind"]: a["priority"] for a in S.active()}
        self.assertGreater(priorities["zram"], priorities["file"])              # the drive only after zram is full
        # the next start: nothing is made again, and nothing is switched on twice
        self.calls.clear()
        self.assertTrue(S.ensure()["on"])
        self.assertEqual(self.names(), [])
        # after a restart the file is there but off
        S.SWAPS.write_text("Filename\tType\tSize\tUsed\tPriority\n" + self.zram)
        S.ensure()
        self.assertEqual(self.names(), ["swapon"])

    def test_another_size_makes_it_again_and_off_removes_it(self):
        S.ensure()
        self.calls.clear()
        with mock.patch("os.geteuid", return_value=0), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(S.main(["set", "16G"]), 0)
        self.assertEqual(self.names(), ["swapoff", "btrfs filesystem mkswapfile", "swapon"])
        self.assertEqual(S.file_size(), 16 * GB)
        self.assertIn("size=16G", S.CONF.read_text())
        self.assertIn("16.0 GB", out.getvalue())
        self.calls.clear()
        with mock.patch("os.geteuid", return_value=0), redirect_stdout(io.StringIO()):
            self.assertEqual(S.main(["off", "--json"]), 0)
        self.assertEqual(self.names(), ["swapoff"])
        self.assertFalse(S.FILE.exists())
        self.assertFalse(S.status()["on"])
        self.assertEqual(S.conf()["size"], "off")
        self.calls.clear()
        S.ensure()                                                             # off stays off at the next start
        self.assertEqual(self.names(), [])

    def test_a_drive_btrfs_cannot_swap_on_is_reported_and_start_up_goes_on(self):
        self.fail["btrfs filesystem mkswapfile"] = "ERROR: cannot create swapfile: multiple devices"
        with mock.patch("os.geteuid", return_value=0), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(S.main(["ensure"]), 0)                            # never a failed unit at start-up
        state = json.loads(S.STATE.read_text())
        self.assertFalse(state["on"])
        self.assertIn("one drive with one data profile", state["error"])
        self.assertIn("Problem:", out.getvalue())
        self.assertNotIn("swapon", self.names())

    def test_too_little_room_makes_none_but_keeps_one_that_is_there(self):
        self.free = 15 * GB
        state = S.ensure()
        self.assertEqual(self.names(), [])
        self.assertFalse(state["on"])
        self.assertIn("too little", state["why"])
        self.free = 200 * GB
        S.ensure()                                                             # made while there was room
        S.SWAPS.write_text("Filename\tType\tSize\tUsed\tPriority\n" + self.zram)
        self.calls.clear()
        self.free = 1 * GB                                                     # the drive filled up since
        S.KEEP_FREE, S.LEAST = 100 * GB, 100 * GB
        self.assertTrue(S.ensure()["on"])
        self.assertEqual(self.names(), ["swapon"])                             # still used; not deleted, not remade

    def test_only_root_changes_it_and_anyone_reads_it(self):
        with mock.patch("os.geteuid", return_value=1000), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(S.main(["set", "8G"]), 1)
        self.assertIn("sudo", err.getvalue())
        with mock.patch("os.geteuid", return_value=1000), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(S.main(["status", "--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["compressed_gb"], 8.0)
        with mock.patch("os.geteuid", return_value=0), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(S.main(["set", "plenty"]), 2)
        self.assertIn("not a size", err.getvalue())


class ByChoiceTest(Base):
    """0.19.0: the drive is swapped to only when someone switched it on, and never while it has problems on record."""

    def health(self, problems):
        S.HEALTH.parent.mkdir(parents=True, exist_ok=True)
        S.HEALTH.write_text(json.dumps({"ok": not problems, "problems": problems}))

    def test_nothing_is_made_until_it_is_switched_on(self):
        S.CONF.unlink()                                                        # a new computer: no configuration
        state = S.ensure()
        self.assertEqual(self.names(), [])
        self.assertFalse(state["on"])
        self.assertEqual(state["setting"], "off")
        self.assertIn("kimios-swap set auto", state["why"])
        with mock.patch("os.geteuid", return_value=0), redirect_stdout(io.StringIO()):
            self.assertEqual(S.main(["set", "auto"]), 0)
        self.assertEqual(self.names(), ["btrfs subvolume create", "btrfs filesystem mkswapfile", "swapon"])
        self.assertTrue(S.status()["on"])

    def test_a_computer_updated_from_0_18_loses_the_file_it_never_asked_for(self):
        S.ensure()                                                             # as 0.18.0 made it: 31 GB, on
        self.assertTrue(S.FILE.exists())
        S.CONF.unlink()                                                        # 0.18.0 wrote no configuration for auto
        S.SWAPS.write_text("Filename\tType\tSize\tUsed\tPriority\n" + self.zram)      # the start after the update
        self.calls.clear()
        state = S.ensure()
        self.assertEqual(self.names(), [])                                     # not switched on, not made again
        self.assertFalse(S.FILE.exists())
        self.assertFalse(state["on"])
        self.assertEqual(state["drive_gb"], 0.0)

    def test_a_drive_with_problems_on_record_is_not_swapped_to(self):
        self.health(["the file system on /dev/mapper/luks-1 has counted 3 blocks from the wrong time"])
        state = S.ensure()
        self.assertEqual(self.names(), [])                                     # no file made, nothing switched on
        self.assertFalse(state["on"])
        self.assertIn("left off", state["why"])
        self.assertIn("blocks from the wrong time", state["why"])
        self.assertNotIn("error", state)                                       # a decision, not a failure
        # a file made while the drive was sound stays off too, and stays on the drive
        self.health([])
        S.ensure()
        S.SWAPS.write_text("Filename\tType\tSize\tUsed\tPriority\n" + self.zram)
        self.health(["sda reports that it is failing (SMART)"])
        self.calls.clear()
        self.assertFalse(S.ensure()["on"])
        self.assertEqual(self.names(), [])
        self.assertTrue(S.FILE.exists())
        # the owner's word goes: health=ignore
        S.CONF.write_text("size=auto\nhealth=ignore\n")
        self.assertTrue(S.ensure()["on"])
        self.assertEqual(self.names(), ["swapon"])

    def test_no_record_or_a_clean_one_changes_nothing(self):
        self.assertTrue(S.ensure()["on"])                                      # kimi-health has not looked yet
        S.SWAPS.write_text("Filename\tType\tSize\tUsed\tPriority\n" + self.zram)
        self.health([])
        self.assertTrue(S.ensure()["on"])
        S.HEALTH.write_text("not json")
        self.assertEqual(S.drive_trouble(), [])


class OtherFilesystemTest(Base):
    kind = "ext4"

    def test_on_ext4_the_file_is_allocated_and_formatted(self):
        S.CONF.write_text("# chosen by hand\nsize=64M\n")
        state = S.ensure()
        self.assertEqual(self.names(), ["mkswap", "swapon"])
        self.assertEqual(S.FILE.stat().st_size, 64 * MB)
        self.assertEqual(S.FILE.stat().st_mode & 0o777, 0o600)
        self.assertTrue(state["on"])
        self.assertEqual(state["setting"], "64m")


class ShippedTest(unittest.TestCase):
    def test_the_service_is_shipped_and_switched_on(self):
        unit = (REPO / "system_files/usr/lib/systemd/system/kimi-swap.service").read_text()
        self.assertIn("ExecStart=/usr/libexec/kimios/kimi-swap ensure", unit)
        self.assertIn("systemd-zram-setup@zram0.service", unit)
        self.assertIn("kimi-health.service", unit)                             # 0.19.0: after the drive was looked at
        self.assertIn("RuntimeDirectoryPreserve=yes", unit)
        build = (REPO / "build_files/build.sh").read_text()
        self.assertIn("systemctl enable kimi-swap.service", build)
        self.assertIn("/usr/bin/kimios-swap", build)
        self.assertIn("/usr/libexec/kimios/kimi-swap", build)
        self.assertTrue((LIB / "kimi-swap").stat().st_mode & 0o111)

    def test_agents_see_the_swap_file_in_the_system_status(self):
        loader = importlib.machinery.SourceFileLoader("kimios_mcp", str(LIB / "kimios-mcp"))
        spec = importlib.util.spec_from_loader("kimios_mcp", loader)
        mcp = importlib.util.module_from_spec(spec)
        loader.exec_module(mcp)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "proc").mkdir()
            (root / "proc/meminfo").write_text("MemTotal: 33300000 kB\nMemAvailable: 20000000 kB\n"
                                               "SwapTotal: 40894460 kB\nSwapFree: 40000000 kB\n")
            (root / "run/kimios-swap").mkdir(parents=True)
            (root / "run/kimios-swap/status.json").write_text(json.dumps(
                {"on": True, "size_gb": 31.0, "used_gb": 0.2, "setting": "auto", "compressed_gb": 8.0,
                 "drive_gb": 31.0, "areas": []}))
            with mock.patch.object(mcp, "ROOT", root):
                memory = mcp.tool_system_status()["memory"]
        self.assertAlmostEqual(memory["swap_total_gb"], 39.0, places=0)
        self.assertEqual(memory["swap_file"], {"on": True, "size_gb": 31.0, "used_gb": 0.2, "setting": "auto",
                                               "compressed_gb": 8.0, "drive_gb": 31.0})


if __name__ == "__main__":
    unittest.main()
