"""SOS IP Changer - rotate the public IP of a USB-connected Android phone.

The phone is the uplink. Toggling its mobile data (or airplane mode) over ADB
re-establishes the carrier session, which usually hands out a new public IP.
The app then verifies the change and can repeat on a timer.
"""

import base64
import ctypes
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from tkinter import messagebox, ttk

APP = "SOS IP Changer"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
IP_URLS = ("https://api.ipify.org", "https://icanhazip.com", "https://ifconfig.me/ip")

# palette: dark OLED, navy + blue accent + green success
C = {
    "bg": "#0b0f14",
    "panel": "#121821",
    "panel2": "#0e141c",
    "border": "#232d3d",
    "text": "#e6edf7",
    "muted": "#8b98ab",
    "accent": "#3b82f6",
    "accent2": "#2563eb",
    "success": "#10b981",
    "danger": "#ef4444",
    "warn": "#f59e0b",
}

FONT = "Segoe UI"
FONT_B = "Segoe UI Semibold"


# ---------------------------------------------------------------- process helpers

def run(args, timeout=30):
    try:
        return subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW
        )
    except Exception as exc:
        return subprocess.CompletedProcess(args, 1, "", str(exc))


def resource_path(rel):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


# ---------------------------------------------------------------- adb

def bundled_adb():
    """Unpack the shipped platform-tools once: PyInstaller deletes its temp
    folder on exit, which would leave a running adb server pointing at nothing."""
    src = resource_path(os.path.join("platform-tools", "adb.exe"))
    if not os.path.exists(src):
        return None
    dest = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "SOS IP", "platform-tools")
    exe = os.path.join(dest, "adb.exe")
    try:
        if not os.path.exists(exe) or os.path.getsize(exe) != os.path.getsize(src):
            os.makedirs(dest, exist_ok=True)
            for name in ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll"):
                shutil.copy2(resource_path(os.path.join("platform-tools", name)), os.path.join(dest, name))
        return exe
    except OSError:
        return src


def adb_path():
    found = shutil.which("adb")
    if found:
        return found
    candidates = [
        bundled_adb(),
        os.path.join(os.path.dirname(sys.executable), "platform-tools", "adb.exe"),
        r"C:\Android\platform-tools\adb.exe",
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk", "platform-tools", "adb.exe"),
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def adb(args, timeout=20):
    exe = adb_path()
    if not exe:
        return subprocess.CompletedProcess(args, 127, "", "adb not found")
    return run([exe] + args, timeout)


def adb_shell(serial, *args, timeout=20):
    return adb(["-s", serial, "shell", *args], timeout)


def adb_devices():
    out = adb(["devices", "-l"]).stdout
    devices = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ("device", "unauthorized", "offline"):
            model = ""
            for part in parts[2:]:
                if part.startswith("model:"):
                    model = part[6:].replace("_", " ")
            devices.append({"serial": parts[0], "state": parts[1], "model": model})
    return devices


def device_info(serial):
    def get(prop):
        return adb_shell(serial, "getprop", prop).stdout.strip()

    return {
        "model": get("ro.product.model"),
        "android": get("ro.build.version.release"),
        "sdk": get("ro.build.version.sdk"),
    }


def denied(text):
    t = (text or "").lower()
    return "permission denied" in t or "not allowed" in t or "error:" in t or "unknown command" in t


def probe_methods(serial):
    """Which toggle command does this phone accept? Usage output means available."""
    first = adb_shell(serial, "svc", "data")
    out = (first.stdout or "") + (first.stderr or "")
    data_ok = "usage" in out.lower() or "control mobile data" in out.lower()
    second = adb_shell(serial, "cmd", "connectivity", "airplane-mode")
    out2 = (second.stdout or "") + (second.stderr or "")
    air_ok = "usage" in out2.lower() or "enabled" in out2.lower() or "disabled" in out2.lower()
    return data_ok, air_ok


def toggle_off(serial, method):
    if method in ("auto", "data"):
        result = adb_shell(serial, "svc", "data", "disable")
        if result.returncode == 0 and not denied((result.stdout or "") + (result.stderr or "")):
            return "data"
    if method in ("auto", "airplane"):
        result = adb_shell(serial, "cmd", "connectivity", "airplane-mode", "enable")
        if result.returncode == 0 and not denied((result.stdout or "") + (result.stderr or "")):
            return "airplane"
    return None


def toggle_on(serial, method):
    if method == "data":
        result = adb_shell(serial, "svc", "data", "enable")
    else:
        result = adb_shell(serial, "cmd", "connectivity", "airplane-mode", "disable")
    return result.returncode == 0 and not denied((result.stdout or "") + (result.stderr or ""))


# ---------------------------------------------------------------- network

def public_ip(timeout=8):
    for url in IP_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ip = resp.read().decode("utf-8", "ignore").strip()
            if re.fullmatch(r"[0-9a-fA-F:.]{3,45}", ip):
                return ip
        except Exception:
            continue
    return None


def connected_ssid():
    out = run(["netsh", "wlan", "show", "interfaces"]).stdout
    m = re.search(r"^\s*SSID\s*:\s*(.+)$", out, re.M)
    return m.group(1).strip() if m else None


def default_route():
    ps = (
        "$r = Get-NetRoute -DestinationPrefix '0.0.0.0/0' | Sort-Object RouteMetric "
        "| Select-Object -First 1; if ($r) { $r.InterfaceAlias; $r.NextHop }"
    )
    lines = [ln.strip() for ln in run(["powershell", "-NoProfile", "-Command", ps]).stdout.splitlines() if ln.strip()]
    lines += [None, None]
    return lines[0], lines[1]


def default_adapter():
    return default_route()[0]


def default_gateway():
    return default_route()[1]


# ---------------------------------------------------------------- config (DPAPI)
# The router password is stored encrypted with the Windows user account, never
# as plaintext in the config file.

CONFIG_PATH = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "SOS IP", "config.json")


class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _dpapi(data, encrypt):
    if not data or os.name != "nt":
        return data
    src, _keep = _blob(data)
    out = _BLOB()
    fn = ctypes.windll.crypt32.CryptProtectData if encrypt else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        return b""
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def save_secret(text):
    try:
        return base64.b64encode(_dpapi((text or "").encode("utf-8"), True)).decode() if text else ""
    except Exception:
        return ""


def load_secret(blob):
    if not blob:
        return ""
    try:
        return _dpapi(base64.b64decode(blob), False).decode("utf-8")
    except Exception:
        return ""


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {}


def save_config(data):
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except Exception:
        pass


# ---------------------------------------------------------------- router probe

def normalize_url(url):
    url = (url or "").strip()
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        url = "http://" + url
    return url.rstrip("/")


