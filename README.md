# Espelhar Celular

GTK4/libadwaita desktop application to mirror an Android phone or a Fire TV
Stick on Ubuntu using [scrcpy](https://github.com/Genymobile/scrcpy).

The interface is in Brazilian Portuguese.

## Features

- **Single-window layout**: the mirrored device is shown on a black stage in
  the same window as a collapsible settings sidebar (gear button in the title
  bar). While mirroring, the window title becomes `Espelhar — <model>`.
- **Embedded video (default)**: scrcpy is run headless and its video is sent
  to a v4l2loopback device, then rendered inside the app with GStreamer
  `gtk4paintablesink`. Audio is still played by scrcpy. Requires a free
  v4l2loopback device and GStreamer GTK4. If either is unavailable, the app
  automatically falls back to the native scrcpy window. scrcpy's control
  channel stays enabled (but has no window) so device-side options such as
  turning the screen off and staying awake keep working; viewer input still
  comes from ADB.
- **Basic control in embedded mode**: real-time touch events are sent via ADB
  (`input motionevent DOWN/MOVE/UP`) over a persistent shell, with pending
  moves coalesced. Click/tap, long press, drag/swipe, mouse wheel scrolling and
  basic keyboard input work without waiting for the pointer to be released.
  Devices without `motionevent` fall back to tap/swipe commands. Full scrcpy
  control, clipboard sync, multi-touch, gamepad forwarding and scrcpy shortcuts
  are only available in native window mode.
- **Native window mode**: turn off **Vídeo embutido nesta janela** in Settings
  to keep the old separate scrcpy window with complete mouse/keyboard/gamepad
  control. The settings sidebar remains in the app window.
- **USB**: detects the device, shows model and Android version, and starts with
  one click.
- **Wi-Fi via USB**: enables ADB on port 5555, discovers the phone IP and
  connects. The USB cable can be unplugged afterwards.
- **Wireless debugging pairing (Android 11+)**: pairing code plus automatic
  mDNS discovery.
- **Fire TV Stick over Wi-Fi**: dedicated tab to connect, disconnect, auto-save
  and auto-reconnect a Fire TV Stick on port 5555. Includes LAN discovery
  (mDNS `_adb._tcp` plus a local TCP port scan) and automatic AAC audio, since
  Fire TV sticks lack the Opus encoder used by scrcpy by default.
- **Automatic reconnection**: remembers the last phone and Fire TV endpoints
  separately, reconnects on startup and after network drops. If you press
  **Disconnect**, automatic reconnection for that device pauses until you
  connect again.
- **Audio**: streamed to the computer by default; optional duplicate audio on
  the phone (Android 13+). Audio capture requires Android 11+ and is disabled
  automatically on older devices.
- **Fullscreen**: can start fullscreen or toggle it on the Home page or in
  Settings. In embedded mode it makes the app window itself fullscreen (F11
  toggles it). In native window mode it starts scrcpy fullscreen; use **F11**
  (GNOME shortcut, configurable in Settings) or **Alt+F** (scrcpy's native
  shortcut).
- **Settings**: resolution, FPS, bitrate, stay awake, turn screen off, lock the
  phone when closing the mirroring/disconnecting or exiting the app, display
  mode (embedded or native), always on top (native mode), fullscreen, F11
  shortcut, mouse/keyboard control and gamepad forwarding (native mode).
- **Automatic video profiles**: USB uses high quality; Wi-Fi uses 30 fps,
  4 Mbps and H.264 to avoid stuttering.
- **Connection test**: measures the real ADB channel throughput and tells you
  whether the link can handle the profile.
- **PC controller on the phone**: forwards a gamepad connected to the computer
  (PS5/PS4) as a virtual HID controller on Android (requires Android 12+).
- **Bluetooth**: not supported by scrcpy/ADB. The Bluetooth tab explains why
  and offers an experimental alternative via Bluetooth PAN tethering.

## Requirements

- Ubuntu with a graphical session (Wayland or X11)
- Python 3 with PyGObject, GTK 4 and libadwaita (already present on Ubuntu
  26.04)
- `scrcpy` 3.0+ (audio requires Android 11+) and `adb`
- For embedded video: GStreamer GTK4 paintable sink (`gstreamer1.0-gtk4`,
  GStreamer GI typelibs and the `v4l2src`/`videoconvert` plugins) plus a free
  v4l2loopback device. The app prefers its own dedicated device
  (`Espelhar_Virtual_Camera`, usually `/dev/video10`) and falls back to other
  free loopback devices such as OBS Virtual Camera.

```bash
sudo apt install scrcpy adb gstreamer1.0-gtk4 gstreamer1.0-plugins-good \
  gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0
```

If no free v4l2loopback device exists, start OBS Studio once (or load
`v4l2loopback`) and reopen the app. Without it, the app uses the native scrcpy
window. To keep a dedicated device available after every reboot, load the
module at boot:

```bash
echo v4l2loopback | sudo tee /etc/modules-load.d/espelhar-celular.conf
echo 'options v4l2loopback devices=1 video_nr=10 card_label=Espelhar_Virtual_Camera exclusive_caps=1' \
  | sudo tee /etc/modprobe.d/espelhar-celular-v4l2loopback.conf
```

This creates `/dev/video10` named `Espelhar_Virtual_Camera` and leaves the
other v4l2loopback slots available for OBS Studio to create its own virtual
camera when needed. If the dedicated device is busy, the app falls back to
another free loopback device or to the native window.

## Running

```bash
cd ~/espelhar-celular
./espelhar_celular.py
```

Or install the launcher in the applications menu and on the desktop:

```bash
./install.sh
```

Then search for **Espelhar Celular** in the applications menu.

## Layout

The app opens in a single window with two areas:

- **Mirror stage** (left): a black area where the device video is centered
  with its original aspect ratio. When nothing is being mirrored it shows the
  current connection status.
- **Settings sidebar** (right, embedded): the same tabs as before (Início,
  Wi-Fi, Fire TV, Bluetooth, Ajustes) with icon-only navigation at the top.
  Use the gear button in the title bar to show or hide the sidebar; when
  hidden, the mirror stage fills the window.

In embedded mode the window title changes to `Espelhar — <model>` while a
session is active. Click the video once to give it keyboard focus. Click/tap,
long press, drag and mouse wheel are translated to coordinates on the device;
Escape sends Back and other common keys are mapped to Android key events.
Long-press the video for a long tap; drag for a swipe. This is basic control,
not a touch-accurate replacement for scrcpy's native control. For full control
(including gamepad), turn off **Vídeo embutido nesta janela** in
**Ajustes → Exibição** and start again: scrcpy opens its own window and the
app's sidebar stays available.

## First USB connection

1. On the phone: **Settings → About phone → Build number** (tap it 7 times).
2. **Developer options → USB debugging** → enable.
3. Connect the cable and accept **“Allow USB debugging”** on the phone.
4. Open the app, select the device and click **Iniciar espelhamento**.

## Wi-Fi (Android phone)

### Option 1: using the cable once (any Android with ADB)

1. Connect via USB and authorize debugging.
2. Open the **Wi-Fi** tab and click **Ativar Wi-Fi**.
3. If the phone asks for debugging authorization again, unlock it and accept
   the prompt (check **“Always allow”**). The app waits up to 60 seconds.
4. Wait for the connected message; the cable may now be unplugged.

### Option 2: wireless debugging (Android 11+)

1. On the phone: **Developer options → Wireless debugging** → enable.
2. Tap **Pair device with pairing code**.
3. In the app, **Wi-Fi** tab: fill in IP, pairing port and code.
4. Click **Parear**. The app discovers the connection port via mDNS and
   connects.

The computer and the phone must be on the same network. Guest networks with
client isolation block the connection.

## Fire TV Stick over Wi-Fi

Fire OS is based on Android, so scrcpy can mirror it once ADB debugging over
the network is enabled.

### Enabling ADB on the Fire TV Stick

1. On the Fire TV: **Settings → My Fire TV → About**.
2. Click **Build** (or the device name) 7 times to unlock **Developer options**.
3. Go to **Developer options** and enable **ADB debugging** (on some versions:
   **Debug over network** / **ADB debugging over network**).
4. Keep the Fire TV and the computer on the same Wi-Fi/Ethernet network and
   note the Fire TV IP address (usually shown in **Settings → My Fire TV →
   About → Network**).
5. On some Fire OS versions the TV shows an authorization prompt the first
   time: accept it with the remote control.

### Connecting in the app

1. Open the **Fire TV** tab.
2. Click **Buscar** to scan the local network, or type the Fire TV IP (default
   port `5555`).
3. Click **Conectar** (or **Conectar** on a discovered device row).
4. Return to **Início** and click **Iniciar espelhamento**.

Notes:

- The Fire TV is saved separately from the phone endpoint and is reconnected
  automatically when **Reconectar automaticamente por Wi-Fi** is enabled.
- Fire TV sticks usually have no Opus encoder. The app automatically passes
  `--audio-codec aac` when audio is enabled, and disables audio on Android
  older than 11.
- `--turn-screen-off` is skipped for TV devices because it does not apply to
  a television.
- If the Fire TV IP changes, use **Buscar** again or update the IP field.
- For Fire OS devices based on Android 9 or older, scrcpy audio is unavailable
  and the app mirrors video silently.

## Performance: video profiles

scrcpy's default settings request ~8 Mbps of video. A congested 2.4 GHz Wi-Fi
network often cannot sustain that, causing stutter. In **Settings → Video**
there is a performance profile selector:

| Profile | What it does | When to use |
| --- | --- | --- |
| **Automático** (default) | USB → high quality; Wi-Fi → 30 fps, 4 Mbps | always |
| **Alta qualidade** | native resolution, device fps, 8 Mbps, audio | USB |
| **Wi-Fi estável** | native resolution, 30 fps, 4 Mbps, H.264 | decent Wi-Fi |
| **Econômico** | 720 px, 30 fps, 2 Mbps | weak Wi-Fi |
| **Manual** | follows the resolution, fps and bitrate controls | specific cases |

In automatic mode, the choice depends on the transport and the last measured
throughput. If the connection test reports less than 1.5 MB/s, the app uses the
economy profile for 15 minutes. Measurements expire on purpose so the app does
not stay stuck on a bad profile after the network improves.

Audio follows the **Settings → Audio** switch on every profile. It consumes only
~128 kbps, a small fraction of the video budget; if the image starts oscillating
on a very busy Wi-Fi network, turning audio off frees a little bandwidth.

The **Registro do scrcpy** panel on the Home page shows the chosen profile and
the exact command line.

## PC controller forwarding

In **Settings → Behavior** there is the **Encaminhar controle do PC** option.
When enabled, the app detects controllers connected to the computer (listed in
the option subtitle) and adds `--gamepad=uhid` to scrcpy: Android sees a virtual
HID controller and a DualSense/DualShock works in games and emulators on the
phone without pairing the controller with the device.

- Works with a controller connected to the PC via USB or Bluetooth.
- Requires Android 12+ on the phone (UHID).
- A controller already paired to the phone itself appears as a second player;
  choose only one path.
- Over Wi-Fi, commands arrive with the mirroring latency; over USB the response
  is much more immediate.
- For DuckStation to recognize it, keep the analog controller type in the
  emulator's own controller settings.

## Why Wi-Fi connections drop

ADB does not keep TCP connections open between sessions. After a PC reboot the
ADB server starts empty and does not reconnect by itself — even if the phone is
still listening on the same port. The app saves the last endpoint and tries to
reconnect automatically on startup and about every 12 seconds. Pressing
**Disconnect** in the Wi-Fi/Fire TV tab pauses automatic reconnection until you
connect again.

`adb tcpip 5555` is temporary: it lasts until the phone reboots. After a phone
reboot the PC cannot re-enable wireless ADB by itself. In that case:

- connect USB once and click **Ativar Wi-Fi**; or
- use **Wireless debugging** (Android 11+) and pair once. Some vendors, such
  as Samsung, disable that option after a reboot — you must re-enable it on the
  phone.

Without root there is no guaranteed way to keep port 5555 active after a phone
reboot. For PC reboots or Wi-Fi fluctuations, the app's automatic reconnection
handles it without a cable.

## Warning: fullscreen on NVIDIA + Wayland

On Ubuntu 26.04 with GNOME 50, NVIDIA 595 driver and a Wayland session there is
a known deadlock in `eglSwapBuffers` that can freeze the entire GNOME Shell,
especially with fullscreen apps or incoming notifications. Keyboard and other
apps stop responding and a hard reboot is usually needed. It is not OOM or a
kernel failure; `nvidia-smi` keeps responding and the journal logs no GPU error.

If it happens, the options are:

- use mirroring in **windowed mode**, without fullscreen or F11;
- enable **Do Not Disturb** while mirroring;
- switch to the **NVIDIA 580** driver (`sudo apt install nvidia-driver-580-open`
  and reboot) or wait for a Mutter/NVIDIA update;
- avoid heavy GPU and screen capture apps (Steam, Chrome Remote Desktop)
  while mirroring.

Fullscreen mode and the F11 shortcut are **disabled by default** in this app to
reduce risk. Re-enable them after changing the driver or when the GNOME/NVIDIA
fix is published.

## Bluetooth

scrcpy cannot stream screen/audio over Bluetooth and ADB has no Bluetooth
transport. The only alternative is creating a local network with **Bluetooth
tethering** (PAN) and using ADB TCP/IP over it — slower and not always
available. The **Bluetooth** tab in the app guides this process and tries the
connection.

## Troubleshooting

- **Phone does not appear**: wait for automatic reconnection; if the phone
  rebooted, re-enable Wi-Fi in the app. Also try another cable/port, use
  “File transfer” mode and run `adb kill-server && adb devices`.
- **“unauthorized”**: unlock the phone and accept the USB debugging prompt.
- **No audio**: check Android 11+, unlock the screen on startup and test
  `scrcpy --audio-codec=aac`.
- **Wi-Fi does not connect**: make sure the phone is on the same network and
  that the port shown in “Wireless debugging” is the connection port (not the
  pairing port).
- **Image stuttering**: check the profile in Settings → Video; run **Testar
  conexão** and use the economy profile or USB if throughput is low. Moving the
  phone closer to the router and preferring 5 GHz also helps.
- **Fire TV not found**: confirm the TV is on the same network, that **ADB
  debugging** is enabled in Developer options, and that the TV is on. Try
  entering the IP manually. Guest/client-isolated networks block the connection.
- **Fire TV connected but audio fails**: the app already uses AAC on TVs; if
  the Fire OS version is based on Android 10 or older, disable audio in
  Settings.
- **Diagnostics**: `./espelhar_celular.py --check` shows scrcpy, adb, devices,
  Wi-Fi IP, profile, Fire TV endpoint and the command that would be used.
  `--bench` also measures throughput. The app also appends its internal log to
  `~/.cache/espelhar-celular/app.log`.
- **Embedded video fails**: the app prefers its dedicated
  `Espelhar_Virtual_Camera` loopback device (`/dev/video10`), so OBS Studio can
  keep its own camera on `/dev/video2`. If the embedded pipeline still fails,
  the app automatically reopens the device in the native scrcpy window and
  records the reason in the log file above.

## Configuration

Preferences are stored in `~/.config/espelhar-celular/config.json`. The phone
and Fire TV endpoints are saved under `last_ip`/`connect_port` and
`firetv_ip`/`firetv_port` respectively. The `embedded` key selects the
single-window embedded viewer (`true`, default) or the separate native scrcpy
window (`false`).

## Credits

- Mirroring tool: [scrcpy](https://github.com/Genymobile/scrcpy) by Genymobile
  (Apache License 2.0).
- ADB: Android Open Source Project, Google/Android contributors (Apache License
  2.0).
- UI toolkit: GTK 4 and libadwaita (LGPL-2.1+).
- Video rendering: GStreamer and the `gtk4paintablesink` plugin from
  gst-plugins-rs (MPL-2.0 / LGPL).
- Virtual camera device: v4l2loopback (GPL-2.0).
- Fire TV and Amazon are trademarks of Amazon.com, Inc. or its affiliates.
- Android is a trademark of Google LLC. All other brands, names and characters
  mentioned belong to their respective owners; this project is not affiliated
  with or endorsed by them.

## Use notice

Personal-use project, **non-commercial**. It is not intended for sale, resale
or commercial distribution.

## AI use

Part of this project was created, reviewed or documented with the help of AI
tools, including **OpenCode**.
