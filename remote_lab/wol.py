"""Wake-on-LAN: send magic packets, check whether this PC can be woken, and run a tiny relay.

A powered-off PC cannot be reached over the internet. Some other device that stays on in the
same LAN (another PC, a Raspberry Pi, a NAS) has to broadcast the magic packet. This module is
standard-library only, so that device just needs Python and this file:

    python wol.py serve --host 100.x.y.z        # relay on an always-on device (e.g. over Tailscale)
    python wol.py add omen AA:BB:CC:DD:EE:FF --host 192.168.0.20
    python wol.py send omen --wait               # wake it and wait until it answers
    python wol.py check                          # on the PC to be woken: is it set up for WOL?
"""
import argparse
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    from . import auth
except ImportError:  # run as a standalone file on a relay device
    import importlib.util

    _spec = importlib.util.spec_from_file_location("auth", Path(__file__).with_name("auth.py"))
    auth = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(auth)

CONFIG = Path.home() / ".remote-lab" / "wol.json"
DEFAULT_CHECK_PORT = 8765  # remote-lab's own port: "up" means the agent API is reachable again


# ---------------------------------------------------------------- packets

def parse_mac(mac: str) -> bytes:
    hexes = re.sub(r"[^0-9a-fA-F]", "", mac or "")
    if len(hexes) != 12:
        raise ValueError(f"invalid MAC address {mac!r}")
    return bytes.fromhex(hexes)


def format_mac(mac: str) -> str:
    return ":".join(f"{b:02X}" for b in parse_mac(mac))


def magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + parse_mac(mac) * 16


def local_ipv4s() -> list[str]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    import ipaddress

    cgnat = ipaddress.ip_network("100.64.0.0/10")  # Tailscale and other overlays: no broadcast there
    return sorted(ip for ip in ips
                  if not ip.startswith(("127.", "169.254.")) and ipaddress.ip_address(ip) not in cgnat)


def send(mac: str, broadcast: str | None = None, port: int = 9, repeat: int = 3) -> dict:
    """Broadcast the magic packet. Without an explicit address it goes out of every local IPv4
    interface, both to 255.255.255.255 and to that interface's /24 broadcast address."""
    pkt = magic_packet(mac)
    if broadcast:
        routes = [(None, broadcast)]
    else:
        routes = [(None, "255.255.255.255")]
        for ip in local_ipv4s():
            routes += [(ip, "255.255.255.255"), (ip, ip.rsplit(".", 1)[0] + ".255")]
    sent, errors = [], []
    for _ in range(max(1, repeat)):
        for src, dst in routes:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    if src:
                        s.bind((src, 0))
                    s.sendto(pkt, (dst, port))
                if (src, dst) not in [tuple(x) for x in sent]:
                    sent.append((src, dst))
            except OSError as e:
                msg = f"{src or 'default'} -> {dst}: {e}"
                if msg not in errors:
                    errors.append(msg)
        time.sleep(0.1)
    if not sent:
        raise OSError("could not send the magic packet on any interface: " + "; ".join(errors))
    return {"mac": format_mac(mac), "port": port, "sent_via": [f"{s or 'default'} -> {d}" for s, d in sent],
            "errors": errors}


def wait_until_up(host: str, port: int = DEFAULT_CHECK_PORT, timeout: float = 120) -> float | None:
    """Poll a TCP port until it accepts connections. Returns seconds waited, or None on timeout."""
    start = time.time()
    while time.time() - start < timeout:
        try:
            with socket.create_connection((host, port), timeout=2):
                return round(time.time() - start, 1)
        except OSError:
            time.sleep(2)
    return None


# ---------------------------------------------------------------- saved targets

def load_targets() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def save_target(name: str, mac: str, host: str | None = None, broadcast: str | None = None,
                check_port: int | None = None) -> dict:
    targets = load_targets()
    t = {"mac": format_mac(mac)}
    if host:
        t["host"] = host
    if broadcast:
        t["broadcast"] = broadcast
    if check_port:
        t["check_port"] = check_port
    targets[name] = t
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(targets, indent=2, ensure_ascii=False), encoding="utf-8")
    return t


def wake(name: str | None = None, mac: str | None = None, broadcast: str | None = None,
         port: int = 9, wait: bool = False, host: str | None = None, check_port: int | None = None,
         timeout: float = 120) -> dict:
    if name:
        t = load_targets().get(name)
        if t is None:
            raise ValueError(f"unknown target {name!r}; saved: {sorted(load_targets())}")
        mac = mac or t["mac"]
        broadcast = broadcast or t.get("broadcast")
        host = host or t.get("host")
        check_port = check_port or t.get("check_port")
    if not mac:
        raise ValueError('wake needs "name" (a saved target) or "mac"')
    res = send(mac, broadcast=broadcast, port=port)
    if wait:
        if not host:
            raise ValueError("wait needs the target's host/IP (save it with the target)")
        cp = check_port or DEFAULT_CHECK_PORT
        waited = wait_until_up(host, cp, timeout)
        res["up"] = waited is not None
        res["waited_s"] = waited if waited is not None else timeout
        res["checked"] = f"{host}:{cp}"
    return res


