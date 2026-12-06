# SOS IP Changer

A small Windows desktop app that gives your internet connection a **new public IP** by rotating the data session of a USB-connected Android phone.

No fake network adapters, no VPN accounts, no proxies. The phone toggles its own mobile data over ADB, the carrier hands out a new address, and the app proves it changed.

![Hotspot tab](docs/hotspot.png)

---

## Why

Many online services bucket usage by **public IP** — free tiers, rate limits, trial windows. If your uplink is a phone, the only clean way to get a different address is to re-establish the carrier session, which is exactly what this does. It also tells you honestly when the IP did **not** change, instead of pretending.

---

## Features

- **One executable.** No installer, no Python, no dependencies — ADB is included.
- **Auto-detects** the phone, its model, Android version and serial — nothing is hardcoded.
- **Probes capabilities** per device and picks the best toggle: `svc data` (mobile data) first, `cmd connectivity airplane-mode` as fallback.
- **Verifies** the change against three independent IP services.
- **Timer** with countdown, `0` = exactly one change.
- **Pauses** when the phone is unplugged instead of failing in a loop.
- **Dark UI**, crisp pre-rendered icons, readable log.
- **Optional second mode**: reconnect a router over UPnP, same timer semantics.

---

## Screenshots

| Router / LAN | Setup help |
|---|---|
| ![Router tab](docs/router-lan.png) | ![Setup popup](docs/router-setup.png) |

---

## Requirements

| | |
|---|---|
| OS | Windows 10 or 11 (x64) |
| Phone | Android 7+ with **USB debugging** enabled |
| Cable | A USB cable that carries data, not charge-only |
| ADB | **Bundled** — Android SDK Platform-Tools ship inside the exe. Nothing to install; an `adb` already on `PATH` is used first |
| Network | The PC should be on the **phone's hotspot** (or USB tethering) so the phone is the uplink |

> ADB is redistributed under the Apache-2.0 license — see [`platform-tools/NOTICE.txt`](platform-tools/NOTICE.txt). On first run it is unpacked to `%LOCALAPPDATA%\SOS IP\platform-tools`.

The app needs **no administrator rights**.

---

## Quick start

1. On the phone: **Settings → About phone → tap Build number 7×**, then **Developer options → USB debugging**.
2. Plug the phone in and tap **Allow** on the USB debugging prompt.
3. Turn on the phone's hotspot and connect the PC to it.
4. Run `SOS IP Changer.exe` — grab it from [**Releases**](../../releases/latest) if you don't have the repo cloned.
5. Press **Change IP now** for a single rotation, or set an interval and press **Start**.

A successful run looks like this:

```
[16:57:04] IP before: 152.56.2.243
[16:57:04] Data off via data. Waiting 5s...
[16:57:09] Data on. Waiting for the network...
[16:57:16] IP changed: 152.56.2.243 -> 152.56.1.54
```

> Windows SmartScreen may warn about an unsigned executable. That is expected for a self-built tool — **More info → Run anyway**.

---

## How it works

```
        ┌────────────┐   USB / ADB    ┌──────────────┐
        │  Windows   │◄──────────────►│   Android    │
        │    app     │   svc data     │    phone     │
        └─────┬──────┘   off / on     └──────┬───────┘
              │                              │ mobile data
              │  https://api.ipify.org       │
              ▼                              ▼
        ┌──────────────────────────────────────────┐
        │              carrier / internet          │
        └──────────────────────────────────────────┘
```

1. Read the current public IP.
2. Toggle the phone's data session (mobile data, or airplane mode).
3. Wait for the uplink to come back.
4. Read the new public IP and compare.
5. Report **Done** or **Finished – IP unchanged**, then repeat on the timer.

The toggle method is chosen per device at startup, so it works on any Android that supports USB debugging rather than one specific model.

---

## Timer semantics

| Interval | Behaviour |
|---|---|
| `0` | One change, then stop |
| `> 0` | Repeat every N minutes until **Stop** |

After 3 consecutive failures the loop pauses (never spins). It resumes by itself once the phone is plugged back in.

---

## Router / LAN (experimental)

The second tab can drop a router's WAN session over **UPnP** — no login required — and it detects the gateway automatically.

What it does today:

- Finds the router through SSDP and reads its WAN IP (`GetExternalIPAddress`).
- Attempts a redial (`ForceTermination`).
- Waits for the line to come back and checks whether the IP actually changed.
- Says **"answers, but exposes no reconnect"** when the firmware doesn't implement it, rather than silently failing.

**Honest expectations:** `ForceTermination` is an *optional* UPnP action, so most ISP-locked ONTs refuse it. Airtel's ONT line also often sits behind CGNAT, where the public IP is shared and will never rotate. If the tab cannot help on your line, use the Hotspot (USB) tab — that path rotates the actual egress.

Providers other than Airtel are shown as "soon" and are not clickable.

---

## Configuration and privacy

- Settings live in `%APPDATA%\SOS IP\config.json`.
- The router password is encrypted with **Windows DPAPI** (per-user), never written in plaintext.
- Nothing is uploaded anywhere; the app only fetches its own public IP.
- No telemetry, no analytics, no accounts.

Delete that config file to reset the app.

---

## Build from source

```powershell
pip install pyinstaller pillow
pyinstaller --noconfirm --onefile --noconsole `
  --icon "assets\icon.ico" `
  --add-data "assets;assets" `
  --add-data "platform-tools;platform-tools" `
  --name "SOS IP Changer" sos_ip_changer.py
```

The result is `dist\SOS IP Changer.exe`. Source runs directly too:

```powershell
python sos_ip_changer.py
```

`assets\` and `platform-tools\` must ship next to the script - the UI icons are loaded from it at runtime, and ADB is unpacked on first run. Both are baked into the exe by `--add-data`.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| "Phone connected but unauthorized" | Unlock the phone and accept the USB debugging prompt |
| "No phone found" | Charge-only cable, USB debugging off, or the cable is in a charge-only port |
| ADB behaves oddly after an update | Delete `%LOCALAPPDATA%\SOS IP\platform-tools` — it is re-extracted on the next run |
| IP unchanged every time | Carrier is using CGNAT, or the phone is bridging another network — see below |
| Hotspot disappears | The app re-enables data and waits up to 90 s; if it stays off, toggle the hotspot by hand |
| Router tab: "Can't reach 192.168.x.x" | The PC is not on the router's network |
| Router tab: "exposes no reconnect" | The ONT's firmware lacks `ForceTermination`; use the phone |

**Bridged topology**: if the phone is connected to Wi-Fi *and* sharing that Wi-Fi as a hotspot, its mobile data is off — rotating it cannot change the public IP. The PC's egress is the router's WAN.

---

## Limitations

- Rotating an IP does not grant more of anything you are not entitled to. Use it within the terms of the services you talk to.
- Some carriers hand back the same address after a redial (sticky lease). The app reports this instead of hiding it.
- The exe is unsigned, so SmartScreen will ask once.
- The router mode is a best-effort UPnP implementation, not a universal router API — there is no such thing.

---

## License

GNU General Public License v3.0 — see [LICENSE](LICENSE).