def http_page(url, timeout=5):
    """Return (title, body) or (None, None) when the router does not answer."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(300000).decode("utf-8", "ignore")
    except Exception:
        return None, None
    match = re.search(r"<title[^>]*>(.*?)</title>", body, re.I | re.S)
    return (match.group(1).strip() if match else ""), body


def ssdp_locations(timeout=2.5):
    message = (
        "M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\nMX: 2\r\n'
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n"
    )
    found = set()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.6)
    try:
        sock.sendto(message.encode(), ("239.255.255.250", 1900))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data, _addr = sock.recvfrom(65507)
            except socket.timeout:
                continue
            for line in data.decode("utf-8", "ignore").splitlines():
                if line.lower().startswith("location:"):
                    found.add(line.split(":", 1)[1].strip())
    except OSError:
        pass
    finally:
        sock.close()
    return found


def upnp_wan_services(location, timeout=4):
    base = urllib.parse.urljoin(location, "/")
    with urllib.request.urlopen(location, timeout=timeout) as resp:
        xml = resp.read()
    services = []
    for node in ET.fromstring(xml).iter():
        if node.tag.split("}")[-1] != "service":
            continue
        service_type = control = None
        for child in node:
            tag = child.tag.split("}")[-1]
            if tag == "serviceType":
                service_type = (child.text or "").strip()
            elif tag == "controlURL":
                control = (child.text or "").strip()
        if service_type and control and ("WANIPConnection" in service_type or "WANPPPConnection" in service_type):
            services.append((service_type, urllib.parse.urljoin(base, control)))
    return services


def soap_call(control, service, action, body=""):
    envelope = (
        '<?xml version="1.0"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        f'<s:Body><u:{action} xmlns:u="{service}">{body}</u:{action}></s:Body></s:Envelope>'
    )
    req = urllib.request.Request(
        control,
        data=envelope.encode(),
        headers={"Content-Type": 'text/xml; charset="utf-8"', "SOAPAction": f'"{service}#{action}"'},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.read().decode("utf-8", "ignore")


def upnp_info():
    """Locate the router's WAN control service and read its external IP."""
    info = {"service": None, "control": None, "wan_ip": None}
    for location in ssdp_locations():
        try:
            services = upnp_wan_services(location)
        except Exception:
            continue
        for service, control in services:
            try:
                xml = soap_call(control, service, "GetExternalIPAddress")
            except Exception:
                continue
            match = re.search(r"<NewExternalIPAddress>([^<]+)</NewExternalIPAddress>", xml)
            info.update(service=service, control=control, wan_ip=(match.group(1).strip() if match else None))
            return info
    return info


KNOWN_ROUTERS = (
    ("h660", "DZS H660GM-A"),
    ("dzs", "DZS ONT"),
    ("hg8145", "Huawei HG8145"),
    ("g-140w", "Nokia G-140W"),
    ("i-240w", "Alcatel I-240W"),
    ("f670", "ZTE F670"),
    ("sercomm", "Sercomm"),
)


def router_probe(url):
    """Fingerprint the router and find out whether it exposes a reconnect."""
    info = {
        "url": "", "reachable": False, "title": "", "model": "",
        "wan_ip": None, "service": None, "control": None, "error": None,
    }
    url = normalize_url(url)
    if not url:
        info["error"] = "No router address. Put it in the Router field."
        return info
    info["url"] = url

    title, body = http_page(url)
    if title is None:
        host = url.split("://", 1)[-1]
        info["error"] = f"Can't reach {host}. Is this PC on the router's network?"
        return info

    info["reachable"] = True
    info["title"] = title or ""
    haystack = (title + " " + (body or "")[:4000]).lower()
    for needle, name in KNOWN_ROUTERS:
        if needle in haystack:
            info["model"] = name
            break

    upnp = upnp_info()
    info["service"], info["control"], info["wan_ip"] = upnp["service"], upnp["control"], upnp["wan_ip"]
    return info


def upnp_redial(info):
    """Ask the router to drop its WAN session. Raises when the router refuses."""
    soap_call(info["control"], info["service"], "ForceTermination")



# ---------------------------------------------------------------- icons
# Pre-rendered anti-aliased PNGs: Tk's canvas has no anti-aliasing, so drawing
# these shapes at runtime looks jagged. Generated once by make_icons.py.

_ICONS = {}


def icon(name):
    if name not in _ICONS:
        try:
            _ICONS[name] = tk.PhotoImage(file=resource_path(os.path.join("assets", name + ".png")))
        except Exception:
            _ICONS[name] = None
    return _ICONS[name]


# ---------------------------------------------------------------- theme

