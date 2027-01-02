#!/usr/bin/env python3
"""Espelhar Celular — GTK interface to mirror Android and Fire TV on Ubuntu.

Features:
  • USB connection (one click to start);
  • Enable ADB over Wi-Fi once using the USB cable;
  • Wireless debugging pairing (Android 11+) and mDNS auto-discovery;
  • Fire TV Stick mirroring over Wi-Fi (ADB debugging on port 5555);
  • Audio on the computer (optionally kept on the phone too, Android 13+);
  • Settings for resolution, FPS, bitrate and window behavior.

Bluetooth is not supported by scrcpy/ADB. The Bluetooth tab explains why and
offers an experimental alternative using Bluetooth PAN tethering.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Network
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk

try:
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
except (ImportError, ValueError):
    Gst = None

APP_ID = "com.felipe.EspelharCelular"
APP_NAME = "Espelhar Celular"
APP_VERSION = "1.8.3"

CONFIG_DIR = Path(GLib.get_user_config_dir()) / "espelhar-celular"
CONFIG_FILE = CONFIG_DIR / "config.json"
LOG_DIR = Path(GLib.get_user_cache_dir()) / "espelhar-celular"
LOG_FILE = LOG_DIR / "app.log"
INPUT_DONE_MARKER = "__ESPELHAR_INPUT_DONE__"

RESOLUTIONS = [
    ("Nativa (recomendada)", None),
    ("1920 px", "1920"),
    ("1280 px", "1280"),
    ("1024 px", "1024"),
    ("800 px", "800"),
]
FPS_OPTIONS = [
    ("Padrão do aparelho", None),
    ("60 fps", "60"),
    ("30 fps", "30"),
]
BITRATE_OPTIONS = [
    ("8 Mbps (padrão)", "8M"),
    ("16 Mbps", "16M"),
    ("4 Mbps", "4M"),
    ("2 Mbps", "2M"),
]
PROFILES = [
    ("Automático (recomendado)", "auto"),
    ("Alta qualidade", "alta"),
    ("Wi-Fi estável (30 fps / 4 Mbps)", "wifi"),
    ("Econômico (Wi-Fi ruim)", "leve"),
    ("Manual", "manual"),
]

# Throughput (MB/s) below which automatic mode switches to the economical profile.
# The Wi-Fi profile (1080p, 4 Mbps) proves stable from ~2 MB/s upward; below
# that the link cannot sustain even the 4 Mbps cap comfortably.
WIFI_SLOW_MBPS = 1.5
# A measurement only influences the automatic profile for 15 minutes.
LINK_FRESH_SECONDS = 900

DEFAULT_CONFIG = {
    "audio": True,
    "audio_dup": False,
    "resolution": 0,
    "fps": 0,
    "bitrate": 0,
    "profile": 0,
    "link_mbps": 0.0,
    "link_at": 0.0,
    "gamepad": False,
    "stay_awake": False,
    "turn_screen_off": False,
    "always_on_top": False,
    "fullscreen": False,
    "embedded": True,
    "control": True,
    "auto_reconnect": True,
    "lock_on_exit": False,
    "last_ip": "",
    "connect_port": "5555",
    "pair_ip": "",
    "pair_port": "",
    "firetv_ip": "",
    "firetv_port": "5555",
}

TV_NAME_HINTS = (
    "fire tv", "fire_tv", "firetv", "aft", "amzn", "android tv",
    "google tv", "tv box", "chromecast", "nvidia shield", "mi box",
    "bravia", "smarttv", "smart tv",
)


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------

def run(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    """Runs a command and returns (exit code, stdout + stderr)."""
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=os.environ.copy(),
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except FileNotFoundError:
        return 127, f"Comando não encontrado: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, f"Tempo esgotado ao executar: {' '.join(cmd)}"
    except Exception as exc:  # pragma: no cover - general protection
        return 1, str(exc)


def find_adb() -> str:
    """Chooses the newest available adb (local SDK, PATH or system)."""
    candidates: list[str] = []
    sdk_root = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if sdk_root:
        candidates.append(str(Path(sdk_root) / "platform-tools" / "adb"))
    candidates.extend(
        [
            str(Path.home() / "Android" / "Sdk" / "platform-tools" / "adb"),
            shutil.which("adb") or "",
            str(Path.home() / ".local" / "bin" / "adb"),
            "/usr/local/bin/adb",
            "/usr/bin/adb",
        ]
    )

    best: tuple[tuple[int, int, int], str] | None = None
    fallback = ""
    seen: set[str] = set()
    for candidate in candidates:
        if not candidate:
            continue
        path = os.path.abspath(candidate)
        if (
            path in seen
            or not os.path.isfile(path)
            or not os.access(path, os.X_OK)
        ):
            continue
        seen.add(path)
        fallback = fallback or path
        _rc, output = run([path, "version"], 5)
        match = re.search(r"Version (\d+)\.(\d+)\.(\d+)", output)
        if not match:
            continue
        version = tuple(int(part) for part in match.groups())
        if best is None or version > best[0]:
            best = (version, path)
    if best:
        return best[1]
    return fallback or "adb"


def find_scrcpy() -> str:
    candidates = [
        shutil.which("scrcpy") or "",
        str(Path.home() / ".local" / "bin" / "scrcpy"),
        "/usr/local/bin/scrcpy",
        "/usr/bin/scrcpy",
        "/snap/bin/scrcpy",
    ]
    for candidate in candidates:
        if (
            candidate
            and os.path.isfile(candidate)
            and os.access(candidate, os.X_OK)
        ):
            return os.path.abspath(candidate)
    return "scrcpy"


def refresh_binaries() -> None:
    global ADB, SCRCPY
    ADB = find_adb()
    SCRCPY = find_scrcpy()


def command_exists(path: str) -> bool:
    return (
        bool(path)
        and os.path.isabs(path)
        and os.path.isfile(path)
        and os.access(path, os.X_OK)
    )


def scrcpy_env() -> dict:
    """scrcpy environment pointing to the same adb used by the program."""
    env = os.environ.copy()
    if command_exists(ADB):
        env["ADB"] = ADB
        env["PATH"] = str(Path(ADB).parent) + os.pathsep + env.get("PATH", "")
    return env


ADB = find_adb()
SCRCPY = find_scrcpy()


def nvidia_wayland_risk() -> bool:
    """Whether there is a known risk of GNOME deadlock with NVIDIA 595 on Wayland."""
    return (
        os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
        and Path("/proc/driver/nvidia/version").exists()
    )


def is_valid_ip(value: str) -> bool:
    try:
        parts = value.split(".")
        if len(parts) != 4:
            return False
        return all(
            part.isdigit() and len(part) <= 3 and 0 <= int(part) <= 255
            for part in parts
        )
    except (ValueError, AttributeError):
        return False


def is_valid_host(value: str) -> bool:
    """Accepts an IPv4 address or a simple hostname (e.g. firetv.local)."""
    if is_valid_ip(value):
        return True
    if not value or len(value) > 253:
        return False
    label = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    return re.fullmatch(rf"{label}(?:\.{label})*", value) is not None


def is_valid_port(value: str) -> bool:
    value = str(value or "").strip()
    return value.isdigit() and 1 <= int(value) <= 65535


def is_network_serial(serial: str) -> bool:
    """Whether an adb serial refers to a TCP/IP or mDNS network device."""
    return (
        ":" in serial
        or "_adb-tls-connect" in serial
        or "_adb._tcp" in serial
        or serial.endswith("._tcp")
    )


def is_tv_model(model: str) -> bool:
    normalized = (model or "").lower().replace("_", " ").replace("-", " ")
    return any(hint in normalized for hint in TV_NAME_HINTS)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for key in DEFAULT_CONFIG:
                if key in data:
                    cfg[key] = data[key]
    except (OSError, ValueError):
        pass

    for key, options in (
        ("resolution", RESOLUTIONS),
        ("fps", FPS_OPTIONS),
        ("bitrate", BITRATE_OPTIONS),
        ("profile", PROFILES),
    ):
        value = cfg.get(key)
        if not isinstance(value, int) or not 0 <= value < len(options):
            cfg[key] = 0

    for key in ("link_mbps", "link_at"):
        try:
            cfg[key] = max(0.0, float(cfg.get(key) or 0.0))
        except (TypeError, ValueError):
            cfg[key] = 0.0

    for key in (
        "audio", "audio_dup", "stay_awake", "turn_screen_off",
        "always_on_top", "fullscreen", "embedded", "control", "auto_reconnect",
        "gamepad", "lock_on_exit",
    ):
        cfg[key] = bool(cfg.get(key))

    for key in (
        "last_ip", "connect_port", "pair_ip", "pair_port",
        "firetv_ip", "firetv_port",
    ):
        cfg[key] = str(cfg.get(key) or "").strip()
    if not is_valid_port(cfg["connect_port"]):
        cfg["connect_port"] = "5555"
    if not is_valid_port(cfg["firetv_port"]):
        cfg["firetv_port"] = "5555"
    return cfg


def save_config(cfg: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(CONFIG_FILE)
    except OSError:
        pass


def parse_devices(output: str) -> list[dict]:
    devices: list[dict] = []
    for line in output.splitlines():
        line = line.strip()
        if (
            not line
            or line.startswith("List of devices")
            or line.startswith("*")
            or line.startswith("adb server")
        ):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta: dict[str, str] = {}
        for item in parts[2:]:
            if ":" in item:
                key, value = item.split(":", 1)
                meta[key] = value
        model = meta.get("model", "").replace("_", " ").strip()
        devices.append(
            {
                "serial": serial,
                "state": state,
                "model": model or serial,
                "meta": meta,
                "is_network": is_network_serial(serial),
            }
        )
    return devices


def list_devices() -> tuple[list[dict], str]:
    rc, output = run([ADB, "devices", "-l"], 10)
    if rc != 0:
        return [], output
    return parse_devices(output), output


def get_wifi_ip(serial: str) -> str | None:
    """Gets the IPv4 address of the device's Wi-Fi interface."""
    commands = [
        ["shell", "ip", "-4", "addr", "show", "wlan0"],
        ["shell", "ip", "-4", "-o", "addr", "show", "scope", "global"],
        ["shell", "ip", "route"],
        ["shell", "ip", "-4", "addr", "show", "wlan1"],
    ]
    for command in commands:
        rc, output = run([ADB, "-s", serial, *command], 10)
        if rc != 0:
            continue
        match = re.search(r"inet (\d{1,3}(?:\.\d{1,3}){3})", output)
        if match and not match.group(1).startswith("127."):
            return match.group(1)
        match = re.search(r"src (\d{1,3}(?:\.\d{1,3}){3})", output)
        if match and not match.group(1).startswith("127."):
            return match.group(1)
    return None


def get_android_info(serial: str) -> dict | None:
    rc, output = run([ADB, "-s", serial, "shell", "getprop"], 15)
    if rc != 0:
        return None
    props: dict[str, str] = {}
    for line in output.splitlines():
        match = re.match(r"^\[([^\]]+)\]: \[(.*)\]\s*$", line.strip())
        if match:
            props[match.group(1)] = match.group(2).strip()
    release = props.get("ro.build.version.release", "")
    if not release:
        return None
    sdk: int | None = None
    try:
        sdk = int(props.get("ro.build.version.sdk", ""))
    except ValueError:
        pass
    model = props.get("ro.product.model", "")
    manufacturer = props.get("ro.product.manufacturer", "")
    device = props.get("ro.product.device", "")
    characteristics = props.get("ro.build.characteristics", "")
    is_tv = (
        "tv" in [part.strip().lower() for part in characteristics.split(",")]
        or is_tv_model(model)
        or is_tv_model(manufacturer)
        or is_tv_model(device)
    )
    return {
        "release": release,
        "sdk": sdk,
        "model": model,
        "manufacturer": manufacturer,
        "device": device,
        "characteristics": characteristics,
        "is_tv": is_tv,
    }


def parse_mdns(output: str) -> list[dict]:
    services: list[dict] = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("List of"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        service_type = next((p for p in parts if "._tcp" in p), "")
        address = next(
            (p for p in parts if re.fullmatch(r"\d+\.\d+\.\d+\.\d+:\d+", p)),
            "",
        )
        if not service_type or not address:
            continue
        ip, port = address.rsplit(":", 1)
        services.append(
            {
                "name": parts[0],
                "type": service_type,
                "address": address,
                "ip": ip,
                "port": port,
            }
        )
    return services


def link_is_fresh(cfg: dict) -> bool:
    """Is the throughput measurement still valid for deciding the automatic profile?"""
    measured_at = cfg.get("link_at") or 0.0
    return bool(measured_at) and (time.time() - measured_at) <= LINK_FRESH_SECONDS


def resolve_profile(cfg: dict, is_network: bool) -> str:
    """Effective profile. Automatic mode decides by transport and throughput.

    USB is stable and fast, so it uses high quality. Wi-Fi on a saturated
    2.4 GHz channel does not deliver scrcpy's default 8 Mbps, which makes the
    image stutter: in that case we use a bitrate cap and no audio. If the
    measured throughput is very low, it falls back to the economical profile.
    """
    profile = PROFILES[cfg["profile"]][1]
    if profile != "auto":
        return profile
    if not is_network:
        return "alta"
    link = cfg.get("link_mbps") or 0.0
    if link_is_fresh(cfg) and 0 < link < WIFI_SLOW_MBPS:
        return "leve"
    return "wifi"


def resolve_video_params(
    cfg: dict,
    is_network: bool,
    is_tv: bool = False,
    sdk: int | None = None,
) -> dict:
    """scrcpy video/audio parameters for the active profile."""
    profile = resolve_profile(cfg, is_network)
    if profile == "leve":
        max_size, max_fps, bitrate, codec = "720", "30", "2M", "h264"
    elif profile == "wifi":
        max_size, max_fps, bitrate, codec = None, "30", "4M", "h264"
    elif profile == "alta":
        # The "High quality" profile is fixed: native resolution, device fps, 8 Mbps.
        max_size, max_fps, bitrate, codec = None, None, "8M", None
    else:  # "manual" uses the settings controls
        max_size = RESOLUTIONS[cfg["resolution"]][1]
        max_fps = FPS_OPTIONS[cfg["fps"]][1]
        bitrate = BITRATE_OPTIONS[cfg["bitrate"]][1]
        codec = None

    # Audio capture requires Android 11 (API 30).
    audio = bool(cfg["audio"]) and (sdk is None or sdk >= 30)
    # Fire TV sticks lack an Opus encoder; AAC works on Android 13+.
    audio_codec = "aac" if (is_tv and audio) else None
    audio_dup = (
        bool(cfg["audio_dup"])
        and audio
        and not is_tv
        and (sdk is None or sdk >= 33)
    )
    return {
        "profile": profile,
        "max_size": max_size,
        "max_fps": max_fps,
        "bitrate": bitrate,
        "audio": audio,
        "audio_codec": audio_codec,
        "audio_dup": audio_dup,
        "codec": codec,
    }


def measure_link_mbps(
    serial: str, megabytes: int = 8, timeout: int = 45
) -> tuple[float, str]:
    """Measures the actual throughput of the ADB channel in the phone → PC direction.

    It is exactly the path scrcpy video takes, so it helps decide whether the
    link can handle 1080p/4 Mbps or whether the economical profile is needed.
    """
    cmd = [
        ADB, "-s", serial, "exec-out",
        f"dd if=/dev/zero bs=1M count={megabytes} 2>/dev/null",
    ]
    start = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=os.environ.copy(),
        )
    except subprocess.TimeoutExpired:
        return 0.0, "tempo esgotado ao medir a conexão"
    except OSError as exc:
        return 0.0, str(exc)

    elapsed = max(time.monotonic() - start, 0.001)
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        return 0.0, detail or f"adb terminou com código {proc.returncode}"
    total = len(proc.stdout or b"")
    if total == 0:
        return 0.0, "nenhum dado recebido do aparelho"
    return total / elapsed / (1024 * 1024), ""


GAMEPAD_HINTS = (
    "wireless controller", "dualsense", "dualshock", "playstation",
    "xbox", "gamepad", "joystick", "8bitdo", "switch pro",
)


def detect_gamepads() -> list[str]:
    """Names of controllers connected to the PC.

    Reads /proc/bus/input/devices and considers only devices that expose
    a joystick handler (js*), which excludes keyboards, mice and microphones.
    """
    try:
        data = Path("/proc/bus/input/devices").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return []

    found: list[str] = []
    for block in data.split("\n\n"):
        if not re.search(r"Handlers=.*\bjs\d+", block):
            continue
        match = re.search(r'^N: Name="?([^"\n]+)"?$', block, re.MULTILINE)
        if not match:
            continue
        name = match.group(1).strip()
        if any(hint in name.lower() for hint in GAMEPAD_HINTS):
            found.append(name)
    return found


def lock_device_screen(serial: str) -> bool:
    """Puts the Android screen to sleep (locks the phone) via ADB."""
    rc, _output = run(
        [ADB, "-s", serial, "shell", "input", "keyevent", "KEYCODE_SLEEP"],
        8,
    )
    return rc == 0


def find_loopback_device() -> str | None:
    """Return a free v4l2loopback device node, preferring the app's own one."""
    base = Path("/sys/class/video4linux")
    candidates: list[tuple[int, str]] = []
    if base.is_dir():
        for entry in sorted(base.glob("video*")):
            try:
                name = (entry / "name").read_text(
                    encoding="utf-8", errors="replace"
                ).strip().lower()
            except OSError:
                continue
            if not any(
                marker in name
                for marker in (
                    "loopback", "virtual camera", "virtual_camera",
                    "dummy video", "espelhar",
                )
            ):
                continue
            dev = f"/dev/{entry.name}"
            if os.path.exists(dev) and os.access(dev, os.R_OK | os.W_OK):
                # Prefer the dedicated "Espelhar..." device over other
                # v4l2loopback devices (for example, OBS Virtual Camera).
                rank = 0 if "espelhar" in name else 1
                candidates.append((rank, dev))
    candidates.sort()
    for _rank, dev in candidates:
        rc, _output = run(["fuser", "-s", dev], 2)
        if rc != 0:
            return dev
    return None


def embedded_view_available() -> tuple[bool, str]:
    """Check GStreamer/v4l2loopback prerequisites for the embedded viewer.

    Returns (True, device_path) when ready, otherwise (False, reason).
    """
    if Gst is None:
        return False, "GStreamer Python bindings (python3-gst-1.0) are missing"
    try:
        Gst.init(None)
        if Gst.ElementFactory.find("gtk4paintablesink") is None:
            return (
                False,
                "GStreamer plugin gtk4paintablesink (gstreamer1.0-gtk4) is missing",
            )
    except Exception as exc:
        return False, f"GStreamer is unavailable: {exc}"
    device = find_loopback_device()
    if not device:
        return False, "no free v4l2loopback device (OBS Virtual Camera) was found"
    return True, device


