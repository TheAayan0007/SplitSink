# Split Wired Audio (`split_wired_audio.py`)

Split wired 3.5mm headphones and built-in laptop speakers into **two independent audio output devices (Sinks)** on Linux (PipeWire & PulseAudio).

This allows you to route individual applications to different wired outputs simultaneously—for example, playing **Spotify** through your wired headphones while playing **Chrome** or system audio through your laptop speakers—using your desktop environment's built-in per-application audio switcher (such as KDE Plasma's three-dots menu or `pavucontrol`).

---

## Why This Happens on Linux

By default, Linux desktop audio servers (PipeWire / PulseAudio) only let you route apps per-application across separate **Sinks** (independent audio devices):

* **Bluetooth / USB Headphones:** Have their own Digital-to-Analog Converter (DAC), so Linux registers them as a second sound card (**2 Sinks** = per-app routing works).
* **Wired 3.5mm Headphones (Default):** Connect to the same onboard Intel/Realtek HDA sound card as your built-in speakers. By default, ALSA combines both outputs onto a single playback PCM stream (`hw:0,0`) with **Auto-Mute Mode** enabled—exposing them as two mutually exclusive **Ports** on **1 Sink**.

### How This Tool Solves It
Many modern laptop HDA codecs (such as Realtek `ALC236`, `ALC256`, `ALC295`, `ALC3204`) actually contain **two separate internal analog DACs**. 

`split_wired_audio.py` enables the Linux HDA driver's `indep_hp` (Independent Headphone) hint, which separates the headphone jack onto a second hardware ALSA PCM device (`Alt Analog`, e.g., `hw:0,2`), disables Auto-Mute, and configures a custom ALSA Card Profile (ACP) so PipeWire/PulseAudio exposes **Speakers** and **Wired Headphones** as two completely independent Sinks with separate hardware volume and mute controls.

---

## Features

* **Hardware & Codec Inspector (`--check`):** Parses `/proc/asound/card*/codec#*` to verify whether your sound chip has distinct DACs for Speakers and Headphones before making any changes.
* **Safe Live Testing:** Tests `indep_hp = true` dynamically via sysfs (`/sys/class/sound/hwC*D*/reconfig`) before writing permanent system files.
* **Auto-Dependency Handling:** Automatically detects and installs missing CLI tools (`alsa-utils`, `pulseaudio-utils`, `udev`) across `apt`, `dnf`, `pacman`, and `zypper`.
* **Reboot-Persistent Setup (`--apply`):** Installs an HDA firmware patch, `modprobe` config, custom ALSA Card Profile (ACP) paths/profile-sets, and `udev` rules—and updates `initramfs` if `snd-hda-intel` is bundled inside it.
* **Clean One-Command Rollback (`--revert`):** Tracks every created file in `/etc/split-wired-audio/manifest.json` and cleanly removes all changes, restoring your default stereo profile.

---

## Requirements

* **OS:** Linux (Kali Linux, Debian, Ubuntu, Fedora, Arch, openSUSE, etc.)
* **Audio Server:** PipeWire (with WirePlumber) or PulseAudio
* **Hardware:** Dual-DAC HDA sound codec (Intel HDA / Realtek ALC series) with kernel support for `CONFIG_SND_HDA_RECONFIG` and `CONFIG_SND_HDA_PATCH_LOADER` (enabled by default on standard distro kernels)
* **Python:** Python 3.9+
* **Privileges:** `sudo` / root access (for `--apply` and `--revert`)

---

## Usage

### 1. Diagnostic Check (Read-Only)
Inspect your sound card, DAC nodes, ALSA mixer controls, and kernel flags without modifying anything:

```bash
python3 split_wired_audio.py --check
```

If your hardware supports splitting, the output will report:
`FEASIBILITY ON THIS HARDWARE: SUPPORTED`

### 2. Apply the Split Configuration
Test the split live and install reboot-persistent configuration files:

```bash
python3 split_wired_audio.py --apply
```

*(Optional)* Skip the confirmation prompt with `-y`:
```bash
python3 split_wired_audio.py --apply -y
```

Once complete:
1. Open your desktop **Sound Settings** (or `pavucontrol`).
2. You will now see **Speakers** and **Wired Headphones** listed as two separate output devices simultaneously.
3. Click the **three-dots menu** (or output dropdown) next to any running application (e.g., Spotify, Chrome, VLC) to route it independently.

### 3. Revert to Default Behavior
Remove all generated files, re-enable Auto-Mute Mode, and restore the original combined stereo profile:

```bash
python3 split_wired_audio.py --revert
```
*(A reboot is recommended after reverting to completely unload the boot-time HDA firmware patch from kernel memory.)*

---

## Files Created on `--apply`

All modifications are recorded in `/etc/split-wired-audio/manifest.json` so `--revert` can cleanly undo them:

| File Path | Purpose |
| :--- | :--- |
| `/lib/firmware/hda-indep-hp.fw` | HDA codec firmware patch setting `[hint] indep_hp = true` for your codec's Vendor/Subsystem ID. |
| `/etc/modprobe.d/hda-indep-hp.conf` | Instructs `snd-hda-intel` to load `hda-indep-hp.fw` on every boot. |
| `/usr/share/alsa-card-profile/mixer/paths/<codec>-split-speaker.conf` | Custom ACP mixer path controlling the internal `Speaker` element with `Auto-Mute Mode` disabled. |
| `/usr/share/alsa-card-profile/mixer/paths/<codec>-split-headphones.conf` | Custom ACP mixer path controlling the `Headphone` element and jack detection. |
| `/usr/share/alsa-card-profile/mixer/profile-sets/<codec>-split.conf` | Custom ACP profile mapping `hw:%f,0` to **Speakers** and `hw:%f,2` (`Alt Analog`) to **Wired Headphones**. |
| `/usr/local/sbin/<codec>-indep-hp` | Helper script invoked by `udev` to ensure `Independent HP=1` and `Auto-Mute Mode=0`. |
| `/etc/udev/rules.d/91-<codec>-split.rules` | Triggers the helper script and binds `ACP_PROFILE_SET` whenever the sound card initializes. |
| `/etc/split-wired-audio/manifest.json` | State file storing original card profile and list of installed files for `--revert`. |

---

## Troubleshooting

* **"FEASIBILITY ON THIS HARDWARE: HARDWARE LIMITATION"**
  * Your laptop's codec only exposes a single internal analog DAC shared between the speakers and the 3.5mm jack. Because both outputs share one physical converter, software cannot send two different analog audio streams at once.
  * **Workaround:** Use an inexpensive **USB-C or USB-A to 3.5mm DAC adapter**, which registers as a separate hardware sound card in Linux.
* **No sound after applying, or profile didn't auto-switch**
  * Open `pavucontrol` -> **Configuration** tab and verify your Built-in Audio profile is set to **`Speakers + Wired Headphones (Independent) + Mic`**.
  * Check `alsamixer` (press `F6` -> select your physical HDA card) to verify `Speaker` and `Headphone` channels are unmuted (`00`) and their volume bars are raised.
* **Audio server busy error during live test**
  * Close active audio/video tabs or media players before running `--apply` so PipeWire/PulseAudio can cleanly release the ALSA PCM device during reconfiguration.
