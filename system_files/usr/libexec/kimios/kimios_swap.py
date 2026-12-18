"""0.18.0: virtual memory on the drive (docs/SCOPE.md, Phase 1: KimiLM on its own operating system).

Fedora gives a computer compressed memory to swap into (zram, at most 8 GB) and no swap on the drive. KimiOS adds
a swap file on the drive, used only after the compressed memory is full (a lower priority), so that programs can
hold more than the computer's memory and the memory itself is left to the models.

What this is for, and what it is not. A model's file is not kept in swap: llama.cpp maps it from the drive, and
the kernel reads the parts in use and drops them again when memory is short. Swap holds the other kind of memory:
what programs wrote themselves (a model's context, the browser, KimiLM). With swap on the drive, that memory can
move out of the way of a model that is larger than memory, and a moment of shortage slows the computer down
instead of ending a model server.

The file: /var/swap/swapfile (its own subvolume on btrfs, so snapshots never hold it). On an encrypted drive it is
inside the encryption. Size: `size=` in /etc/kimios/swap.conf: "auto" is as much as the computer's memory, at
most 32 GB, at most a quarter of the drive's free space, and never leaving under 20 GB free. "off" removes it.
Nothing here supports hibernation.

0.19.0: off unless it is switched on (`sudo kimios-swap set auto`), and left off while kimi-health has a problem
with the drive or the computer on record. Swap is memory kept on the drive with nothing to check it by: a drive
that loses or changes what is written returns changed memory, and programs with nothing wrong with them end
(the first one being the start of a kernel panic). A computer updated from 0.18.0 that never chose a size has its
swap file removed at the next start; `health=ignore` in the configuration uses the drive whatever its record."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

CONF = Path("/etc/kimios/swap.conf")
DIR = Path("/var/swap")
FILE = DIR / "swapfile"
STATE = Path("/run/kimios-swap/status.json")
HEALTH = Path("/run/kimios-health/status.json")      # 0.19.0: kimi-health's record of the drive (kimios_health)
DEFAULT = "off"                                      # 0.19.0: the drive is swapped to by choice (0.18.0: auto)
MEMINFO, SWAPS, MOUNTS = Path("/proc/meminfo"), Path("/proc/swaps"), Path("/proc/mounts")
PRIORITY = 10               # after zram (100), before a swap with no priority (negative)
GB = 2**30
CAP, QUARTER, KEEP_FREE, LEAST = 32 * GB, 4, 20 * GB, 2 * GB


def run(cmd):
    """Run a program; (exit code, what it printed). Tests replace this."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{type(exc).__name__}: {exc}"


def conf():
    out = {"size": DEFAULT}
    try:
        for line in CONF.read_text().splitlines():
            line = line.split("#")[0].strip()
            if "=" in line:
                k, v = line.split("=", 1)
                out[k.strip().lower()] = v.strip().lower()
    except OSError:
        pass
    return out


def parse_size(text):
    """Bytes for "16G", "16", "8192M"; None for "auto"; 0 for "off"."""
    text = str(text or "auto").strip().lower()
    if text in ("auto", ""):
        return None
    if text in ("off", "no", "none", "0"):
        return 0
    unit = GB
    if text.endswith(("g", "gb", "gib")):
        text = text.rstrip("bi").rstrip("g")
    elif text.endswith(("m", "mb", "mib")):
        text, unit = text.rstrip("bi").rstrip("m"), 2**20
    try:
        return max(0, int(float(text) * unit))
    except ValueError:
        raise ValueError(f"not a size: {text!r} (use for example 16G, auto or off)") from None


def memory():
    try:
        for line in MEMINFO.read_text().splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def filesystem(path):
    """The kind of file system `path` is on (btrfs, ext4, xfs, …), from the mount table."""
    best, kind = "", ""
    try:
        target = os.path.realpath(path)
        for line in MOUNTS.read_text().splitlines():
            parts = line.split()
            if len(parts) >= 3 and (target == parts[1] or target.startswith(parts[1].rstrip("/") + "/")) \
                    and len(parts[1]) >= len(best):
                best, kind = parts[1], parts[2]
    except OSError:
        pass
    return kind


