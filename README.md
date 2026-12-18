# KimiOS

An LLM-native operating system. KimiOS is what [KimiLM](https://github.com/kiplabat/KimiLM) becomes
when it owns the whole machine: it boots into KimiLM, keeps models from taking the system down,
describes the hardware it finds, and, in later phases, writes drivers and learns to control devices
it has never seen.

It is built on [Fedora bootc](https://docs.fedoraproject.org/en-US/bootc/): the system is a container
image that is replaced as a whole and can be rolled back with one reboot.

**Status:** Phase 1 done; Phase 2 started (the tool server, a first software registry). See
[docs/SCOPE.md](docs/SCOPE.md) for the full plan.

> **Kimi — We are here.** KimiOS and KimiLM were opened to the world on 4 December 2026, the day Kimi was born.
> [Read the story](STORY.md).

## Try it

On a machine running Fedora Silverblue 45:

```bash
sudo bootc switch ghcr.io/kiplabat/kimios:latest
sudo systemctl reboot
```

Choose the **KimiOS** session on the login screen. To go back: `sudo bootc rollback`.

KimiLM's **Performance** window shows the computer's use live (processor, graphics, memory, network, disks,
temperatures, power). On KimiOS the `kimi-telemetry` service adds what only the system can read and writes it to
`/run/kimios/telemetry.json` once a second: how busy an Intel GPU really is (its i915 counters, not just its clock),
processor and graphics power from RAPL, fans, slowing down for heat, and KimiLM's memory slice. To look yourself:

```bash
/usr/libexec/kimios/kimi-telemetry --once        # as root for power and GPU busy time
systemctl status kimi-telemetry
```

### Virtual memory on the drive (0.18.0)

Fedora swaps into compressed memory only (zram, at most 8 GB). KimiOS can add a swap file on the drive at
`/var/swap/swapfile`, used after the compressed memory is full: as large as the computer's memory, at most 32 GB,
at most a quarter of the drive's free space, and never leaving under 20 GB free. On an encrypted drive it is
inside the encryption.

Since 0.19.0 it is **off until you switch it on**, and it stays off while `kimios-health` has a problem on
record. Swap is memory kept on the drive with nothing to check it by: a drive that loses or changes what is
written to it gives changed memory back, and programs that had nothing wrong with them end. Switch it on for a
drive you trust. A computer updated from 0.18.0 that never chose a size has its swap file removed at the next
start.

```bash
kimios-swap status            # what is on, how large, how much is in use
sudo kimios-swap set auto     # switch it on (or a size: 16G)
sudo kimios-swap off          # remove it
```

What it does for models: a model's file is mapped from the drive and is never in swap; the kernel reads the parts
in use and drops them when memory is short. That is what lets a sparse (mixture-of-experts) model larger than
memory run at all. The swap file holds the other memory (a model's context, KimiLM, the browser), so that it can
move out of the way of a large model, and a moment of shortage slows the computer down instead of ending a model
server. The drive is far slower than memory: a model whose working parts do not fit in memory is slow whatever
the swap. KimiLM's slice still keeps models to 70 % of memory (`kimilm.slice`).

### Drive health, and a computer that stops answering (0.19.0)

A drive that loses or changes data does not say so: programs crash, the file system stops being readable, and the
system has to be installed again. `kimi-health` looks where such a fault first shows, when the computer starts and
every six hours: the error counters btrfs keeps for its drive, what each drive reports about itself (SMART), and
the drive, file-system and hardware errors in the kernel's log of this start and of the one before.

```bash
kimios-health                 # no problems found, or the problems in words (exit code 3 when there are any)
sudo kimios-health check      # look again now
journalctl -k -b -1 -p err    # what the kernel logged before the last shutdown
```

Agents see the same in `system_status` (`drive_health`). With a problem on record: copy what matters to another
drive first, then find the cause (`sudo smartctl -a /dev/sda`, the firmware's memory test). btrfs keeps its
counters until they are set back: `sudo btrfs device stats -z /var` after a repair.

When the computer stops answering, do not hold the power button: that cuts the drive off in the middle of its
writes. Hold **Alt** and **PrtSc** (SysRq) and press a letter; the kernel hears it whatever the desktop is doing:

- **F** ends the program that uses the most memory. This is usually enough when a model has filled the memory.
- **S**, then **U**, then **B** saves what is in memory, makes the drives read-only and restarts.

See what KimiOS found on the machine:

```bash
cat /var/lib/kimios/hardware.json
```

## What agents can do on KimiOS

KimiLM connects to `kimios-mcp`, KimiOS's tool server, by itself (Plugins & connectors → KimiOS). Agents can
then look up the hardware (and what any device without a driver would need), what the machine has shown it can
do (its models' measured speeds and scores), how busy it is right now (processor, graphics, watts, heat), the installed apps and what they open, memory, battery, temperatures, network and
disks, drives, logs and the installed KimiOS versions; and, with your approval where KimiLM asks for it, open
files and apps, change allowed desktop settings (each change reports the old value), mount drives, show
notifications and install or remove Flathub apps. For devices that heat, cool or move, agents can learn how a
device responds from recorded data, tune a controller and try it in simulation first (`control_*` tools).

Devices you plug in (0.8.0, with KimiLM 2.29.0): phones (adb), Raspberry Pi and other boards, sensors, displays,
keyboard-and-mouse dongles, sound and Bluetooth devices are announced when they arrive and shown in KimiLM's
Devices with their drivers and what they can do; agents use them through `devices` and `device_control`. KimiOS
gives the signed-in user access to them (`70-kimios-devices.rules`) and ships adb, libimobiledevice and ddcutil.
Programs an agent needs and that are not installed go into KimiLM's own toolbox (`kimilm-tools`), with no password;
the toolbox is made in the background after the first login (`kimios-toolbox.service`).

Control panels and games (0.16.0, with KimiLM 2.34.0): describe a panel for a device (sliders, switches, live
charts; for a device the guard runs, the targets you set become a controller the guard checks and holds) or a game
(2D or 3D, with the computer as a player), and a model builds it as an app in KimiLM's Apps. Every rebuild is a new
version and the old ones stay. An app put in the computer's apps menu is a desktop entry that KimiOS's software
registry lists, so agents can open it with `launch_app`; game controllers' full reports are given to the
signed-in session (`70-kimios-devices.rules`).

Making devices do what you ask (0.9.0): `kimi-simbench` runs simulated devices (a two-compartment fridge, a heated
room, an air sensor) on serial ports, and `kimi-envelope` is the guard between them and agents. An agent reads a
device's datasheet, writes its driver as a manifest and tests it, records step experiments, fits a model, checks
a controller (for example "top at 4 °C, bottom at −18 °C") and starts it; the guard applies the datasheet's limits
on every tick whatever is asked, and falls back to the device's own controller, or to safe values, when
something fails. Tools: `bench`, `driver`, `bench_experiment`, `controller`, `bench_event`. Watch it in KimiLM's
Devices. Remove the simulations with `sudo systemctl disable --now kimi-simbench`.

Real devices (0.10.0): `kimios-device template` prints a datasheet to fill in; `sudo kimios-device register FILE`
registers the device (its port then belongs to the envelope alone, at `/dev/kimios/<id>`); `kimios-device list`;
`sudo kimios-device unregister ID`. Agents then work with it exactly as with a simulated one, and KimiLM asks you
before anything that moves it.

Installer (0.12.0): Actions → *Build KimiOS installer ISO* → *Run workflow* builds an x86_64 ISO (a workflow artifact).
It asks for the disk and the user; it never installs to the first disk it finds. See docs/SCOPE.md §4.

What is installed and what it can do (0.12.0): `kimios-registry search convert pdf` lists the apps, commands,
services, D-Bus services and plugins that match, each with how to use it; `kimios-registry describe commands tar`
shows a program's options from its manual. Agents ask the same through the `software` tool.

Snapshots and undo (0.11.0): before an unattended task changes files, or before software is removed, KimiLM takes a
snapshot of your home folder (instant on btrfs, through `kimi-snapshot`; elsewhere the folders the action names are
copied). `kimios-snapshot changes latest ~/Documents` lists what was added, changed and removed since;
`kimios-snapshot restore ID ~/Documents/report.md` puts it back (the current version is kept beside it). Agents use
the `snapshot` tool. If the simulated devices are missing after updating from 0.9.0, run
`sudo systemctl restart kimios-envelope-setup kimi-simbench kimi-envelope` (0.11.0 does this at boot).

## Headless (0.15.0)

`ghcr.io/kiplabat/kimios-headless` is KimiOS without a desktop, for a box that sits somewhere and is used from
another computer. On a machine that already runs KimiOS, switch it, then reboot:

```bash
sudo bootc switch --enforce-container-sigpolicy ghcr.io/kiplabat/kimios-headless:latest && systemctl reboot
```

Leave out `--enforce-container-sigpolicy` if signature checking was never turned on on that machine. The same
command with `kimios` instead of `kimios-headless` switches back to the desktop.

After the reboot, sign in on its screen or over SSH (`ssh you@<name>.local`) and run `kimios-headless setup`. It
prints two lines for the computer you use:
- an `ssh -N -L 8765:localhost:8765 …` tunnel;
- a `http://localhost:8765/?token=…` link to open there.

KimiLM listens on the box itself only; the tunnel is the way in. Other commands:
- `kimios-headless url` shows the lines again;
- `rotate` makes a new token;
- `status`, `logs`, `stop`.

## Develop

```bash
python3 -m unittest discover -s tests -v   # tests, no root needed
podman build -t kimios .                    # build the image
```

Every push to `main` builds the image and pushes it to `ghcr.io/kiplabat/kimios`.

## Licence

Apache-2.0 ([LICENSE](LICENSE)), the same as the bootc tooling KimiOS builds on and as
[kimios-registry](https://github.com/kiplabat/kimios-registry). Contributions are accepted under it.