def get_screen_size(serial: str) -> tuple[int, int] | None:
    """Return the device's current logical screen size in pixels."""
    rc, output = run([ADB, "-s", serial, "shell", "wm", "size"], 8)
    if rc != 0:
        return None
    match = re.search(r"Override size:\s*(\d+)x(\d+)", output)
    if not match:
        match = re.search(r"Physical size:\s*(\d+)x(\d+)", output)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def build_scrcpy_command(
    serial: str,
    cfg: dict,
    model: str = "Celular",
    is_network: bool = False,
    is_tv: bool = False,
    sdk: int | None = None,
    embedded: bool = False,
    v4l2_device: str | None = None,
) -> list[str]:
    params = resolve_video_params(cfg, is_network, is_tv, sdk)
    cmd = [
        SCRCPY,
        "-s", serial,
        "--window-title", f"Espelhar — {model}",
    ]
    if embedded:
        # Control stays enabled because scrcpy requires it for device-side
        # actions such as --turn-screen-off and --stay-awake. With --no-window
        # there is no scrcpy input window; the embedded viewer uses ADB input.
        cmd.append("--no-window")
        if v4l2_device:
            cmd.append(f"--v4l2-sink={v4l2_device}")
    if params["audio"]:
        if sdk is not None:
            cmd.append("--require-audio")
        if params["audio_codec"]:
            cmd.extend(["--audio-codec", params["audio_codec"]])
        if params["audio_dup"]:
            cmd.append("--audio-dup")
    else:
        cmd.append("--no-audio")

    if params["max_size"]:
        cmd.extend(["--max-size", params["max_size"]])
    if params["max_fps"]:
        cmd.extend(["--max-fps", params["max_fps"]])
    if params["bitrate"] != "8M":
        cmd.extend(["--video-bit-rate", params["bitrate"]])
    if params["codec"]:
        cmd.extend(["--video-codec", params["codec"]])

    if cfg["stay_awake"]:
        cmd.append("--stay-awake")
    if cfg["turn_screen_off"] and not is_tv:
        cmd.append("--turn-screen-off")
    if not embedded:
        if cfg["always_on_top"]:
            cmd.append("--always-on-top")
        if cfg["fullscreen"]:
            cmd.append("--fullscreen")
        if not cfg["control"]:
            cmd.append("--no-control")
        if cfg["gamepad"] and (sdk is None or sdk >= 31):
            # Creates a virtual HID controller on the device and forwards the PC gamepad.
            cmd.append("--gamepad=uhid")
    return cmd


def local_ipv4_interfaces() -> list[tuple[IPv4Network, str]]:
    """Returns (network, own_ip) for each active global IPv4 interface."""
    rc, output = run(["ip", "-4", "-o", "addr", "show", "scope", "global"], 10)
    interfaces: list[tuple[IPv4Network, str]] = []
    if rc != 0:
        return interfaces
    for line in output.splitlines():
        match = re.search(
            r"inet\s+(\d{1,3}(?:\.\d{1,3}){3})/(\d{1,2})", line
        )
        if not match:
            continue
        own_ip = match.group(1)
        try:
            network = IPv4Network(
                f"{own_ip}/{match.group(2)}", strict=False
            )
        except ValueError:
            continue
        # Scan at most a /24 around our own address to stay fast.
        if network.prefixlen < 24:
            network = IPv4Network(f"{own_ip}/24", strict=False)
        interfaces.append((network, own_ip))
    return interfaces