def free_space(path):
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    usage = shutil.disk_usage(p)
    return usage.free


def file_size():
    try:
        return FILE.stat().st_size
    except OSError:
        return 0


def wanted(setting, ram, free, have=0):
    """(bytes, why): how large the swap file should be. `free` is the drive's free space now, `have` the size of
    the file already there (its space comes back if it is made again)."""
    room = free + have
    size = parse_size(setting)
    if size == 0:
        return 0, "off: `sudo kimios-swap set auto` (or a size, as 16G) switches it on"
    if size is None:
        size = min(ram, CAP, room // QUARTER, room - KEEP_FREE)
        size = (size // GB) * GB
        if size < LEAST:
            return 0, (f"the drive has {room / GB:.0f} GB free: too little for a swap file that leaves "
                       f"{KEEP_FREE // GB} GB (set size= in /etc/kimios/swap.conf to choose one yourself)")
        return size, "auto: as much as memory, at most 32 GB and a quarter of the free space"
    if size > room - 5 * GB:
        return 0, f"{size / GB:.0f} GB was asked for and the drive has {room / GB:.0f} GB free"
    return size, "set in /etc/kimios/swap.conf"


def active():
    """The swap areas in use now: [{name, kind, size, used, priority}] (sizes in bytes)."""
    out = []
    try:
        for line in SWAPS.read_text().splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 5:
                out.append({"name": parts[0], "kind": "zram" if "zram" in parts[0] else parts[1],
                            "size": int(parts[2]) * 1024, "used": int(parts[3]) * 1024, "priority": int(parts[4])})
    except (OSError, ValueError):
        pass
    return out


def is_on():
    return any(a["name"] == str(FILE) for a in active())


def drive_trouble():
    """0.19.0: the problems kimi-health has on record ([] when there are none, when it has not looked, or when
    the configuration says health=ignore)."""
    if conf().get("health") == "ignore":
        return []
    try:
        return [str(p) for p in json.loads(HEALTH.read_text()).get("problems") or []]
    except (OSError, ValueError, AttributeError):
        return []


def make(size):
    """Create the swap file. Returns an error text, or None."""
    kind = filesystem(DIR.parent)
    if kind == "btrfs":
        if not DIR.exists():
            code, out = run(["btrfs", "subvolume", "create", str(DIR)])      # snapshots do not include it
            if code:
                return f"could not make the folder for the swap file: {out}"
        # one command since btrfs-progs 6.1: no copy-on-write, no compression, the swap signature written
        code, out = run(["btrfs", "filesystem", "mkswapfile", "--size", f"{size // 2**20}m", "--uuid", "clear", str(FILE)])
        if code:
            return ("btrfs could not make a swap file here (it needs a file system on one drive with one data "
                    f"profile): {out}")
    else:
        try:
            DIR.mkdir(parents=True, exist_ok=True)
            fd = os.open(FILE, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
            try:
                os.posix_fallocate(fd, 0, size)
            finally:
                os.close(fd)
        except OSError as exc:
            return f"could not make the swap file: {exc}"
        code, out = run(["mkswap", str(FILE)])
        if code:
            return f"mkswap failed: {out}"
    try:
        os.chmod(FILE, 0o600)
        os.chmod(DIR, 0o700)
    except OSError:
        pass
    if shutil.which("selinuxenabled") and run(["selinuxenabled"])[0] == 0:
        run(["chcon", "-t", "swapfile_t", str(FILE)])       # without it SELinux refuses swapon
    return None


def remove():
    if is_on():
        code, out = run(["swapoff", str(FILE)])
        if code:
            return f"swapoff failed (is memory too full to bring it back?): {out}"
    try:
        FILE.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return f"could not delete the swap file: {exc}"
    return None


def status(error=None, why=None):
    areas = active()
    mine = next((a for a in areas if a["name"] == str(FILE)), None)
    out = {"file": str(FILE), "on": bool(mine), "size_gb": round((mine or {}).get("size", file_size()) / GB, 1),
           "used_gb": round((mine or {}).get("used", 0) / GB, 2), "setting": conf().get("size", DEFAULT),
           "memory_gb": round(memory() / GB, 1),
           "compressed_gb": round(sum(a["size"] for a in areas if a["kind"] == "zram") / GB, 1),
           "drive_gb": round(sum(a["size"] for a in areas if a["kind"] != "zram") / GB, 1),
           "areas": areas}
    if why:
        out["why"] = why
    if error:
        out["error"] = error
    return out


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


def ensure():
    """Bring the swap file to what the configuration asks for and switch it on. Never fails the start of the
    computer: what went wrong is in the status."""
    try:
        size, why = wanted(conf().get("size"), memory(), free_space(DIR), file_size())
    except ValueError as exc:
        return save(status(error=str(exc)))
    have = file_size()
    error = None
    if size == 0 and have and parse_size(conf().get("size")) == 0:     # off, or never switched on: remove it
        return save(status(error=remove(), why=why))
    trouble = drive_trouble()
    if trouble and not is_on() and (size or have):               # 0.19.0: not onto a drive with problems on record
        return save(status(why=f"left off: kimios-health has a problem on record ({trouble[0]}). Memory swapped "
                               "to a drive that loses or changes data ends running programs. To use the drive "
                               "anyway: health=ignore in /etc/kimios/swap.conf"))
    if size == 0:                                                # too little room: keep what is there
        if have and not is_on():
            code, out = run(["swapon", "--priority", str(PRIORITY), str(FILE)])
            error = None if code == 0 else f"swapon failed: {out}"
        return save(status(error=error, why=why))
    if have and abs(have - size) > 64 * 2**20:                   # a new size: make it again
        error = remove()
        have = 0 if not error else have
    if not have and not error:
        error = make(size)
        if error:
            try:
                FILE.unlink()
            except OSError:
                pass
    if not error and not is_on():
        code, out = run(["swapon", "--priority", str(PRIORITY), str(FILE)])
        if code:
            error = f"swapon failed: {out}"
    return save(status(error=error, why=why))


def set_size(text):
    parse_size(text)                                             # refuse a size that cannot be read
    CONF.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    try:
        lines = [ln for ln in CONF.read_text().splitlines() if not ln.split("#")[0].strip().lower().startswith("size")]
    except OSError:
        lines = ["# KimiOS virtual memory (kimios-swap): size=auto, size=16G or size=off (off when not set)"]
    CONF.write_text("\n".join(lines + [f"size={str(text).strip()}"]) + "\n")
    return ensure()


def say(state):
    if state.get("error"):
        print(f"Problem: {state['error']}")
    on = "on" if state["on"] else "off"
    print(f"Swap file on the drive: {on}, {state['size_gb']} GB at {state['file']} ({state['used_gb']} GB in use), "
          f"setting: {state['setting']}")
    if state.get("why"):
        print(f"  {state['why']}")
    print(f"Memory {state['memory_gb']} GB; compressed memory (zram) {state['compressed_gb']} GB; swap on the "
          f"drive {state['drive_gb']} GB")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    argv = [a for a in argv if a != "--json"]
    cmd = argv[0] if argv else "status"
    if cmd in ("ensure", "set", "off") and os.geteuid() != 0:
        print("This changes the computer's swap: run it with sudo.", file=sys.stderr)
        return 1
    try:
        if cmd == "ensure":
            state = ensure()
        elif cmd == "set" and len(argv) == 2:
            state = set_size(argv[1])
        elif cmd == "off":
            state = set_size("off")
        elif cmd == "status":
            state = status()
        else:
            print("kimios-swap status | set SIZE (16G, auto) | off        add --json for the readings alone",
                  file=sys.stderr)
            return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if as_json:
        print(json.dumps(state))
    else:
        say(state)
    return 0            # `ensure` runs at start-up: a problem is reported, not a failed unit
