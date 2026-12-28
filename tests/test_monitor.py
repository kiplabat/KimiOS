"""0.22.0: an external monitor as a real device behind the guard, with a stand-in for ddcutil that behaves like one."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LIB = REPO / "system_files/usr/libexec/kimios"
sys.path.insert(0, str(LIB))
import kimios_envelope as E  # noqa: E402

DRIVER = {"read": [{"command": "GET 10", "pattern": r"VCP 10 C (?P<brightness>\d+) \d+"}, {"command": "GET 12", "pattern": r"VCP 12 C (?P<contrast>\d+) \d+"}],
          "write": {"brightness": {"command": "SET 10 {value}"}, "contrast": {"command": "SET 12 {value}"}}}
FAKE = '''#!{python}
import json, sys
f = "{state}"; s = json.load(open(f)); a = sys.argv[1:]
s["calls"].append(a); json.dump(s, open(f, "w"))
assert a[:3] == ["--noconfig", "--bus", "4"], a
if a[3] == "getvcp":
    if a[4] not in s["vcp"]:
        print("VCP", a[4], "ERR"); sys.exit(1)
    print("VCP", a[4], "C", s["vcp"][a[4]], 100)
else:
    s["vcp"][a[4]] = int(a[5]); json.dump(s, open(f, "w"))
'''


def make_edid(model="HP M27fw", serial="3CM1230ABC"):
    d = bytearray(128)
    d[:8] = b"\x00\xff\xff\xff\xff\xff\xff\x00"
    d[8:12] = bytes([(8 << 2) | (16 >> 3), ((16 & 7) << 5) | 14, 0x5A, 0x36])      # HPN, 365a
    for at, tag, text in ((72, 0xFC, model), (90, 0xFF, serial)):
        d[at:at + 18] = b"\0\0\0" + bytes([tag, 0]) + (text + "\n").encode().ljust(13)[:13]
    return bytes(d)


class Monitor(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.root = self.tmp / "root"
        bus = self.root / "sys/devices/pci/i2c-4"
        bus.mkdir(parents=True)
        for name, data, link in (("card1-HDMI-A-1", make_edid(), bus), ("card1-eDP-1", make_edid("Built-in", ""), bus), ("card1-DP-1", b"", None)):
            con = self.root / "sys/class/drm" / name
            con.mkdir(parents=True)
            (con / "edid").write_bytes(data)
            if link:
                (con / "ddc").symlink_to(link)
        self.state = self.tmp / "state.json"
        self.state.write_text(json.dumps({"vcp": {"10": 75, "12": 50, "D6": 1}, "calls": []}))
        fake = self.tmp / "ddcutil"
        fake.write_text(FAKE.format(python=sys.executable, state=self.state))
        fake.chmod(0o755)
        self.env = {"KIMIOS_DDCUTIL": str(fake), "KIMIOS_DEV_ROOT": str(self.root), "KIMIOS_DEVICES_DIR": str(self.tmp / "devices"),
                    "KIMIOS_UDEV_RULES": str(self.tmp / "71.rules"), "KIMIOS_NO_UDEVADM": "1", "KIMIOS_ALLOW_USER": "1"}
        os.environ["KIMIOS_DDCUTIL"] = str(fake)

    def tearDown(self):
        os.environ.pop("KIMIOS_DDCUTIL", None)

    def cli(self, *args):
        return subprocess.run([sys.executable, str(LIB / "kimios-device"), *args], capture_output=True, text=True, env={**os.environ, **self.env})

    def vcp(self):
        return json.loads(self.state.read_text())["vcp"]

    def test_the_monitor_is_found_by_what_it_says_and_the_built_in_screen_is_left_alone(self):
        found = E.monitors(self.root)
        self.assertEqual([(m["maker"], m["model"], m["serial"], m["bus"], m["connector"]) for m in found], [("HPN", "HP M27fw", "3CM1230ABC", "4", "HDMI-A-1")])

    def test_only_three_levels_can_be_touched_and_nothing_is_written_twice(self):
        t = E.DdcTransport("ddc:4")
        t.GAP = 0
        self.assertEqual(t.exchange("GET 10"), "VCP 10 C 75 100")
        for bad in ("SET D6 5", "SET 60 15", "SET 04 1", "GET D6", "SET 10 101", "SET 10 -1", "SET 10 5 6", "SET 10 40; reboot", "setvcp 10 1"):
            self.assertTrue(t.exchange(bad).startswith("ERR"), bad)
        self.assertEqual(self.vcp(), {"10": 75, "12": 50, "D6": 1})
        self.assertEqual((t.exchange("SET 10 40"), t.exchange("SET 10 40")), ("OK 40", "OK 40"))
        self.assertEqual(sum("setvcp" in c for c in json.loads(self.state.read_text())["calls"]), 1)

    def test_from_the_monitor_to_a_shared_driver(self):
        reg = json.loads(self.cli("monitor").stdout)
        self.assertEqual(reg["id"], "hp-m27fw")
        self.assertEqual(set(reg["datasheet"]["outputs"]), {"brightness", "contrast"})          # it has no loudspeaker
        self.assertEqual(E.check_datasheet({**reg["datasheet"], "id": reg["id"]}), [])
        (self.tmp / "m.json").write_text(json.dumps(reg))
        out = self.cli("register", str(self.tmp / "m.json"))
        self.assertIn("Registered hp-m27fw", out.stdout, out.stderr)
        self.assertIn('SUBSYSTEM=="i2c-dev"', (self.tmp / "71.rules").read_text())
        old, E.DEV_ROOT = E.DEV_ROOT, self.root
        env = E.Envelope(self.tmp / "none", self.tmp / "state", real_dir=self.tmp / "devices")
        try:
            env.scan()
            transport = env.devices["hp-m27fw"]["transport"]
            transport.GAP = 0
            tested = env.handle({"op": "driver_test", "device": "hp-m27fw", "manifest": DRIVER})
            self.assertTrue(tested["passed"], tested)
            self.assertEqual(self.vcp()["10"], 75)                                               # the test moves nothing
            env.handle({"op": "driver_promote", "device": "hp-m27fw", "manifest": DRIVER, "_thread": False})
            run = env.runs["hp-m27fw"]
            run.tick(0)
            self.assertEqual(self.vcp()["10"], 75)                                               # it rests where it is
            s = json.loads(self.state.read_text())
            s["vcp"]["10"] = 33                                                                  # a hand on the monitor's own buttons
            self.state.write_text(json.dumps(s))
            run.tick(10), run.tick(20)
            self.assertEqual(self.vcp()["10"], 33)
            run.start_experiment([{"set": {"brightness": 90}, "seconds": 40}], now=20)
            run.tick(21)
            self.assertEqual(self.vcp()["10"], 53)                                               # at most a fifth of the way a second
            run.tick(30), run.tick(70), run.tick(80)
            self.assertEqual(self.vcp()["10"], 90)                                               # … and stays there afterwards
            run.start_experiment([{"set": {"brightness": 0}, "seconds": 40}], now=80)
            run.tick(120)
            self.assertEqual(self.vcp()["10"], 10)                                               # never black
            import kimios_share as S
            entry = S.make_entry("driver", env.devices["hp-m27fw"]["datasheet"], DRIVER, {"test": "passed", "checks": 4, "on": "device"}, version="0.22.0")
            self.assertEqual((entry["slug"], entry["shape"]["outputs"]), ("hp-m27fw-monitor-ddc-ci", ["brightness", "contrast"]))
            self.assertNotIn("3CM1230ABC", json.dumps(entry))                                    # whose monitor it is stays here
        finally:
            E.DEV_ROOT = old

    def test_unplugged_and_ddc_switched_off_are_said(self):
        os.environ["KIMIOS_DDCUTIL"] = "/bin/false"
        with self.assertRaisesRegex(E.EnvelopeError, "DDC/CI switched on"):
            E.DdcTransport("ddc:4").exchange("GET 10")
        self.assertIsNone(E.resolve_port({"id": "x", "monitor": {"maker": "DEL", "product": "0001"}}, self.root))


if __name__ == "__main__":
    unittest.main()
