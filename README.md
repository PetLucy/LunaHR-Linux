# LunaHR — Heart Rate to VRChat & Discord

<img src="lunahr.png" width="200" height="200" />

LunaHR is a free, cross-platform desktop application for **Linux and Windows** that brings live heart-rate data into VRChat through OSC (Open Sound Control) and optionally shares it through Discord Rich Presence.

Connect directly to a Polar H10, stream from Pulsoid, or receive OSC data from another application such as HeartOSC. LunaHR provides a live BPM display, a heart-rate graph, and configurable output to VRChat, all in one application.

Originally started as a Linux port of [ImLunaUwU](https://github.com/ImLunaUwU)'s [LunaHR](https://github.com/ImLunaUwU/LunaHR), this project has evolved into a cross-platform fork with additional input sources, desktop automation, Discord integration, and automated builds and tests. It remains compatible with the original LunaHR avatar assets.

**[Download LunaHR for Linux or Windows](https://github.com/PetLucy/LunaHR-Linux/releases/latest)**

[Consider supporting the original creator LunaUwU on Ko-Fi :3](https://ko-fi.com/imlunauwu)

[Please only support me if you're feeling extra generous after supporting LunaUwU](https://ko-fi.com/pet_lucy)

<img src="example.png">

## Features

- **Polar H10:** Direct Bluetooth Low Energy (BLE) connection with automatic reconnection.
- **Pulsoid:** Stream heart-rate data using a Pulsoid access token.
- **OSC Input / Relay:** Receive heart-rate data from HeartOSC or another compatible OSC sender over your local network.
- Live BPM display and heart-rate graph.
- Discord Rich Presence with live BPM and the current heart-rate source.
- System tray support with active and inactive streaming icons.
- Single-instance operation and command-line controls for automatic startup alongside VR software.
- Configurable OSC destination host and multiple output ports.
- Linux and Windows support, with native Arch Linux packaging, a Linux AppImage, and a standalone Windows executable.
- Display-independent command forwarding to an already-running instance.

## Installation

Download builds and Unity avatar assets from the [Releases page](https://github.com/PetLucy/LunaHR-Linux/releases).

| Platform | Installation |
| --- | --- |
| Arch Linux | `yay -S lunahr` |
| Other Linux distributions (x86_64) | `lunahr.AppImage` |
| Windows (x64) | `LunaHR.exe` |

### Arch Linux

```sh
yay -S lunahr
```

### Other Linux distributions

1. Download `lunahr.AppImage` from the Releases page.
2. Make it executable:

   ```sh
   chmod +x lunahr.AppImage
   ```

3. Launch it:

   ```sh
   ./lunahr.AppImage
   ```

### Windows

1. Download `LunaHR.exe` from the Releases page.
2. Run the executable and configure your preferred heart-rate source in Settings.

The Windows build is a standalone executable and does not require a separate Python installation. It is currently unsigned, so Windows may display an unknown-publisher or SmartScreen warning.

**Compatibility:** OSC Input / Relay has been successfully tested on Windows with HeartOSC and a Garmin watch. Automated regression tests pass on both Linux and Windows. Direct Polar H10 Bluetooth connectivity and Pulsoid have not yet been independently verified on Windows; please report any issues you encounter.

## Usage

Enable OSC in VRChat before using an avatar's heart-rate display. LunaHR sends OSC to `127.0.0.1:9000` by default. The output host and ports can be changed in Settings if needed.

### Application

#### Polar H10

1. Select **Polar H10 (BLE)** in LunaHR's Settings.
2. Make sure Bluetooth is enabled and that you are wearing your Polar H10. Slightly wet the electrodes on the strap for best results.
3. Press **Connect**. LunaHR discovers and connects to the monitor directly; manual pairing is not normally required on Linux.

LunaHR automatically attempts to reconnect if the Bluetooth connection is lost.

#### Pulsoid

1. Select **Pulsoid** in LunaHR's Settings.
2. [Get or create an access token for your Pulsoid account.](https://pulsoid.net/ui/keys)
3. Enter the token in Settings and save.
4. Press **Connect**.

#### OSC Input / Relay (HeartOSC, etc.)

This mode allows LunaHR to receive heart-rate data from another OSC application, rather than connecting directly to a Bluetooth device or Pulsoid. It is useful for devices such as Garmin watches that can already send heart-rate data through a compatible phone app like HeartOSC.

```text
Heart-rate monitor -> Phone / OSC sender -> LunaHR -> VRChat
                                              |
                                              +----> Discord Rich Presence
```

**Configure LunaHR:**

1. Select **OSC Input / Relay (HeartOSC, etc.)** in Settings.
2. Leave the OSC listen address and port at their defaults (`0.0.0.0:9011`) unless you need to change them.
3. Leave **Relay incoming heart-rate OSC to output** enabled if you want to preserve the sender's supported avatar parameters.
4. Save the settings and press **Connect** to start listening.

**Configure HeartOSC on your phone:**

Connect the phone and computer to the same local network. In HeartOSC's settings, change the destination from VRChat to LunaHR:

| Setting | Value |
| --- | --- |
| OSC Host | Your computer's LAN IPv4 address (e.g. `192.168.1.10`) |
| OSC Port | `9011` |
| Heart Rate Parameter | `/avatar/parameters/HR` |
| HR Connected Parameter | `/avatar/parameters/isHRConnected` |
| Heartbeat Toggle Parameter | `/avatar/parameters/HeartBeatToggle` |
| Heartbeat Pulse Parameter | `/avatar/parameters/isHRBeat` |

Start streaming in HeartOSC. LunaHR will display the incoming BPM, update the graph and Discord presence, and send OSC to the configured output destination (normally VRChat on port `9000`).

LunaHR generates its own original `hr/` avatar parameters in addition to relaying the configured incoming parameters. This allows use with the original LunaHR prefabs as well as avatars configured for HeartOSC. Arbitrary OSC addresses are not forwarded unless explicitly configured as extra relay addresses.

If the sender disconnects or stops providing heart-rate data for 15 seconds, LunaHR clears its live reading and remains listening for the stream to resume.

**Networking and safety:**

- The listen port must be different from every configured OSC output port to prevent feedback loops.
- The default listen address (`0.0.0.0`) accepts IPv4 traffic on all local interfaces. Use `127.0.0.1` for local-only senders, or a specific local interface address if appropriate.
- Set **Allowed sender IP** to your phone's IP address to restrict incoming traffic. If left blank, LunaHR accepts the first valid sender until the sender lock expires.
- If your firewall blocks incoming OSC, allow UDP port `9011` (or your chosen listen port) from your trusted local network. On Windows, allow access on private networks only.
- Do not expose the listener to the internet or port-forward it on your router. OSC over UDP is not authenticated or encrypted.

#### Discord Rich Presence

Enable **Share current heart rate on Discord** in Settings to display your current BPM and active source on your Discord profile while streaming. The official LunaHR Application ID is included by default, so you do not need to create a Discord developer application.

Rich Presence is enabled by default. The first heart-rate reading triggers a presence update; subsequent updates are limited to approximately 15-second intervals. Discord's desktop client must be running with activity sharing enabled. Presence is cleared when the stream stops. You can disable the feature at any time in LunaHR's Settings if you do not want to share your heart rate.

#### System tray and command-line options

LunaHR can continue running in the system tray. Left-click the tray icon to show or hide the window. The icon and tooltip reflect the current streaming status.

| Option | Behavior |
| --- | --- |
| `--connect` | Start the configured source if it is not already active. |
| `--minimized` | Hide the window in the system tray. |
| `--tray` | Alias for `--minimized`. |
| `--show` | Show the application window. |
| `--quit` | Ask the running instance to exit. |

For example, to start LunaHR automatically alongside VR software:

```sh
lunahr --connect --minimized
```

For AppImage users, use `./lunahr.AppImage` instead of `lunahr`. On Windows, run the equivalent command in PowerShell from the executable's directory:

```powershell
.\LunaHR.exe --connect --minimized
```

LunaHR uses single-instance command forwarding: if it is already running, a new invocation sends its commands to the active instance instead of launching a second window. Running without flags shows the existing window. Repeated `--connect` commands do not interrupt an active connection or OSC listener. Visibility flags can be combined, with the last visibility flag taking precedence.

Commands can also be forwarded to an already-running LunaHR instance from a non-graphical environment, such as a systemd user service or SSH session on Linux. Starting a new graphical instance still requires access to a desktop session. On Linux, make sure your automation launcher inherits the graphical session environment when starting LunaHR for the first time.

### Avatar
The needed prefabs are in the Unity packages available on the [Releases page](https://github.com/PetLucy/LunaHR-Linux/releases). Avatar setup is as simple as any other VRCFury asset, and you should be able to drag and drop them onto your avatar.

*Please note that I did not create these prefabs; all credit should go to the original creator ImLunaUwU*

Before importing the unitypackage, please make sure you already have Poiyomi Toon (or Poi Pro) installed.
Alternatively, if you do not want to use Poi, you'd lack the BPM effect unless you set it up yourself.

The PC version now has heartbeat sounds!

*LunaHR/HR Prefab should be dragged onto the avatar root itself.*

When adding to the avatar, the display defaults to be on your left wrist/left lower arm bone. This can be changed by unpacking the prefab and changing armature link settings.

Remember to have the HR prefab floating a little, as it otherwise would most likely clip into your arm. By default, it is set up for the Rexouium and Rex edits, but can be used on any avatars by moving it to an appropriate position.

VRCFury should take care of all setup from this point.

*The HR Prefab can be left on before uploading, as it now uses VRCFury toggles.*

Feel free to customize materials to your liking.

## Development and testing

To run from source, clone this repository and install the Python dependencies in a virtual environment:

```sh
git clone https://github.com/PetLucy/LunaHR-Linux.git
cd LunaHR-Linux
python -m venv .venv
```

Activate the environment using the command for your shell:

- Bash/Zsh: `source .venv/bin/activate`
- Fish: `source .venv/bin/activate.fish`
- Windows PowerShell: `.\.venv\Scripts\Activate.ps1`

Then install the dependencies and launch LunaHR:

```sh
python -m pip install -r requirements.txt
python lunahr.py
```

Run the automated regression tests from the repository root:

```sh
python tests/test_osc_input.py lunahr.py
```

The 11 regression tests cover OSC packet validation, relay filtering, feedback-loop prevention, UDP listener lifecycle, GUI integration, repeated connection requests, and headless single-instance command forwarding. They do not require a physical heart-rate monitor or a running VRChat or Discord client.

GitHub Actions runs the regression tests before packaging the Linux AppImage and Windows executable. Tagged releases and manual workflow runs can produce downloadable build artifacts.

## Credits and license

- [ImLunaUwU](https://github.com/ImLunaUwU) — creator of the original [LunaHR](https://github.com/ImLunaUwU/LunaHR) project and the Unity prefabs distributed with this release.
- [PetLucy](https://github.com/PetLucy) — development and maintenance of this cross-platform fork.
- [HRtoVRChat_OSC by 200Tigersbloxed](https://github.com/200Tigersbloxed/HRtoVRChat_OSC/) — an earlier project that heavily inspired LunaHR. Its OSC parameters and Unity assets are not directly compatible with LunaHR.
- [RED_SIM](https://www.patreon.com/red_sim) — creator of the [Simple Counter Shader](https://www.patreon.com/posts/simple-counter-62864361) used by the PC-only prefab.

See [LICENSE](LICENSE) for the project's license terms.
