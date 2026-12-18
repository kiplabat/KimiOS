"""0.19.0: is the drive (and the computer under it) keeping what is written to it?

A drive that loses or changes data does not say so. Programs crash for no reason of their own, the file system
stops being readable, and the operating system has to be installed again. KimiOS cannot repair hardware; it can
look at the three places where such a fault first shows and say so early, in words:

  btrfs    the error counters every btrfs file system keeps for its drive (writes, reads, flushes the drive did not
           confirm, corrupted blocks, blocks from the wrong time: writes the drive said it made and did not)
  SMART    what each drive reports about itself (smartctl): failing, unreadable sectors, an NVMe drive's warnings
  kernel   what the kernel logged since the computer started, and before the last shutdown: drive commands that
           failed, file-system errors, hardware errors in memory or the processor (machine checks)

`check` runs as root when the computer starts and every six hours (kimi-health.service, kimi-health.timer) and
writes /run/kimios-health/status.json. `status` is for anyone, and for agents (`system_status`). While a problem
is on record the swap file on the drive stays off (kimios_swap): memory written to a drive that changes it comes
back changed, and that ends programs that had nothing wrong with them."""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

STATE = Path("/run/kimios-health/status.json")
MOUNTS = Path("/proc/mounts")
STALE = 8 * 3600            # the timer checks every six hours: older than this, the reading is said to be old

# btrfs device stats: counter → what it means, in words
COUNTERS = {
    "write_io_errs": "writes that failed",
    "read_io_errs": "reads that failed",
    "flush_io_errs": "flushes the drive did not confirm",
    "corruption_errs": "blocks that came back changed",
    "generation_errs": "blocks from the wrong time (writes the drive reported and did not keep)",
}

# Kernel lines that name the system's own drive, file system, memory or processor: these are problems.
SYSTEM = re.compile(
    r"BTRFS:? (error|critical)|BTRFS:? warning .*(csum failed|checksum error)"
    r"|EXT4-fs error|XFS \(.*\): (Corruption|Metadata corruption|Internal error)"
    r"|\bata\d+(\.\d+)?: (exception Emask|failed command|SError)"
    r"|\bnvme\d*\w*: (I/O \d+ .*timeout|controller is down|Abort status|I/O error)"
    r"|\[Hardware Error\]|Machine check events logged|mce: .*(Uncorrected|Corrected) error", re.I)
# Lines that may be about a drive that was pulled out (a USB stick): said, not counted against the computer.
OTHER = re.compile(r"I/O error, dev|Buffer I/O error|critical medium error|Medium Error", re.I)


def run(cmd, timeout=60):
    """Run a program; (exit code, what it printed). Tests replace this."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout if p.stdout.strip() else p.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def btrfs_filesystems():
    """{device: [the places it is mounted]} for each btrfs file system (one drive is mounted in several places:
    /sysroot, /var, /var/home)."""
    out = {}
    try:
        for line in MOUNTS.read_text().splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[2] == "btrfs" and parts[1] not in out.setdefault(parts[0], []):
                out[parts[0]].append(parts[1])
    except OSError:
        pass
    return out


def btrfs_errors(mount):
    """{device: {counter: count}} for the counters that are not zero; None when btrfs could not be asked."""
    code, text = run(["btrfs", "device", "stats", mount])
    if code not in (0, 64):                         # 64: `--check` style exit when a counter is not zero
        return None
    out = {}
    for line in text.splitlines():
        m = re.match(r"\[(.+)\]\.(\w+)\s+(\d+)\s*$", line.strip())
        if m and m.group(2) in COUNTERS and int(m.group(3)):
            out.setdefault(m.group(1), {})[m.group(2)] = int(m.group(3))
    return out


def disks():
    """The drives of this computer: [{name, model, serial, size, internal}] (no zram, no loop devices)."""
    code, text = run(["lsblk", "-J", "-d", "-o", "NAME,TYPE,TRAN,RM,MODEL,SERIAL,SIZE"])
    if code:
        return []
    try:
        rows = json.loads(text).get("blockdevices") or []
    except ValueError:
        return []
    out = []
    for r in rows:
        name = str(r.get("name") or "")
        if r.get("type") != "disk" or name.startswith(("zram", "loop")):
            continue
        removable = r.get("rm") in (True, "1", 1) or (r.get("tran") or "") == "usb"
        out.append({"name": name, "model": (r.get("model") or "").strip(), "serial": (r.get("serial") or "").strip(),
                    "size": r.get("size") or "", "internal": not removable})
    return out


def smart(name):
    """What a drive reports about itself: ({state, readings…}, problems, notes). state: passed, failing or
    unknown (no smartctl, or a drive that does not answer, as many USB cases do not)."""
    if not shutil.which("smartctl"):
        return {"state": "unknown"}, [], []
    _code, text = run(["smartctl", "-j", "-H", "-A", f"/dev/{name}"])
    try:
        j = json.loads(text)
    except ValueError:
        return {"state": "unknown"}, [], []
    passed = (j.get("smart_status") or {}).get("passed")
    info = {"state": "unknown" if passed is None else ("passed" if passed else "failing")}
    problems, notes = [], []
    if passed is False:
        problems.append(f"{name} reports that it is failing (SMART)")
    for row in (j.get("ata_smart_attributes") or {}).get("table") or []:
        value = (row.get("raw") or {}).get("value") or 0
        if not isinstance(value, int) or value <= 0:
            continue
        if row.get("id") == 197:
            problems.append(f"{name} has {value} sectors it could not read and has not replaced yet")
        elif row.get("id") == 198:
            problems.append(f"{name} has {value} sectors it cannot read")
        elif row.get("id") == 5:
            notes.append(f"{name} has replaced {value} worn sectors with spares")
        elif row.get("id") == 199:
            notes.append(f"{name} has counted {value} errors on the link to the computer over its life "
                         "(its connector or cable)")
    nvme = j.get("nvme_smart_health_information_log") or {}
    if nvme.get("critical_warning"):
        problems.append(f"{name} raises a critical warning (NVMe, code {nvme['critical_warning']})")
    if nvme.get("media_errors"):
        problems.append(f"{name} has {nvme['media_errors']} errors in what it stores (NVMe media errors)")
    if isinstance(nvme.get("percentage_used"), int):
        info["worn_percent"] = nvme["percentage_used"]
        if nvme["percentage_used"] >= 100:
            notes.append(f"{name} has used all the writes its maker rates it for")
    hours = (j.get("power_on_time") or {}).get("hours")
    if isinstance(hours, int):
        info["hours_on"] = hours
    return info, problems, notes


def kernel_lines(boot):
    """(system lines, other lines) from the kernel's log of one start: 0 is this one, -1 the one before."""
    code, text = run(["journalctl", "-k", "-b", str(boot), "-p", "warning", "-o", "cat", "--no-pager"], timeout=120)
    if code:
        return [], []
    system, other = [], []
    for line in text.splitlines():
        if SYSTEM.search(line):
            system.append(line.strip()[:240])
        elif OTHER.search(line):
            other.append(line.strip()[:240])
    return system, other