# ---------------------------------------------------------------- readiness check (Windows)

_PS_CHECK = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$out = @()
foreach ($a in Get-NetAdapter -Physical) {
  $pm = Get-NetAdapterPowerManagement -Name $a.Name
  $adv = Get-NetAdapterAdvancedProperty -Name $a.Name | Where-Object { $_.DisplayName -match 'Wake|WOL|Shutdown|Energy|Green|EEE|Power Saving' } |
         ForEach-Object { @{ name = $_.DisplayName; value = [string]$_.DisplayValue } }
  $out += [pscustomobject]@{
    name = $a.Name; description = $a.InterfaceDescription; mac = $a.MacAddress
    status = [string]$a.Status; media = [string]$a.PhysicalMediaType
    wake_on_magic_packet = [string]$pm.WakeOnMagicPacket
    allow_wake = [string]$pm.AllowComputerToTurnOffDevice
    advanced = @($adv)
  }
}
$armed = (powercfg /devicequery wake_armed) -join "`n"
$battery = [bool](Get-CimInstance Win32_Battery)
[pscustomobject]@{ adapters = @($out); wake_armed = $armed; has_battery = $battery } | ConvertTo-Json -Depth 5
"""


def check() -> dict:
    if platform.system() != "Windows":
        raise OSError("the readiness check only runs on Windows; on Linux see `ethtool <nic>` (Wake-on: g)")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_CHECK],
                       capture_output=True, timeout=60)
    data = json.loads(r.stdout.decode("utf-8", errors="replace") or "{}")
    data["fast_startup"] = _fast_startup()
    data["verdict"] = _verdict(data)
    return data


def _fast_startup() -> bool | None:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\Session Manager\Power") as k:
            return bool(winreg.QueryValueEx(k, "HiberbootEnabled")[0])
    except OSError:
        return None


ON_VALUES = {"enabled", "on", "true", "사용", "사용함", "활성화", "활성화함", "켜기"}
OFF_VALUES = {"disabled", "off", "false", "사용 안 함", "사용 안함", "사용 않함", "비활성화", "비활성화함", "끄기"}


def _state(v) -> bool | None:
    v = str(v or "").strip().lower()
    return True if v in ON_VALUES else False if v in OFF_VALUES else None


def _is_wired(a: dict) -> bool:
    media = (a.get("media") or "").lower()
    desc = (a.get("description") or "").lower()
    return "802.3" in media or ("ethernet" in desc and "wi-fi" not in desc and "wireless" not in desc)


def _magic_packet_state(a: dict) -> bool | None:
    st = _state(a.get("wake_on_magic_packet"))  # empty without admin rights
    if st is not None:
        return st
    for p in a.get("advanced") or []:
        n = p.get("name", "")
        if re.fullmatch(r"(?i)wake on (magic packet|매직 패킷)", n.strip()):
            return _state(p.get("value"))
    return None


def _verdict(d: dict) -> list[str]:
    notes = []
    adapters = d.get("adapters") or []
    wired = [a for a in adapters if _is_wired(a)]
    armed = (d.get("wake_armed") or "").lower()
    if not wired:
        notes.append("FAIL  No wired Ethernet adapter. Wi-Fi almost never wakes a PC from shutdown.")
    for a in wired:
        before = len(notes)
        desc = a.get("description") or ""
        notes.append(f"INFO  {a['name']}: {desc}, MAC {format_mac(a['mac'])}, {a['status']}")
        if "usb" in desc.lower():
            notes.append(f"WARN  {a['name']} is a USB adapter. USB Ethernet usually wakes the PC from sleep only, "
                         "not from shutdown, because the USB port loses power. Prefer a built-in port.")
        if (a.get("status") or "").lower() != "up":
            notes.append(f"WARN  {a['name']} has no cable connected; WOL needs the cable plugged in.")
        mp = _magic_packet_state(a)
        if mp is False:
            notes.append(f"FAIL  'Wake on Magic Packet' is disabled on {a['name']} "
                         "(Device Manager > adapter > Advanced).")
        elif mp is None:
            notes.append(f"WARN  Could not read 'Wake on Magic Packet' for {a['name']} (run as administrator "
                         "for details, or check Device Manager > adapter > Advanced).")
        if desc.lower() not in armed:
            notes.append(f"FAIL  {a['name']} is not allowed to wake the PC. Device Manager > adapter > Power "
                         "Management: tick 'Allow this device to wake the computer' (+ 'Only allow a magic packet').")
        for p in a.get("advanced") or []:
            n, v = p.get("name", ""), _state(p.get("value"))
            if re.search(r"(?i)shutdown.*wake|wake.*shutdown", n) and v is False:
                notes.append(f"FAIL  '{n}' is disabled on {a['name']}: needed to wake from full shutdown.")
            if re.search(r"(?i)energy|green|eee|power saving", n) and v is True:
                notes.append(f"WARN  '{n}' is on for {a['name']}; power saving can drop the link while the PC "
                             "is off. Turn it off if WOL fails.")
        if not any(n.startswith("FAIL") for n in notes[before:]):
            notes.append(f"OK    {a['name']} looks ready for WOL on the Windows side.")
    if d.get("fast_startup"):
        notes.append("WARN  Windows Fast Startup is on. It often breaks WOL from shutdown: Control Panel > "
                     "Power Options > Choose what the power buttons do > untick 'Turn on fast startup'.")
    if d.get("has_battery"):
        notes.append("WARN  This is a laptop. Many laptops wake only from sleep, and only on AC power. "
                     "Test sleep first, then shutdown.")
    notes.append("TODO  BIOS/UEFI cannot be read from Windows: enable 'Wake on LAN' / 'Power on by PCI-E', "
                 "and disable 'ErP' / 'Deep Sleep' if present.")
    return notes


# ---------------------------------------------------------------- HTTP (shared with the main server)

def handle_http(method: str, path: str, query: dict, body_reader) -> tuple[int, dict] | None:
    """Routes under /wol. Returns (status, json) or None if the path is not ours. Auth is the caller's job."""
    if not path.startswith("/wol"):
        return None
    if (method, path) == ("GET", "/wol/targets"):
        return 200, {"ok": True, "targets": load_targets()}
    if (method, path) == ("GET", "/wol/check"):
        return 200, {"ok": True, **check()}
    if (method, path) == ("POST", "/wol/targets"):
        b = body_reader()
        if not b.get("name") or not b.get("mac"):
            raise ValueError('need "name" and "mac"')
        return 200, {"ok": True, "target": save_target(b["name"], b["mac"], b.get("host"), b.get("broadcast"),
                                                       b.get("check_port"))}
    if (method, path) == ("POST", "/wol"):
        b = body_reader()
        res = wake(name=b.get("name"), mac=b.get("mac"), broadcast=b.get("broadcast"),
                   port=int(b.get("port", 9)), wait=bool(b.get("wait")), host=b.get("host"),
                   check_port=b.get("check_port"), timeout=min(float(b.get("timeout", 120)), 600))
        return 200, {"ok": True, **res}
    return 404, {"ok": False, "error": f"no route {method} {path}"}