def tcp_port_open(ip: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except OSError:
        return False


def scan_tcp_hosts(port: int = 5555) -> list[str]:
    """Scans local /24 networks for hosts with the given TCP port open."""
    hosts: list[str] = []
    seen: set[str] = set()
    for network, own_ip in local_ipv4_interfaces():
        for address in network.hosts():
            ip = str(address)
            if ip == own_ip or ip in seen:
                continue
            seen.add(ip)
            hosts.append(ip)
    if not hosts:
        return []
    with ThreadPoolExecutor(max_workers=64) as pool:
        results = list(
            pool.map(lambda ip: tcp_port_open(ip, port), hosts)
        )
    return [ip for ip, is_open in zip(hosts, results) if is_open]


def icon_button(label: str, icon_name: str, css: str | None = None) -> Gtk.Button:
    button = Gtk.Button()
    content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
    content.set_halign(Gtk.Align.CENTER)
    content.append(Gtk.Image.new_from_icon_name(icon_name))
    content.append(Gtk.Label(label=label))
    button.set_child(content)
    if css:
        button.add_css_class(css)
    return button


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(1280, 900)
        self.set_size_request(860, 540)

        self.cfg = load_config()
        self.devices: list[dict] = []
        self.device_signature: tuple | None = None
        self.info_cache: dict[str, dict] = {}
        self.selected_serial: str | None = None
        self._pending_select: str | None = None
        self._updating_dropdown = False
        self._fetching = False
        self._busy = False
        self._discovering = False
        self._mdns_attempted = False
        self._mdns_rows: list[Adw.ActionRow] = []
        self._auto_connecting = False
        self._auto_attempting = False
        self._last_auto_attempt = 0.0
        self._auto_fail_count = 0
        self._auto_warned = False
        self._manual_wifi_off = False
        self._tv_auto_connecting = False
        self._tv_last_auto_attempt = 0.0
        self._tv_auto_fail_count = 0
        self._tv_auto_warned = False
        self._manual_tv_off = False
        self._scanning_tv = False
        self._tv_scan_rows: list[Adw.ActionRow] = []
        self._syncing_fullscreen = False
        self._syncing_f11 = False
        self._f11_settings = None
        try:
            self._f11_settings = Gio.Settings.new(
                "org.gnome.desktop.wm.keybindings"
            )
        except Exception:
            self._f11_settings = None

        self.proc: subprocess.Popen | None = None
        self.active_serial: str | None = None
        self.active_model: str | None = None
        self.active_summary: str = ""
        self.active_is_tv = False
        self._video_description: str = ""
        self._stopping = False
        self._closing = False
        self._syncing_sidebar = False
        self._embedded_session = False
        self._v4l2_device: str | None = None
        self._gst_pipeline = None
        self._gst_bus = None
        self._gst_failed = False
        self._fallback_native_pending = False
        self._stage_message: tuple[str, str, str] | None = None
        self._screen_sizes: dict[str, tuple[int, int]] = {}
        self._input_items: deque[tuple[str, str]] = deque()
        self._input_cond = threading.Condition()
        self._input_shell = None
        self._input_shell_serial: str | None = None
        self._input_prefix = "input"
        self._input_prefix_serial: str | None = None
        self._input_motion_supported = True
        self._fallback_start: tuple[tuple[int, int], float] | None = None
        self._pointer_down = False
        self._pointer_last_device: tuple[int, int] | None = None
        self._last_mouse = (0.0, 0.0)
        self._app_fullscreen_started = False
        self._css_installed = False

        self._prepare_log_file()
        self._build_ui()
        self._append_log(
            f"--- sessão iniciada em {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n"
        )
        self._update_saved_endpoint_row()
        self._update_firetv_saved_row()
        self._refresh_dependency_ui()
        self._update_embedded_ui()
        self._refresh_devices()
        GLib.timeout_add_seconds(4, self._poll_devices)
        self.connect("close-request", self._on_close)
        threading.Thread(target=self._input_worker, daemon=True).start()

    # -- UI construction ---------------------------------------------------

    def _install_css(self) -> None:
        if self._css_installed:
            return
        display = Gdk.Display.get_default()
        if display is None:
            return
        provider = Gtk.CssProvider()
        provider.load_from_data(
            b"""
            .mirror-stage { background-color: #000000; }
            .mirror-picture { background-color: #000000; }
            .mirror-placeholder-icon { color: #ffffff; opacity: 0.85; }
            .mirror-placeholder-title { color: #ffffff; font-size: 1.5em; font-weight: 700; }
            .mirror-placeholder-sub { color: #b8b8b8; }
            """
        )
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self._css_installed = True

    def _build_ui(self) -> None:
        self._install_css()
        self.toasts = Adw.ToastOverlay()
        toolbar = Adw.ToolbarView()
        self.toasts.set_child(toolbar)
        self.set_content(self.toasts)

        self.stack = Adw.ViewStack()
        self.stack.add_titled_with_icon(
            self._build_home_page(), "inicio", "Início", "go-home-symbolic"
        )
        self.stack.add_titled_with_icon(
            self._build_wifi_page(), "wifi", "Wi-Fi", "network-wireless-symbolic"
        )
        self.stack.add_titled_with_icon(
            self._build_firetv_page(), "firetv", "Fire TV", "tv-symbolic"
        )
        self.stack.add_titled_with_icon(
            self._build_bluetooth_page(),
            "bluetooth",
            "Bluetooth",
            "bluetooth-symbolic",
        )
        self.stack.add_titled_with_icon(
            self._build_settings_page(),
            "ajustes",
            "Ajustes",
            "emblem-system-symbolic",
        )
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)

        # Settings sidebar embedded in the same window as the mirror stage.
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        sidebar.set_size_request(360, -1)
        sidebar.add_css_class("settings-sidebar")
        sidebar_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        sidebar_header.set_margin_top(10)
        sidebar_header.set_margin_bottom(8)
        sidebar_header.set_margin_start(12)
        sidebar_header.set_margin_end(12)
        sidebar_title = Gtk.Label(label="Configurações", xalign=0)
        sidebar_title.add_css_class("title-5")
        sidebar_title.set_hexpand(True)
        sidebar_header.append(sidebar_title)
        sidebar.append(sidebar_header)

        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self.stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.NARROW)
        switcher.set_halign(Gtk.Align.CENTER)
        switcher.set_margin_bottom(8)
        sidebar.append(switcher)
        sidebar.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        sidebar.append(self.stack)

        self.split_view = Adw.OverlaySplitView()
        self.split_view.set_sidebar(sidebar)
        self.split_view.set_content(self._build_mirror_stage())
        self.split_view.set_sidebar_position(Gtk.PackType.END)
        self.split_view.set_min_sidebar_width(360)
        self.split_view.set_max_sidebar_width(420)
        self.split_view.set_show_sidebar(True)
        self.split_view.connect(
            "notify::show-sidebar", self._on_sidebar_visibility_changed
        )

        header = Adw.HeaderBar()
        self.header_title = Adw.WindowTitle(title=APP_NAME)
        header.set_title_widget(self.header_title)

        menu = Gio.Menu()
        menu.append("Sobre o Espelhar Celular", "win.about")
        menu_button = Gtk.MenuButton()
        menu_button.set_icon_name("open-menu-symbolic")
        menu_button.set_menu_model(menu)
        menu_button.set_tooltip_text("Menu")
        header.pack_end(menu_button)

        self.sidebar_toggle = Gtk.ToggleButton()
        self.sidebar_toggle.set_icon_name("emblem-system-symbolic")
        self.sidebar_toggle.set_tooltip_text(
            "Mostrar/ocultar a barra de configurações"
        )
        self.sidebar_toggle.set_active(True)
        self.sidebar_toggle.connect("toggled", self._on_sidebar_toggle)
        header.pack_end(self.sidebar_toggle)

        about_action = Gio.SimpleAction.new("about", None)
        about_action.connect("activate", self._show_about)
        self.add_action(about_action)

        toolbar.add_top_bar(header)
        toolbar.set_content(self.split_view)

        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        if theme.has_icon("espelhar-celular"):
            self.set_icon_name("espelhar-celular")
        else:
            self.set_icon_name("phone")

    def _build_mirror_stage(self) -> Gtk.Widget:
        """Black, phone-centered stage with the embedded GStreamer video."""
        self.mirror_stage = Gtk.Overlay()
        self.mirror_stage.add_css_class("mirror-stage")
        self.mirror_stage.set_hexpand(True)
        self.mirror_stage.set_vexpand(True)
        self.mirror_stage.set_focusable(True)

        self.stage_stack = Gtk.Stack()
        self.stage_stack.set_hexpand(True)
        self.stage_stack.set_vexpand(True)
        self.stage_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stage_stack.set_transition_duration(150)

        placeholder = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        placeholder.set_halign(Gtk.Align.CENTER)
        placeholder.set_valign(Gtk.Align.CENTER)
        placeholder.set_margin_top(32)
        placeholder.set_margin_bottom(32)
        placeholder.set_margin_start(32)
        placeholder.set_margin_end(32)
        self.stage_icon = Gtk.Image.new_from_icon_name("phone-symbolic")
        self.stage_icon.set_pixel_size(80)
        self.stage_icon.set_halign(Gtk.Align.CENTER)
        self.stage_icon.add_css_class("mirror-placeholder-icon")
        self.stage_title = Gtk.Label()
        self.stage_title.add_css_class("mirror-placeholder-title")
        self.stage_title.set_wrap(True)
        self.stage_title.set_justify(Gtk.Justification.CENTER)
        self.stage_title.set_max_width_chars(40)
        self.stage_sub = Gtk.Label()
        self.stage_sub.add_css_class("mirror-placeholder-sub")
        self.stage_sub.set_wrap(True)
        self.stage_sub.set_justify(Gtk.Justification.CENTER)
        self.stage_sub.set_max_width_chars(48)
        placeholder.append(self.stage_icon)
        placeholder.append(self.stage_title)
        placeholder.append(self.stage_sub)

        self.mirror_picture = Gtk.Picture()
        self.mirror_picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        self.mirror_picture.set_can_shrink(True)
        self.mirror_picture.set_hexpand(True)
        self.mirror_picture.set_vexpand(True)
        self.mirror_picture.add_css_class("mirror-picture")

        self.stage_stack.add_named(placeholder, "placeholder")
        self.stage_stack.add_named(self.mirror_picture, "video")
        self.mirror_stage.set_child(self.stage_stack)
        self.stage_stack.set_visible_child_name("placeholder")

        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("pressed", self._on_video_pressed)
        click.connect("released", self._on_video_released)
        self.mirror_picture.add_controller(click)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_video_motion)
        self.mirror_picture.add_controller(motion)

        scroll = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL
        )
        scroll.connect("scroll", self._on_video_scroll)
        self.mirror_picture.add_controller(scroll)

        key = Gtk.EventControllerKey()
        key.connect("key-pressed", self._on_video_key)
        self.mirror_stage.add_controller(key)

        self._set_stage_message(
            "phone-symbolic", "Procurando dispositivos…", ""
        )
        return self.mirror_stage

    def _on_sidebar_toggle(self, button: Gtk.ToggleButton) -> None:
        if self._syncing_sidebar:
            return
        self.split_view.set_show_sidebar(button.get_active())

    def _on_sidebar_visibility_changed(
        self, split_view: Adw.OverlaySplitView, _pspec
    ) -> None:
        if not hasattr(self, "sidebar_toggle"):
            return
        self._syncing_sidebar = True
        self.sidebar_toggle.set_active(split_view.get_show_sidebar())
        self._syncing_sidebar = False

    def _page_scroller(self, child: Gtk.Widget) -> Gtk.ScrolledWindow:
        clamp = Adw.Clamp()
        clamp.set_maximum_size(840)
        clamp.set_tightening_threshold(680)
        clamp.set_child(child)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_child(clamp)
        return scroller

    def _build_home_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_margin_top(20)
        box.set_margin_bottom(20)
        box.set_margin_start(16)
        box.set_margin_end(16)

        # Status card
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.add_css_class("card")
        pad = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        pad.set_margin_top(18)
        pad.set_margin_bottom(18)
        pad.set_margin_start(18)
        pad.set_margin_end(18)
        card.append(pad)

        self.status_icon = Gtk.Image.new_from_icon_name("phone-symbolic")
        self.status_icon.set_pixel_size(40)
        self.status_icon.set_valign(Gtk.Align.START)
        pad.append(self.status_icon)

        texts = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        texts.set_hexpand(True)
        self.status_title = Gtk.Label(xalign=0)
        self.status_title.add_css_class("title-2")
        self.status_title.set_wrap(True)
        self.status_sub = Gtk.Label(xalign=0)
        self.status_sub.add_css_class("dim-label")
        self.status_sub.set_wrap(True)
        texts.append(self.status_title)
        texts.append(self.status_sub)
        pad.append(texts)

        self.spinner = Gtk.Spinner()
        self.spinner.set_valign(Gtk.Align.CENTER)
        self.spinner.set_visible(False)
        pad.append(self.spinner)
        box.append(card)

        # Device selection
        device_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        device_label = Gtk.Label(label="Dispositivo", xalign=0)
        device_label.add_css_class("title-5")
        device_box.append(device_label)

        device_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.device_dropdown = Gtk.DropDown()
        self.device_dropdown.set_hexpand(True)
        self.device_dropdown.set_model(Gtk.StringList.new(["Nenhum dispositivo encontrado"]))
        self.device_dropdown.set_sensitive(False)
        self.device_dropdown.connect("notify::selected", self._on_device_changed)
        device_row.append(self.device_dropdown)

        refresh_button = Gtk.Button(icon_name="view-refresh-symbolic")
        refresh_button.set_tooltip_text("Atualizar lista de dispositivos")
        refresh_button.connect("clicked", lambda *_: self._refresh_devices())
        device_row.append(refresh_button)
        device_box.append(device_row)

        self.device_detail = Gtk.Label(xalign=0)
        self.device_detail.add_css_class("dim-label")
        self.device_detail.set_wrap(True)
        device_box.append(self.device_detail)
        box.append(device_box)

        # Action buttons
        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.start_btn = icon_button(
            "Iniciar espelhamento",
            "media-playback-start-symbolic",
            "suggested-action",
        )
        self.start_btn.add_css_class("pill")
        self.start_btn.set_hexpand(True)
        self.start_btn.set_size_request(-1, 48)
        self.start_btn.connect("clicked", self._start_mirror)
        actions.append(self.start_btn)

        self.stop_btn = icon_button(
            "Parar",
            "media-playback-stop-symbolic",
            "pill",
        )
        self.stop_btn.set_size_request(120, 48)
        self.stop_btn.set_sensitive(False)
        self.stop_btn.connect("clicked", self._stop_mirror)
        actions.append(self.stop_btn)
        box.append(actions)

        hint = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        hint.set_halign(Gtk.Align.START)
        hint_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        wifi_link = icon_button("Wi-Fi", "network-wireless-symbolic", "flat")
        wifi_link.set_tooltip_text("Configurar conexão Wi-Fi")
        wifi_link.connect("clicked", lambda *_: self._switch_page("wifi"))
        hint_row.append(wifi_link)
        firetv_link = icon_button("Fire TV", "tv-symbolic", "flat")
        firetv_link.set_tooltip_text("Conectar Fire TV")
        firetv_link.connect("clicked", lambda *_: self._switch_page("firetv"))
        hint_row.append(firetv_link)

        self.fullscreen_toggle = Gtk.ToggleButton()
        self.fullscreen_toggle.add_css_class("flat")
        fullscreen_content = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=6
        )
        fullscreen_content.append(
            Gtk.Image.new_from_icon_name("view-fullscreen-symbolic")
        )
        fullscreen_content.append(Gtk.Label(label="Tela cheia"))
        self.fullscreen_toggle.set_child(fullscreen_content)
        self.fullscreen_toggle.set_active(self.cfg["fullscreen"])
        self.fullscreen_toggle.set_tooltip_text(
            "Iniciar o espelhamento em tela cheia. "
            "Durante a sessão, use F11 (ou Alt+F na janela do scrcpy)."
        )
        self.fullscreen_toggle.connect("toggled", self._on_fullscreen_toggle)
        hint_row.append(self.fullscreen_toggle)
        hint.append(hint_row)
        box.append(hint)

        # Log
        self.log_expander = Gtk.Expander(label="Registro do scrcpy")
        self.log_expander.set_expanded(False)
        self.log_buffer = Gtk.TextBuffer()
        self.log_view = Gtk.TextView(buffer=self.log_buffer)
        self.log_view.set_editable(False)
        self.log_view.set_cursor_visible(False)
        self.log_view.set_monospace(True)
        self.log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.log_view.set_margin_top(8)
        self.log_view.set_margin_bottom(8)
        self.log_view.set_margin_start(8)
        self.log_view.set_margin_end(8)
        self.log_scroller = Gtk.ScrolledWindow()
        self.log_scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.log_scroller.set_min_content_height(220)
        self.log_scroller.set_child(self.log_view)
        self.log_expander.set_child(self.log_scroller)
        box.append(self.log_expander)

        self._set_status("Procurando dispositivos…", "")
        self._update_ready_state()
        return self._page_scroller(box)

    def _build_wifi_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        usb_group = Adw.PreferencesGroup()
        usb_group.set_title("Ativar Wi-Fi pelo USB")
        usb_group.set_description(
            "Conecte o celular por USB uma vez. O programa habilita o ADB na "
            "porta 5555, descobre o IP e conecta pela rede. Depois o cabo pode "
            "ser desconectado. Mantenha o celular desbloqueado: o aparelho pode "
            "pedir autorização de depuração novamente."
        )
        usb_row = Adw.ActionRow()
        usb_row.set_title("Habilitar ADB via Wi-Fi")
        usb_row.set_subtitle("Usa a rede Wi-Fi do celular e a porta 5555")
        self.wifi_usb_row = usb_row
        self.wifi_usb_btn = Gtk.Button(label="Ativar Wi-Fi")
        self.wifi_usb_btn.add_css_class("suggested-action")
        self.wifi_usb_btn.set_valign(Gtk.Align.CENTER)
        self.wifi_usb_btn.connect("clicked", self._enable_wifi_usb)
        usb_row.add_suffix(self.wifi_usb_btn)
        usb_group.add(usb_row)
        page.add(usb_group)

        pair_group = Adw.PreferencesGroup()
        pair_group.set_title("Pareamento sem fio (Android 11+)")
        pair_group.set_description(
            "No celular: Opções do desenvolvedor → Depuração sem fio → "
            "Parear dispositivo com código. Informe o IP, a porta de "
            "pareamento e o código de 6 dígitos."
        )
        self.pair_ip = Adw.EntryRow(title="IP do celular")
        self.pair_ip.set_text(self.cfg.get("pair_ip") or self.cfg.get("last_ip") or "")
        self.pair_port = Adw.EntryRow(title="Porta de pareamento")
        self.pair_port.set_text(self.cfg.get("pair_port") or "")
        self.pair_port.set_input_purpose(Gtk.InputPurpose.DIGITS)
        self.pair_code = Adw.EntryRow(title="Código de 6 dígitos")
        self.pair_code.set_input_purpose(Gtk.InputPurpose.DIGITS)
        pair_group.add(self.pair_ip)
        pair_group.add(self.pair_port)
        pair_group.add(self.pair_code)

        pair_action = Adw.ActionRow()
        pair_action.set_title("Parear e conectar")
        pair_action.set_subtitle("O código aparece na tela do celular")
        self.pair_btn = Gtk.Button(label="Parear")
        self.pair_btn.add_css_class("suggested-action")
        self.pair_btn.set_valign(Gtk.Align.CENTER)
        self.pair_btn.connect("clicked", self._pair_wifi)
        pair_action.add_suffix(self.pair_btn)
        pair_group.add(pair_action)
        page.add(pair_group)

        connect_group = Adw.PreferencesGroup()
        connect_group.set_title("Conectar por Wi-Fi")
        connect_group.set_description(
            "Use o IP e a porta exibidos em Depuração sem fio no celular. "
            "Se o Wi-Fi foi ativado pelo USB, a porta costuma ser 5555."
        )
        self.connect_ip = Adw.EntryRow(title="IP do celular")
        self.connect_ip.set_text(self.cfg.get("last_ip") or "")
        self.connect_port = Adw.EntryRow(title="Porta")
        self.connect_port.set_text(self.cfg.get("connect_port") or "5555")
        self.connect_port.set_input_purpose(Gtk.InputPurpose.DIGITS)
        connect_group.add(self.connect_ip)
        connect_group.add(self.connect_port)

        connect_action = Adw.ActionRow()
        connect_action.set_title("Conexão")
        self.disconnect_btn = Gtk.Button(label="Desconectar")
        self.disconnect_btn.set_valign(Gtk.Align.CENTER)
        self.disconnect_btn.connect("clicked", self._disconnect_wifi)
        self.connect_btn = Gtk.Button(label="Conectar")
        self.connect_btn.add_css_class("suggested-action")
        self.connect_btn.set_valign(Gtk.Align.CENTER)
        self.connect_btn.connect("clicked", self._connect_wifi)
        connect_action.add_suffix(self.disconnect_btn)
        connect_action.add_suffix(self.connect_btn)
        connect_group.add(connect_action)
        page.add(connect_group)

        self.mdns_group = Adw.PreferencesGroup()
        self.mdns_group.set_title("Descoberta automática")
        self.mdns_group.set_description(
            "Procura celulares com depuração sem fio ativa na mesma rede."
        )
        discover_row = Adw.ActionRow()
        discover_row.set_title("Buscar dispositivos")
        self.mdns_btn = Gtk.Button(label="Descobrir")
        self.mdns_btn.set_valign(Gtk.Align.CENTER)
        self.mdns_btn.connect("clicked", self._discover_mdns)
        discover_row.add_suffix(self.mdns_btn)
        self.mdns_group.add(discover_row)
        page.add(self.mdns_group)

        tip_group = Adw.PreferencesGroup()
        tip_group.set_title("Dicas")
        tip_group.set_description(
            "O computador e o celular precisam estar na mesma rede. "
            "Redes de convidados ou com isolamento de clientes podem impedir "
            "a conexão. Se o celular pedir autorização depois de ativar o "
            "Wi-Fi, desbloqueie a tela e aceite “Permitir depuração USB”. "
            "No Android 11, mantenha a tela desbloqueada ao iniciar."
        )
        page.add(tip_group)
        return page

    def _build_firetv_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        intro_group = Adw.PreferencesGroup()
        intro_group.set_title("Espelhar Fire TV Stick pelo Wi-Fi")
        intro_group.set_description(
            "Na TV: Configurações → Meu Fire TV → Sobre → clique 7 vezes em "
            "Build para liberar as Opções do desenvolvedor. Depois ative "
            "“Depuração ADB” (em algumas versões, “Depuração ADB pela rede”). "
            "Mantenha o computador e o Fire TV na mesma rede Wi-Fi. "
            "O áudio usa AAC automaticamente para não travar no Fire TV."
        )
        self.firetv_ip = Adw.EntryRow(title="IP do Fire TV")
        self.firetv_ip.set_text(self.cfg.get("firetv_ip") or "")
        self.firetv_ip.connect("activate", self._connect_firetv)
        self.firetv_port = Adw.EntryRow(title="Porta ADB")
        self.firetv_port.set_text(self.cfg.get("firetv_port") or "5555")
        self.firetv_port.set_input_purpose(Gtk.InputPurpose.DIGITS)
        self.firetv_port.connect("activate", self._connect_firetv)
        intro_group.add(self.firetv_ip)
        intro_group.add(self.firetv_port)

        connect_action = Adw.ActionRow()
        connect_action.set_title("Conexão com o Fire TV")
        connect_action.set_subtitle("Usa ADB sem fio na porta 5555 (ou na informada)")
        connect_action.set_use_markup(False)
        self.firetv_disconnect_btn = Gtk.Button(label="Desconectar")
        self.firetv_disconnect_btn.set_valign(Gtk.Align.CENTER)
        self.firetv_disconnect_btn.connect("clicked", self._disconnect_firetv)
        self.firetv_connect_btn = Gtk.Button(label="Conectar")
        self.firetv_connect_btn.add_css_class("suggested-action")
        self.firetv_connect_btn.set_valign(Gtk.Align.CENTER)
        self.firetv_connect_btn.connect("clicked", self._connect_firetv)
        connect_action.add_suffix(self.firetv_disconnect_btn)
        connect_action.add_suffix(self.firetv_connect_btn)
        intro_group.add(connect_action)

        self.firetv_saved_row = Adw.ActionRow()
        self.firetv_saved_row.set_title("Endereço salvo do Fire TV")
        self.firetv_saved_row.set_use_markup(False)
        self.firetv_forget_btn = Gtk.Button(label="Esquecer")
        self.firetv_forget_btn.set_valign(Gtk.Align.CENTER)
        self.firetv_forget_btn.connect("clicked", self._forget_firetv)
        self.firetv_saved_row.add_suffix(self.firetv_forget_btn)
        intro_group.add(self.firetv_saved_row)
        page.add(intro_group)

        discover_group = Adw.PreferencesGroup()
        discover_group.set_title("Descoberta automática")
        discover_group.set_description(
            "Procura anúncios mDNS de ADB e portas 5555 abertas na rede local "
            "para encontrar Fire TV Sticks."
        )
        scan_row = Adw.ActionRow()
        scan_row.set_title("Buscar Fire TV na rede")
        scan_row.set_subtitle("Pode levar alguns segundos")
        self.firetv_scan_btn = Gtk.Button(label="Buscar")
        self.firetv_scan_btn.set_valign(Gtk.Align.CENTER)
        self.firetv_scan_btn.connect("clicked", self._scan_firetv)
        scan_row.add_suffix(self.firetv_scan_btn)
        discover_group.add(scan_row)
        page.add(discover_group)

        self.firetv_results_group = Adw.PreferencesGroup()
        self.firetv_results_group.set_title("Fire TV encontrados")
        self.firetv_results_group.set_visible(False)
        page.add(self.firetv_results_group)

        tips_group = Adw.PreferencesGroup()
        tips_group.set_title("Dicas")
        tips_group.set_description(
            "O Fire TV precisa de “Depuração ADB” ativada nas Opções do "
            "desenvolvedor. Se a TV mostrar um aviso pedindo para permitir a "
            "depuração, aceite com o controle remoto. Em redes de convidados "
            "com isolamento de clientes a conexão é bloqueada. O perfil "
            "automático usa 30 fps e 4 Mbps no Wi-Fi."
        )
        page.add(tips_group)
        return page

    def _build_bluetooth_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        group = Adw.PreferencesGroup()
        group.set_title("Bluetooth não é compatível com espelhamento")
        group.set_description(
            "O scrcpy transmite tela e áudio por USB ou por rede TCP/IP. "
            "O ADB, usado para controlar o aparelho, não funciona por "
            "Bluetooth. Não existe pareamento Bluetooth para espelhar a tela."
        )
        page.add(group)

        alt_group = Adw.PreferencesGroup()
        alt_group.set_title("Alternativa experimental: rede via Bluetooth")
        alt_group.set_description(
            "É possível criar uma rede local entre o celular e o Ubuntu usando "
            "ancoragem Bluetooth. Isso não é Bluetooth \"direto\": o ADB continua "
            "usando TCP/IP, só que sobre a rede criada pelo Bluetooth.\n\n"
            "1. Pareie o celular em Configurações → Bluetooth.\n"
            "2. No celular, ative a ancoragem Bluetooth (compartilhamento de "
            "internet).\n"
            "3. No Ubuntu, conecte-se à rede do celular em Configurações → Rede.\n"
            "4. Habilite o ADB sem fio uma vez pela aba Wi-Fi, com o cabo USB.\n"
            "5. Clique em Verificar rede Bluetooth abaixo.\n\n"
            "O Wi-Fi é bem mais rápido e estável. Use esta alternativa apenas "
            "se não houver rede Wi-Fi disponível."
        )
        check_row = Adw.ActionRow()
        check_row.set_title("Verificar rede Bluetooth")
        check_row.set_subtitle("Procura uma interface PAN e tenta conectar em :5555")
        self.bt_check_btn = Gtk.Button(label="Verificar")
        self.bt_check_btn.set_valign(Gtk.Align.CENTER)
        self.bt_check_btn.connect("clicked", self._check_bluetooth)
        check_row.add_suffix(self.bt_check_btn)
        alt_group.add(check_row)

        settings_row = Adw.ActionRow()
        settings_row.set_title("Configurações de Bluetooth do Ubuntu")
        settings_row.set_subtitle("Parear o celular e ativar a rede")
        open_btn = Gtk.Button(label="Abrir")
        open_btn.set_valign(Gtk.Align.CENTER)
        open_btn.connect("clicked", self._open_bluetooth_settings)
        settings_row.add_suffix(open_btn)
        alt_group.add(settings_row)
        page.add(alt_group)
        return page

    def _build_settings_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        display_group = Adw.PreferencesGroup()
        display_group.set_title("Exibição")
        display_group.set_description(
            "O vídeo embutido mostra o aparelho dentro desta janela usando "
            "v4l2loopback + GStreamer, com toque, arrasto, rolagem e teclado "
            "básicos via ADB. Para controle completo, gamepad e atalhos do "
            "scrcpy, desligue esta opção e use a janela nativa."
        )
        self.embedded_row = self._switch_row(
            display_group,
            "Vídeo embutido nesta janela",
            "Mostra o espelhamento ao lado da barra de configurações",
            "embedded",
        )
        page.add(display_group)

        audio_group = Adw.PreferencesGroup()
        audio_group.set_title("Áudio")
        audio_group.set_description(
            "O áudio é transmitido por padrão em Android 11 ou superior."
        )
        self.audio_row = Adw.SwitchRow()
        self.audio_row.set_title("Transmitir áudio para o computador")
        self.audio_row.set_subtitle("O som do celular sai nas caixas de som do Ubuntu")
        self.audio_row.set_active(self.cfg["audio"])
        self.audio_row.connect(
            "notify::active",
            lambda row, _pspec: self._setting_changed("audio", row.get_active()),
        )
        audio_group.add(self.audio_row)

        self.audio_dup_row = Adw.SwitchRow()
        self.audio_dup_row.set_title("Manter áudio também no celular")
        self.audio_dup_row.set_subtitle(
            "Requer Android 13+. Alguns apps bloqueiam a captura de áudio."
        )
        self.audio_dup_row.set_active(self.cfg["audio_dup"])
        self.audio_dup_row.set_sensitive(self.cfg["audio"])
        self.audio_dup_row.connect(
            "notify::active",
            lambda row, _pspec: self._setting_changed("audio_dup", row.get_active()),
        )
        audio_group.add(self.audio_dup_row)
        page.add(audio_group)

        self.video_group = Adw.PreferencesGroup()
        self.video_group.set_title("Vídeo")
        self.video_group.set_description(
            "Resoluções menores e menos quadros por segundo reduzem o consumo "
            "e melhoram a estabilidade no Wi-Fi."
        )
        self.profile_row = self._combo_row(
            self.video_group, "Perfil de desempenho", PROFILES, "profile"
        )
        self.profile_hint_row = Adw.ActionRow()
        self.profile_hint_row.set_title("Perfil aplicado")
        self.profile_hint_row.set_subtitle("…")
        self.profile_hint_row.set_use_markup(False)
        self.video_group.add(self.profile_hint_row)
        self.resolution_row = self._combo_row(
            self.video_group, "Resolução máxima", RESOLUTIONS, "resolution"
        )
        self.fps_row = self._combo_row(
            self.video_group, "Taxa de quadros", FPS_OPTIONS, "fps"
        )
        self.bitrate_row = self._combo_row(
            self.video_group, "Bitrate de vídeo", BITRATE_OPTIONS, "bitrate"
        )
        page.add(self.video_group)

        behavior_group = Adw.PreferencesGroup()
        behavior_group.set_title("Comportamento")
        self._switch_row(
            behavior_group,
            "Manter tela do celular ligada",
            "Evita que o aparelho bloqueie durante o espelhamento",
            "stay_awake",
        )
        self._switch_row(
            behavior_group,
            "Apagar tela do celular ao espelhar",
            "A tela física fica apagada, mas o espelhamento continua",
            "turn_screen_off",
        )
        self._switch_row(
            behavior_group,
            "Bloquear celular ao encerrar ou sair",
            "Desliga a tela do celular ao fechar o espelhamento, "
            "desconectar o Wi-Fi ou fechar o programa",
            "lock_on_exit",
        )
        self.always_on_top_row = self._switch_row(
            behavior_group,
            "Janela sempre no topo",
            "Mantém a janela do celular sobre as demais",
            "always_on_top",
        )
        self.fullscreen_row = self._switch_row(
            behavior_group,
            "Iniciar em tela cheia",
            "Abre o espelhamento em tela cheia (F11 alterna).",
            "fullscreen",
        )

        self.f11_row = Adw.SwitchRow()
        self.f11_row.set_title("Usar F11 para tela cheia")
        self.f11_row.set_subtitle(
            "Alterna a janela em foco (inclusive o espelhamento) no GNOME"
        )
        if self._f11_settings is None:
            self.f11_row.set_sensitive(False)
            self.f11_row.set_subtitle(
                "Recurso disponível apenas em desktops GNOME"
            )
        else:
            self.f11_row.set_active(self._f11_shortcut_enabled())
            self.f11_row.connect("notify::active", self._on_f11_toggled)
            self._f11_settings.connect(
                "changed::toggle-fullscreen", self._sync_f11_row
            )
        behavior_group.add(self.f11_row)
        self.control_row = self._switch_row(
            behavior_group,
            "Permitir controle por mouse e teclado",
            "Clique e digite no celular pela janela do scrcpy",
            "control",
        )
        self.gamepad_row = self._switch_row(
            behavior_group,
            "Encaminhar controle do PC",
            "Usa o controle ligado ao computador (PS5/PS4) para jogar no celular",
            "gamepad",
        )
        page.add(behavior_group)

        connection_group = Adw.PreferencesGroup()
        connection_group.set_title("Conexão")
        connection_group.set_description(
            "A reconexão automática usa o último endereço Wi-Fi salvo. "
            "Ela não consegue reativar o ADB sem fio se o celular tiver "
            "reiniciado — nesse caso, ative a depuração sem fio ou use o USB "
            "uma vez."
        )
        self.auto_reconnect_row = self._switch_row(
            connection_group,
            "Reconectar automaticamente por Wi-Fi",
            "Ao abrir o programa e quando a conexão cair",
            "auto_reconnect",
        )
        self.saved_row = Adw.ActionRow()
        self.saved_row.set_title("Endereço Wi-Fi salvo")
        self.saved_row.set_use_markup(False)
        self.forget_btn = Gtk.Button(label="Esquecer")
        self.forget_btn.set_valign(Gtk.Align.CENTER)
        self.forget_btn.connect("clicked", self._forget_wifi)
        self.saved_row.add_suffix(self.forget_btn)
        connection_group.add(self.saved_row)

        diag_row = Adw.ActionRow()
        diag_row.set_title("Testar conexão")
        diag_row.set_subtitle(
            "Mede a vazão do canal ADB e indica o perfil de vídeo adequado"
        )
        diag_row.set_use_markup(False)
        self.diag_btn = Gtk.Button(label="Testar")
        self.diag_btn.set_valign(Gtk.Align.CENTER)
        self.diag_btn.connect("clicked", self._test_link)
        diag_row.add_suffix(self.diag_btn)
        connection_group.add(diag_row)
        page.add(connection_group)

        dep_group = Adw.PreferencesGroup()
        dep_group.set_title("Dependências")
        dep_group.set_description(
            "O programa usa scrcpy e adb. No Ubuntu: "
            "sudo apt install scrcpy adb"
        )
        self.scrcpy_row = Adw.ActionRow()
        self.scrcpy_row.set_title("scrcpy")
        self.scrcpy_row.set_subtitle("Verificando…")
        self.scrcpy_row.set_use_markup(False)
        self.install_btn = Gtk.Button(label="Instalar")
        self.install_btn.add_css_class("suggested-action")
        self.install_btn.set_valign(Gtk.Align.CENTER)
        self.install_btn.connect("clicked", self._install_deps)
        self.scrcpy_row.add_suffix(self.install_btn)
        dep_group.add(self.scrcpy_row)

        self.adb_row = Adw.ActionRow()
        self.adb_row.set_title("adb (Android Debug Bridge)")
        self.adb_row.set_subtitle("Verificando…")
        self.adb_row.set_use_markup(False)
        dep_group.add(self.adb_row)
        page.add(dep_group)

        about_group = Adw.PreferencesGroup()
        about_group.set_title("Sobre")
        version_row = Adw.ActionRow()
        version_row.set_title(APP_NAME)
        version_row.set_subtitle(
            f"Versão {APP_VERSION} • configurações em {CONFIG_FILE}"
        )
        version_row.set_use_markup(False)
        about_group.add(version_row)
        page.add(about_group)
        self._update_profile_rows()
        return page

    def _combo_row(
        self,
        group: Adw.PreferencesGroup,
        title: str,
        options: list[tuple[str, str | None]],
        key: str,
    ) -> Adw.ComboRow:
        row = Adw.ComboRow()
        row.set_title(title)
        row.set_model(Gtk.StringList.new([option[0] for option in options]))
        row.set_selected(self.cfg[key])
        row.connect(
            "notify::selected",
            lambda widget, _pspec, k=key: self._setting_changed(
                k, widget.get_selected()
            ),
        )
        group.add(row)
        return row

    def _switch_row(
        self,
        group: Adw.PreferencesGroup,
        title: str,
        subtitle: str,
        key: str,
    ) -> Adw.SwitchRow:
        row = Adw.SwitchRow()
        row.set_title(title)
        row.set_subtitle(subtitle)
        row.set_active(self.cfg[key])
        row.connect(
            "notify::active",
            lambda widget, _pspec, k=key: self._setting_changed(
                k, widget.get_active()
            ),
        )
        group.add(row)
        return row

    # -- preferences and status -------------------------------------------

    def _on_fullscreen_toggle(self, button: Gtk.ToggleButton) -> None:
        if self._syncing_fullscreen:
            return
        active = button.get_active()
        self.cfg["fullscreen"] = active
        if hasattr(self, "fullscreen_row"):
            self._syncing_fullscreen = True
            self.fullscreen_row.set_active(active)
            self._syncing_fullscreen = False
        save_config(self.cfg)
        if self._is_running():
            self._toast(
                "Tela cheia vale para a próxima sessão. "
                "Na sessão atual, use F11 (ou Alt+F)."
            )

    def _f11_shortcut_enabled(self) -> bool:
        if self._f11_settings is None:
            return False
        try:
            return "<F11>" in self._f11_settings.get_strv("toggle-fullscreen")
        except Exception:
            return False

    def _on_f11_toggled(self, row: Adw.SwitchRow, _pspec=None) -> None:
        if self._syncing_f11 or self._f11_settings is None:
            return
        enabled = row.get_active()
        try:
            keys = list(self._f11_settings.get_strv("toggle-fullscreen"))
            if enabled:
                if "<F11>" not in keys:
                    keys.append("<F11>")
            else:
                keys = [key for key in keys if key != "<F11>"]
            self._f11_settings.set_strv("toggle-fullscreen", keys)
            Gio.Settings.sync()
        except Exception:
            self._syncing_f11 = True
            row.set_active(self._f11_shortcut_enabled())
            self._syncing_f11 = False
            self._toast("Não foi possível alterar o atalho F11 neste sistema.")
            return
        if enabled:
            self._toast("F11 ativado para tela cheia da janela em foco.")
            self._warn_fullscreen_risk()
        else:
            self._toast("Atalho F11 desativado.")

    def _sync_f11_row(self, *_args) -> None:
        if not hasattr(self, "f11_row"):
            return
        self._syncing_f11 = True
        self.f11_row.set_active(self._f11_shortcut_enabled())
        self._syncing_f11 = False

    def _warn_fullscreen_risk(self) -> None:
        if nvidia_wayland_risk():
            self._toast(
                "Atenção: NVIDIA + Wayland tem um bug conhecido de "
                "tela cheia que pode travar o GNOME. Prefira modo janela."
            )

    def _sync_fullscreen_toggle(self, active: bool) -> None:
        if not hasattr(self, "fullscreen_toggle"):
            return
        if self.fullscreen_toggle.get_active() == active:
            return
        self._syncing_fullscreen = True
        self.fullscreen_toggle.set_active(active)
        self._syncing_fullscreen = False

    def _setting_changed(self, key: str, value) -> None:
        self.cfg[key] = value
        if key in ("audio", "profile", "resolution", "fps", "bitrate"):
            self._update_profile_rows()
        if key == "gamepad":
            self._update_gamepad_subtitle()
        if key == "embedded":
            self._update_embedded_ui()
            if self._is_running():
                self._toast(
                    "A mudança de exibição vale para o próximo espelhamento."
                )
        if key == "control" and not value:
            self._cancel_active_touch(blocking=True)
            self._clear_pending_input()
        if key == "fullscreen":
            self._sync_fullscreen_toggle(bool(value))
            if value:
                self._warn_fullscreen_risk()
        if key == "auto_reconnect" and value:
            self._manual_wifi_off = False
            self._auto_warned = False
            self._auto_fail_count = 0
            self._manual_tv_off = False
            self._tv_auto_warned = False
            self._tv_auto_fail_count = 0
            self._maybe_auto_reconnect(force=True)
            self._maybe_auto_reconnect_tv(force=True)
        save_config(self.cfg)

    def _update_embedded_ui(self) -> None:
        if not hasattr(self, "embedded_row"):
            return
        embedded = bool(self.cfg.get("embedded", True))
        if embedded:
            available, info = embedded_view_available()
            if available:
                self.embedded_row.set_subtitle(
                    "Mostra o espelhamento ao lado da barra de configurações"
                )
            else:
                self.embedded_row.set_subtitle(
                    f"Indisponível ({info}); a janela nativa do scrcpy será usada"
                )
        else:
            self.embedded_row.set_subtitle(
                "Usa a janela separada do scrcpy com controle completo"
            )
        if hasattr(self, "always_on_top_row"):
            if embedded:
                self.always_on_top_row.set_sensitive(False)
                self.always_on_top_row.set_subtitle(
                    "Disponível apenas no modo janela nativa do scrcpy"
                )
            else:
                self.always_on_top_row.set_sensitive(True)
                self.always_on_top_row.set_subtitle(
                    "Mantém a janela do celular sobre as demais"
                )
        if hasattr(self, "fullscreen_row"):
            if embedded:
                self.fullscreen_row.set_subtitle(
                    "Abre a janela do app em tela cheia (F11 alterna). "
                    "No NVIDIA + Wayland, pode travar o GNOME; prefira modo janela."
                )
            else:
                self.fullscreen_row.set_subtitle(
                    "Abre o scrcpy em tela cheia (F11/Alt+F alternam). "
                    "No NVIDIA + Wayland, pode travar o GNOME; prefira modo janela."
                )
        if hasattr(self, "control_row"):
            if embedded:
                self.control_row.set_subtitle(
                    "Toque, arrasto, rolagem e teclado básicos via ADB no vídeo embutido"
                )
            else:
                self.control_row.set_subtitle(
                    "Clique e digite no celular pela janela do scrcpy"
                )
        if hasattr(self, "fullscreen_toggle"):
            if embedded:
                self.fullscreen_toggle.set_tooltip_text(
                    "Iniciar a janela do app em tela cheia. "
                    "Durante a sessão, use F11."
                )
            else:
                self.fullscreen_toggle.set_tooltip_text(
                    "Iniciar o espelhamento em tela cheia. "
                    "Durante a sessão, use F11 (ou Alt+F na janela do scrcpy)."
                )
        self._update_gamepad_subtitle()

    def _update_profile_rows(self) -> None:
        """Enables each control according to the profile actually applied."""
        if not hasattr(self, "resolution_row"):
            return
        chosen = PROFILES[self.cfg["profile"]][1]
        manual = chosen == "manual"
        for row in (self.resolution_row, self.fps_row, self.bitrate_row):
            row.set_sensitive(manual)

        _device, _info, is_network, is_tv, _sdk = self._current_context()
        self._update_audio_dup_subtitle()

        # Audio always follows the user's choice; profiles only affect video.
        self.audio_row.set_sensitive(True)
        self.audio_dup_row.set_sensitive(self.cfg["audio"] and not is_tv)
        if is_tv:
            self.audio_row.set_subtitle(
                "No Fire TV/TV o áudio usa AAC automaticamente (Android 11+)"
            )
        elif is_network and not manual:
            self.audio_row.set_subtitle(
                "No Wi-Fi, se a imagem oscilar, desligar o áudio libera banda"
            )
        else:
            self.audio_row.set_subtitle(
                "O som do celular sai nas caixas de som do Ubuntu"
            )
        self._update_video_description()

    def _update_video_description(self) -> None:
        """Shows, in Settings → Video, which profile will be used on this device."""
        if not hasattr(self, "profile_hint_row"):
            return
        device, _info, is_network, is_tv, sdk = self._current_context()
        params = resolve_video_params(self.cfg, is_network, is_tv, sdk)
        label = next(
            (name for name, value in PROFILES if value == params["profile"]),
            params["profile"],
        )
        if device is None:
            transport = "aguardando conexão"
        else:
            transport = "Wi-Fi" if is_network else "USB"
            if is_tv:
                transport += " (Fire TV/TV)"

        bits = []
        if params["max_size"]:
            bits.append(f"{params['max_size']} px")
        else:
            bits.append("resolução nativa")
        if params["max_fps"]:
            bits.append(f"{params['max_fps']} fps")
        bits.append(params["bitrate"])
        if params["audio"]:
            bits.append(
                f"com áudio ({params['audio_codec']})"
                if params["audio_codec"]
                else "com áudio"
            )
        else:
            bits.append("sem áudio")
        link = self.cfg.get("link_mbps") or 0.0
        if link and link_is_fresh(self.cfg):
            bits.append(f"vazão medida {link:.1f} MB/s")

        self.profile_hint_row.set_subtitle(
            f"{transport} → “{label}”: " + " • ".join(bits)
        )
        if label != self._video_description:
            self._video_description = label
            self.video_group.set_description(
                f"Perfil “{label}” em uso. "
                "No automático, USB usa qualidade alta e Wi-Fi usa menos "
                "bitrate para a imagem não travar."
            )

    def _test_link(self, *_args) -> None:
        device = self._current_device()
        if device is None or device["state"] != "device":
            self._toast("Conecte um dispositivo primeiro.")
            return
        if self._busy:
            return
        self._set_busy(True)
        self.diag_btn.set_sensitive(False)
        self.diag_btn.set_label("Medindo…")
        serial = device["serial"]

        def worker() -> None:
            mbps, error = measure_link_mbps(serial)
            GLib.idle_add(self._test_link_done, serial, mbps, error)

        threading.Thread(target=worker, daemon=True).start()

    def _test_link_done(self, serial: str, mbps: float, error: str) -> bool:
        self._set_busy(False)
        self.diag_btn.set_sensitive(True)
        self.diag_btn.set_label("Testar")
        if mbps <= 0:
            self._append_log(f"Teste de conexão falhou: {error}\n")
            self._toast("Não foi possível medir a conexão. Veja o Registro.")
            return False

        self.cfg["link_mbps"] = round(mbps, 2)
        self.cfg["link_at"] = time.time()
        save_config(self.cfg)
        self._append_log(
            f"Vazão de {serial}: {mbps:.1f} MB/s ({mbps * 8:.0f} Mbps)\n"
        )
        self._update_profile_rows()

        device = self._current_device()
        is_network = bool(device and device["is_network"])
        if not is_network:
            message = f"{mbps:.1f} MB/s no USB — perfil alta qualidade é o ideal."
        elif mbps < WIFI_SLOW_MBPS:
            message = (
                f"{mbps:.1f} MB/s — link fraco. Use o perfil econômico "
                "ou o cabo USB."
            )
        else:
            message = f"{mbps:.1f} MB/s — o perfil Wi-Fi estável dá conta."
        self._toast(message)
        return False

    def _save_config(self) -> None:
        save_config(self.cfg)

    def _update_saved_endpoint_row(self) -> None:
        if not hasattr(self, "saved_row"):
            return
        ip = self.cfg.get("last_ip", "").strip()
        port = self.cfg.get("connect_port") or "5555"
        if ip and is_valid_ip(ip):
            self.saved_row.set_subtitle(f"{ip}:{port}")
            self.forget_btn.set_sensitive(True)
        else:
            self.saved_row.set_subtitle(
                "Nenhum endereço salvo. Conecte por Wi-Fi uma vez."
            )
            self.forget_btn.set_sensitive(False)

    def _forget_wifi(self, *_args) -> None:
        self.cfg["last_ip"] = ""
        self.cfg["connect_port"] = "5555"
        save_config(self.cfg)
        self.connect_ip.set_text("")
        self.connect_port.set_text("5555")
        self._update_saved_endpoint_row()
        self._auto_warned = False
        self._auto_fail_count = 0
        self._toast("Endereço Wi-Fi esquecido.")

    def _update_firetv_saved_row(self) -> None:
        if not hasattr(self, "firetv_saved_row"):
            return
        ip = str(self.cfg.get("firetv_ip") or "").strip()
        port = self.cfg.get("firetv_port") or "5555"
        if is_valid_host(ip):
            self.firetv_saved_row.set_subtitle(f"{ip}:{port}")
            self.firetv_forget_btn.set_sensitive(True)
        else:
            self.firetv_saved_row.set_subtitle(
                "Nenhum Fire TV salvo. Conecte ou busque na rede."
            )
            self.firetv_forget_btn.set_sensitive(False)

    def _forget_firetv(self, *_args) -> None:
        self.cfg["firetv_ip"] = ""
        self.cfg["firetv_port"] = "5555"
        save_config(self.cfg)
        self.firetv_ip.set_text("")
        self.firetv_port.set_text("5555")
        self._update_firetv_saved_row()
        self._tv_auto_warned = False
        self._tv_auto_fail_count = 0
        self._toast("Endereço do Fire TV esquecido.")

    def _set_status(self, title: str, subtitle: str) -> None:
        self.status_title.set_text(title)
        self.status_sub.set_text(subtitle)

    def _show_stage(self, name: str) -> None:
        if hasattr(self, "stage_stack"):
            self.stage_stack.set_visible_child_name(name)

    def _apply_stage_message(self, message: tuple[str, str, str]) -> None:
        icon_name, title, subtitle = message
        self.stage_icon.set_from_icon_name(icon_name)
        self.stage_title.set_text(title)
        self.stage_sub.set_text(subtitle)
        self.stage_sub.set_visible(bool(subtitle))
        self._show_stage("placeholder")

    def _set_stage_message(
        self, icon_name: str, title: str, subtitle: str
    ) -> None:
        if not hasattr(self, "stage_stack"):
            return
        message = (icon_name, title, subtitle)
        self._stage_message = message
        self._apply_stage_message(message)

    def _update_stage_placeholder_from_status(self) -> None:
        if not hasattr(self, "stage_stack"):
            return
        if self._is_running():
            if self._embedded_session:
                if self._gst_pipeline is not None and not self._gst_failed:
                    self._show_stage("video")
                    return
                if self._stage_message:
                    self._apply_stage_message(self._stage_message)
                    return
                self._set_stage_message(
                    "video-display-symbolic",
                    f"Iniciando {self.active_model or 'espelhamento'}…",
                    "Preparando o vídeo embutido",
                )
            else:
                self._set_stage_message(
                    "video-display-symbolic",
                    f"Espelhando {self.active_model or 'aparelho'}",
                    "O vídeo e o controle estão abertos na janela separada "
                    "do scrcpy.",
                )
            return
        if self._gst_failed and self._stage_message:
            self._apply_stage_message(self._stage_message)
            return
        self._set_stage_message(
            "phone-symbolic",
            self.status_title.get_text(),
            self.status_sub.get_text(),
        )

    def _toast(self, message: str) -> None:
        toast = Adw.Toast.new(message)
        toast.set_timeout(4)
        self.toasts.add_toast(toast)

    def _prepare_log_file(self) -> None:
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > 300_000:
                LOG_FILE.replace(LOG_FILE.with_suffix(".log.1"))
        except OSError:
            pass

    def _append_log(self, text: str) -> bool:
        if not text:
            return False
        if not text.endswith("\n"):
            text += "\n"
        try:
            with LOG_FILE.open("a", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            pass
        end = self.log_buffer.get_end_iter()
        self.log_buffer.insert(end, text)
        count = self.log_buffer.get_char_count()
        if count > 200_000:
            start = self.log_buffer.get_start_iter()
            cut = self.log_buffer.get_iter_at_offset(min(50_000, count - 1))
            self.log_buffer.delete(start, cut)
        GLib.idle_add(self._scroll_log)
        return False

    def _scroll_log(self) -> bool:
        adjustment = self.log_scroller.get_vadjustment()
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        return False

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.spinner.set_visible(busy)
        if busy:
            self.spinner.start()
        else:
            self.spinner.stop()

    def _switch_page(self, name: str) -> None:
        self.stack.set_visible_child_name(name)
        if hasattr(self, "split_view"):
            self.split_view.set_show_sidebar(True)
        if name == "wifi" and not self._mdns_attempted:
            self._mdns_attempted = True
            self._discover_mdns()

    # -- dependencies ------------------------------------------------------

    def _refresh_dependency_ui(self) -> None:
        scrcpy = SCRCPY if command_exists(SCRCPY) else None
        adb = ADB if command_exists(ADB) else None

        if scrcpy:
            _rc, output = run([scrcpy, "--version"], 5)
            first = output.splitlines()[0] if output else "scrcpy instalado"
            first = first.split(" <")[0].strip()
            self.scrcpy_row.set_subtitle(f"{first} — {scrcpy}")
        else:
            self.scrcpy_row.set_subtitle(
                "Não instalado. Use o botão Instalar ou: sudo apt install scrcpy"
            )

        if adb:
            _rc, output = run([adb, "version"], 5)
            first = output.splitlines()[0] if output else "adb instalado"
            self.adb_row.set_subtitle(f"{first} — {adb}")
        else:
            self.adb_row.set_subtitle(
                "Não instalado. Use o botão Instalar ou: sudo apt install adb"
            )

        self.install_btn.set_visible(not scrcpy or not adb)
        self._update_status()
        self._update_ready_state()

    def _install_deps(self, *_args) -> None:
        if self._busy:
            return
        if not shutil.which("pkexec"):
            self._toast("Instale pelo terminal: sudo apt install scrcpy adb")
            return
        self._set_busy(True)
        self.install_btn.set_sensitive(False)
        self.install_btn.set_label("Instalando…")

        def worker() -> None:
            rc, output = run(
                [
                    "pkexec", "env", "DEBIAN_FRONTEND=noninteractive",
                    "apt-get", "install", "-y", "scrcpy", "adb",
                ],
                900,
            )
            GLib.idle_add(self._install_done, rc, output)

        threading.Thread(target=worker, daemon=True).start()

    def _install_done(self, rc: int, output: str) -> bool:
        self._set_busy(False)
        self.install_btn.set_sensitive(True)
        self.install_btn.set_label("Instalar")
        self._append_log(output)
        refresh_binaries()
        self._refresh_dependency_ui()
        if command_exists(SCRCPY) and command_exists(ADB):
            self._toast("Dependências instaladas com sucesso.")
        else:
            self._toast(
                "Não foi possível instalar. Rode no terminal: "
                "sudo apt update && sudo apt install scrcpy adb"
            )
        return False

    # -- devices -----------------------------------------------------------

    def _poll_devices(self) -> bool:
        if not self._busy and not self._fetching:
            self._refresh_devices()
        return True

    def _refresh_devices(self) -> None:
        if self._fetching:
            return
        if not command_exists(ADB):
            self._apply_devices([], "adb não encontrado")
            return
        self._fetching = True

        def worker() -> None:
            devices, output = list_devices()
            GLib.idle_add(self._apply_devices, devices, output)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_devices(self, devices: list[dict], _output: str) -> bool:
        self._fetching = False
        signature = tuple(
            (device["serial"], device["state"], device["model"])
            for device in devices
        )
        current = [device["serial"] for device in devices]
        needs_rebuild = (
            signature != self.device_signature
            or bool(self._pending_select)
            or (self.selected_serial is not None and self.selected_serial not in current)
            or (self.selected_serial is None and bool(devices))
        )
        self.devices = devices
        self.device_signature = signature

        if needs_rebuild:
            self._learn_wifi_endpoints()
            phone_online = any(
                device["is_network"]
                and device["state"] == "device"
                and not self._device_is_tv(device)
                for device in devices
            )
            tv_online = any(
                device["is_network"]
                and device["state"] == "device"
                and self._device_is_tv(device)
                for device in devices
            )
            if phone_online:
                self._auto_fail_count = 0
                self._auto_warned = False
            if tv_online:
                self._tv_auto_fail_count = 0
                self._tv_auto_warned = False
            self._rebuild_dropdown()
        else:
            self._update_status()
            self._update_ready_state()

        self._maybe_auto_reconnect()
        self._maybe_auto_reconnect_tv()
        return False

    @staticmethod
    def _device_endpoint(serial: str) -> tuple[str, str] | None:
        try:
            ip, port = serial.rsplit(":", 1)
        except ValueError:
            return None
        if not is_valid_ip(ip) or not is_valid_port(port):
            return None
        return ip, port

    def _learn_wifi_endpoints(self) -> None:
        """Saves the last phone and Fire TV endpoints without mixing them up."""
        changed = False
        tv_changed = False
        phone_changed = False
        for device in self.devices:
            if not device["is_network"]:
                continue
            endpoint = self._device_endpoint(device["serial"])
            if endpoint is None:
                continue
            ip, port = endpoint
            if self._device_is_tv(device):
                if (
                    self.cfg.get("firetv_ip") != ip
                    or self.cfg.get("firetv_port") != port
                ):
                    self.cfg["firetv_ip"] = ip
                    self.cfg["firetv_port"] = port
                    changed = True
                    tv_changed = True
                # Older versions saved the TV IP as the phone endpoint.
                if (
                    self.cfg.get("last_ip") == ip
                    and self.cfg.get("connect_port") == port
                ):
                    self.cfg["last_ip"] = ""
                    changed = True
                    phone_changed = True
            elif (
                self.cfg.get("last_ip") != ip
                or self.cfg.get("connect_port") != port
            ):
                self.cfg["last_ip"] = ip
                self.cfg["connect_port"] = port
                changed = True
                phone_changed = True
        if changed:
            save_config(self.cfg)
            self._update_saved_endpoint_row()
            self._update_firetv_saved_row()
            if tv_changed:
                self.firetv_ip.set_text(self.cfg.get("firetv_ip", ""))
                self.firetv_port.set_text(
                    self.cfg.get("firetv_port") or "5555"
                )
            if phone_changed and hasattr(self, "connect_ip"):
                self.connect_ip.set_text(self.cfg.get("last_ip", ""))
                self.connect_port.set_text(
                    self.cfg.get("connect_port") or "5555"
                )

    def _maybe_auto_reconnect(self, force: bool = False) -> None:
        if self._auto_connecting or self._busy or self._manual_wifi_off:
            return
        if not self.cfg.get("auto_reconnect"):
            return
        ip = self.cfg.get("last_ip", "").strip()
        if not is_valid_ip(ip):
            # Wireless debugging may have saved only the pairing IP.
            pair_ip = self.cfg.get("pair_ip", "").strip()
            if is_valid_ip(pair_ip):
                ip = pair_ip
        if not is_valid_ip(ip):
            return

        network_devices = [
            d
            for d in self.devices
            if d["is_network"] and not self._device_is_tv(d)
        ]
        if any(d["state"] in ("device", "unauthorized") for d in network_devices):
            return
        if any(
            not d["is_network"]
            and d["state"] == "device"
            and not self._device_is_tv(d)
            for d in self.devices
        ):
            return

        now = time.monotonic()
        if not force and (now - self._last_auto_attempt) < 12:
            return
        self._last_auto_attempt = now
        self._auto_connecting = True
        self._auto_attempting = True

        port = self.cfg.get("connect_port") or "5555"
        if not is_valid_port(port):
            port = "5555"
        offline = [
            device["serial"]
            for device in network_devices
            if device["state"] == "offline"
        ]
        if self._auto_fail_count == 0:
            self._append_log(
                f"Reconexão automática: tentando {ip}:{port}…\n"
            )
        self._update_status()

        def worker() -> None:
            outputs = ""
            for serial in offline:
                _rc, output = run([ADB, "disconnect", serial], 8)
                outputs += output

            endpoint = ""
            endpoint_ip = ip
            endpoint_port = port
            for candidate in self._auto_endpoints(ip, port):
                _rc, output = run([ADB, "connect", candidate], 12)
                outputs += output
                if (
                    "connected to" in output
                    or "already connected" in output
                ):
                    endpoint = candidate
                    endpoint_ip, endpoint_port = candidate.rsplit(":", 1)
                    break

            if not endpoint:
                mdns_endpoint, mdns_output = self._auto_mdns_endpoint(ip)
                outputs += mdns_output
                if mdns_endpoint:
                    endpoint = mdns_endpoint
                    endpoint_ip, endpoint_port = endpoint.rsplit(":", 1)

            state = ""
            if endpoint:
                devices, _ = list_devices()
                state = next(
                    (
                        device["state"]
                        for device in devices
                        if device["serial"] == endpoint
                    ),
                    "",
                )
                if state not in ("device", "unauthorized"):
                    endpoint = ""

            GLib.idle_add(
                self._auto_reconnect_done,
                endpoint,
                state,
                outputs,
                endpoint_ip,
                endpoint_port,
            )

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _auto_endpoints(ip: str, port: str) -> list[str]:
        endpoints = [f"{ip}:{port}"]
        if port != "5555":
            endpoints.append(f"{ip}:5555")
        return endpoints

    def _auto_mdns_endpoint(self, ip: str) -> tuple[str, str]:
        rc, output = run([ADB, "mdns", "services"], 10)
        if rc != 0:
            return "", output
        services = parse_mdns(output)
        connectable = [
            service
            for service in services
            if "_adb-tls-connect" in service["type"]
            or "_adb._tcp" in service["type"]
        ]
        same_ip = [
            service for service in connectable if service["ip"] == ip
        ]
        if same_ip:
            targets = same_ip
        else:
            # Only phones using wireless debugging advertise this service;
            # Fire TV sticks expose plain _adb._tcp on port 5555.
            tls = [
                service
                for service in connectable
                if "_adb-tls-connect" in service["type"]
            ]
            targets = tls if len(tls) == 1 else []

        for service in targets:
            endpoint = f"{service['ip']}:{service['port']}"
            _rc, connect_output = run([ADB, "connect", endpoint], 12)
            output += connect_output
            if (
                "connected to" in connect_output
                or "already connected" in connect_output
            ):
                return endpoint, output
        return "", output

    def _auto_reconnect_done(
        self,
        endpoint: str,
        state: str,
        output: str,
        ip: str,
        port: str,
    ) -> bool:
        self._auto_connecting = False
        self._auto_attempting = False

        if endpoint and (
            self._manual_wifi_off or not self.cfg.get("auto_reconnect")
        ):
            def disconnect() -> None:
                run([ADB, "disconnect", endpoint], 8)

            threading.Thread(target=disconnect, daemon=True).start()
            endpoint = ""

        if endpoint:
            self.cfg["last_ip"] = ip
            self.cfg["connect_port"] = port
            save_config(self.cfg)
            self._update_saved_endpoint_row()
            self._auto_fail_count = 0
            self._auto_warned = False
            self._append_log(
                f"Wi-Fi reconectado automaticamente em {endpoint}.\n"
            )
            current = self._current_device()
            if current is None or current["state"] != "device":
                self._pending_select = endpoint
            if state == "unauthorized":
                self._toast(
                    "Wi-Fi encontrado, mas o celular pede autorização. "
                    "Desbloqueie e aceite “Permitir depuração USB”."
                )
            else:
                self._toast(
                    f"Wi-Fi reconectado automaticamente em {endpoint}."
                )
            GLib.timeout_add(400, self._refresh_devices)
        else:
            self._auto_fail_count += 1
            if self._auto_fail_count == 1:
                self._append_log(
                    "Reconexão automática falhou: o endereço salvo não "
                    "respondeu.\n" + output
                )
            if self._auto_fail_count >= 2 and not self._auto_warned:
                self._auto_warned = True
                self._toast(
                    "Não consegui reconectar automaticamente. Se o celular "
                    "reiniciou, ative a depuração sem fio ou use o USB uma vez."
                )
        self._update_status()
        return False

    # -- Fire TV auto reconnect -------------------------------------------

    def _maybe_auto_reconnect_tv(self, force: bool = False) -> None:
        if self._tv_auto_connecting or self._busy or self._manual_tv_off:
            return
        if not self.cfg.get("auto_reconnect"):
            return
        ip = str(self.cfg.get("firetv_ip") or "").strip()
        if not is_valid_host(ip):
            return

        tv_network = [
            device
            for device in self.devices
            if device["is_network"] and self._device_is_tv(device)
        ]
        if any(
            device["state"] in ("device", "unauthorized")
            for device in tv_network
        ):
            return
        if any(
            not device["is_network"]
            and device["state"] == "device"
            and self._device_is_tv(device)
            for device in self.devices
        ):
            return

        now = time.monotonic()
        if not force and (now - self._tv_last_auto_attempt) < 12:
            return
        self._tv_last_auto_attempt = now
        self._tv_auto_connecting = True

        port = self.cfg.get("firetv_port") or "5555"
        if not is_valid_port(port):
            port = "5555"
        offline = [
            device["serial"]
            for device in tv_network
            if device["state"] == "offline"
        ]
        if self._tv_auto_fail_count == 0:
            self._append_log(
                f"Reconexão automática do Fire TV: tentando {ip}:{port}…\n"
            )
        self._update_status()

        def worker() -> None:
            outputs = ""
            for serial in offline:
                _rc, output = run([ADB, "disconnect", serial], 8)
                outputs += output

            endpoints = [f"{ip}:{port}"]
            if port != "5555":
                endpoints.append(f"{ip}:5555")
            endpoint = ""
            endpoint_ip, endpoint_port = ip, port
            for candidate in endpoints:
                _rc, output = run([ADB, "connect", candidate], 12)
                outputs += output
                if (
                    "connected to" in output
                    or "already connected" in output
                ):
                    endpoint = candidate
                    endpoint_ip, endpoint_port = candidate.rsplit(":", 1)
                    break

            state = ""
            if endpoint:
                devices, _ = list_devices()
                state = next(
                    (
                        device["state"]
                        for device in devices
                        if device["serial"] == endpoint
                    ),
                    "",
                )
                if state not in ("device", "unauthorized"):
                    endpoint = ""
            GLib.idle_add(
                self._tv_auto_reconnect_done,
                endpoint,
                state,
                outputs,
                endpoint_ip,
                endpoint_port,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _tv_auto_reconnect_done(
        self,
        endpoint: str,
        state: str,
        output: str,
        ip: str,
        port: str,
    ) -> bool:
        self._tv_auto_connecting = False
        if endpoint and (
            self._manual_tv_off or not self.cfg.get("auto_reconnect")
        ):
            def disconnect() -> None:
                run([ADB, "disconnect", endpoint], 8)

            threading.Thread(target=disconnect, daemon=True).start()
            endpoint = ""

        if endpoint:
            self.cfg["firetv_ip"] = ip
            self.cfg["firetv_port"] = port
            save_config(self.cfg)
            self._update_firetv_saved_row()
            self._tv_auto_fail_count = 0
            self._tv_auto_warned = False
            self._append_log(
                f"Fire TV reconectado automaticamente em {endpoint}.\n"
            )
            current = self._current_device()
            if current is None or current["state"] != "device":
                self._pending_select = endpoint
            if state == "unauthorized":
                self._toast(
                    "Fire TV encontrado, mas pede autorização. "
                    "Use o controle remoto para aceitar a depuração ADB."
                )
            else:
                self._toast(
                    f"Fire TV reconectado automaticamente em {endpoint}."
                )
            GLib.timeout_add(400, self._refresh_devices)
        else:
            self._tv_auto_fail_count += 1
            if self._tv_auto_fail_count == 1:
                self._append_log(
                    "Reconexão automática do Fire TV falhou.\n" + output
                )
            if self._tv_auto_fail_count >= 2 and not self._tv_auto_warned:
                self._tv_auto_warned = True
                self._toast(
                    "Não consegui reconectar ao Fire TV. Confira se a TV "
                    "está ligada e com a depuração ADB ativa."
                )
        self._update_status()
        return False

    def _preferred_device(self) -> dict | None:
        for device in self.devices:
            if (
                not device["is_network"]
                and not self._device_is_tv(device)
                and device["state"] == "device"
            ):
                return device
        for device in self.devices:
            if (
                device["is_network"]
                and not self._device_is_tv(device)
                and device["state"] == "device"
            ):
                return device
        for device in self.devices:
            if device["state"] == "device":
                return device
        return self.devices[0] if self.devices else None

    def _rebuild_dropdown(self) -> None:
        previous = self.selected_serial
        pending = self._pending_select
        self._pending_select = None
        serials = [device["serial"] for device in self.devices]
        target = None
        if pending and pending in serials:
            target = pending
        elif previous and previous in serials:
            target = previous
        else:
            preferred = self._preferred_device()
            if preferred:
                target = preferred["serial"]

        self._updating_dropdown = True
        if self.devices:
            labels = []
            for device in self.devices:
                kind = "Wi-Fi" if device["is_network"] else "USB"
                label = f"{device['model']} — {kind}"
                if self._device_is_tv(device):
                    label += " (TV)"
                if device["state"] != "device":
                    states = {
                        "unauthorized": "não autorizado",
                        "offline": "offline",
                        "recovery": "recovery",
                    }
                    label += f" ({states.get(device['state'], device['state'])})"
                labels.append(label)
            self.device_dropdown.set_model(Gtk.StringList.new(labels))
            index = serials.index(target) if target in serials else 0
            self.device_dropdown.set_selected(index)
            self.device_dropdown.set_sensitive(not self._is_running())
            self.selected_serial = serials[index]
        else:
            self.device_dropdown.set_model(
                Gtk.StringList.new(["Nenhum dispositivo encontrado"])
            )
            self.device_dropdown.set_selected(0)
            self.device_dropdown.set_sensitive(False)
            self.selected_serial = None
        self._updating_dropdown = False

        self._update_selected_info()
        self._update_status()
        self._update_ready_state()

    def _on_device_changed(self, dropdown: Gtk.DropDown, _pspec) -> None:
        if self._updating_dropdown:
            return
        index = dropdown.get_selected()
        if index == Gtk.INVALID_LIST_POSITION or index >= len(self.devices):
            return
        self.selected_serial = self.devices[index]["serial"]
        self._update_selected_info()
        self._update_status()
        self._update_ready_state()

    def _current_device(self) -> dict | None:
        for device in self.devices:
            if device["serial"] == self.selected_serial:
                return device
        return None

    def _device_is_tv(self, device: dict | None) -> bool:
        if not device:
            return False
        info = self.info_cache.get(device["serial"])
        if info and "is_tv" in info:
            return bool(info["is_tv"])
        return is_tv_model(device.get("model", ""))

    def _current_context(
        self,
    ) -> tuple[dict | None, dict | None, bool, bool, int | None]:
        device = self._current_device()
        if not device:
            return None, None, False, False, None
        info = self.info_cache.get(device["serial"])
        sdk = info.get("sdk") if info else None
        return (
            device,
            info,
            bool(device["is_network"]),
            self._device_is_tv(device),
            sdk,
        )

    def _update_selected_info(self) -> None:
        device = self._current_device()
        if not device:
            self.device_detail.set_text("")
            return
        cached = self.info_cache.get(device["serial"])
        if cached:
            self._render_detail(device, cached)
            return
        self.device_detail.set_text("Lendo informações do aparelho…")
        if device["state"] != "device":
            self._render_detail(device, None)
            return
        serial = device["serial"]

        def worker() -> None:
            info = get_android_info(serial)
            GLib.idle_add(self._apply_info, serial, info)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_info(self, serial: str, info: dict | None) -> bool:
        if info:
            self.info_cache[serial] = info
        if self.selected_serial == serial:
            device = self._current_device()
            if device:
                self._render_detail(device, info)
        self._update_audio_dup_subtitle()
        self._update_status()
        return False

    def _render_detail(self, device: dict, info: dict | None) -> None:
        kind = "Wi-Fi" if device["is_network"] else "USB"
        parts = [kind]
        if self._device_is_tv(device):
            parts.append("TV")
        if info:
            if info.get("release"):
                parts.append(f"Android {info['release']}")
            if info.get("sdk"):
                parts.append(f"API {info['sdk']}")
            if info.get("model"):
                parts.append(info["model"])
        parts.append(device["serial"])
        states = {
            "unauthorized": "não autorizado",
            "offline": "offline",
            "recovery": "recovery",
        }
        if device["state"] != "device":
            parts.append(states.get(device["state"], device["state"]))
        self.device_detail.set_text(" • ".join(parts))

    def _update_audio_dup_subtitle(self) -> None:
        device = self._current_device()
        info = self.info_cache.get(device["serial"]) if device else None
        sdk = info.get("sdk") if info else None
        if device and self._device_is_tv(device):
            self.audio_dup_row.set_subtitle(
                "Indisponível em Fire TV/Android TV"
            )
        elif sdk and sdk < 33:
            release = info.get("release", "?")
            self.audio_dup_row.set_subtitle(
                f"Indisponível: requer Android 13+ (aparelho atual: Android {release})"
            )
        else:
            self.audio_dup_row.set_subtitle(
                "Requer Android 13+. Alguns apps bloqueiam a captura de áudio."
            )

    def _update_gamepad_subtitle(self) -> None:
        """Shows in Settings which controllers are connected to the computer."""
        if not hasattr(self, "gamepad_row"):
            return
        if self.cfg.get("embedded", True):
            self.gamepad_row.set_sensitive(False)
            self.gamepad_row.set_subtitle(
                "Disponível apenas no modo janela nativa do scrcpy "
                "(controle completo)"
            )
            return
        self.gamepad_row.set_sensitive(True)
        pads = detect_gamepads()
        if pads:
            self.gamepad_row.set_subtitle(
                "Detectado no PC: " + ", ".join(pads)
            )
        elif self.cfg.get("gamepad"):
            self.gamepad_row.set_subtitle(
                "Nenhum controle detectado no PC — ligue o PS5/PS4 por "
                "Bluetooth ou USB antes de espelhar"
            )
        else:
            self.gamepad_row.set_subtitle(
                "Usa o controle ligado ao computador (PS5/PS4) para jogar "
                "no celular"
            )

    def _update_status(self) -> None:
        self._update_status_content()
        self._update_stage_placeholder_from_status()

    def _update_status_content(self) -> None:
        self._update_profile_rows()
        self._update_gamepad_subtitle()
        if self._is_running():
            self.status_icon.set_from_icon_name("video-display-symbolic")
            model = self.active_model or "celular"
            subtitle = "Sessão ativa"
            if self.active_summary:
                subtitle += f" • {self.active_summary}"
            self._set_status(f"Espelhando {model}", f"{subtitle}.")
            return

        if not command_exists(SCRCPY):
            self.status_icon.set_from_icon_name("dialog-warning-symbolic")
            self._set_status(
                "scrcpy não encontrado",
                "Abra Ajustes → Dependências para instalar.",
            )
            return

        device = self._current_device()
        if not device:
            self.status_icon.set_from_icon_name("phone-symbolic")
            if self._auto_attempting:
                ip = self.cfg.get("last_ip", "")
                port = self.cfg.get("connect_port") or "5555"
                self._set_status(
                    "Reconectando por Wi-Fi",
                    f"Tentando {ip}:{port}…",
                )
            elif self._tv_auto_connecting:
                ip = self.cfg.get("firetv_ip", "")
                port = self.cfg.get("firetv_port") or "5555"
                self._set_status(
                    "Reconectando o Fire TV",
                    f"Tentando {ip}:{port}…",
                )
            elif (
                self.cfg.get("auto_reconnect")
                and not self._manual_wifi_off
                and is_valid_ip(self.cfg.get("last_ip", ""))
            ):
                ip = self.cfg.get("last_ip", "")
                port = self.cfg.get("connect_port") or "5555"
                self._set_status(
                    "Sem conexão — reconexão automática ativa",
                    f"Endereço salvo: {ip}:{port}. Se o celular reiniciou, "
                    "ative a depuração sem fio ou use o USB uma vez.",
                )
            elif (
                self.cfg.get("auto_reconnect")
                and not self._manual_tv_off
                and is_valid_host(self.cfg.get("firetv_ip", ""))
            ):
                ip = self.cfg.get("firetv_ip", "")
                port = self.cfg.get("firetv_port") or "5555"
                self._set_status(
                    "Sem conexão — reconexão automática ativa",
                    f"Fire TV salvo: {ip}:{port}. Verifique se a TV está "
                    "ligada e com a depuração ADB ativa.",
                )
            else:
                self._set_status(
                    "Nenhum dispositivo conectado",
                    "Conecte por USB, configure o Wi-Fi ou conecte um "
                    "Fire TV Stick na aba Fire TV.",
                )
            return

        info = self.info_cache.get(device["serial"])
        is_tv = self._device_is_tv(device)
        if device["state"] == "unauthorized":
            self.status_icon.set_from_icon_name("dialog-warning-symbolic")
            if is_tv:
                self._set_status(
                    "Autorize o Fire TV",
                    "Use o controle remoto e aceite o aviso de depuração ADB.",
                )
            else:
                self._set_status(
                    "Autorize o celular",
                    "Desbloqueie o aparelho e aceite “Permitir depuração USB”.",
                )
        elif device["state"] != "device":
            can_reconnect = (
                self.cfg.get("auto_reconnect")
                and (
                    (is_tv and not self._manual_tv_off)
                    or (not is_tv and not self._manual_wifi_off)
                )
            )
            if device["is_network"] and can_reconnect:
                self.status_icon.set_from_icon_name("network-wireless-symbolic")
                self._set_status(
                    "Reconectando Fire TV" if is_tv else "Reconectando Wi-Fi",
                    "Conexão instável — tentando reconectar automaticamente…",
                )
            else:
                self.status_icon.set_from_icon_name("dialog-warning-symbolic")
                self._set_status(
                    "Dispositivo indisponível",
                    "Reconecte o cabo ou reinicie o adb (adb kill-server).",
                )
        else:
            self.status_icon.set_from_icon_name("phone-symbolic")
            model = info.get("model") if info else device["model"]
            title = f"{model} conectado" if model else "Dispositivo conectado"
            kind = "Wi-Fi" if device["is_network"] else "USB"
            subtitle = f"{kind} • {device['serial']}"
            if info and info.get("release"):
                subtitle = f"{kind} • Android {info['release']} • {device['serial']}"
            self._set_status(title, subtitle)

    def _update_ready_state(self) -> None:
        running = self._is_running()
        device = self._current_device()
        has_scrcpy = command_exists(SCRCPY)
        usable = device is not None and device["state"] == "device"
        self.start_btn.set_sensitive(usable and has_scrcpy and not running)
        self.stop_btn.set_sensitive(running)
        self.device_dropdown.set_sensitive(bool(self.devices) and not running)
        if not has_scrcpy:
            self.start_btn.set_tooltip_text("Instale o scrcpy em Ajustes → Dependências")
        elif device is None:
            self.start_btn.set_tooltip_text("Conecte um dispositivo primeiro")
        elif device["state"] == "unauthorized":
            self.start_btn.set_tooltip_text("Autorize a depuração USB no celular")
        elif device["state"] != "device":
            self.start_btn.set_tooltip_text("Dispositivo indisponível")
        else:
            self.start_btn.set_tooltip_text("Iniciar o espelhamento")

    # -- embedded viewer and basic ADB input --------------------------------

    def _start_embedded_pipeline(self) -> bool:
        if (
            not self._embedded_session
            or self._gst_pipeline is not None
            or self._gst_failed
        ):
            return False
        if self.proc is None or self.proc.poll() is not None:
            return False
        if Gst is None or not self._v4l2_device:
            self._gst_failed = True
            self._stage_message = (
                "dialog-warning-symbolic",
                "Vídeo embutido indisponível",
                "GStreamer ou v4l2loopback não está disponível.",
            )
            self._update_stage_placeholder_from_status()
            return False
        pipeline = None
        try:
            Gst.init(None)
            pipeline = Gst.parse_launch(
                f"v4l2src device={self._v4l2_device} ! videoconvert ! "
                "gtk4paintablesink name=sink"
            )
            sink = pipeline.get_by_name("sink")
            if sink is None:
                raise RuntimeError("gtk4paintablesink not found")
            paintable = sink.get_property("paintable")
            self.mirror_picture.set_paintable(paintable)
            bus = pipeline.get_bus()
            bus.add_signal_watch()
            bus.connect("message::error", self._on_gst_error)
            self._gst_pipeline = pipeline
            self._gst_bus = bus
            self._gst_failed = False
            self._stage_message = None
            pipeline.set_state(Gst.State.PLAYING)
            self._show_stage("video")
            self._append_log(
                f"[vídeo embutido: {self._v4l2_device}]\n"
            )
        except Exception as exc:
            if pipeline is not None:
                try:
                    pipeline.set_state(Gst.State.NULL)
                except Exception:
                    pass
            self._gst_pipeline = None
            self._gst_bus = None
            self._gst_failed = True
            self._stage_message = (
                "dialog-warning-symbolic",
                "Falha ao iniciar o vídeo embutido",
                "Veja o Registro; o áudio do aparelho continua ativo.",
            )
            self._append_log(f"[erro no vídeo embutido: {exc}]\n")
            self._update_stage_placeholder_from_status()
            self._toast(
                "Não foi possível exibir o vídeo embutido. Veja o Registro."
            )
        return False

    def _on_gst_error(self, _bus, message) -> None:
        if self._closing:
            return
        self._cancel_active_touch(blocking=True)
        self._clear_pending_input()
        try:
            error, _debug = message.parse_error()
            text = error.message
        except Exception:
            text = "erro desconhecido"
        self._append_log(f"[erro no vídeo embutido: {text}]\n")
        self._stop_embedded_pipeline()
        self._gst_failed = True
        if self._is_running():
            self._fallback_native_pending = True
            self._stage_message = (
                "dialog-warning-symbolic",
                "Falha no vídeo embutido",
                "Abrindo na janela nativa do scrcpy…",
            )
            self._update_stage_placeholder_from_status()
            self._stop_mirror()
        else:
            self._fallback_native_pending = False
            self._toast(
                "Vídeo embutido falhou; abrindo na janela nativa do scrcpy."
            )
            GLib.timeout_add(250, self._fallback_to_native)

    def _stop_embedded_pipeline(self) -> None:
        pipeline = self._gst_pipeline
        bus = self._gst_bus
        self._gst_pipeline = None
        self._gst_bus = None
        if pipeline is not None:
            try:
                if bus is not None:
                    bus.remove_signal_watch()
                pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
        if hasattr(self, "mirror_picture"):
            self.mirror_picture.set_paintable(None)
        self._show_stage("placeholder")

    def _fetch_screen_size(self, serial: str) -> None:
        size = get_screen_size(serial)
        if size:
            self._screen_sizes[serial] = size

    def _effective_screen_size(self) -> tuple[int, int] | None:
        serial = self.active_serial or ""
        size = self._screen_sizes.get(serial)
        if size is None:
            return None
        if hasattr(self, "mirror_picture"):
            paintable = self.mirror_picture.get_paintable()
            if paintable is not None:
                iw = paintable.get_intrinsic_width()
                ih = paintable.get_intrinsic_height()
                if iw > 0 and ih > 0 and ((iw > ih) != (size[0] > size[1])):
                    return size[1], size[0]
        return size

    def _video_point(self, x: float, y: float) -> tuple[int, int] | None:
        if not self._embedded_session or not self._is_running():
            return None
        if not hasattr(self, "mirror_picture"):
            return None
        paintable = self.mirror_picture.get_paintable()
        if paintable is None:
            return None
        iw = paintable.get_intrinsic_width()
        ih = paintable.get_intrinsic_height()
        pw = self.mirror_picture.get_width()
        ph = self.mirror_picture.get_height()
        if iw <= 0 or ih <= 0 or pw <= 0 or ph <= 0:
            return None
        scale = min(pw / iw, ph / ih)
        dw, dh = iw * scale, ih * scale
        ox, oy = (pw - dw) / 2.0, (ph - dh) / 2.0
        if x < ox or x > ox + dw or y < oy or y > oy + dh:
            return None
        nx = (x - ox) / dw
        ny = (y - oy) / dh
        size = self._effective_screen_size()
        if size is None:
            size = (iw, ih)
        dev_w, dev_h = size
        dx = int(round(nx * (dev_w - 1)))
        dy = int(round(ny * (dev_h - 1)))
        return max(0, min(dev_w - 1, dx)), max(0, min(dev_h - 1, dy))

    def _enqueue_input(self, command: str, force: bool = False) -> None:
        if not force and not self.cfg.get("control", True):
            return
        if not self._embedded_session or not self._is_running():
            return
        serial = self.active_serial
        if not serial:
            return
        self._queue_input(serial, command)

    def _queue_input(self, serial: str, command: str) -> None:
        with self._input_cond:
            items = self._input_items
            if command.startswith("input motionevent MOVE "):
                if (
                    items
                    and items[-1][0] == serial
                    and items[-1][1].startswith("input motionevent MOVE ")
                ):
                    items[-1] = (serial, command)
                else:
                    items.append((serial, command))
            elif command.startswith("input motionevent CANCEL "):
                while (
                    items
                    and items[-1][0] == serial
                    and items[-1][1].startswith("input motionevent MOVE ")
                ):
                    items.pop()
                items.append((serial, command))
            else:
                items.append((serial, command))
            self._input_cond.notify()

    def _detect_input_backend(self, serial: str) -> None:
        self._input_prefix_serial = serial
        rc, output = run([ADB, "-s", serial, "shell", "cmd input 2>&1"], 6)
        if "motionevent" in output:
            self._input_prefix = "cmd input"
            self._input_motion_supported = True
            return
        rc, output = run([ADB, "-s", serial, "shell", "input 2>&1"], 6)
        self._input_prefix = "input"
        self._input_motion_supported = "motionevent" in output

    def _effective_input_command(self, command: str) -> str:
        if self._input_prefix == "cmd input" and command.startswith("input "):
            return "cmd input " + command[len("input "):]
        return command

    def _ensure_input_shell(self, serial: str):
        if self._input_prefix_serial != serial:
            self._detect_input_backend(serial)
        proc = self._input_shell
        if (
            proc is not None
            and proc.poll() is None
            and self._input_shell_serial == serial
        ):
            return proc
        self._close_input_shell()
        try:
            proc = subprocess.Popen(
                [ADB, "-s", serial, "shell"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=os.environ.copy(),
            )
        except OSError:
            return None
        self._input_shell = proc
        self._input_shell_serial = serial
        return proc

    def _close_input_shell(self) -> None:
        proc = self._input_shell
        self._input_shell = None
        self._input_shell_serial = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write("exit\n")
                proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.terminate()
        except Exception:
            pass

    def _send_input_command(self, serial: str, command: str) -> None:
        command = self._effective_input_command(command)
        proc = self._ensure_input_shell(serial)
        if proc is not None:
            try:
                proc.stdin.write(f"{command}; echo {INPUT_DONE_MARKER}\n")
                proc.stdin.flush()
                while True:
                    line = proc.stdout.readline()
                    if line == "":
                        break
                    if line.strip() == INPUT_DONE_MARKER:
                        return
            except Exception:
                pass
            self._close_input_shell()
        try:
            run([ADB, "-s", serial, "shell", command], 3)
        except Exception:
            pass

    def _input_worker(self) -> None:
        while True:
            with self._input_cond:
                while not self._input_items:
                    self._input_cond.wait()
                serial, command = self._input_items.popleft()
            self._send_input_command(serial, command)

    def _cancel_active_touch(self, blocking: bool = False) -> None:
        if not self._pointer_down:
            return
        self._pointer_down = False
        self._fallback_start = None
        point = self._pointer_last_device or (0, 0)
        self._pointer_last_device = None
        if not self._input_motion_supported:
            return
        serial = self.active_serial
        if not serial:
            return
        raw_command = f"input motionevent CANCEL {point[0]} {point[1]}"
        if blocking or not self._is_running():
            try:
                run(
                    [ADB, "-s", serial, "shell",
                     self._effective_input_command(raw_command)],
                    2,
                )
            except Exception:
                pass
        else:
            self._queue_input(serial, raw_command)

    def _clear_pending_input(self) -> None:
        with self._input_cond:
            self._input_items.clear()

    def _on_video_pressed(self, _gesture, _n_press, x, y) -> None:
        if hasattr(self, "mirror_stage"):
            self.mirror_stage.grab_focus()
        if (
            not self._embedded_session
            or not self.cfg.get("control", True)
            or not self._is_running()
        ):
            return
        if self._pointer_down:
            self._cancel_active_touch(blocking=True)
        point = self._video_point(x, y)
        if point is None:
            return
        self._pointer_down = True
        self._pointer_last_device = point
        self._last_mouse = (x, y)
        if not self._input_motion_supported:
            self._fallback_start = (point, time.monotonic())
            return
        self._enqueue_input(f"input motionevent DOWN {point[0]} {point[1]}")

    def _on_video_motion(self, _controller, x, y) -> None:
        self._last_mouse = (x, y)
        if (
            not self._pointer_down
            or not self._embedded_session
            or not self.cfg.get("control", True)
            or not self._is_running()
        ):
            return
        point = self._video_point(x, y)
        if point is None or point == self._pointer_last_device:
            return
        self._pointer_last_device = point
        if not self._input_motion_supported:
            return
        self._enqueue_input(f"input motionevent MOVE {point[0]} {point[1]}")

    def _on_video_released(self, _gesture, _n_press, x, y) -> None:
        if not self._pointer_down:
            return
        self._pointer_down = False
        point = None
        if self._embedded_session and self._is_running():
            point = self._video_point(x, y)
        if point is None:
            point = self._pointer_last_device
        self._pointer_last_device = None
        serial = self.active_serial
        if point is None or not serial:
            self._fallback_start = None
            return
        running = self._is_running() and self._embedded_session
        if not self._input_motion_supported:
            start = self._fallback_start
            self._fallback_start = None
            if start is None:
                return
            start_point, started = start
            elapsed = int((time.monotonic() - started) * 1000)
            if (
                abs(point[0] - start_point[0])
                + abs(point[1] - start_point[1])
                < 24
            ):
                if elapsed >= 550:
                    duration = min(max(elapsed, 550), 2000)
                    command = (
                        f"input swipe {start_point[0]} {start_point[1]} "
                        f"{start_point[0]} {start_point[1]} {duration}"
                    )
                else:
                    command = f"input tap {start_point[0]} {start_point[1]}"
            else:
                duration = min(max(elapsed, 120), 1800)
                command = (
                    f"input swipe {start_point[0]} {start_point[1]} "
                    f"{point[0]} {point[1]} {duration}"
                )
            if running:
                self._queue_input(serial, command)
            else:
                try:
                    run(
                        [ADB, "-s", serial, "shell",
                         self._effective_input_command(command)],
                        3,
                    )
                except Exception:
                    pass
            return
        command = f"input motionevent UP {point[0]} {point[1]}"
        if running:
            # Always release the active touch, even if control was toggled off
            # in the middle of the gesture.
            self._queue_input(serial, command)
        else:
            try:
                run(
                    [ADB, "-s", serial, "shell",
                     self._effective_input_command(command)],
                    8,
                )
            except Exception:
                pass

    def _on_video_scroll(self, _controller, _dx, dy) -> bool:
        if not self._embedded_session or not self.cfg.get("control", True):
            return False
        point = self._video_point(*self._last_mouse)
        if point is None:
            return False
        delta = int(max(-240.0, min(240.0, dy * 120.0)))
        if delta == 0:
            return True
        size = self._effective_screen_size()
        dev_h = size[1] if size else point[1] + abs(delta) + 1
        y_start = max(0, min(dev_h - 1, point[1] + delta))
        y_end = max(0, min(dev_h - 1, point[1] - delta))
        if y_start == y_end:
            return True
        self._enqueue_input(
            f"input swipe {point[0]} {y_start} {point[0]} {y_end} 160"
        )
        return True

    def _on_video_key(self, _controller, keyval, _keycode, state) -> bool:
        if (
            not self._embedded_session
            or not self._is_running()
            or not self.cfg.get("control", True)
        ):
            return False
        mods = state & Gtk.accelerator_get_default_mod_mask()
        if mods & (
            Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.ALT_MASK
            | Gdk.ModifierType.SUPER_MASK
        ):
            return False
        name = Gdk.keyval_name(keyval)
        key_map = {
            "Escape": "KEYCODE_BACK",
            "Return": "KEYCODE_ENTER",
            "KP_Enter": "KEYCODE_ENTER",
            "BackSpace": "KEYCODE_DEL",
            "Tab": "KEYCODE_TAB",
            "Delete": "KEYCODE_FORWARD_DEL",
            "Home": "KEYCODE_MOVE_HOME",
            "End": "KEYCODE_MOVE_END",
            "Page_Up": "KEYCODE_PAGE_UP",
            "Page_Down": "KEYCODE_PAGE_DOWN",
            "Up": "KEYCODE_DPAD_UP",
            "Down": "KEYCODE_DPAD_DOWN",
            "Left": "KEYCODE_DPAD_LEFT",
            "Right": "KEYCODE_DPAD_RIGHT",
            "space": "KEYCODE_SPACE",
        }
        if name in key_map:
            self._enqueue_input(f"input keyevent {key_map[name]}")
            return True
        codepoint = Gdk.keyval_to_unicode(keyval)
        if codepoint and 32 <= codepoint < 127:
            char = chr(codepoint)
            if char != " ":
                self._enqueue_input(f"input text {shlex.quote(char)}")
                return True
        return False

    def _set_mirror_title(self, model: str) -> None:
        title = f"Espelhar — {model}"
        self.set_title(title)
        if hasattr(self, "header_title"):
            self.header_title.set_title(title)

    def _reset_window_title(self) -> None:
        self.set_title(APP_NAME)
        if hasattr(self, "header_title"):
            self.header_title.set_title(APP_NAME)

    # -- mirroring ---------------------------------------------------------

    def _is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def _start_mirror(
        self, *_args, force_native: bool = False
    ) -> None:
        if self._is_running():
            return
        self._fallback_native_pending = False
        if not command_exists(SCRCPY):
            self._toast("scrcpy não encontrado. Instale em Ajustes → Dependências.")
            self._switch_page("ajustes")
            return
        device = self._current_device()
        if device is None:
            self._toast("Conecte o celular por USB ou Wi-Fi primeiro.")
            return
        if device["state"] != "device":
            self._toast(
                "O aparelho não está autorizado. Aceite o aviso de "
                "depuração no próprio aparelho."
            )
            return

        info = self.info_cache.get(device["serial"], {})
        sdk = info.get("sdk")
        is_tv = self._device_is_tv(device)
        use_embedded = (
            False if force_native else bool(self.cfg.get("embedded", True))
        )
        v4l2_device: str | None = None
        if use_embedded:
            available, detail = embedded_view_available()
            if available:
                v4l2_device = detail
            else:
                use_embedded = False
                self._toast(
                    f"Vídeo embutido indisponível: {detail}. "
                    "Usando a janela nativa do scrcpy."
                )
        if (
            not is_tv
            and self.cfg["audio"]
            and self.cfg["audio_dup"]
            and sdk
            and sdk < 33
        ):
            self._toast(
                "Manter o áudio no celular exige Android 13+. "
                "Desative a opção em Ajustes."
            )
            self._switch_page("ajustes")
            return
        if not use_embedded and self.cfg["gamepad"] and sdk and sdk < 31:
            self._toast(
                "Encaminhar controle do PC exige Android 12+. "
                "Iniciando sem encaminhar o controle."
            )

        model = info.get("model") or device["model"]
        is_network = device["is_network"]
        params = resolve_video_params(self.cfg, is_network, is_tv, sdk)
        label = next(
            (name for name, value in PROFILES if value == params["profile"]),
            params["profile"],
        )
        cmd = build_scrcpy_command(
            device["serial"],
            self.cfg,
            model,
            is_network,
            is_tv,
            sdk,
            embedded=use_embedded,
            v4l2_device=v4l2_device,
        )
        readable = " ".join(shlex.quote(part) for part in cmd)
        transport = "Wi-Fi" if is_network else "USB"
        if is_tv:
            transport += " • TV"
        audio_label = "sem áudio"
        if params["audio"]:
            audio_label = (
                f"com áudio ({params['audio_codec']})"
                if params["audio_codec"]
                else "com áudio"
            )
        self._append_log(
            f"Perfil “{label}” ({transport}): "
            f"{params['bitrate']} • "
            f"{params['max_fps'] or 'fps do aparelho'} • "
            f"{audio_label}\n"
        )
        if use_embedded:
            self._append_log(
                f"Modo: vídeo embutido ({v4l2_device}); controle básico via ADB.\n"
            )
            if self.cfg.get("gamepad"):
                self._append_log(
                    "Controle do PC: indisponível no vídeo embutido; use o "
                    "modo janela nativa do scrcpy.\n"
                )
        self._append_log(f"$ {readable}\n")

        if use_embedded:
            self._stop_embedded_pipeline()
            self._clear_pending_input()
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=scrcpy_env(),
            )
        except OSError as exc:
            self._embedded_session = False
            self._v4l2_device = None
            self._append_log(f"Erro ao iniciar scrcpy: {exc}\n")
            self.log_expander.set_expanded(True)
            self._toast(f"Não foi possível iniciar o scrcpy: {exc}")
            return

        self.proc = proc
        self.active_serial = device["serial"]
        self.active_model = model
        self.active_is_tv = is_tv
        self.active_summary = (
            f"{'Fire TV/TV' if is_tv else 'celular'} • perfil “{label}” • "
            f"{audio_label} • {'vídeo embutido' if use_embedded else 'janela nativa'}"
        )
        self._embedded_session = use_embedded
        self._v4l2_device = v4l2_device
        self._gst_failed = False
        self._stage_message = None
        self._app_fullscreen_started = False
        if use_embedded:
            # Warm up the persistent input shell while the video pipeline starts.
            self._queue_input(device["serial"], "true")
            self._set_mirror_title(model)
            self._stage_message = (
                "video-display-symbolic",
                f"Iniciando {model}…",
                "Preparando o vídeo embutido",
            )
            self._apply_stage_message(self._stage_message)
            threading.Thread(
                target=self._fetch_screen_size,
                args=(device["serial"],),
                daemon=True,
            ).start()
            GLib.timeout_add(1500, self._start_embedded_pipeline)
            if self.cfg.get("fullscreen"):
                self.fullscreen()
                self._app_fullscreen_started = True
        else:
            self._reset_window_title()
        self._stopping = False
        threading.Thread(target=self._read_scrcpy, args=(proc,), daemon=True).start()
        self._update_status()
        self._update_ready_state()

    def _fallback_to_native(self) -> bool:
        self._start_mirror(force_native=True)
        return False

    def _read_scrcpy(self, proc: subprocess.Popen) -> None:
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    GLib.idle_add(self._append_log, line)
                    if self._embedded_session and "v4l2 sink started" in line:
                        GLib.idle_add(self._start_embedded_pipeline)
        finally:
            rc = proc.wait()
            GLib.idle_add(self._on_mirror_exit, proc, rc)

    def _on_mirror_exit(self, proc: subprocess.Popen, rc: int) -> bool:
        if proc is not self.proc:
            return False
        serial = self.active_serial
        was_tv = self.active_is_tv
        was_stopping = self._stopping
        was_embedded = self._embedded_session
        had_pipeline = self._gst_pipeline is not None
        was_gst_failed = self._gst_failed
        fallback_pending = self._fallback_native_pending
        self._fallback_native_pending = False
        should_fallback = (
            not self._closing
            and (
                fallback_pending
                or (
                    was_embedded
                    and not had_pipeline
                    and not was_gst_failed
                    and not was_stopping
                )
            )
        )
        self._cancel_active_touch(blocking=True)
        self._clear_pending_input()
        self._stop_embedded_pipeline()
        self._embedded_session = False
        self._v4l2_device = None
        self._gst_failed = False
        self._stage_message = None
        if self._app_fullscreen_started:
            self._app_fullscreen_started = False
            self.unfullscreen()
        self._reset_window_title()
        self.proc = None
        self.active_serial = None
        self.active_model = None
        self.active_is_tv = False
        self.active_summary = ""
        self._append_log(f"\n[scrcpy encerrado com código {rc}]\n")
        self._update_status()
        self._update_ready_state()
        if should_fallback:
            self._append_log(
                "Fallback: abrindo na janela nativa do scrcpy.\n"
            )
            self._toast(
                "Vídeo embutido falhou; abrindo na janela nativa do scrcpy."
            )
            self._stopping = False
            GLib.timeout_add(300, self._fallback_to_native)
            return False
        if self._stopping:
            self._toast("Espelhamento encerrado.")
        elif rc != 0:
            self.log_expander.set_expanded(True)
            self._toast(
                f"O scrcpy terminou com erro (código {rc}). Veja o Registro."
            )
        else:
            self._toast("Espelhamento encerrado.")
        self._stopping = False
        if (
            self.cfg.get("lock_on_exit")
            and serial
            and not was_tv
            and not self._closing
            and (rc == 0 or was_stopping)
        ):
            self._lock_phone_async(serial)
        return False

    def _lock_phone_async(self, serial: str) -> None:
        def worker() -> None:
            locked = lock_device_screen(serial)
            GLib.idle_add(self._lock_phone_done, serial, locked)

        threading.Thread(target=worker, daemon=True).start()

    def _lock_phone_done(self, serial: str, locked: bool) -> bool:
        if locked:
            self._append_log(f"[celular bloqueado: {serial}]\n")
            self._toast("Celular bloqueado.")
        else:
            self._append_log(
                f"[não foi possível bloquear o celular: {serial}]\n"
            )
        return False

    def _stop_mirror(self, *_args) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        self._stopping = True
        self.stop_btn.set_sensitive(False)
        self._append_log("Encerrando espelhamento…\n")
        self._cancel_active_touch(blocking=True)
        self._clear_pending_input()
        if self._embedded_session:
            self._stage_message = (
                "media-playback-stop-symbolic",
                "Encerrando espelhamento…",
                "",
            )
            self._stop_embedded_pipeline()
            self._apply_stage_message(self._stage_message)

        def worker() -> None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except OSError:
                pass

        threading.Thread(target=worker, daemon=True).start()

    # -- Wi-Fi -------------------------------------------------------------

    def _enable_wifi_usb(self, *_args) -> None:
        if self._busy:
            return
        self._manual_wifi_off = False
        self._auto_warned = False
        self._auto_fail_count = 0
        usb_device = next(
            (
                device
                for device in self.devices
                if not device["is_network"]
                and not self._device_is_tv(device)
                and device["state"] == "device"
            ),
            None,
        )
        if usb_device is None:
            self._toast("Conecte o celular por USB para ativar o Wi-Fi.")
            return

        self._set_busy(True)
        self.wifi_usb_btn.set_sensitive(False)
        self.wifi_usb_btn.set_label("Ativando…")
        serial = usb_device["serial"]

        def worker() -> None:
            ip = get_wifi_ip(serial)
            if not ip:
                GLib.idle_add(
                    self._wifi_usb_done,
                    None,
                    False,
                    "Não foi possível descobrir o IP Wi-Fi. "
                    "Verifique se o celular está conectado a uma rede Wi-Fi.",
                )
                return

            rc, output = run([ADB, "-s", serial, "tcpip", "5555"], 25)
            log = output
            if rc != 0:
                GLib.idle_add(
                    self._wifi_usb_done,
                    ip,
                    False,
                    log + "\nFalha ao ativar o modo TCP/IP.",
                )
                return

            time.sleep(1.0)

            # adbd restarts and the device may ask for authorization again.
            # Wait for the user to accept on the phone before opening the TCP connection.
            deadline = time.time() + 60
            asked_authorization = False
            missing_since: float | None = None
            usb_state = ""
            authorized = False
            while time.time() < deadline:
                devices, _ = list_devices()
                usb_state = next(
                    (
                        device["state"]
                        for device in devices
                        if device["serial"] == serial
                    ),
                    "",
                )
                if usb_state == "device":
                    authorized = True
                    break
                if usb_state == "unauthorized":
                    missing_since = None
                    if not asked_authorization:
                        asked_authorization = True
                        GLib.idle_add(self._wifi_waiting_authorization)
                elif not usb_state:
                    missing_since = missing_since or time.time()
                    if time.time() - missing_since > 8:
                        break
                else:
                    missing_since = None
                time.sleep(1.5)

            if usb_state == "unauthorized" and not authorized:
                GLib.idle_add(
                    self._wifi_usb_done,
                    ip,
                    False,
                    log,
                    "unauthorized",
                )
                return

            connected = False
            for _attempt in range(6):
                rc_connect, output_connect = run(
                    [ADB, "connect", f"{ip}:5555"], 15
                )
                log += output_connect
                if (
                    "connected to" in output_connect
                    or "already connected" in output_connect
                ):
                    connected = True
                    break
                time.sleep(1.5)
            state = ""
            if connected:
                devices, _ = list_devices()
                state = next(
                    (
                        device["state"]
                        for device in devices
                        if device["serial"] == f"{ip}:5555"
                    ),
                    "",
                )
            GLib.idle_add(self._wifi_usb_done, ip, connected, log, state)

        threading.Thread(target=worker, daemon=True).start()

    def _wifi_waiting_authorization(self) -> bool:
        self.wifi_usb_btn.set_label("Aguardando celular…")
        self.wifi_usb_row.set_subtitle(
            "Aguardando você aceitar o aviso de depuração no celular…"
        )
        self._set_status(
            "Aguardando autorização",
            "Desbloqueie o celular e aceite “Permitir depuração USB”.",
        )
        self._toast(
            "Desbloqueie o celular e aceite o aviso de depuração USB "
            "(marque “Sempre permitir”)."
        )
        return False

    def _wifi_usb_done(
        self,
        ip: str | None,
        connected: bool,
        output: str,
        state: str = "",
    ) -> bool:
        self._set_busy(False)
        self.wifi_usb_btn.set_sensitive(True)
        self.wifi_usb_btn.set_label("Ativar Wi-Fi")
        self.wifi_usb_row.set_subtitle("Usa a rede Wi-Fi do celular e a porta 5555")
        self._append_log(output)
        if ip:
            self.cfg["last_ip"] = ip
            self.cfg["connect_port"] = "5555"
            self.cfg["pair_ip"] = ip
            save_config(self.cfg)
            self._update_saved_endpoint_row()
            self.connect_ip.set_text(ip)
            self.connect_port.set_text("5555")
            self.pair_ip.set_text(ip)
        if connected and ip:
            self._pending_select = f"{ip}:5555"
            if state == "unauthorized":
                self._toast(
                    "Wi-Fi conectado, mas o celular pede autorização. "
                    "Desbloqueie a tela e aceite “Permitir depuração USB”."
                )
            elif state and state != "device":
                self._toast(
                    f"Wi-Fi ativado em {ip}:5555, mas o ADB está “{state}”. "
                    "Verifique o celular."
                )
            else:
                self._toast(
                    f"Wi-Fi ativado em {ip}:5555. Você já pode desconectar o cabo."
                )
            if self.stack.get_visible_child_name() == "wifi":
                self._switch_page("inicio")
            GLib.timeout_add(600, self._refresh_devices)
        else:
            if state == "unauthorized":
                self._toast(
                    "Wi-Fi habilitado, mas o celular ainda não autorizou. "
                    "Desbloqueie, aceite o aviso de depuração e toque em "
                    "“Conectar”."
                )
            else:
                self._toast(
                    "O modo Wi-Fi foi ativado, mas a conexão não foi concluída. "
                    "Confira IP e porta e tente “Conectar”."
                )
            self._refresh_devices()
        return False

    def _pair_wifi(self, *_args) -> None:
        if self._busy:
            return
        ip = self.pair_ip.get_text().strip()
        port = self.pair_port.get_text().strip()
        code = self.pair_code.get_text().strip()
        if not is_valid_ip(ip):
            self._toast("Informe um IP válido (ex.: 192.168.1.107).")
            return
        if not is_valid_port(port):
            self._toast("Informe a porta de pareamento exibida no celular.")
            return
        if not code:
            self._toast("Informe o código de pareamento exibido no celular.")
            return

        self._set_busy(True)
        self.pair_btn.set_sensitive(False)
        self.pair_btn.set_label("Pareando…")

        def worker() -> None:
            rc, output = run(
                [ADB, "pair", f"{ip}:{port}", code], 45
            )
            success = (
                "Successfully paired" in output
                or "already paired" in output.lower()
            )
            GLib.idle_add(self._pair_done, ip, port, success, output)

        threading.Thread(target=worker, daemon=True).start()

    def _pair_done(
        self, ip: str, port: str, success: bool, output: str
    ) -> bool:
        self._set_busy(False)
        self.pair_btn.set_sensitive(True)
        self.pair_btn.set_label("Parear")
        self._append_log(output)
        if success:
            self.cfg["pair_ip"] = ip
            self.cfg["pair_port"] = port
            self.cfg["last_ip"] = ip
            save_config(self.cfg)
            self.connect_ip.set_text(ip)
            self.pair_code.set_text("")
            self._toast("Pareado! Procurando a porta de conexão…")
            self._discover_mdns(auto_connect_ip=ip)
        else:
            self._toast(
                "Não foi possível parear. Confira o código, a porta e se a "
                "depuração sem fio está ativa."
            )
        return False

    def _connect_wifi(self, ip=None, port=None, *_args) -> None:
        if self._busy:
            return
        self._manual_wifi_off = False
        self._auto_warned = False
        self._auto_fail_count = 0
        ip = str(ip if ip is not None else self.connect_ip.get_text()).strip()
        port = str(port if port is not None else self.connect_port.get_text()).strip()
        if not is_valid_ip(ip):
            self._toast("Informe um IP válido (ex.: 192.168.1.107).")
            return
        if not is_valid_port(port):
            self._toast("Informe uma porta válida (ex.: 5555).")
            return

        self._set_busy(True)
        self.connect_btn.set_sensitive(False)
        self.connect_btn.set_label("Conectando…")

        def worker() -> None:
            endpoint = f"{ip}:{port}"
            rc, output = run([ADB, "connect", endpoint], 20)
            success = (
                "connected to" in output
                or "already connected" in output
            )
            state = ""
            info = None
            if success:
                devices, _ = list_devices()
                state = next(
                    (
                        device["state"]
                        for device in devices
                        if device["serial"] == endpoint
                    ),
                    "",
                )
                if state == "device":
                    info = get_android_info(endpoint)
            GLib.idle_add(
                self._connect_done, ip, port, success, output, state, info
            )

        threading.Thread(target=worker, daemon=True).start()

    def _connect_done(
        self,
        ip: str,
        port: str,
        success: bool,
        output: str,
        state: str = "",
        info: dict | None = None,
    ) -> bool:
        self._set_busy(False)
        self.connect_btn.set_sensitive(True)
        self.connect_btn.set_label("Conectar")
        self._append_log(output)
        if success:
            endpoint = f"{ip}:{port}"
            known = next(
                (
                    device
                    for device in self.devices
                    if device["serial"] == endpoint
                ),
                None,
            )
            is_tv = bool(info and info.get("is_tv")) or (
                known is not None and self._device_is_tv(known)
            )
            if info:
                self.info_cache[endpoint] = info
            if is_tv:
                self.cfg["firetv_ip"] = ip
                self.cfg["firetv_port"] = port
                save_config(self.cfg)
                self._update_firetv_saved_row()
                self.firetv_ip.set_text(ip)
                self.firetv_port.set_text(port)
                self._manual_tv_off = False
                self._tv_auto_fail_count = 0
                self._tv_auto_warned = False
            else:
                self.cfg["last_ip"] = ip
                self.cfg["connect_port"] = port
                save_config(self.cfg)
                self._update_saved_endpoint_row()
                self.connect_ip.set_text(ip)
                self.connect_port.set_text(port)
                self._auto_fail_count = 0
                self._auto_warned = False
            self._pending_select = endpoint
            if state == "unauthorized":
                self._toast(
                    "Wi-Fi conectado. Desbloqueie o aparelho e aceite "
                    "“Permitir depuração USB”."
                )
            elif state and state != "device":
                self._toast(
                    f"Conexão aberta, mas o ADB está “{state}”. "
                    "Verifique o aparelho."
                )
            elif is_tv:
                self._toast(f"Fire TV conectado em {ip}:{port}.")
            else:
                self._toast(f"Conectado por Wi-Fi em {ip}:{port}.")
            if self.stack.get_visible_child_name() == "wifi":
                self._switch_page("inicio")
            GLib.timeout_add(600, self._refresh_devices)
        else:
            self._toast(
                "Falha na conexão. Confira IP e porta e se a depuração sem "
                "fio está ativa no aparelho."
            )
        return False

    def _disconnect_wifi(self, *_args) -> None:
        self._manual_wifi_off = True
        self._auto_attempting = False
        targets = [
            device["serial"]
            for device in self.devices
            if device["is_network"] and not self._device_is_tv(device)
        ]
        if not targets:
            ip = self.connect_ip.get_text().strip() or self.cfg.get("last_ip", "")
            port = self.connect_port.get_text().strip() or "5555"
            if is_valid_ip(ip):
                targets = [f"{ip}:{port}"]
        if not targets:
            self._toast("Nenhum dispositivo Wi-Fi para desconectar.")
            return

        def worker() -> None:
            output = ""
            if self.cfg.get("lock_on_exit"):
                for target in targets:
                    if lock_device_screen(target):
                        output += f"{target}: celular bloqueado\n"
            for target in targets:
                _rc, result = run([ADB, "disconnect", target], 10)
                output += result
            GLib.idle_add(self._disconnect_done, output)

        self._toast("Desconectando Wi-Fi…")
        threading.Thread(target=worker, daemon=True).start()

    def _disconnect_done(self, output: str) -> bool:
        self._append_log(output)
        self._toast("Dispositivo(s) Wi-Fi desconectado(s).")
        device = self._current_device()
        if device and not self._device_is_tv(device):
            self.selected_serial = None
        self._refresh_devices()
        return False

    def _discover_mdns(self, *_args, auto_connect_ip: str | None = None) -> None:
        if self._discovering:
            return
        self._discovering = True
        self.mdns_btn.set_sensitive(False)
        self.mdns_btn.set_label("Buscando…")

        def worker() -> None:
            rc, output = run([ADB, "mdns", "services"], 15)
            services = parse_mdns(output) if rc == 0 else []
            error = "" if rc == 0 else output
            GLib.idle_add(self._mdns_done, services, error, auto_connect_ip)

        threading.Thread(target=worker, daemon=True).start()

    def _mdns_done(
        self,
        services: list[dict],
        error: str,
        auto_connect_ip: str | None,
    ) -> bool:
        self._discovering = False
        self.mdns_btn.set_sensitive(True)
        self.mdns_btn.set_label("Descobrir")

        for row in self._mdns_rows:
            self.mdns_group.remove(row)
        self._mdns_rows.clear()

        if error:
            self._append_log(error)
            row = Adw.ActionRow()
            row.set_title("Não foi possível buscar dispositivos")
            row.set_subtitle(error.strip().splitlines()[-1] if error.strip() else "")
            row.set_use_markup(False)
            self.mdns_group.add(row)
            self._mdns_rows.append(row)
            return False

        if not services:
            row = Adw.ActionRow()
            row.set_title("Nenhum dispositivo encontrado")
            row.set_subtitle(
                "Ative a depuração sem fio e mantenha o celular na mesma rede."
            )
            self.mdns_group.add(row)
            self._mdns_rows.append(row)
            return False

        auto_service = None
        if auto_connect_ip:
            auto_service = next(
                (
                    service
                    for service in services
                    if service["ip"] == auto_connect_ip
                    and (
                        "_adb-tls-connect" in service["type"]
                        or "_adb._tcp" in service["type"]
                    )
                ),
                None,
            )

        for service in services:
            is_connect = (
                "_adb-tls-connect" in service["type"]
                or "_adb._tcp" in service["type"]
            )
            is_pairing = "_adb-tls-pairing" in service["type"]
            kind = "Conexão" if is_connect else "Pareamento"
            row = Adw.ActionRow()
            row.set_title(service["address"])
            row.set_subtitle(
                f"{kind} • {service['name']}"
                if service["name"] not in service["address"]
                else kind
            )
            row.set_use_markup(False)
            button = Gtk.Button(label="Conectar" if is_connect else "Usar")
            button.set_valign(Gtk.Align.CENTER)
            if is_connect:
                button.add_css_class("suggested-action")
                button.connect(
                    "clicked",
                    lambda _btn, s=service: self._connect_wifi(s["ip"], s["port"]),
                )
            elif is_pairing:
                button.connect(
                    "clicked",
                    lambda _btn, s=service: self._use_pairing_service(s),
                )
            else:
                button.set_sensitive(False)
            row.add_suffix(button)
            self.mdns_group.add(row)
            self._mdns_rows.append(row)

        if auto_service:
            self._toast(
                f"Dispositivo encontrado em {auto_service['address']}."
            )
            self.connect_ip.set_text(auto_service["ip"])
            self.connect_port.set_text(auto_service["port"])
            self._connect_wifi(auto_service["ip"], auto_service["port"])
        elif auto_connect_ip:
            self.connect_ip.set_text(auto_connect_ip)
            self._toast(
                "Pareamento concluído. Informe a porta de conexão exibida "
                "em Depuração sem fio no celular."
            )
            self.connect_port.grab_focus()
        else:
            connect_services = [
                service for service in services
                if (
                    "_adb-tls-connect" in service["type"]
                    or "_adb._tcp" in service["type"]
                )
            ]
            if len(connect_services) == 1:
                service = connect_services[0]
                self.connect_ip.set_text(service["ip"])
                self.connect_port.set_text(service["port"])
                self._toast("Dispositivo encontrado. Clique em Conectar.")
            else:
                self._toast("Serviços encontrados. Escolha um dispositivo.")
        return False

    def _use_pairing_service(self, service: dict) -> None:
        self.pair_ip.set_text(service["ip"])
        self.pair_port.set_text(service["port"])
        self._toast("Digite o código de pareamento exibido no celular.")

    # -- Fire TV -----------------------------------------------------------

    def _connect_firetv(self, *_args) -> None:
        if self._busy:
            return
        self._manual_tv_off = False
        self._tv_auto_warned = False
        self._tv_auto_fail_count = 0
        ip = self.firetv_ip.get_text().strip()
        port = self.firetv_port.get_text().strip() or "5555"
        if not is_valid_host(ip):
            self._toast("Informe o IP do Fire TV (ex.: 192.168.1.101).")
            return
        if not is_valid_port(port):
            self._toast("Informe uma porta ADB válida (ex.: 5555).")
            return

        self._set_busy(True)
        self.firetv_connect_btn.set_sensitive(False)
        self.firetv_connect_btn.set_label("Conectando…")

        def worker() -> None:
            endpoint = f"{ip}:{port}"
            rc, output = run([ADB, "connect", endpoint], 20)
            success = (
                "connected to" in output
                or "already connected" in output
            )
            state = ""
            info = None
            if success:
                devices, _ = list_devices()
                state = next(
                    (
                        device["state"]
                        for device in devices
                        if device["serial"] == endpoint
                    ),
                    "",
                )
                if state == "device":
                    info = get_android_info(endpoint)
            GLib.idle_add(
                self._firetv_connect_done,
                ip,
                port,
                success,
                output,
                state,
                info,
            )

        threading.Thread(target=worker, daemon=True).start()

    def _firetv_connect_done(
        self,
        ip: str,
        port: str,
        success: bool,
        output: str,
        state: str = "",
        info: dict | None = None,
    ) -> bool:
        self._set_busy(False)
        self.firetv_connect_btn.set_sensitive(True)
        self.firetv_connect_btn.set_label("Conectar")
        self._append_log(output)
        if success:
            self.cfg["firetv_ip"] = ip
            self.cfg["firetv_port"] = port
            save_config(self.cfg)
            self._update_firetv_saved_row()
            self.firetv_ip.set_text(ip)
            self.firetv_port.set_text(port)
            self._pending_select = f"{ip}:{port}"
            if info:
                self.info_cache[f"{ip}:{port}"] = info
            if state == "unauthorized":
                self._toast(
                    "Fire TV encontrado. Use o controle remoto para aceitar "
                    "o aviso de depuração ADB."
                )
            elif state and state != "device":
                self._toast(
                    f"Conexão aberta com o Fire TV, mas o ADB está “{state}”."
                )
            else:
                self._toast(f"Fire TV conectado em {ip}:{port}.")
            if self.stack.get_visible_child_name() == "firetv":
                self._switch_page("inicio")
            GLib.timeout_add(600, self._refresh_devices)
        else:
            self._toast(
                "Falha ao conectar no Fire TV. Confira o IP, se a TV está "
                "ligada e se a depuração ADB está ativa."
            )
        return False

    def _disconnect_firetv(self, *_args) -> None:
        self._manual_tv_off = True
        targets = [
            device["serial"]
            for device in self.devices
            if device["is_network"] and self._device_is_tv(device)
        ]
        if not targets:
            ip = self.firetv_ip.get_text().strip() or self.cfg.get("firetv_ip", "")
            port = self.firetv_port.get_text().strip() or "5555"
            if is_valid_host(ip):
                targets = [f"{ip}:{port}"]
        if not targets:
            self._toast("Nenhum Fire TV conectado para desconectar.")
            return

        def worker() -> None:
            output = ""
            for target in targets:
                _rc, result = run([ADB, "disconnect", target], 10)
                output += result
            GLib.idle_add(self._firetv_disconnect_done, output)

        self._toast("Desconectando Fire TV…")
        threading.Thread(target=worker, daemon=True).start()

    def _firetv_disconnect_done(self, output: str) -> bool:
        self._append_log(output)
        self._toast("Fire TV desconectado.")
        device = self._current_device()
        if device and self._device_is_tv(device):
            self.selected_serial = None
        self._refresh_devices()
        return False

    def _scan_firetv(self, *_args) -> None:
        if self._scanning_tv or self._busy:
            return
        port = self.firetv_port.get_text().strip() or "5555"
        if not is_valid_port(port):
            port = "5555"
        self._scanning_tv = True
        self._set_busy(True)
        self.firetv_scan_btn.set_sensitive(False)
        self.firetv_scan_btn.set_label("Buscando…")

        def worker() -> None:
            log = ""
            candidates: dict[str, list[str]] = {}

            def add_candidate(ip: str, candidate_port: str) -> None:
                if not is_valid_ip(ip) or not is_valid_port(candidate_port):
                    return
                candidates.setdefault(ip, [])
                if candidate_port not in candidates[ip]:
                    candidates[ip].append(candidate_port)

            rc_mdns, mdns_output = run([ADB, "mdns", "services"], 10)
            log += mdns_output
            if rc_mdns == 0:
                for service in parse_mdns(mdns_output):
                    # Fire TV sticks advertise plain _adb._tcp; wireless
                    # debugging phones use _adb-tls-connect and are ignored.
                    if "_adb._tcp" in service["type"]:
                        add_candidate(service["ip"], service["port"])

            for ip in scan_tcp_hosts(int(port)):
                add_candidate(ip, port)

            connected_outputs = ""
            for ip, ports in candidates.items():
                for candidate_port in ports:
                    endpoint = f"{ip}:{candidate_port}"
                    _rc, output = run([ADB, "connect", endpoint], 10)
                    connected_outputs += output

            devices, _ = list_devices()
            states = {device["serial"]: device for device in devices}
            results: list[dict] = []
            for ip, ports in candidates.items():
                for candidate_port in ports:
                    endpoint = f"{ip}:{candidate_port}"
                    device = states.get(endpoint)
                    if not device or device["state"] not in (
                        "device", "unauthorized",
                    ):
                        continue
                    info = (
                        get_android_info(endpoint)
                        if device["state"] == "device"
                        else None
                    )
                    tv = bool(info and info.get("is_tv")) or is_tv_model(
                        device.get("model", "")
                    )
                    if not tv:
                        continue
                    results.append(
                        {
                            "ip": ip,
                            "port": candidate_port,
                            "model": (
                                (info or {}).get("model")
                                or device.get("model")
                                or "Fire TV"
                            ),
                            "release": (info or {}).get("release", ""),
                            "sdk": (info or {}).get("sdk"),
                            "state": device["state"],
                        }
                    )
            GLib.idle_add(
                self._firetv_scan_done, results, log + connected_outputs
            )

        threading.Thread(target=worker, daemon=True).start()

    def _firetv_scan_done(
        self, results: list[dict], output: str
    ) -> bool:
        self._scanning_tv = False
        self._set_busy(False)
        self.firetv_scan_btn.set_sensitive(True)
        self.firetv_scan_btn.set_label("Buscar")
        self._append_log(output)

        for row in self._tv_scan_rows:
            self.firetv_results_group.remove(row)
        self._tv_scan_rows.clear()

        if not results:
            row = Adw.ActionRow()
            row.set_title("Nenhum Fire TV encontrado")
            row.set_subtitle(
                "Confira se a TV está ligada, na mesma rede e com a "
                "depuração ADB ativada."
            )
            row.set_use_markup(False)
            self.firetv_results_group.add(row)
            self._tv_scan_rows.append(row)
            self.firetv_results_group.set_visible(True)
            self._toast("Nenhum Fire TV encontrado na rede.")
            return False

        results.sort(key=lambda item: (item["ip"], item["port"]))
        for result in results:
            row = Adw.ActionRow()
            model = result["model"] or "Fire TV"
            row.set_title(model)
            bits = [f"{result['ip']}:{result['port']}"]
            if result.get("release"):
                bits.append(f"Android {result['release']}")
            if result.get("sdk"):
                bits.append(f"API {result['sdk']}")
            if result.get("state") != "device":
                bits.append("não autorizado — aceite o aviso na TV")
            row.set_subtitle(" • ".join(bits))
            row.set_use_markup(False)
            button = Gtk.Button(
                label="Conectar" if result["state"] == "device" else "Usar"
            )
            button.set_valign(Gtk.Align.CENTER)
            if result["state"] == "device":
                button.add_css_class("suggested-action")
            button.connect(
                "clicked",
                lambda _btn, r=result: self._use_firetv_result(r),
            )
            row.add_suffix(button)
            self.firetv_results_group.add(row)
            self._tv_scan_rows.append(row)
        self.firetv_results_group.set_visible(True)

        if len(results) == 1:
            result = results[0]
            self.firetv_ip.set_text(result["ip"])
            self.firetv_port.set_text(result["port"])
            self._toast(
                f"Fire TV encontrado em {result['ip']}:{result['port']}."
            )
        else:
            self._toast(
                f"{len(results)} Fire TVs encontrados. Escolha um na lista."
            )
        return False

    def _use_firetv_result(self, result: dict) -> None:
        self.firetv_ip.set_text(result["ip"])
        self.firetv_port.set_text(result["port"])
        if result.get("state") == "device":
            self._connect_firetv()
        else:
            self._toast(
                "Aceite o aviso de depuração ADB na TV e clique em Conectar."
            )

    # -- Bluetooth ---------------------------------------------------------

    def _check_bluetooth(self, *_args) -> None:
        if self._busy:
            return
        self._set_busy(True)
        self.bt_check_btn.set_sensitive(False)
        self.bt_check_btn.set_label("Verificando…")

        def worker() -> None:
            rc, addr_output = run(["ip", "-4", "-o", "addr", "show"], 10)
            interfaces: list[tuple[str, str]] = []
            for line in addr_output.splitlines():
                match = re.search(
                    r"\d+:\s+(bnep\S*|pan\S*)\s+inet\s+"
                    r"(\d{1,3}(?:\.\d{1,3}){3})/",
                    line,
                )
                if match:
                    interfaces.append((match.group(1), match.group(2)))

            if not interfaces:
                rc_nm, nm_output = run(
                    ["nmcli", "-t", "-f", "TYPE,DEVICE", "connection", "show", "--active"],
                    10,
                )
                bt_active = any(
                    line.startswith("bluetooth:") or ":bnep" in line
                    for line in nm_output.splitlines()
                )
                if bt_active:
                    message = (
                        "Há uma conexão Bluetooth ativa, mas sem endereço IP "
                        "detectável. Verifique se a ancoragem Bluetooth está "
                        "ativada no celular."
                    )
                else:
                    message = (
                        "Nenhuma rede Bluetooth ativa. Pareie o celular e ative "
                        "a ancoragem Bluetooth antes de verificar."
                    )
                GLib.idle_add(
                    self._bt_done,
                    False,
                    message,
                    addr_output + (nm_output if rc_nm == 0 else ""),
                )
                return

            interface, local_ip = interfaces[0]
            rc_route, route_output = run(["ip", "route"], 10)
            phone_ip = ""
            for line in route_output.splitlines():
                if "default via" in line and f"dev {interface}" in line:
                    match = re.search(
                        r"default via (\d{1,3}(?:\.\d{1,3}){3})", line
                    )
                    if match:
                        phone_ip = match.group(1)
                        break
            if not phone_ip:
                phone_ip = local_ip.rsplit(".", 1)[0] + ".1"

            rc_connect, connect_output = run(
                [ADB, "connect", f"{phone_ip}:5555"], 15
            )
            success = (
                "connected to" in connect_output
                or "already connected" in connect_output
            )
            message = (
                f"Conectado via rede Bluetooth em {phone_ip}:5555."
                if success
                else "A rede Bluetooth existe, mas o ADB não conectou. "
                "Ative o ADB via Wi-Fi pelo USB antes de tentar novamente."
            )
            GLib.idle_add(
                self._bt_done,
                success,
                message,
                addr_output + route_output + connect_output,
                f"{phone_ip}:5555",
            )

        threading.Thread(target=worker, daemon=True).start()

    def _bt_done(
        self, success: bool, message: str, output: str, serial: str = ""
    ) -> bool:
        self._set_busy(False)
        self.bt_check_btn.set_sensitive(True)
        self.bt_check_btn.set_label("Verificar")
        self._append_log(output)
        self._toast(message)
        if success:
            self._pending_select = serial or None
            GLib.timeout_add(400, self._refresh_devices)
            if self.stack.get_visible_child_name() == "bluetooth":
                self._switch_page("inicio")
        return False

    def _open_bluetooth_settings(self, *_args) -> None:
        try:
            subprocess.Popen(["gnome-control-center", "bluetooth"])
        except OSError:
            self._toast("Abra as configurações de Bluetooth do Ubuntu manualmente.")

    # -- menu / window -----------------------------------------------------

    def _show_about(self, *_args) -> None:
        icon = "espelhar-celular"
        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        if not theme.has_icon(icon):
            icon = "phone"
        about = Adw.AboutDialog()
        about.set_application_name(APP_NAME)
        about.set_application_icon(icon)
        about.set_developer_name("Felipe")
        about.set_version(APP_VERSION)
        about.set_comments(
            "Interface simples para espelhar a tela e o áudio de celulares "
            "Android e Fire TV Stick no Ubuntu usando scrcpy.\n\nConexões por "
            "USB e Wi-Fi, pareamento sem fio, Fire TV pela rede e ajustes de "
            "vídeo e áudio."
        )
        about.present(self)

    def _on_close(self, *_args) -> bool:
        self._closing = True
        self._save_config()
        serial = self.active_serial
        was_tv = self.active_is_tv
        proc = self.proc
        self._cancel_active_touch(blocking=True)
        self._clear_pending_input()
        self._stop_embedded_pipeline()
        self._embedded_session = False
        self._close_input_shell()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        if self.cfg.get("lock_on_exit") and serial and not was_tv:
            lock_device_screen(serial)
        return False


class EspelharApp(Adw.Application):
    def __init__(self):
        super().__init__(
            application_id=APP_ID,
            flags=Gio.ApplicationFlags.DEFAULT_FLAGS,
        )
        self.window: MainWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        if Gst is not None:
            try:
                Gst.init(None)
            except Exception:
                pass

    def do_activate(self) -> None:
        if self.window is None:
            self.window = MainWindow(self)
        self.window.present()


# ---------------------------------------------------------------------------
# Command-line diagnostics
# ---------------------------------------------------------------------------

def cli_check(bench: bool = False) -> None:
    print(f"{APP_NAME} {APP_VERSION}\n")
    cfg = load_config()
    scrcpy_path = SCRCPY if command_exists(SCRCPY) else None
    adb_path = ADB if command_exists(ADB) else None
    print(f"scrcpy: {scrcpy_path or 'NÃO ENCONTRADO'}")
    if scrcpy_path:
        _rc, output = run([scrcpy_path, "--version"], 5)
        first = output.splitlines()[0] if output else "sem versão"
        print(f"  {first.split(' <')[0].strip()}")
    print(f"adb:    {adb_path or 'NÃO ENCONTRADO'}")
    if adb_path:
        _rc, output = run([adb_path, "version"], 5)
        print(f"  {output.splitlines()[0] if output else 'sem versão'}")
    emb_ok, emb_detail = embedded_view_available()
    use_embedded = bool(cfg.get("embedded", True)) and emb_ok
    emb_state = "disponível" if emb_ok else "indisponível"
    print(f"Vídeo embutido: {emb_state} — {emb_detail}")
    if cfg.get("embedded", True) and not emb_ok:
        print("  → usando a janela nativa do scrcpy como fallback")

    devices, output = list_devices()
    print("\nDispositivos:")
    if not devices:
        print("  nenhum")
        print("  " + output.strip().replace("\n", "\n  "))
    else:
        for device in devices:
            kind = "Wi-Fi" if device["is_network"] else "USB"
            print(
                f"  {device['serial']}  [{kind}]  {device['state']}  {device['model']}"
            )
            info = (
                get_android_info(device["serial"])
                if device["state"] == "device"
                else None
            )
            if info:
                print(
                    f"    Android {info.get('release', '?')} "
                    f"(API {info.get('sdk', '?')}) • {info.get('model', '')}"
                )
            if not device["is_network"] and device["state"] == "device":
                ip = get_wifi_ip(device["serial"])
                print(f"    IP Wi-Fi: {ip or 'não detectado'}")
            if device["state"] == "device":
                is_tv = bool(info and info.get("is_tv"))
                sdk = info.get("sdk") if info else None
                params = resolve_video_params(
                    cfg, device["is_network"], is_tv, sdk
                )
                label = next(
                    (
                        name
                        for name, value in PROFILES
                        if value == params["profile"]
                    ),
                    params["profile"],
                )
                audio_text = "sem áudio"
                if params["audio"]:
                    audio_text = (
                        f"com áudio ({params['audio_codec']})"
                        if params["audio_codec"]
                        else "com áudio"
                    )
                print(
                    f"    Perfil: {label} • {params['bitrate']} • "
                    f"{params['max_fps'] or 'fps do aparelho'} • "
                    f"{audio_text}"
                )
                print(
                    "    scrcpy: "
                    + " ".join(
                        shlex.quote(part)
                        for part in build_scrcpy_command(
                            device["serial"],
                            cfg,
                            info.get("model") if info else device["model"],
                            device["is_network"],
                            is_tv,
                            sdk,
                            embedded=use_embedded,
                            v4l2_device=emb_detail if use_embedded else None,
                        )
                    )
                )
                if use_embedded:
                    print(f"    Modo: vídeo embutido ({emb_detail})")
                if bench:
                    mbps, error = measure_link_mbps(device["serial"])
                    if mbps > 0:
                        print(
                            f"    Vazão medida: {mbps:.1f} MB/s "
                            f"({mbps * 8:.0f} Mbps)"
                        )
                    else:
                        print(f"    Vazão medida: falhou ({error})")
    print(f"\nFire TV salvo: {cfg.get('firetv_ip') or 'nenhum'}"
          f":{cfg.get('firetv_port') or '5555'}")
    print(f"Configuração: {CONFIG_FILE}")
    print(f"Log do app:   {LOG_FILE}")


def main() -> None:
    if "--check" in sys.argv or "--bench" in sys.argv:
        cli_check(bench="--bench" in sys.argv)
        return
    app = EspelharApp()
    app.run(sys.argv)


if __name__ == "__main__":
    main()