def check():
    """Look everywhere once. Returns the status (see the module text) and never raises for a missing program."""
    problems, notes = [], []
    filesystems = []
    for device, mounts in btrfs_filesystems().items():
        errors, mount = None, mounts[0]
        for mount in mounts:                        # a place this service may not enter is passed over
            errors = btrfs_errors(mount)
            if errors is not None:
                break
        filesystems.append({"device": device, "mount": mount, "errors": errors or {}})
        if errors is None:
            notes.append(f"btrfs could not be asked about the file system on {device}")
        for dev, counts in (errors or {}).items():
            for counter, n in counts.items():
                problems.append(f"the file system on {dev} has counted {n} {COUNTERS[counter]}")
    drives = []
    for d in disks():
        info, bad, said = smart(d["name"])
        drives.append({**d, **info})
        # a drive that is plugged in (a USB stick, an external drive) is said, not held against the computer
        (problems if d["internal"] else notes).extend(bad)
        notes.extend(said)
    if drives and not shutil.which("smartctl"):
        notes.append("smartctl is not installed: the drives were not asked about themselves")
    now, other_now = kernel_lines(0)
    before, _other_before = kernel_lines(-1)
    if now:
        problems.append(f"the kernel has logged {len(now)} drive, file-system or hardware errors since the "
                        f"computer started, the first: {now[0]}")
    if before:
        problems.append(f"the kernel logged {len(before)} drive, file-system or hardware errors before the last "
                        f"shutdown, the last: {before[-1]}")
    if other_now:
        notes.append(f"{len(other_now)} read or write errors on a drive since the computer started (also logged "
                     f"when a USB drive is pulled out), the first: {other_now[0]}")
    return {"ok": not problems, "checked": int(time.time()), "problems": problems, "notes": notes,
            "drives": drives, "filesystems": filesystems,
            "kernel": {"this_start": len(now), "last_start": len(before), "lines": (now[:4] + before[-4:])}}


def save(state):
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.chmod(tmp, 0o644)
        os.replace(tmp, STATE)
    except OSError:
        pass
    return state


def load():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return None


def say(state):
    if state is None:
        print("Drive health: not checked yet (sudo kimios-health check)")
        return
    age = max(0, int(time.time()) - int(state.get("checked") or 0))
    when = f"{age // 60} min ago" if age < 7200 else f"{age // 3600} h ago"
    old = " (an old reading: sudo kimios-health check)" if age > STALE else ""
    if state.get("ok"):
        print(f"Drive health: no problems found, checked {when}{old}")
    else:
        print(f"Drive health: PROBLEMS, checked {when}{old}")
        for p in state.get("problems") or []:
            print(f"  - {p}")
        print("  Copy what matters to another drive now. Hardware that reports errors loses data without warning;\n"
              "  the swap file on the drive stays off meanwhile. After a repair, `sudo btrfs device stats -z /var`\n"
              "  sets the file system's counters back to zero.")
    for n in state.get("notes") or []:
        print(f"  note: {n}")
    for d in state.get("drives") or []:
        label = " ".join(x for x in (d.get("model"), d.get("size")) if x) or "drive"
        where = "" if d.get("internal") else ", plugged in"
        print(f"  {d['name']}: {label}{where}, SMART {d.get('state', 'unknown')}")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    cmd = argv[0] if argv else "status"
    if cmd == "check":
        if os.geteuid() != 0:
            print("Asking the drives about themselves needs root: sudo kimios-health check", file=sys.stderr)
            return 1
        state = save(check())
        for p in state["problems"]:
            print(f"<3>kimi-health: {p}", file=sys.stderr)          # priority 3 (error) in the journal
    elif cmd == "status":
        state = load()
    else:
        print("kimios-health status | check        add --json for the readings alone", file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(state))
    else:
        say(state)
    if cmd == "status" and state is not None and not state.get("ok"):
        return 3
    return 0            # `check` runs at start-up and by timer: a problem is reported, not a failed unit