def apply_theme(root):
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    style.configure(
        ".",
        background=C["bg"],
        foreground=C["text"],
        fieldbackground=C["panel2"],
        bordercolor=C["border"],
        darkcolor=C["panel"],
        lightcolor=C["panel"],
        troughcolor=C["panel2"],
        focuscolor=C["accent"],
        font=(FONT, 10),
    )
    style.configure("TFrame", background=C["bg"])
    style.configure("TLabel", background=C["bg"], foreground=C["text"])
    style.configure("Muted.TLabel", background=C["bg"], foreground=C["muted"])
    style.configure("TButton", background=C["panel2"], foreground=C["text"], borderwidth=1, relief="flat", padding=(12, 6))
    style.map(
        "TButton",
        background=[("active", C["border"]), ("pressed", C["accent2"]), ("disabled", C["panel"])],
        foreground=[("disabled", C["muted"])],
    )
    style.configure("Accent.TButton", background=C["accent"], foreground="#ffffff", bordercolor=C["accent"])
    style.map("Accent.TButton", background=[("active", C["accent2"]), ("disabled", C["border"])])
    style.configure("Danger.TButton", background=C["danger"], foreground="#ffffff", bordercolor=C["danger"])
    style.map("Danger.TButton", background=[("active", "#dc2626")])
    style.configure("Card.TRadiobutton", background=C["panel"], foreground=C["text"])
    style.map("Card.TRadiobutton", background=[("active", C["panel"])])
    style.configure("Card.TCheckbutton", background=C["panel"], foreground=C["text"])
    style.map("Card.TCheckbutton", background=[("active", C["panel"])])
    style.configure("TEntry", fieldbackground=C["panel2"], foreground=C["text"], insertcolor=C["text"], bordercolor=C["border"], padding=6)
    style.configure("TCombobox", fieldbackground=C["panel2"], background=C["panel2"], foreground=C["text"], arrowcolor=C["muted"], bordercolor=C["border"])
    style.map("TCombobox", fieldbackground=[("readonly", C["panel2"])], foreground=[("readonly", C["text"])])
    style.configure("TLabelframe", background=C["bg"], bordercolor=C["border"])
    style.configure("TLabelframe.Label", background=C["bg"], foreground=C["muted"])
    style.configure(
        "Vertical.TScrollbar",
        background=C["border"],
        troughcolor=C["panel2"],
        bordercolor=C["panel2"],
        arrowcolor=C["muted"],
        gripcount=0,
        width=10,
    )
    style.map("Vertical.TScrollbar", background=[("active", C["muted"])])
    # arrowless scrollbar: the clam arrows are aliased and look chunky
    style.layout(
        "Vertical.TScrollbar",
        [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
            ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})
        ]})],
    )

    root.option_add("*TCombobox*Listbox.background", C["panel2"])
    root.option_add("*TCombobox*Listbox.foreground", C["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", C["accent"])
    root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")


# ---------------------------------------------------------------- widgets

class IconButton(tk.Frame):
    def __init__(self, parent, text, image, command, bg=None, fg=None, hover=None):
        bg = bg or C["panel2"]
        fg = fg or C["text"]
        hover = hover or C["border"]
        super().__init__(parent, bg=bg, highlightbackground=C["border"], highlightthickness=1, cursor="hand2")
        self._bg = bg
        self.image = tk.Label(self, image=icon(image), bg=bg, bd=0)
        self.image.pack(side="left", padx=(8, 4) if text else 8, pady=4)
        self.label = tk.Label(self, text=text, bg=bg, fg=fg, font=(FONT, 9))
        if text:
            self.label.pack(side="left", padx=(0, 8))
        for widget in (self, self.image, self.label):
            widget.bind("<Button-1>", lambda _e: command())
            widget.bind("<Enter>", lambda _e: self._paint(hover))
            widget.bind("<Leave>", lambda _e: self._paint(self._bg))

    def _paint(self, color):
        self.configure(bg=color)
        self.image.configure(bg=color)
        self.label.configure(bg=color)


class Segmented(tk.Frame):
    """Crisp replacement for ttk radiobuttons, whose indicator glyphs are aliased."""

    def __init__(self, parent, options, variable):
        super().__init__(parent, bg=C["panel2"], highlightbackground=C["border"], highlightthickness=1)
        self.variable = variable
        self.items = {}
        for option in options:
            value, text = option[0], option[1]
            enabled = option[2] if len(option) > 2 else True
            lbl = tk.Label(
                self, text=text, font=(FONT, 9), padx=10, pady=3,
                cursor="hand2" if enabled else "arrow",
            )
            lbl.pack(side="left", padx=1, pady=1)
            if enabled:
                lbl.bind("<Button-1>", lambda _e, v=value: self.variable.set(v))
            self.items[value] = (lbl, enabled)
        variable.trace_add("write", lambda *_: self._paint())
        self._paint()

    def _paint(self):
        current = self.variable.get()
        for value, (lbl, enabled) in self.items.items():
            if not enabled:
                lbl.configure(bg=C["panel2"], fg=C["border"])
            elif value == current:
                lbl.configure(bg=C["accent"], fg="#ffffff")
            else:
                lbl.configure(bg=C["panel2"], fg=C["muted"])


def center_on(parent, dialog, width, height):
    parent.update_idletasks()
    x = parent.winfo_rootx() + (parent.winfo_width() - width) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - height) // 2
    dialog.geometry(f"{width}x{height}+{max(x, 0)}+{max(y, 0)}")


def dialog(parent, title, width, height):
    dlg = tk.Toplevel(parent)
    dlg.title(title)
    dlg.configure(bg=C["bg"])
    center_on(parent, dlg, width, height)
    dlg.transient(parent)
    dlg.grab_set()
    try:
        dlg.iconbitmap(resource_path(os.path.join("assets", "icon.ico")))
    except Exception:
        pass
    return dlg


def card(parent, title):
    outer = tk.Frame(parent, bg=C["panel"], highlightbackground=C["border"], highlightthickness=1)
    tk.Label(
        outer, text=title.upper(), bg=C["panel"], fg=C["muted"], font=(FONT_B, 8)
    ).pack(anchor="w", padx=14, pady=(9, 2))
    body = tk.Frame(outer, bg=C["panel"])
    body.pack(fill="both", expand=True, padx=14, pady=(0, 10))
    return outer, body


def label(parent, text="", fg=None, font=None, bg=None):
    return tk.Label(parent, text=text, bg=bg or C["panel"], fg=fg or C["text"], font=font or (FONT, 10), anchor="w")


# ---------------------------------------------------------------- app

