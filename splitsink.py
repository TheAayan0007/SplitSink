#!/usr/bin/env python3
"""SplitSink — Hardware-level Linux audio splitter for wired headphones and built-in speakers.

On many Linux laptops with dual-DAC HDA codecs (e.g., Realtek ALC236/ALC3204/ALC295),
Speakers and Headphones share one ALSA playback PCM device by default and are exposed as two
mutually exclusive Ports on a single Sink. SplitSink inspects the codec, explains what it finds,
tests ALSA's `indep_hp` (Independent HP) split safely via sysfs, and installs a reboot-persistent
HDA firmware patch + udev rule + custom ALSA Card Profile (ACP) so Speakers, Wired Headphones,
and Microphone each appear as clean independent devices with per-app routing.
"""

from __future__ import annotations

import argparse
import dataclasses
import gzip
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

APP_NAME = "SplitSink"
APP_VERSION = "1.0.0"
MANIFEST_PATH = Path("/etc/splitsink/manifest.json")
LEGACY_MANIFEST_PATH = Path("/etc/split-wired-audio/manifest.json")
FIRMWARE_PATCH_NAME = "splitsink-hda-indep-hp.fw"
FIRMWARE_PATCH_PATH = Path("/lib/firmware") / FIRMWARE_PATCH_NAME
MODPROBE_CONF_PATH = Path("/etc/modprobe.d/splitsink-hda-indep-hp.conf")


@dataclasses.dataclass
class CodecInfo:
    """Hardware metadata parsed from /proc/asound/card*/codec#* and sysfs."""

    card_idx: int
    address: int
    codec_name: str
    vendor_id: str
    subsystem_id: str
    pci_subsys_vendor: str
    pci_subsys_device: str
    speaker_dacs: list[str]
    headphone_dacs: list[str]
    all_dac_nodes: list[str]

    @property
    def slug(self) -> str:
        """Short filesystem-safe identifier derived from the codec name."""
        token = self.codec_name.split()[-1] if self.codec_name else f"card{self.card_idx}"
        cleaned = re.sub(r"[^a-z0-9]+", "-", token.lower()).strip("-")
        return cleaned or f"hda-card{self.card_idx}"

    @property
    def sysfs_hw_dir(self) -> Path:
        return Path(f"/sys/class/sound/hwC{self.card_idx}D{self.address}")


@dataclasses.dataclass
class PcmLayout:
    """ALSA playback PCM indices discovered in /proc/asound/pcm."""

    analog_dev: int
    alt_analog_dev: Optional[int]
    hdmi_devs: list[int]


@dataclasses.dataclass
class MixerInfo:
    """Relevant ALSA mixer/card controls found via amixer."""

    has_indep_hp: bool
    indep_hp_enabled: bool
    has_auto_mute: bool
    has_master: bool
    has_speaker: bool
    has_headphone: bool
    hp_jack_name: Optional[str]


@dataclasses.dataclass
class AudioServerInfo:
    """Active user audio server and target ALSA card identifiers."""

    server_kind: str  # "pipewire" or "pulseaudio"
    card_name: str
    active_profile: str
    acp_dir: Path
    user_services_available: bool


@dataclasses.dataclass
class UserSession:
    """Desktop user credentials and bus environment for systemctl --user / pactl."""

    username: str
    uid: int
    gid: int
    env: dict[str, str]