class _RelayHandler(BaseHTTPRequestHandler):
    server_version = "remote-lab-wol/0.1"
    token = ""

    def log_message(self, fmt, *args):
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}", flush=True)

    def _json(self, status: int, obj: dict):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _go(self, method: str):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        path = url.path.rstrip("/") or "/"
        if path == "/health":
            return self._json(200, {"ok": True, "role": "wol-relay"})
        h = self.headers.get("Authorization", "")
        if not auth.check(h[7:] if h.startswith("Bearer ") else (q.get("token") or [""])[0], self.token):
            return self._json(401, {"ok": False, "error": "unauthorized"})

        def body():
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        try:
            res = handle_http(method, path, q, body)
            self._json(*(res or (404, {"ok": False, "error": "not found"})))
        except (ValueError, OSError) as e:
            self._json(400, {"ok": False, "error": str(e)})

    def do_GET(self):
        self._go("GET")

    def do_POST(self):
        self._go("POST")


# ---------------------------------------------------------------- CLI

def main(argv=None):
    if os.name == "nt" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(prog="remote-lab-wol", description="Wake-on-LAN for remote-lab")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("send", help="send a magic packet")
    s.add_argument("target", help="saved target name or MAC address")
    s.add_argument("--broadcast")
    s.add_argument("--port", type=int, default=9)
    s.add_argument("--wait", action="store_true", help="wait until the target answers on its check port")
    s.add_argument("--timeout", type=float, default=120)
    a = sub.add_parser("add", help="save a target")
    a.add_argument("name")
    a.add_argument("mac")
    a.add_argument("--host", help="target's LAN/Tailscale IP, used by --wait")
    a.add_argument("--broadcast")
    a.add_argument("--check-port", type=int)
    sub.add_parser("list", help="list saved targets")
    sub.add_parser("check", help="is THIS Windows PC set up to be woken?")
    r = sub.add_parser("serve", help="run a WOL relay on an always-on device")
    r.add_argument("--host", default="127.0.0.1")
    r.add_argument("--port", type=int, default=8766)
    r.add_argument("--token")
    args = ap.parse_args(argv)

    if args.cmd == "send":
        try:
            parse_mac(args.target)
            kw = {"mac": args.target}
        except ValueError:
            kw = {"name": args.target}
        print(json.dumps(wake(**kw, broadcast=args.broadcast, port=args.port, wait=args.wait,
                              timeout=args.timeout), indent=2, ensure_ascii=False))
    elif args.cmd == "add":
        print(json.dumps(save_target(args.name, args.mac, args.host, args.broadcast, args.check_port),
                         ensure_ascii=False))
    elif args.cmd == "list":
        print(json.dumps(load_targets(), indent=2, ensure_ascii=False))
    elif args.cmd == "check":
        d = check()
        for line in d["verdict"]:
            print(line)
    elif args.cmd == "serve":
        _RelayHandler.token = auth.load_token(args.token)
        srv = ThreadingHTTPServer((args.host, args.port), _RelayHandler)
        print(f"WOL relay on http://{args.host}:{args.port}  token: {_RelayHandler.token}", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