class App:
    def __init__(self, root):
        self.root = root
        self.logs = queue.Queue()
        self.device = None
        self.running = False
        self.busy = False
        self.paused = False
        self.oneshot = False
        self.remaining = 0
        self.minutes = 0
        self.fail_streak = 0
        self.section = "hotspot"
        self.method = tk.StringVar(value="auto")
        self.interval = tk.StringVar(value="10")

        cfg = load_config()
        self.target = "phone"
        self.router_info = None
        self.router_confirmed = False
        self.router_interval = tk.StringVar(value=str(cfg.get("router_interval") or "10"))
        self.router_url = tk.StringVar(value=cfg.get("router_url") or "")
        self.router_user = tk.StringVar(value=cfg.get("router_user") or "admin")
        self.router_pass = tk.StringVar(value=load_secret(cfg.get("router_pass") or ""))
        self.router_gateway = cfg.get("router_gateway") or ""

        root.title(APP)
        root.geometry("740x720")
        root.minsize(680, 650)
        root.configure(bg=C["bg"])
        apply_theme(root)
        try:
            root.iconbitmap(resource_path(os.path.join("assets", "icon.ico")))
        except Exception:
            pass

        self._build()
        self.log("Ready.")
        self.rescan()
        self.refresh_network()
        root.after(200, self._drain)

    # ------------------------------------------------------------ layout

    def _build(self):
        header = tk.Frame(self.root, bg=C["bg"])
        header.pack(fill="x", padx=18, pady=(16, 6))

        logo = tk.Label(header, image=icon("refresh_accent_28"), bg=C["bg"], bd=0)
        logo.pack(side="left")
        tk.Label(header, text=APP, bg=C["bg"], fg=C["text"], font=(FONT_B, 15)).pack(side="left", padx=(10, 0))

        pill = tk.Frame(header, bg=C["panel"], highlightbackground=C["border"], highlightthickness=1)
        pill.pack(side="right")
        tk.Label(pill, text="PUBLIC IP", bg=C["panel"], fg=C["muted"], font=(FONT_B, 7)).pack(side="left", padx=(10, 6), pady=5)
        self.ip_value = tk.Label(pill, text="checking...", bg=C["panel"], fg=C["text"], font=(FONT_B, 10))
        self.ip_value.pack(side="left", padx=(0, 4))
        refresh = IconButton(pill, "", "refresh_muted_16", self.refresh_network, bg=C["panel"])
        refresh.pack(side="left", padx=(0, 6), pady=4)

        nav = tk.Frame(self.root, bg=C["bg"])
        nav.pack(fill="x", padx=18, pady=(2, 8))
        self.tabs = {}
        for key, text in (("hotspot", "Hotspot (USB)"), ("router", "Router / LAN")):
            self.tabs[key] = self._make_tab(nav, key, text)

        self.content = tk.Frame(self.root, bg=C["bg"])

        footer = tk.Frame(self.root, bg=C["bg"])
        footer.pack(side="bottom", fill="x", padx=18, pady=(0, 10))
        self.footer_status = tk.Label(footer, text="Ready", bg=C["bg"], fg=C["muted"], font=(FONT, 9))
        self.footer_status.pack(side="left")
        tk.Label(footer, text="v2", bg=C["bg"], fg=C["muted"], font=(FONT, 9)).pack(side="right")

        # one log shared by both sections, always visible
        self._build_log()

        self.content.pack(fill="both", expand=True, padx=18, pady=(0, 6))

        self.hotspot = tk.Frame(self.content, bg=C["bg"])
        self.router = tk.Frame(self.content, bg=C["bg"])
        self._build_hotspot(self.hotspot)
        self._build_router(self.router)
        self.show_section("hotspot")

    def _make_tab(self, parent, key, text):
        frame = tk.Frame(parent, bg=C["bg"], cursor="hand2")
        frame.pack(side="left", padx=(0, 18))
        lbl = tk.Label(frame, text=text, bg=C["bg"], fg=C["muted"], font=(FONT_B, 10), pady=6)
        lbl.pack()
        line = tk.Frame(frame, bg=C["bg"], height=2)
        line.pack(fill="x")
        for widget in (frame, lbl):
            widget.bind("<Button-1>", lambda _e, k=key: self.show_section(k))
        return {"frame": frame, "label": lbl, "line": line}

    def show_section(self, key):
        self.section = key
        for name, tab in self.tabs.items():
            active = name == key
            tab["label"].configure(fg=C["text"] if active else C["muted"])
            tab["line"].configure(bg=C["accent"] if active else C["bg"])
        self.hotspot.pack_forget()
        self.router.pack_forget()
        (self.hotspot if key == "hotspot" else self.router).pack(fill="both", expand=True)

    def _build_hotspot(self, parent):
        device_card, body = card(parent, "Device")
        device_card.pack(fill="x", pady=(0, 10))

        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x")
        self.dot = tk.Label(row, image=icon("dot_idle_10"), bg=C["panel"], bd=0)
        self.dot.pack(side="left", padx=(0, 8))
        self.device_status = tk.Label(row, text="Not connected", bg=C["panel"], fg=C["muted"], font=(FONT_B, 10))
        self.device_status.pack(side="left")
        IconButton(row, "Setup", "usb_text_16", self.open_setup).pack(side="right", padx=(6, 0))
        ttk.Button(row, text="Change device", command=self.change_device).pack(side="right", padx=(6, 0))
        ttk.Button(row, text="Re-scan", command=self.rescan).pack(side="right")

        self.device_detail = label(body, "Connect the phone by USB and enable USB debugging.", fg=C["muted"], font=(FONT, 9))
        self.device_detail.pack(fill="x", pady=(6, 0))
        self.device_method = label(body, "", fg=C["muted"], font=(FONT, 9))
        self.device_method.pack(fill="x", pady=(2, 0))

        rotation_card, body = card(parent, "Rotation")
        rotation_card.pack(fill="x", pady=(0, 10))

        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(0, 6))
        tk.Label(row, text="Method", bg=C["panel"], fg=C["muted"], font=(FONT, 9)).pack(side="left", padx=(0, 12))
        Segmented(
            row,
            (("auto", "Auto"), ("data", "Mobile data"), ("airplane", "Airplane mode")),
            self.method,
        ).pack(side="left")

        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(0, 8))
        tk.Label(row, text="Every", bg=C["panel"], fg=C["muted"], font=(FONT, 9)).pack(side="left")
        ttk.Entry(row, textvariable=self.interval, width=6).pack(side="left", padx=6)
        tk.Label(row, text="minutes  (0 = once)", bg=C["panel"], fg=C["muted"], font=(FONT, 9)).pack(side="left")
        self.countdown = tk.Label(row, text="—", bg=C["panel"], fg=C["text"], font=(FONT_B, 10))
        self.countdown.pack(side="right")

        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x")
        self.start_btn = ttk.Button(row, text="Start", style="Accent.TButton", command=self.start)
        self.start_btn.pack(side="left")
        ttk.Button(row, text="Change IP now", command=self.change_now).pack(side="left", padx=8)
        self.state_label = tk.Label(row, text="Idle", bg=C["panel"], fg=C["muted"], font=(FONT, 9))
        self.state_label.pack(side="right")

        network_card, body = card(parent, "Network")
        network_card.pack(fill="x", pady=(0, 10))
        grid = tk.Frame(body, bg=C["panel"])
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        grid.columnconfigure(3, weight=1)
        self.net = {}
        for i, (key, text) in enumerate((("ip", "Public IP"), ("adapter", "Adapter"), ("ssid", "Wi-Fi"), ("gateway", "Gateway"))):
            r, col = divmod(i, 2)
            tk.Label(grid, text=text, bg=C["panel"], fg=C["muted"], font=(FONT, 9)).grid(row=r, column=col * 2, sticky="w", pady=2)
            value = tk.Label(grid, text="—", bg=C["panel"], fg=C["text"], font=(FONT, 10))
            value.grid(row=r, column=col * 2 + 1, sticky="w", padx=(8, 24), pady=2)
            self.net[key] = value

    def _build_log(self):
        card_frame, body = card(self.root, "Log")
        card_frame.pack(side="bottom", fill="x", padx=18, pady=(0, 8))
        wrap = tk.Frame(body, bg=C["panel2"], highlightbackground=C["border"], highlightthickness=1)
        wrap.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            wrap, height=4, bg=C["panel2"], fg=C["text"], insertbackground=C["text"],
            relief="flat", wrap="word", font=("Consolas", 9), padx=8, pady=6, borderwidth=0,
        )
        scroll = ttk.Scrollbar(wrap, orient="vertical", command=self.log_text.yview)
        self.log_scroll = scroll
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.configure(state="disabled")

        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(6, 0))
        ttk.Button(row, text="Clear", command=self.clear_log).pack(side="right")

    def _build_router(self, parent):
        router_card, body = card(parent, "Router")
        router_card.pack(fill="x", pady=(0, 10))

        head = tk.Frame(body, bg=C["panel"])
        head.pack(fill="x", pady=(0, 6))
        self.provider = tk.StringVar(value="airtel")
        Segmented(
            head,
            (("airtel", "Airtel"), ("jio", "Jio · soon", False),
             ("bsnl", "BSNL · soon", False), ("other", "Other · soon", False)),
            self.provider,
        ).pack(side="left")
        IconButton(head, "Setup", "router_text_16", self.open_router_setup).pack(side="right")

        form = tk.Frame(body, bg=C["panel"])
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)
        for i, (text, var, show) in enumerate((
            ("Router", self.router_url, ""),
            ("Username", self.router_user, ""),
            ("Password", self.router_pass, "•"),
        )):
            tk.Label(form, text=text, bg=C["panel"], fg=C["muted"], font=(FONT, 9)).grid(row=i, column=0, sticky="w", pady=3)
            ttk.Entry(form, textvariable=var, show=show).grid(row=i, column=1, sticky="ew", padx=(10, 0), pady=3)

        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(8, 0))
        ttk.Button(row, text="Test connection", command=self.test_router).pack(side="left")
        self.router_state = tk.Label(row, text="Not tested", bg=C["panel"], fg=C["muted"], font=(FONT, 9))
        self.router_state.pack(side="left", padx=10)

        self.router_detail = label(
            body, "Login is optional - Test connection tries UPnP first.", fg=C["muted"], font=(FONT, 9)
        )
        self.router_detail.pack(fill="x", pady=(4, 0))

        rotation_card, body = card(parent, "Rotation")
        rotation_card.pack(fill="x", pady=(0, 10))

        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(0, 8))
        tk.Label(row, text="Every", bg=C["panel"], fg=C["muted"], font=(FONT, 9)).pack(side="left")
        ttk.Entry(row, textvariable=self.router_interval, width=6).pack(side="left", padx=6)
        tk.Label(row, text="minutes  (0 = once)", bg=C["panel"], fg=C["muted"], font=(FONT, 9)).pack(side="left")
        self.router_countdown = tk.Label(row, text="—", bg=C["panel"], fg=C["text"], font=(FONT_B, 10))
        self.router_countdown.pack(side="right")

        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x")
        self.router_start_btn = ttk.Button(row, text="Start", style="Accent.TButton", command=self.start_router)
        self.router_start_btn.pack(side="left")
        ttk.Button(row, text="Change IP now", command=self.change_now_router).pack(side="left", padx=8)
        self.router_status_label = tk.Label(row, text="Idle", bg=C["panel"], fg=C["muted"], font=(FONT, 9))
        self.router_status_label.pack(side="right")

    # ------------------------------------------------------------ logging

    def log(self, message):
        self.logs.put(time.strftime("[%H:%M:%S] ") + message)

    def _drain(self):
        while not self.logs.empty():
            message = self.logs.get()
            self.log_text.configure(state="normal")
            self.log_text.insert("end", message + "\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
            self._sync_scroll()
        self.root.after(200, self._drain)

    def _sync_scroll(self):
        needed = self.log_text.yview()[1] < 1.0
        if needed and not self.log_scroll.winfo_ismapped():
            self.log_scroll.pack(side="right", fill="y")
        elif not needed and self.log_scroll.winfo_ismapped():
            self.log_scroll.pack_forget()

    def clear_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._sync_scroll()

    def status(self, text, color=None):
        target = self.router_status_label if self.target == "router" else self.state_label
        target.configure(text=text, fg=color or C["muted"])
        self.footer_status.configure(text=text)

    # ------------------------------------------------------------ device

    def rescan(self):
        self.device_status.configure(text="Scanning...", fg=C["muted"])
        self._paint_dot(C["muted"])
        threading.Thread(target=self._rescan_worker, daemon=True).start()

    def _rescan_worker(self):
        devices = adb_devices()
        info = None
        authorized = [d for d in devices if d["state"] == "device"]
        if authorized:
            chosen = authorized[0]
            if self.device:
                chosen = next((d for d in authorized if d["serial"] == self.device["serial"]), chosen)
            info = {**chosen, **device_info(chosen["serial"])}
            data_ok, air_ok = probe_methods(chosen["serial"])
            info["data_ok"] = data_ok
            info["air_ok"] = air_ok
        self.root.after(0, lambda: self._apply_scan(devices, info))

    def _apply_scan(self, devices, info):
        if info:
            self.device = info
            self.device_status.configure(text=f"Connected · {info['model'] or 'Android'}", fg=C["success"])
            self._paint_dot(C["success"])
            self.device_detail.configure(
                text=f"Android {info['android'] or '?'}  ·  serial {info['serial']}",
                fg=C["muted"],
            )
            self.device_method.configure(text=self._method_text(info), fg=C["muted"])
        elif any(d["state"] == "unauthorized" for d in devices):
            self.device = None
            self.device_status.configure(text="Unauthorized", fg=C["warn"])
            self._paint_dot(C["warn"])
            self.device_detail.configure(text="Unlock the phone and tap 'Allow' on the USB debugging prompt.", fg=C["warn"])
            self.device_method.configure(text="")
        else:
            self.device = None
            self.device_status.configure(text="Not connected", fg=C["muted"])
            self._paint_dot(C["muted"])
            self.device_detail.configure(text="Connect the phone by USB and enable USB debugging.", fg=C["muted"])
            self.device_method.configure(text="")

    def _method_text(self, info):
        if info.get("data_ok"):
            return "Toggle method: mobile data (svc data)"
        if info.get("air_ok"):
            return "Toggle method: airplane mode (fallback)"
        return "No toggle method available on this phone."

    def _paint_dot(self, color):
        name = "dot_ok_10" if color == C["success"] else "dot_warn_10" if color == C["warn"] else "dot_idle_10"
        self.dot.configure(image=icon(name))

    def change_device(self):
        devices = [d for d in adb_devices() if d["state"] == "device"]
        if len(devices) <= 1:
            self.log("Only one phone connected." if devices else "No phone connected.")
            return
        serial = self.choose_device(devices)
        if serial:
            chosen = next(d for d in devices if d["serial"] == serial)
            info = {**chosen, **device_info(serial)}
            data_ok, air_ok = probe_methods(serial)
            info["data_ok"] = data_ok
            info["air_ok"] = air_ok
            self.device = info
            self._apply_scan(devices, info)

    def choose_device(self, devices):
        dlg = dialog(self.root, "Choose device", 460, 300)
        dlg.resizable(False, False)

        tk.Label(dlg, text="Multiple phones detected", bg=C["bg"], fg=C["text"], font=(FONT_B, 13)).pack(anchor="w", padx=18, pady=(18, 2))
        tk.Label(dlg, text="Pick the phone that is providing the hotspot.", bg=C["bg"], fg=C["muted"], font=(FONT, 9)).pack(anchor="w", padx=18)

        var = tk.StringVar(value=devices[0]["serial"])
        box = tk.Frame(dlg, bg=C["panel"], highlightbackground=C["border"], highlightthickness=1)
        box.pack(fill="both", expand=True, padx=18, pady=12)
        rows = {}

        def paint():
            for serial, lbl in rows.items():
                on = serial == var.get()
                lbl.configure(bg=C["accent"] if on else C["panel"], fg="#ffffff" if on else C["text"])

        for dev in devices:
            lbl = tk.Label(
                box, text=f"{dev['model'] or 'Android'}   ·   {dev['serial']}", bg=C["panel"],
                fg=C["text"], anchor="w", padx=10, pady=6, font=(FONT, 9), cursor="hand2",
            )
            lbl.pack(fill="x", padx=6, pady=2)
            lbl.bind("<Button-1>", lambda _e, s=dev["serial"]: (var.set(s), paint()))
            rows[dev["serial"]] = lbl
        paint()

        result = {"serial": None}
        row = tk.Frame(dlg, bg=C["bg"])
        row.pack(fill="x", padx=18, pady=(0, 16))
        ttk.Button(row, text="Cancel", command=dlg.destroy).pack(side="right")
        ttk.Button(row, text="Use this device", style="Accent.TButton", command=lambda: (result.update(serial=var.get()), dlg.destroy())).pack(side="right", padx=8)
        dlg.wait_window()
        return result["serial"]

    # ------------------------------------------------------------ setup dialog

    def open_setup(self):
        dlg = dialog(self.root, "Setup", 540, 420)

        head = tk.Frame(dlg, bg=C["bg"])
        head.pack(fill="x", padx=18, pady=(18, 6))
        tk.Label(head, image=icon("usb_accent_30"), bg=C["bg"], bd=0).pack(side="left")
        tk.Label(head, text="Connect your phone", bg=C["bg"], fg=C["text"], font=(FONT_B, 14)).pack(side="left", padx=10)

        steps = [
            "1.  Settings → About phone → tap Build number 7 times.",
            "2.  Developer options → enable USB debugging.",
            "3.  Connect the USB cable and choose File transfer / MTP.",
            "4.  Tap Allow on 'Allow USB debugging?' and tick Always allow.",
            "5.  Realme / Nothing: enable 'Disable adb authorization timeout'.",
            "6.  If adb is missing on the PC:  winget install Google.PlatformTools",
            "7.  Press Re-check below. The phone must show as Connected.",
        ]
        box = tk.Frame(dlg, bg=C["panel"], highlightbackground=C["border"], highlightthickness=1)
        box.pack(fill="both", expand=True, padx=18, pady=6)
        for step in steps:
            tk.Label(box, text=step, bg=C["panel"], fg=C["text"], font=(FONT, 9), justify="left", anchor="w", wraplength=480).pack(fill="x", padx=12, pady=5)

        state = tk.Label(dlg, text="Checking...", bg=C["bg"], fg=C["muted"], font=(FONT, 9))
        state.pack(anchor="w", padx=18, pady=(6, 0))

        def recheck():
            state.configure(text="Checking...", fg=C["muted"])
            devices = adb_devices()
            authorized = [d for d in devices if d["state"] == "device"]
            if authorized:
                state.configure(text=f"Connected: {authorized[0]['model'] or authorized[0]['serial']}", fg=C["success"])
            elif any(d["state"] == "unauthorized" for d in devices):
                state.configure(text="Found, but unauthorized. Accept the prompt on the phone.", fg=C["warn"])
            else:
                state.configure(text="No phone found. Check the cable and USB debugging.", fg=C["danger"])

        row = tk.Frame(dlg, bg=C["bg"])
        row.pack(fill="x", padx=18, pady=14)
        ttk.Button(row, text="Close", command=dlg.destroy).pack(side="right")
        ttk.Button(row, text="Re-check", style="Accent.TButton", command=recheck).pack(side="right", padx=8)
        recheck()

    # ------------------------------------------------------------ network info

    def refresh_network(self):
        threading.Thread(target=self._network_worker, daemon=True).start()

    def _network_worker(self):
        with ThreadPoolExecutor(3) as pool:
            f_ip = pool.submit(public_ip)
            f_route = pool.submit(default_route)
            f_ssid = pool.submit(connected_ssid)
            ip, ssid = f_ip.result(), f_ssid.result()
            adapter, gateway = f_route.result()
        self.root.after(0, lambda: self._apply_network(ip, adapter, ssid, gateway))

    def _apply_network(self, ip, adapter, ssid, gateway):
        self.net["ip"].configure(text=ip or "unavailable")
        self.net["adapter"].configure(text=adapter or "—")
        self.net["ssid"].configure(text=ssid or "—")
        self.net["gateway"].configure(text=gateway or "—")
        if ip:
            self.ip_value.configure(text=ip)
        # keep the router field in step with the network the PC is actually on
        current = self.router_url.get().strip()
        if gateway and (not current or current == self.router_gateway):
            self.router_url.set(gateway)
        self.router_gateway = gateway or self.router_gateway

    # ------------------------------------------------------------ rotation

    def start(self):
        if self.running:
            self.stop()
            return
        try:
            minutes = float(self.interval.get().strip() or "0")
        except ValueError:
            messagebox.showerror(APP, "Interval must be a number. Use 0 for a single change.")
            return
        if minutes < 0:
            messagebox.showerror(APP, "Interval can't be negative.")
            return
        if 0 < minutes < 1:
            minutes = 1

        devices = adb_devices()
        authorized = [d for d in devices if d["state"] == "device"]
        if not authorized:
            if any(d["state"] == "unauthorized" for d in devices):
                self.log("Phone is unauthorized. Accept the USB debugging prompt on the phone.")
                messagebox.showwarning(APP, "Phone connected but unauthorized.\n\nUnlock it and tap Allow on the USB debugging prompt.")
            else:
                self.log("No phone found. Connect USB and enable USB debugging.")
                messagebox.showwarning(APP, "No phone found.\n\nConnect the USB cable and enable USB debugging.")
            return

        chosen = None
        if self.device:
            chosen = next((d for d in authorized if d["serial"] == self.device["serial"]), None)
        if not chosen and len(authorized) > 1:
            serial = self.choose_device(authorized)
            if not serial:
                return
            chosen = next(d for d in authorized if d["serial"] == serial)
        if not chosen:
            chosen = authorized[0]

        info = {**chosen, **device_info(chosen["serial"])}
        data_ok, air_ok = probe_methods(chosen["serial"])
        info["data_ok"] = data_ok
        info["air_ok"] = air_ok
        self.device = info
        self._apply_scan(devices, info)

        self.minutes = minutes
        self.oneshot = minutes == 0
        self.target = "phone"
        self.running = True
        self.paused = False
        self.fail_streak = 0
        self.start_btn.configure(text="Stop")
        self.router_start_btn.configure(text="Start")
        self.log(f"Using {info['model'] or 'Android'} ({info['serial']})")
        self.log(f"Toggle method: {self._method_text(info)}")

        adapter = default_adapter()
        if adapter and "wi" not in adapter.lower():
            self.log(f"Warning: default route is '{adapter}', not Wi-Fi. Rotating the phone may not change the PC's IP.")

        if self.oneshot:
            self.status("Changing once...", C["accent"])
            self.rotate_async()
        else:
            self.remaining = int(minutes * 60)
            self.status("Running", C["success"])
            self._countdown()
            self.tick()

    def stop(self):
        self.running = False
        self.paused = False
        self.start_btn.configure(text="Start")
        self.router_start_btn.configure(text="Start")
        self.status("Stopped")
        self.countdown.configure(text="—")
        self.router_countdown.configure(text="—")

    def change_now(self):
        if self.busy:
            self.log("A change is already running.")
            return
        if not self.device:
            devices = [d for d in adb_devices() if d["state"] == "device"]
            if not devices:
                messagebox.showwarning(APP, "No phone connected.")
                return
            chosen = devices[0]
            if len(devices) > 1:
                serial = self.choose_device(devices)
                if not serial:
                    return
                chosen = next(d for d in devices if d["serial"] == serial)
            info = {**chosen, **device_info(chosen["serial"])}
            data_ok, air_ok = probe_methods(chosen["serial"])
            info["data_ok"] = data_ok
            info["air_ok"] = air_ok
            self.device = info
            self._apply_scan(devices, info)
        self.target = "phone"
        self.status("Changing...", C["accent"])
        self.rotate_async()

    def rotate_async(self):
        if self.busy:
            return
        self.busy = True
        worker = self._router_rotate_worker if self.target == "router" else self._rotate_worker
        threading.Thread(target=worker, daemon=True).start()

    def _rotate_worker(self):
        ok = False
        try:
            device = self.device
            if not device or not self.device_present(device["serial"]):
                self.log("Phone not connected. Reconnect USB and try again.")
                self.ui(self._pause)
                return

            before = public_ip()
            self.log(f"IP before: {before or 'unknown'}")

            method = self.method.get()
            used = toggle_off(device["serial"], method)
            if not used:
                self.log("Could not toggle data. Check USB debugging and permissions.")
                self.ui(self._fail)
                return
            self.log(f"Data off via {used}. Waiting 5s...")
            time.sleep(5)

            if not toggle_on(device["serial"], used):
                self.log("Could not turn data back on.")
                self.ui(self._fail)
                return
            self.log("Data on. Waiting for the network...")

            after = None
            deadline = time.time() + 90
            while time.time() < deadline:
                after = public_ip(timeout=3)
                if after:
                    break
                time.sleep(1.5)

            if not after:
                self.log("No internet yet. If the hotspot turned off, enable it on the phone.")
                self.ui(self._fail)
                return

            if after != before:
                self.log(f"IP changed: {before} -> {after}")
                self.fail_streak = 0
                ok = True
                self.ui(lambda: self.ip_value.configure(text=after))
                self.ui(lambda: self.net["ip"].configure(text=after))
            else:
                self.log(f"IP unchanged ({after}). The carrier may be CGNAT; try another uplink.")
                self.ui(self._fail)
        except Exception as exc:
            self.log(f"Error: {exc}")
            self.ui(self._fail)
        finally:
            self.busy = False
            if self.oneshot or not self.running:
                self.ui(lambda: self._finish_oneshot(ok))

    def _fail(self):
        self.fail_streak += 1
        if self.running and not self.oneshot and self.fail_streak >= 3:
            if self.target == "router":
                self.log("Stopped after 3 consecutive failures.")
                self.stop()
                return
            self.paused = True
            self.status("Paused after 3 failures", C["warn"])
            self.log("Paused after 3 consecutive failures. Press Start to resume.")
        elif not self.running:
            self.status("Idle")

    def _pause(self):
        if self.running and not self.oneshot:
            self.paused = True
            self.status("Paused - phone disconnected", C["warn"])

    def _finish_oneshot(self, ok=True):
        self.running = False
        self.start_btn.configure(text="Start")
        self.router_start_btn.configure(text="Start")
        if ok:
            self.status("Done", C["success"])
        else:
            self.status("Finished - IP unchanged", C["warn"])
        self.countdown.configure(text="—")
        self.router_countdown.configure(text="—")

    def device_present(self, serial):
        if not serial:
            return False
        return any(d["serial"] == serial and d["state"] == "device" for d in adb_devices())

    # ------------------------------------------------------------ router

    def test_router(self):
        url = self.router_url.get().strip() or (default_gateway() or "")
        if url and not self.router_url.get().strip():
            self.router_url.set(url)
        self.router_state.configure(text="Testing...", fg=C["muted"])
        threading.Thread(target=self._test_router_worker, args=(url,), daemon=True).start()

    def _test_router_worker(self, url):
        info = router_probe(url)
        self.root.after(0, lambda: self._apply_router(info))

    def _apply_router(self, info):
        self.router_info = info
        if not info.get("reachable"):
            self.router_state.configure(text="Unreachable", fg=C["danger"])
            self.router_detail.configure(text=info.get("error") or "Can't reach the router.", fg=C["danger"])
            return

        model = info.get("model") or info.get("title") or "Router"
        if info.get("control"):
            self.router_state.configure(text="Ready", fg=C["success"])
            wan = f"  ·  WAN IP {info['wan_ip']}" if info.get("wan_ip") else ""
            self.router_detail.configure(text=f"{model}  ·  reconnect via UPnP{wan}", fg=C["muted"])
        else:
            self.router_state.configure(text="No reconnect method", fg=C["warn"])
            self.router_detail.configure(
                text=f"{model} answers, but exposes no reconnect. Use Hotspot (USB) on this model.", fg=C["warn"]
            )
        self._save_router()

    def _save_router(self):
        save_config({
            "router_url": self.router_url.get().strip(),
            "router_gateway": self.router_gateway,
            "router_user": self.router_user.get().strip(),
            "router_pass": save_secret(self.router_pass.get()),
            "router_interval": self.router_interval.get().strip(),
        })

    def _router_ready(self):
        if not self.router_info or not self.router_info.get("reachable"):
            messagebox.showinfo(APP, "Press Test connection first.\n\nThe router has to answer before it can be rotated.")
            return False
        if not self.router_info.get("control"):
            messagebox.showwarning(
                APP,
                "This router exposes no reconnect method.\n\n"
                "Use the Hotspot (USB) tab on this model.",
            )
            return False
        if not self.router_confirmed:
            ok = messagebox.askyesno(
                APP,
                "The router will drop its internet connection.\n"
                "Everything on this network goes offline for 30-60 seconds.\n\n"
                "Continue?",
            )
            if not ok:
                return False
            self.router_confirmed = True
        return True

    def start_router(self):
        if self.running and self.target == "router":
            self.stop()
            return
        if self.running:
            self.stop()
        try:
            minutes = float(self.router_interval.get().strip() or "0")
        except ValueError:
            messagebox.showerror(APP, "Interval must be a number. Use 0 for a single change.")
            return
        if minutes < 0:
            messagebox.showerror(APP, "Interval can't be negative.")
            return
        if 0 < minutes < 1:
            minutes = 1
        if not self._router_ready():
            return

        self.target = "router"
        self.minutes = minutes
        self.oneshot = minutes == 0
        self.running = True
        self.paused = False
        self.fail_streak = 0
        self.start_btn.configure(text="Start")
        self.router_start_btn.configure(text="Stop")
        self._save_router()

        if self.oneshot:
            self.status("Changing once...", C["accent"])
            self.rotate_async()
        else:
            self.remaining = int(minutes * 60)
            self.status("Running", C["success"])
            self._countdown()
            self.tick()

    def change_now_router(self):
        if self.busy:
            self.log("A change is already running.")
            return
        if self.running:
            self.log("Stop the timer first.")
            return
        if not self._router_ready():
            return
        self.target = "router"
        self.oneshot = True
        self.status("Changing...", C["accent"])
        self.rotate_async()

    def _router_rotate_worker(self):
        ok = False
        try:
            info = self.router_info
            if not info or not info.get("control"):
                self.log("No reconnect method for this router.")
                self.ui(self._fail)
                return

            before = public_ip()
            self.log(f"IP before: {before or 'unknown'}")

            try:
                upnp_redial(info)
            except Exception as exc:
                self.log(f"Router refused the reconnect: {exc}")
                self.ui(self._fail)
                return
            self.log("Router asked to redial. Waiting for the WAN to come back...")

            after = None
            started = time.time()
            while time.time() - started < 90:
                time.sleep(3)
                after = public_ip(timeout=4)
                if after and after != before:
                    break
            after = after or public_ip(timeout=4)

            if not after:
                self.log("No internet after the reconnect. Check the router's WAN status.")
                self.ui(self._fail)
                return

            if after != before:
                self.log(f"IP changed: {before} -> {after}")
                self.fail_streak = 0
                ok = True
                self.ui(lambda: self.ip_value.configure(text=after))
                self.ui(lambda: self.net["ip"].configure(text=after))
            else:
                self.log(f"IP unchanged ({after}). The ISP kept the lease.")
                self.ui(self._fail)
        except Exception as exc:
            self.log(f"Error: {exc}")
            self.ui(self._fail)
        finally:
            self.busy = False
            if self.oneshot or not self.running:
                self.ui(lambda: self._finish_oneshot(ok))

    def open_router_setup(self):
        dlg = dialog(self.root, "Router setup", 540, 370)

        head = tk.Frame(dlg, bg=C["bg"])
        head.pack(fill="x", padx=18, pady=(18, 6))
        tk.Label(head, image=icon("router_accent_30"), bg=C["bg"], bd=0).pack(side="left")
        tk.Label(head, text="Connect to your router", bg=C["bg"], fg=C["text"], font=(FONT_B, 14)).pack(side="left", padx=10)

        steps = [
            "1.  Turn the router over and find the sticker.",
            "2.  Username and password are on that sticker (often admin).",
            "3.  The Router field fills itself from your gateway.",
            "4.  This PC must be on the router's network, not the phone hotspot.",
            "5.  Press Test connection: it shows the model, the method and the WAN IP.",
        ]
        box = tk.Frame(dlg, bg=C["panel"], highlightbackground=C["border"], highlightthickness=1)
        box.pack(fill="both", expand=True, padx=18, pady=6)
        for step in steps:
            tk.Label(box, text=step, bg=C["panel"], fg=C["text"], font=(FONT, 9), justify="left",
                     anchor="w", wraplength=460).pack(fill="x", padx=12, pady=5)

        state = tk.Label(dlg, text="Checking...", bg=C["bg"], fg=C["muted"], font=(FONT, 9), justify="left", anchor="w", wraplength=480)
        state.pack(fill="x", padx=18, pady=(6, 0))

        def target_url():
            return normalize_url(self.router_url.get()) or normalize_url(default_gateway() or "")

        def recheck():
            state.configure(text="Checking...", fg=C["muted"])
            url = target_url()

            def work():
                if not url:
                    msg, col = "No gateway found. Set the Router field by hand.", C["danger"]
                else:
                    title, _body = http_page(url)
                    if title is None:
                        msg = f"Can't reach {url.split('://', 1)[-1]}. Is this PC on the router's network?"
                        col = C["danger"]
                    else:
                        msg = f"Router found: {title or 'web interface'} · press Test connection."
                        col = C["success"]

                def apply():
                    try:
                        if dlg.winfo_exists():
                            state.configure(text=msg, fg=col)
                    except tk.TclError:
                        pass

                try:
                    dlg.after(0, apply)
                except Exception:
                    pass

            threading.Thread(target=work, daemon=True).start()

        row = tk.Frame(dlg, bg=C["bg"])
        row.pack(fill="x", padx=18, pady=14)
        ttk.Button(row, text="Close", command=dlg.destroy).pack(side="right")
        ttk.Button(row, text="Re-check", style="Accent.TButton", command=recheck).pack(side="right", padx=8)
        ttk.Button(row, text="Open router page", command=lambda: webbrowser.open(target_url() or "http://192.168.1.1")).pack(side="left")
        recheck()

    def _countdown(self):
        if self.running and not self.paused:
            m, s = divmod(max(self.remaining, 0), 60)
            self._cd_label().configure(text=f"{m:02d}:{s:02d}")

    def _cd_label(self):
        return self.router_countdown if self.target == "router" else self.countdown

    def tick(self):
        if not self.running:
            return
        if self.paused:
            if self.target == "phone" and self.device and self.device_present(self.device["serial"]):
                self.paused = False
                self.remaining = int(self.minutes * 60)
                self.status("Resumed", C["success"])
            else:
                self._cd_label().configure(text="paused")
                self.root.after(2000, self.tick)
                return
        if self.remaining <= 0 and not self.busy:
            self.remaining = int(self.minutes * 60)
            self.rotate_async()
        if self.remaining > 0:
            self.remaining -= 1
        self._countdown()
        self.root.after(1000, self.tick)

    def ui(self, fn):
        self.root.after(0, fn)


# ---------------------------------------------------------------- entry

def selftest():
    print("adb:", adb_path())
    print("devices:", adb_devices())
    print("public ip:", public_ip())
    print("ssid:", connected_ssid())
    print("adapter:", default_adapter())
    print("gateway:", default_gateway())


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