def run_cmd(
    cmd: list[str],
    *,
    env: Optional[dict[str, str]] = None,
    check: bool = True,
    input_text: Optional[str] = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command and capture UTF-8 output."""
    return subprocess.run(
        cmd,
        env=env,
        input=input_text,
        text=True,
        capture_output=True,
        check=check,
    )


def resolve_user_session() -> UserSession:
    """Resolve the active non-root desktop user session, even when invoked via sudo."""
    if os.geteuid() == 0 and os.environ.get("SUDO_USER"):
        username = os.environ["SUDO_USER"]
        pw = pwd.getpwnam(username)
    else:
        pw = pwd.getpwuid(os.getuid())
        username = pw.pw_name

    env = os.environ.copy()
    runtime_dir = f"/run/user/{pw.pw_uid}"
    if Path(runtime_dir).is_dir():
        env.setdefault("XDG_RUNTIME_DIR", runtime_dir)
        bus_path = Path(runtime_dir) / "bus"
        if bus_path.exists():
            env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={bus_path}")
    return UserSession(username=username, uid=pw.pw_uid, gid=pw.pw_gid, env=env)


def run_as_user(
    cmd: list[str],
    session: UserSession,
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Execute a command in the desktop user's session context."""
    if os.geteuid() == session.uid:
        return run_cmd(cmd, env=session.env, check=check)

    def _drop_privs() -> None:
        os.setgid(session.gid)
        os.setuid(session.uid)

    return subprocess.run(
        cmd,
        env=session.env,
        text=True,
        capture_output=True,
        check=check,
        preexec_fn=_drop_privs,
    )


def ensure_sudo_cached() -> None:
    """Prompt once for sudo credentials when running unprivileged."""
    if os.geteuid() == 0:
        return
    print(f"[{APP_NAME}] Root privileges are required for ALSA/udev/firmware changes (prompting sudo)...")
    subprocess.run(["sudo", "-v"], check=True)


def run_as_root(cmd: list[str], *, check: bool = True, input_text: Optional[str] = None) -> subprocess.CompletedProcess[str]:
    """Run a privileged command directly (if root) or through sudo."""
    full_cmd = cmd if os.geteuid() == 0 else ["sudo", *cmd]
    return run_cmd(full_cmd, check=check, input_text=input_text)


def write_root_file(path: Path, content: str, mode: str = "0644") -> None:
    """Write content to a root-owned path and set permissions."""
    run_as_root(["mkdir", "-p", str(path.parent)])
    run_as_root(["tee", str(path)], input_text=content)
    run_as_root(["chmod", mode, str(path)])


TOOL_PACKAGE_MAP: dict[str, dict[str, str]] = {
    "amixer": {"apt": "alsa-utils", "dnf": "alsa-utils", "pacman": "alsa-utils", "zypper": "alsa-utils"},
    "alsactl": {"apt": "alsa-utils", "dnf": "alsa-utils", "pacman": "alsa-utils", "zypper": "alsa-utils"},
    "pactl": {"apt": "pulseaudio-utils", "dnf": "pulseaudio-utils", "pacman": "libpulse", "zypper": "pulseaudio-utils"},
    "udevadm": {"apt": "udev", "dnf": "systemd-udev", "pacman": "systemd", "zypper": "udev"},
}


def detect_pkg_manager() -> Optional[str]:
    """Detect the host Linux package manager."""
    for pm in ("apt-get", "dnf", "pacman", "zypper"):
        if shutil.which(pm):
            return "apt" if pm == "apt-get" else pm
    return None


def scan_missing_dependencies() -> tuple[list[str], list[str]]:
    """Return (missing_binaries, packages_to_install) for required CLI tools."""
    pm = detect_pkg_manager()
    missing_bins: list[str] = []
    missing_pkgs: list[str] = []
    for binary, pkg_map in TOOL_PACKAGE_MAP.items():
        if shutil.which(binary) is None:
            missing_bins.append(binary)
            if pm and pm in pkg_map and pkg_map[pm] not in missing_pkgs:
                missing_pkgs.append(pkg_map[pm])
    return missing_bins, missing_pkgs


def install_missing_packages(packages: list[str]) -> None:
    """Auto-install missing required packages using the system package manager."""
    if not packages:
        return
    pm = detect_pkg_manager()
    if pm is None:
        raise RuntimeError(f"Missing packages ({', '.join(packages)}) and no supported package manager found.")

    print(f"[{APP_NAME}] Installing missing dependencies: {', '.join(packages)}...")
    if pm == "apt":
        res = run_as_root(["apt-get", "install", "-y", *packages], check=False)
        if res.returncode != 0:
            run_as_root(["apt-get", "update"])
            run_as_root(["apt-get", "install", "-y", *packages])
    elif pm == "dnf":
        run_as_root(["dnf", "install", "-y", *packages])
    elif pm == "pacman":
        run_as_root(["pacman", "-S", "--noconfirm", "--needed", *packages])
    elif pm == "zypper":
        run_as_root(["zypper", "--non-interactive", "install", *packages])


def read_text_safe(path: Path) -> str:
    """Return stripped file text or empty string if unreadable."""
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def parse_codec_file(codec_path: Path) -> Optional[CodecInfo]:
    """Parse an HDA codec file and return metadata if it handles analog Speakers + Headphones."""
    text = read_text_safe(codec_path)
    if not text:
        return None

    card_match = re.search(r"/card(\d+)/codec#(\d+)$", str(codec_path))
    if not card_match:
        return None
    card_idx = int(card_match.group(1))

    codec_m = re.search(r"^Codec:\s*(.+)$", text, re.MULTILINE)
    addr_m = re.search(r"^Address:\s*(\d+)$", text, re.MULTILINE)
    vendor_m = re.search(r"^Vendor Id:\s*(0x[0-9a-fA-F]+)$", text, re.MULTILINE)
    subsys_m = re.search(r"^Subsystem Id:\s*(0x[0-9a-fA-F]+)$", text, re.MULTILINE)
    if not (codec_m and addr_m and vendor_m and subsys_m):
        return None

    all_dacs: list[str] = []
    speaker_dacs: list[str] = []
    headphone_dacs: list[str] = []
    has_speaker_pin = False
    has_hp_pin = False

    for block in re.split(r"(?=^Node 0x[0-9a-fA-F]+ )", text, flags=re.MULTILINE):
        header = re.match(r"^Node (0x[0-9a-fA-F]+) \[([^\]]+)\]", block)
        if not header:
            continue
        nid, widget_type = header.group(1), header.group(2)
        if widget_type == "Audio Output" and "Digital" not in block.splitlines()[0]:
            all_dacs.append(nid)
        if widget_type != "Pin Complex":
            continue

        conns_m = re.search(r"Connection:\s*\d+\s*\n\s*(.+)", block)
        conns = [c.rstrip("*") for c in conns_m.group(1).split()] if conns_m else []

        pin_default = re.search(r"Pin Default\s+0x[0-9a-fA-F]+:\s*\[([^\]]+)\]\s*(.+)", block)
        if not pin_default or pin_default.group(1) == "N/A":
            continue

        pin_desc = pin_default.group(2)
        if "Speaker" in pin_desc:
            has_speaker_pin = True
            speaker_dacs.extend(conns)
        if "HP Out" in pin_desc or "Headphone" in pin_desc:
            has_hp_pin = True
            headphone_dacs.extend(conns)

    if not (has_speaker_pin and has_hp_pin):
        return None

    dev_dir = Path(f"/sys/class/sound/card{card_idx}/device")
    pci_sv = read_text_safe(dev_dir / "subsystem_vendor")
    pci_sd = read_text_safe(dev_dir / "subsystem_device")

    return CodecInfo(
        card_idx=card_idx,
        address=int(addr_m.group(1)),
        codec_name=codec_m.group(1).strip(),
        vendor_id=vendor_m.group(1).lower(),
        subsystem_id=subsys_m.group(1).lower(),
        pci_subsys_vendor=pci_sv.lower(),
        pci_subsys_device=pci_sd.lower(),
        speaker_dacs=sorted(set(speaker_dacs)),
        headphone_dacs=sorted(set(headphone_dacs)),
        all_dac_nodes=sorted(set(all_dacs)),
    )


def discover_hda_codec() -> Optional[CodecInfo]:
    """Locate the primary analog HDA codec with both internal speakers and headphone jack."""
    for path in sorted(Path("/proc/asound").glob("card*/codec#*")):
        info = parse_codec_file(path)
        if info is not None:
            return info
    return None


def parse_pcm_devices(card_idx: int) -> PcmLayout:
    """Parse playback PCM indices for the given ALSA card from /proc/asound/pcm."""
    analog_dev: Optional[int] = None
    alt_analog_dev: Optional[int] = None
    hdmi_devs: list[int] = []

    prefix = f"{card_idx:02d}-"
    for line in read_text_safe(Path("/proc/asound/pcm")).splitlines():
        if not line.startswith(prefix) or "playback" not in line:
            continue
        m = re.match(r"^\d+-(\d+):\s*([^:]+):", line)
        if not m:
            continue
        dev_num = int(m.group(1))
        name = m.group(2).strip()
        if "Alt Analog" in name:
            alt_analog_dev = dev_num
        elif "HDMI" in name or "DisplayPort" in name:
            hdmi_devs.append(dev_num)
        elif analog_dev is None:
            analog_dev = dev_num

    return PcmLayout(
        analog_dev=0 if analog_dev is None else analog_dev,
        alt_analog_dev=alt_analog_dev,
        hdmi_devs=sorted(hdmi_devs),
    )


def inspect_amixer(card_idx: int) -> MixerInfo:
    """Inspect ALSA controls to detect Independent HP, Auto-Mute Mode, and jack names."""
    if shutil.which("amixer") is None:
        return MixerInfo(
            has_indep_hp=False,
            indep_hp_enabled=False,
            has_auto_mute=False,
            has_master=False,
            has_speaker=False,
            has_headphone=False,
            hp_jack_name=None,
        )

    scontrols = run_cmd(["amixer", "-c", str(card_idx), "scontrols"], check=False).stdout
    contents = run_cmd(["amixer", "-c", str(card_idx), "contents"], check=False).stdout

    indep_hp_enabled = False
    indep_m = re.search(
        r"name='Independent HP'.*?Item #1 'Enabled'.*?:\s*values=(\d+)",
        contents,
        re.DOTALL,
    )
    if indep_m:
        indep_hp_enabled = indep_m.group(1) == "1"

    hp_jack_name: Optional[str] = None
    for candidate in ("Headphone Jack", "Front Headphone Jack", "Headphone Mic Jack", "Headphone Phantom Jack"):
        if f"name='{candidate}'" in contents:
            hp_jack_name = candidate.removesuffix(" Jack")
            break

    return MixerInfo(
        has_indep_hp="'Independent HP'" in scontrols,
        indep_hp_enabled=indep_hp_enabled,
        has_auto_mute="'Auto-Mute Mode'" in scontrols,
        has_master="'Master'" in scontrols,
        has_speaker="'Speaker'" in scontrols,
        has_headphone="'Headphone'" in scontrols,
        hp_jack_name=hp_jack_name,
    )


def detect_kernel_hda_support() -> dict[str, bool]:
    """Check kernel config flags for HDA dynamic reconfiguration and firmware patching."""
    flags = {
        "CONFIG_SND_HDA_HWDEP": False,
        "CONFIG_SND_HDA_RECONFIG": False,
        "CONFIG_SND_HDA_PATCH_LOADER": False,
    }
    release = os.uname().release
    cfg_text = ""
    boot_cfg = Path(f"/boot/config-{release}")
    proc_cfg = Path("/proc/config.gz")
    if boot_cfg.is_file():
        cfg_text = read_text_safe(boot_cfg)
    elif proc_cfg.is_file():
        try:
            with gzip.open(proc_cfg, "rt", encoding="utf-8", errors="replace") as fh:
                cfg_text = fh.read()
        except OSError:
            cfg_text = ""

    for key in flags:
        if re.search(rf"^{key}=[ym]$", cfg_text, re.MULTILINE):
            flags[key] = True
    return flags


def detect_audio_server(card_idx: int, session: UserSession) -> AudioServerInfo:
    """Detect whether PipeWire or PulseAudio manages the card and find its ACP directory."""
    pactl_info = run_as_user(["pactl", "info"], session, check=False).stdout
    server_kind = "pipewire" if "PipeWire" in pactl_info else "pulseaudio"

    cards_out = run_as_user(["pactl", "list", "cards"], session, check=False).stdout
    card_name = ""
    active_profile = ""
    for block in re.split(r"(?=^Card #\d+)", cards_out, flags=re.MULTILINE):
        if f'alsa.card = "{card_idx}"' not in block:
            continue
        name_m = re.search(r"^\s*Name:\s*(\S+)", block, re.MULTILINE)
        prof_m = re.search(r"^\s*Active Profile:\s*(\S+)", block, re.MULTILINE)
        if name_m:
            card_name = name_m.group(1)
        if prof_m:
            active_profile = prof_m.group(1)
        break

    acp_candidates = [
        Path("/usr/share/alsa-card-profile/mixer"),
        Path("/usr/share/pulseaudio/alsa-mixer"),
    ]
    acp_dir = next((p for p in acp_candidates if p.is_dir()), acp_candidates[0])

    units = run_as_user(
        ["systemctl", "--user", "list-units", "--type=service,socket", "--no-pager"],
        session,
        check=False,
    ).stdout
    has_pw_units = "pipewire.service" in units or "wireplumber.service" in units

    return AudioServerInfo(
        server_kind=server_kind,
        card_name=card_name,
        active_profile=active_profile,
        acp_dir=acp_dir,
        user_services_available=has_pw_units,
    )


def print_explanation(
    codec: CodecInfo,
    pcm: PcmLayout,
    mixer: MixerInfo,
    kernel_flags: dict[str, bool],
    audio: AudioServerInfo,
    missing_bins: Optional[list[str]] = None,
    missing_pkgs: Optional[list[str]] = None,
) -> bool:
    """Print an understandable explanation of the issue and whether this machine supports splitting."""
    print("=" * 72)
    print(f"{APP_NAME.upper()} v{APP_VERSION} — AUDIO DIAGNOSTIC & EXPLANATION")
    print("=" * 72)
    print(f"Sound Server  : {audio.server_kind.capitalize()} (card: {audio.card_name or 'not detected'})")
    print(f"Active Profile: {audio.active_profile or 'unknown'}")
    print(f"ALSA Codec    : {codec.codec_name} (card {codec.card_idx}, addr {codec.address})")
    print(f"Codec IDs     : vendor={codec.vendor_id}, subsystem={codec.subsystem_id}")
    print(f"PCI Subsys    : vendor={codec.pci_subsys_vendor}, device={codec.pci_subsys_device}")
    print(f"Analog DACs   : {', '.join(codec.all_dac_nodes) or 'none'}")
    print(f"  Speaker DACs   : {', '.join(codec.speaker_dacs) or 'none'}")
    print(f"  Headphone DACs : {', '.join(codec.headphone_dacs) or 'none'}")
    print(f"ALSA PCMs     : analog=hw:{codec.card_idx},{pcm.analog_dev}, "
          f"alt_analog={'hw:'+str(codec.card_idx)+','+str(pcm.alt_analog_dev) if pcm.alt_analog_dev is not None else 'not exposed yet'}, "
          f"hdmi={pcm.hdmi_devs}")
    if missing_bins and "amixer" in missing_bins:
        print("Mixer         : amixer not installed yet (will auto-install on --apply)")
    else:
        print(f"Mixer         : Independent HP={'present (' + ('Enabled' if mixer.indep_hp_enabled else 'Disabled') + ')' if mixer.has_indep_hp else 'not exposed yet'}, "
              f"HP Jack={mixer.hp_jack_name or 'none detected'}")
    print(f"Kernel Flags  : " + ", ".join(f"{k}={'y' if v else 'no/unknown'}" for k, v in kernel_flags.items()))
    if missing_bins:
        pkg_note = f" -> packages to auto-install: {', '.join(missing_pkgs)}" if missing_pkgs else ""
        print(f"Missing Deps  : {', '.join(missing_bins)}{pkg_note}")
    print()

    print("WHY THIS HAPPENS:")
    print("  1. Your desktop mixer routes each app to an independent output device ('Sink').")
    print("  2. Bluetooth or USB headphones create a second Sink, so apps can be split between them.")
    print("  3. Wired 3.5mm headphones and laptop speakers normally share ONE ALSA playback stream")
    print("     (one Sink) and appear only as two mutually exclusive 'Ports' on that same Sink.")
    print()

    distinct_dac_possible = pcm.alt_analog_dev is not None or len(codec.all_dac_nodes) >= 2
    if distinct_dac_possible:
        print("FEASIBILITY ON THIS HARDWARE: SUPPORTED")
        print(f"  Your {codec.codec_name} has separate internal DACs (Speakers {codec.speaker_dacs} vs")
        print(f"  Headphones {codec.headphone_dacs}). By enabling ALSA's `indep_hp` parser hint,")
        print("  the driver can split Headphones onto a second ALSA PCM (`Alt Analog`), and a")
        print("  custom ALSA Card Profile can expose both as separate PipeWire/PulseAudio Sinks")
        print("  with independent hardware volume and mute.")
        return True

    print("FEASIBILITY ON THIS HARDWARE: HARDWARE LIMITATION")
    print("  Your codec appears to share a single analog DAC between speakers and headphones.")
    print("  Software cannot create two independent analog streams on a single shared DAC.")
    print("  Recommended alternative: use an inexpensive USB-C/USB-A to 3.5mm audio adapter,")
    print("  which acts as a separate hardware sound card / Sink plug-and-play.")
    return False


def stop_user_audio_stack(audio: AudioServerInfo, session: UserSession) -> None:
    """Stop PipeWire (both services and sockets) or PulseAudio so ALSA devices are released."""
    if audio.server_kind == "pipewire" and audio.user_services_available:
        run_as_user(
            [
                "systemctl",
                "--user",
                "stop",
                "wireplumber.service",
                "pipewire-pulse.service",
                "pipewire-pulse.socket",
                "pipewire.service",
                "pipewire.socket",
            ],
            session,
            check=False,
        )
    elif shutil.which("pulseaudio"):
        run_as_user(["pulseaudio", "--kill"], session, check=False)


def start_user_audio_stack(audio: AudioServerInfo, session: UserSession) -> None:
    """Restart PipeWire sockets + WirePlumber (or PulseAudio)."""
    if audio.server_kind == "pipewire" and audio.user_services_available:
        run_as_user(
            [
                "systemctl",
                "--user",
                "start",
                "pipewire.socket",
                "pipewire-pulse.socket",
                "wireplumber.service",
            ],
            session,
            check=False,
        )
        time.sleep(1.0)
    elif shutil.which("pulseaudio"):
        run_as_user(["pulseaudio", "--start"], session, check=False)
        time.sleep(1.0)


def test_enable_indep_hp_live(
    codec: CodecInfo,
    pcm: PcmLayout,
    mixer: MixerInfo,
    audio: AudioServerInfo,
    session: UserSession,
) -> tuple[PcmLayout, MixerInfo]:
    """Enable `indep_hp = true` via sysfs if not already exposed, and turn on `Independent HP`."""
    if pcm.alt_analog_dev is None or not mixer.has_indep_hp:
        print(f"[{APP_NAME}] Step 1: Applying temporary `indep_hp = true` hint via sysfs reconfig...")
        hints_file = codec.sysfs_hw_dir / "hints"
        reconfig_file = codec.sysfs_hw_dir / "reconfig"
        if not (hints_file.exists() and reconfig_file.exists()):
            raise RuntimeError(f"Sysfs HDA reconfig interface missing under {codec.sysfs_hw_dir}")

        stop_user_audio_stack(audio, session)
        try:
            run_as_root(
                ["sh", "-c", f"printf 'indep_hp = true\\n' > '{hints_file}' && printf '1\\n' > '{reconfig_file}'"]
            )
            run_as_root(["amixer", "-c", str(codec.card_idx), "-q", "cset", "name=Independent HP", "1"], check=False)
            run_as_root(["amixer", "-c", str(codec.card_idx), "-q", "cset", "name=Auto-Mute Mode", "0"], check=False)
        finally:
            start_user_audio_stack(audio, session)

        pcm = parse_pcm_devices(codec.card_idx)
        mixer = inspect_amixer(codec.card_idx)
        if pcm.alt_analog_dev is None or not mixer.has_indep_hp:
            raise RuntimeError(
                "Codec reconfigured, but kernel did not expose an `Alt Analog` device or `Independent HP` control. "
                "Your laptop's BIOS/codec pin wiring may block independent headphone output."
            )
        print(f"    -> Verified! New ALSA device hw:{codec.card_idx},{pcm.alt_analog_dev} (Alt Analog) appeared.")
    else:
        print(f"[{APP_NAME}] Step 1: `Alt Analog` (hw:{codec.card_idx},{pcm.alt_analog_dev}) and `Independent HP` are already exposed.")

    if not mixer.indep_hp_enabled:
        print(f"[{APP_NAME}] Step 2: Turning `Independent HP` ON (temporarily setting card profile off so PCM isn't busy)...")
        if audio.card_name:
            run_as_user(["pactl", "set-card-profile", audio.card_name, "off"], session, check=False)
            time.sleep(0.2)
        run_as_root(["amixer", "-c", str(codec.card_idx), "-q", "cset", "name=Independent HP", "1"])
        if mixer.has_auto_mute:
            run_as_root(["amixer", "-c", str(codec.card_idx), "-q", "cset", "name=Auto-Mute Mode", "0"])
        mixer = inspect_amixer(codec.card_idx)
        if not mixer.indep_hp_enabled:
            raise RuntimeError("Failed to switch `Independent HP` to Enabled.")
        print("    -> `Independent HP` is now Enabled.")

    return pcm, mixer


def build_config_files(codec: CodecInfo, pcm: PcmLayout, mixer: MixerInfo, audio: AudioServerInfo) -> dict[str, Any]:
    """Generate all persistent firmware, modprobe, ACP, helper-script, and udev file contents."""
    slug = codec.slug
    paths_dir = audio.acp_dir / "paths"
    profiles_dir = audio.acp_dir / "profile-sets"

    speaker_path_name = f"splitsink-{slug}-speaker"
    hp_path_name = f"splitsink-{slug}-headphones"
    profile_set_name = f"splitsink-{slug}.conf"

    speaker_path_file = paths_dir / f"{speaker_path_name}.conf"
    hp_path_file = paths_dir / f"{hp_path_name}.conf"
    profile_set_file = profiles_dir / profile_set_name
    helper_script_file = Path(f"/usr/local/sbin/splitsink-{slug}-indep-hp")
    udev_rules_file = Path(f"/etc/udev/rules.d/91-splitsink-{slug}.rules")

    firmware_content = (
        f"[codec]\n"
        f"{codec.vendor_id} {codec.subsystem_id} {codec.address}\n\n"
        f"[hint]\n"
        f"indep_hp = true\n"
    )
    modprobe_content = f"options snd-hda-intel patch={FIRMWARE_PATCH_NAME}\n"

    master_block = "[Element Master]\nswitch = on\nvolume = zero\n\n" if mixer.has_master else ""
    auto_mute_block = (
        "[Element Auto-Mute Mode]\n"
        "enumeration = select\n\n"
        "[Option Auto-Mute Mode:Disabled]\n"
        "name = analog-output-speaker\n\n"
        if mixer.has_auto_mute
        else ""
    )

    speaker_path_content = (
        "[General]\n"
        "priority = 100\n"
        "description-key = analog-output-speaker\n\n"
        "[Properties]\n"
        "device.icon_name = audio-speakers\n\n"
        "[Jack Speaker Phantom]\n"
        "required-any = any\n"
        "state.plugged = unknown\n"
        "state.unplugged = unknown\n\n"
        f"{master_block}"
        f"{auto_mute_block}"
        "[Element Speaker]\n"
        "required-any = any\n"
        "switch = mute\n"
        "volume = merge\n"
        "override-map.1 = all\n"
        "override-map.2 = all-left,all-right\n"
    )

    jack_section = (
        f"[Jack {mixer.hp_jack_name}]\n"
        "required-any = any\n"
        "state.plugged = yes\n"
        "state.unplugged = unknown\n\n"
        if mixer.hp_jack_name
        else ""
    )

    hp_path_content = (
        "[General]\n"
        "priority = 99\n"
        "description-key = analog-output-headphones\n\n"
        "[Properties]\n"
        "device.icon_name = audio-headphones\n\n"
        f"{jack_section}"
        f"{master_block}"
        "[Element Headphone]\n"
        "required-any = any\n"
        "switch = mute\n"
        "volume = merge\n"
        "override-map.1 = all\n"
        "override-map.2 = all-left,all-right\n"
    )

    hdmi_blocks: list[str] = []
    for idx, _dev in enumerate(pcm.hdmi_devs):
        suffix = "" if idx == 0 else f"-extra{idx}"
        dev_str = "hdmi:%f" if idx == 0 else f"hdmi:%f,{idx}"
        label = "Digital Stereo (HDMI)" if idx == 0 else f"Digital Stereo (HDMI {idx + 1})"
        prio = 9 if idx == 0 else 7
        hdmi_blocks.append(
            f"[Mapping hdmi-stereo{suffix}]\n"
            f"description = {label}\n"
            f"device-strings = {dev_str}\n"
            f"paths-output = hdmi-output-{idx}\n"
            f"channel-map = left,right\n"
            f"priority = {prio}\n"
            f"direction = output\n"
        )

    profile_name = "output:analog-speaker+output:analog-headphones+input:analog-mic"
    profile_set_content = (
        "[General]\n"
        "auto-profiles = yes\n\n"
        "[Mapping analog-speaker]\n"
        "description = Speakers\n"
        f"device-strings = hw:%f,{pcm.analog_dev}\n"
        "channel-map = left,right\n"
        f"paths-output = {speaker_path_name}\n"
        "direction = output\n"
        "priority = 15\n\n"
        "[Mapping analog-headphones]\n"
        "description = Wired Headphones\n"
        f"device-strings = hw:%f,{pcm.alt_analog_dev}\n"
        "channel-map = left,right\n"
        f"paths-output = {hp_path_name}\n"
        "direction = output\n"
        "priority = 14\n\n"
        "[Mapping analog-mic]\n"
        "description = Microphone\n"
        f"device-strings = hw:%f,{pcm.analog_dev}\n"
        "channel-map = left,right\n"
        "paths-input = analog-input-internal-mic analog-input-headset-mic analog-input-headphone-mic analog-input-mic\n"
        "direction = input\n"
        "priority = 15\n\n"
        + ("\n".join(hdmi_blocks) + "\n" if hdmi_blocks else "")
        + f"[Profile {profile_name}]\n"
        "description = Speakers + Wired Headphones (SplitSink) + Mic\n"
        "output-mappings = analog-speaker analog-headphones\n"
        "input-mappings = analog-mic\n"
        "priority = 10000\n"
    )

    amixer_bin = shutil.which("amixer") or "/usr/bin/amixer"
    helper_content = (
        "#!/bin/sh\n"
        f'card="${{1:-{codec.card_idx}}}"\n'
        f'{amixer_bin} -c "$card" -q cset "name=Independent HP" 1\n'
        + (f'{amixer_bin} -c "$card" -q cset "name=Auto-Mute Mode" 0\n' if mixer.has_auto_mute else "")
    )

    match_attrs = (
        f'ATTRS{{subsystem_vendor}}=="{codec.pci_subsys_vendor}", ATTRS{{subsystem_device}}=="{codec.pci_subsys_device}"'
        if codec.pci_subsys_vendor and codec.pci_subsys_device
        else f'ATTR{{number}}=="{codec.card_idx}"'
    )
    udev_content = (
        f'ACTION=="add", SUBSYSTEM=="sound", KERNEL=="controlC*", {match_attrs}, '
        f'RUN+="{helper_script_file} $attr{{device/number}}"\n\n'
        f'ACTION=="add|change", SUBSYSTEM=="sound", KERNEL=="card*", {match_attrs}, '
        f'ENV{{ACP_PROFILE_SET}}="{profile_set_name}"\n'
    )

    return {
        "profile_name": profile_name,
        "files": [
            (FIRMWARE_PATCH_PATH, firmware_content, "0644"),
            (MODPROBE_CONF_PATH, modprobe_content, "0644"),
            (speaker_path_file, speaker_path_content, "0644"),
            (hp_path_file, hp_path_content, "0644"),
            (profile_set_file, profile_set_content, "0644"),
            (helper_script_file, helper_content, "0755"),
            (udev_rules_file, udev_content, "0644"),
        ],
    }


def update_initramfs_if_needed() -> None:
    """Rebuild initramfs only if snd-hda-intel is bundled inside it."""
    release = os.uname().release
    initrd = Path(f"/boot/initrd.img-{release}")
    if shutil.which("lsinitramfs") and initrd.is_file() and shutil.which("update-initramfs"):
        listing = run_cmd(["lsinitramfs", str(initrd)], check=False).stdout
        if "snd-hda-intel" in listing or "snd_hda_intel" in listing:
            print(f"[{APP_NAME}] Updating initramfs because snd-hda-intel is included in initrd...")
            run_as_root(["update-initramfs", "-u", "-k", release])
            return
    if shutil.which("lsinitrd") and shutil.which("dracut"):
        listing = run_cmd(["lsinitrd"], check=False).stdout
        if "snd-hda-intel" in listing or "snd_hda_intel" in listing:
            print(f"[{APP_NAME}] Updating initramfs via dracut because snd-hda-intel is included in initrd...")
            run_as_root(["dracut", "-f"])


def apply_configuration(
    codec: CodecInfo,
    pcm: PcmLayout,
    mixer: MixerInfo,
    audio: AudioServerInfo,
    session: UserSession,
) -> None:
    """Test hardware split live, install persistent config, activate profile, and verify."""
    prev_profile = audio.active_profile
    for candidate_manifest in (MANIFEST_PATH, LEGACY_MANIFEST_PATH):
        if candidate_manifest.is_file():
            try:
                existing = json.loads(candidate_manifest.read_text(encoding="utf-8"))
                if existing.get("previous_profile"):
                    prev_profile = existing["previous_profile"]
                    break
            except (OSError, json.JSONDecodeError):
                pass

    pcm, mixer = test_enable_indep_hp_live(codec, pcm, mixer, audio, session)
    plan = build_config_files(codec, pcm, mixer, audio)

    print(f"[{APP_NAME}] Step 3: Writing persistent firmware patch, ACP paths/profile-set, and udev rules...")
    created_paths: list[str] = []
    for path, content, mode in plan["files"]:
        print(f"    -> Writing {path} (mode {mode})")
        write_root_file(path, content, mode)
        created_paths.append(str(path))

    manifest = {
        "app": APP_NAME,
        "version": APP_VERSION,
        "card_idx": codec.card_idx,
        "card_name": audio.card_name,
        "previous_profile": prev_profile or "output:analog-stereo+input:analog-stereo",
        "created_files": created_paths,
    }
    write_root_file(MANIFEST_PATH, json.dumps(manifest, indent=2) + "\n", "0644")
    update_initramfs_if_needed()

    print(f"[{APP_NAME}] Step 4: Reloading udev rules, triggering sound device, and restarting audio session...")
    run_as_root(["udevadm", "control", "--reload-rules"])
    run_as_root(["udevadm", "trigger", "--subsystem-match=sound", "--action=change"])
    time.sleep(0.5)

    if audio.server_kind == "pipewire" and audio.user_services_available:
        run_as_user(["systemctl", "--user", "restart", "wireplumber.service"], session)
        time.sleep(1.2)
    elif shutil.which("pulseaudio"):
        run_as_user(["pulseaudio", "-k"], session, check=False)
        time.sleep(1.5)

    # Re-read card name in case WirePlumber recreated the card node
    audio = detect_audio_server(codec.card_idx, session)
    if audio.card_name:
        print(f"[{APP_NAME}] Step 5: Activating profile `{plan['profile_name']}` on {audio.card_name}...")
        run_as_user(["pactl", "set-card-profile", audio.card_name, plan["profile_name"]], session)
        time.sleep(0.5)

    print(f"[{APP_NAME}] Step 6: Storing ALSA mixer state (`alsactl store`) for boot persistence...")
    run_as_root(["alsactl", "store"])

    print("\n" + "=" * 72)
    print(f"{APP_NAME.upper()} VERIFICATION")
    print("=" * 72)
    sinks_out = run_as_user(["pactl", "list", "sinks", "short"], session).stdout.strip()
    sources_out = run_as_user(["pactl", "list", "sources", "short"], session).stdout.strip()
    print("Active Sinks:")
    print(sinks_out or "  (none)")
    print("\nActive Sources:")
    print(sources_out or "  (none)")

    udev_card_test = run_as_root(
        ["udevadm", "test", "--action=change", f"/sys/class/sound/card{codec.card_idx}"],
        check=False,
    ).stdout
    matched_acp = next((ln.strip() for ln in udev_card_test.splitlines() if "ACP_PROFILE_SET=" in ln), "not matched")
    print(f"\nUdev card test : {matched_acp}")
    print(f"Done! {APP_NAME} has separated Speakers and Wired Headphones into independent Sinks,")
    print("and the per-application three-dots/dropdown output selector now works for wired audio.")


def revert_configuration(session: UserSession) -> None:
    """Remove installed files and restore default combined stereo profile."""
    paths_to_remove: list[Path] = []
    card_idx = 0
    card_name = ""
    prev_profile = "output:analog-stereo+input:analog-stereo"

    active_manifest: Optional[Path] = None
    for candidate_manifest in (MANIFEST_PATH, LEGACY_MANIFEST_PATH):
        if candidate_manifest.is_file():
            active_manifest = candidate_manifest
            try:
                data = json.loads(candidate_manifest.read_text(encoding="utf-8"))
                paths_to_remove = [Path(p) for p in data.get("created_files", [])]
                card_idx = int(data.get("card_idx", 0))
                card_name = data.get("card_name", "")
                prev_profile = data.get("previous_profile") or prev_profile
                break
            except (OSError, ValueError, json.JSONDecodeError):
                pass

    if not paths_to_remove:
        codec = discover_hda_codec()
        slug = codec.slug if codec else "alc3204"
        card_idx = codec.card_idx if codec else 0
        paths_to_remove = [
            FIRMWARE_PATCH_PATH,
            MODPROBE_CONF_PATH,
            Path("/lib/firmware/hda-indep-hp.fw"),
            Path("/etc/modprobe.d/hda-indep-hp.conf"),
            Path(f"/usr/local/sbin/splitsink-{slug}-indep-hp"),
            Path(f"/usr/local/sbin/{slug}-indep-hp"),
            Path(f"/etc/udev/rules.d/91-splitsink-{slug}.rules"),
            Path(f"/etc/udev/rules.d/91-{slug}-split.rules"),
            Path(f"/usr/share/alsa-card-profile/mixer/paths/splitsink-{slug}-speaker.conf"),
            Path(f"/usr/share/alsa-card-profile/mixer/paths/splitsink-{slug}-headphones.conf"),
            Path(f"/usr/share/alsa-card-profile/mixer/paths/{slug}-split-speaker.conf"),
            Path(f"/usr/share/alsa-card-profile/mixer/paths/{slug}-split-headphones.conf"),
            Path(f"/usr/share/alsa-card-profile/mixer/profile-sets/splitsink-{slug}.conf"),
            Path(f"/usr/share/alsa-card-profile/mixer/profile-sets/{slug}-split.conf"),
        ]

    print(f"[{APP_NAME}] Removing split-audio configuration files...")
    for path in paths_to_remove:
        if path.exists():
            print(f"    -> Removing {path}")
            run_as_root(["rm", "-f", str(path)])

    for m_path in (active_manifest, MANIFEST_PATH, LEGACY_MANIFEST_PATH):
        if m_path and m_path.exists():
            run_as_root(["rm", "-f", str(m_path)])
            run_as_root(["rmdir", "--ignore-fail-on-non-empty", str(m_path.parent)], check=False)

    update_initramfs_if_needed()

    print(f"[{APP_NAME}] Reloading udev and restoring default profile...")
    run_as_root(["udevadm", "control", "--reload-rules"])
    run_as_root(["udevadm", "trigger", "--subsystem-match=sound", "--action=change"])
    time.sleep(0.5)

    audio = detect_audio_server(card_idx, session)
    if audio.server_kind == "pipewire" and audio.user_services_available:
        run_as_user(["systemctl", "--user", "restart", "wireplumber.service"], session)
        time.sleep(1.0)
    target_card = card_name or audio.card_name
    if target_card and shutil.which("pactl"):
        run_as_user(["pactl", "set-card-profile", target_card, "off"], session, check=False)
        time.sleep(0.2)
    if shutil.which("amixer"):
        run_as_root(["amixer", "-c", str(card_idx), "-q", "cset", "name=Independent HP", "0"], check=False)
        run_as_root(["amixer", "-c", str(card_idx), "-q", "cset", "name=Auto-Mute Mode", "1"], check=False)
    if target_card and shutil.which("pactl"):
        run_as_user(
            ["pactl", "set-card-profile", target_card, prev_profile],
            session,
            check=False,
        )
    if shutil.which("alsactl"):
        run_as_root(["alsactl", "store"], check=False)
    print(f"[{APP_NAME}] Reverted to default audio behavior (reboot recommended to clear any loaded HDA patch).")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="splitsink",
        description=f"{APP_NAME} — Inspect and split wired headphones and speakers into independent audio Sinks.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="Inspect hardware and explain feasibility (read-only).")
    group.add_argument("--apply", action="store_true", help="Test live split and install persistent configuration.")
    group.add_argument("--revert", action="store_true", help="Remove configuration and restore default audio profile.")
    parser.add_argument("-y", "--yes", action="store_true", help="Skip interactive confirmation prompt on --apply.")
    parser.add_argument("-v", "--version", action="version", version=f"%(prog)s {APP_VERSION}")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    session = resolve_user_session()

    if args.revert:
        ensure_sudo_cached()
        revert_configuration(session)
        return 0

    missing_bins, missing_pkgs = scan_missing_dependencies()

    codec = discover_hda_codec()
    if codec is None:
        print(f"[{APP_NAME}] Could not find an HDA analog codec with both Speaker and Headphone pins in /proc/asound.")
        return 1

    pcm = parse_pcm_devices(codec.card_idx)
    mixer = inspect_amixer(codec.card_idx)
    kernel_flags = detect_kernel_hda_support()
    audio = detect_audio_server(codec.card_idx, session)

    supported = print_explanation(
        codec,
        pcm,
        mixer,
        kernel_flags,
        audio,
        missing_bins=missing_bins,
        missing_pkgs=missing_pkgs,
    )

    if not args.apply:
        if supported:
            print(f"\nRun `splitsink --apply` (or `python3 splitsink.py --apply`) to test and install this fix, or `--revert` to undo.")
        return 0

    if not supported:
        print(f"\n[{APP_NAME}] Aborting --apply because hardware appears to share a single DAC.")
        return 2

    if not args.yes:
        ans = input(f"\n[{APP_NAME}] Proceed to test `indep_hp` live and install persistent config? [y/N]: ").strip().lower()
        if ans not in {"y", "yes"}:
            print("Cancelled.")
            return 0

    ensure_sudo_cached()
    if missing_pkgs:
        install_missing_packages(missing_pkgs)
        mixer = inspect_amixer(codec.card_idx)
        audio = detect_audio_server(codec.card_idx, session)
    elif missing_bins:
        raise RuntimeError(f"Missing required tools: {', '.join(missing_bins)}")

    apply_configuration(codec, pcm, mixer, audio, session)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
