"""Live connections: who is using the MCP, and who is connected to this PC from elsewhere.

  - Each MCP server process (one per client, stdio) writes state/connections/<pid>.json when it starts and on every
    tool call: the client program that started it (parent chain), whether that program runs on this desktop, in a
    Remote Desktop session (with the client IP) or under an SSH server (with the client IP), and its last tool call.
  - inbound(): established TCP connections from other machines to a listening port of this PC (NoMachine, SSH,
    Remote Desktop, ...), with the remote IP and the program that accepted them.
Only process names, IPs and tool names are recorded; never arguments or content.
"""
from __future__ import annotations

import atexit
import ctypes
import json
import os
import socket
import struct
import subprocess
import sys
import time

from .paths import sub

IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    import ctypes.wintypes as wt

REMOTE_PARENTS = {   # program in the client's parent chain -> how the person reached this PC
    "sshd.exe": "SSH", "bvsshserver.exe": "SSH (Bitvise SSH Server)", "bvterm.exe": "SSH (Bitvise SSH Server)",
    "nxnode.bin": "NoMachine", "nxnode.exe": "NoMachine", "nxserver.bin": "NoMachine",
    "winrshost.exe": "WinRM", "wsmprovhost.exe": "PowerShell remoting", "psexesvc.exe": "PsExec",
}
REMOTE_ACCESS = {    # programs that accept remote-desktop / shell connections (for the inbound list)
    "nxd.exe": "NoMachine", "nxserver.bin": "NoMachine", "nxnode.bin": "NoMachine", "nxservice64.exe": "NoMachine",
    "sshd.exe": "SSH", "bvsshserver.exe": "SSH (Bitvise)", "teamviewer_service.exe": "TeamViewer",
    "teamviewer.exe": "TeamViewer", "anydesk.exe": "AnyDesk", "rustdesk.exe": "RustDesk", "tvnserver.exe": "VNC",
    "winvnc.exe": "VNC", "vncserver.exe": "VNC", "remoting_host.exe": "Chrome Remote Desktop",
    "srmanager.exe": "Splashtop", "srserver.exe": "Splashtop", "srfeature.exe": "Splashtop",
    "srservice.exe": "Splashtop",
}
REMOTE_VIEWERS = {   # programs on THIS PC that open sessions to other machines (for the outgoing list)
    "strwinclt.exe": "Splashtop viewer", "nxplayer.bin": "NoMachine viewer", "nxplayer.exe": "NoMachine viewer",
    "mstsc.exe": "Remote Desktop viewer", "bvssh.exe": "Bitvise SSH", "bvtermc.exe": "Bitvise SSH terminal",
    "sexec.exe": "Bitvise sexec (cluster session)", "sftpc.exe": "Bitvise SFTP", "ssh.exe": "SSH",
    "tvnviewer.exe": "VNC viewer", "vncviewer.exe": "VNC viewer", "teamviewer.exe": "TeamViewer",
    "anydesk.exe": "AnyDesk",
}
CLOUD_PORTS = {443}  # relay / account links of remote-access programs (not a session to a lab machine)
KNOWN_CLIENTS = {"claude.exe": "Claude", "code.exe": "VS Code", "cursor.exe": "Cursor", "windsurf.exe": "Windsurf",
                 "devenv.exe": "Visual Studio", "idea64.exe": "IntelliJ", "pycharm64.exe": "PyCharm"}
SHELLS = {"python.exe", "pythonw.exe", "uv.exe", "cmd.exe", "conhost.exe", "node.exe", "powershell.exe", "pwsh.exe",
          "bash.exe", "sh.exe", "wsl.exe", "windowsterminal.exe", "openconsole.exe"}
RDP_PORT = 3389
ACTIVE_S = 15        # a client counts as 'active' if its last tool call is this recent

_k32 = ctypes.WinDLL("kernel32", use_last_error=True) if IS_WINDOWS else None
_me: dict | None = None


def _run(args: list[str]) -> str:
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


# ------------------------------------------------------------------ processes
class _PE32(ctypes.Structure if IS_WINDOWS else object):
    _fields_ = [] if not IS_WINDOWS else [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
                ("szExeFile", ctypes.c_wchar * 260)]


def processes() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, exe name)."""
    _k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    snap = _k32.CreateToolhelp32Snapshot(0x2, 0)   # TH32CS_SNAPPROCESS
    out: dict[int, tuple[int, str]] = {}
    pe = _PE32()
    pe.dwSize = ctypes.sizeof(_PE32)
    try:
        ok = _k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            out[pe.th32ProcessID] = (pe.th32ParentProcessID, pe.szExeFile)
            ok = _k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        _k32.CloseHandle(snap)
    return out


def parent_chain(pid: int, procs: dict | None = None, depth: int = 12) -> list[tuple[int, str]]:
    procs = procs or processes()
    chain, seen = [], set()
    while pid in procs and pid not in seen and len(chain) < depth:
        seen.add(pid)
        ppid, name = procs[pid]
        chain.append((pid, name))
        pid = ppid
    return chain


def session_of(pid: int) -> int:
    if not IS_WINDOWS:
        return 0
    s = wt.DWORD()
    return s.value if _k32.ProcessIdToSessionId(wt.DWORD(pid), ctypes.byref(s)) else -1


def session_info(sid: int) -> dict:
    """Protocol (console / RDP) and client address of a Windows session (SSH and
    Screen Sharing are found from the parent chain and the connection list)."""
    info = {"session": sid, "protocol": "console", "client_ip": ""}
    if not IS_WINDOWS:
        return info
    wts = ctypes.WinDLL("wtsapi32")
    buf, n = ctypes.c_void_p(), wt.DWORD()
    if wts.WTSQuerySessionInformationW(None, sid, 16, ctypes.byref(buf), ctypes.byref(n)):   # WTSClientProtocolType
        proto = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ushort)).contents.value
        wts.WTSFreeMemory(buf)
        info["protocol"] = {0: "console", 2: "Remote Desktop"}.get(proto, f"protocol {proto}")
    if info["protocol"] != "console" and wts.WTSQuerySessionInformationW(None, sid, 14, ctypes.byref(buf), ctypes.byref(n)):
        raw = ctypes.string_at(buf, n.value)                                                   # WTSClientAddress
        wts.WTSFreeMemory(buf)
        fam = struct.unpack_from("<I", raw)[0]
        if fam == socket.AF_INET:
            info["client_ip"] = ".".join(str(b) for b in raw[6:10])
    return info


# ------------------------------------------------------------------ this server's client
def describe_client(pid: int | None = None) -> dict:
    pid = pid or os.getpid()
    procs = processes()
    chain = parent_chain(pid, procs)
    names = [n.lower() for _, n in chain]
    sess = session_info(session_of(pid))
    via = next((REMOTE_PARENTS[n] for n in names if n in REMOTE_PARENTS), "")
    ip = ""
    if via.startswith("SSH"):
        ip = (os.environ.get("SSH_CLIENT") or os.environ.get("SSH_CONNECTION") or "").split(" ")[0]
    if not via and sess["protocol"] != "console":
        via, ip = sess["protocol"], sess["client_ip"]
    client = next((f"{KNOWN_CLIENTS[n.lower()]} ({n})" for _, n in chain[1:] if n.lower() in KNOWN_CLIENTS), "") or         next((n for _, n in chain[1:] if n.lower() not in SHELLS), "")
    return {"pid": pid, "client": client or (chain[1][1] if len(chain) > 1 else "?"),
            "chain": " <- ".join(n for _, n in chain[:8]), "origin": "remote" if via else "this desktop",
            "via": via or "local (stdio)", "ip": ip, "session": sess["session"], "protocol": sess["protocol"]}


def _file(pid: int):
    return sub("state") / "connections" / f"{pid}.json"


def register_server(**extra) -> dict:
    """Called once when an MCP server starts. The shared HTTP server passes transport="http", url, client, via
    (its clients are named per call in last_client)."""
    global _me
    try:
        _me = {**describe_client(), "transport": "stdio", "started": time.time(), "last_call": 0.0, "last_tool": "",
               "last_client": "", "calls": 0, **extra}
    except Exception as ex:  # noqa: BLE001
        _me = {"pid": os.getpid(), "client": "?", "chain": "", "origin": "unknown", "via": f"error: {ex}", "ip": "",
               "session": -1, "protocol": "", "started": time.time(), "last_call": 0.0, "last_tool": "", "calls": 0,
               "transport": "stdio", "last_client": "", **extra}
    _write()
    atexit.register(lambda: _file(os.getpid()).unlink(missing_ok=True))
    return _me


def touch(tool_name: str, client: str = "") -> None:
    """Called on every tool call (tool name and the calling client's name only)."""
    if _me is None:
        return
    _me.update(last_call=time.time(), last_tool=tool_name, last_client=client, calls=_me["calls"] + 1)
    _write()


def _write() -> None:
    try:
        f = _file(_me["pid"])
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(_me), encoding="utf-8")
        os.replace(tmp, f)
    except Exception:  # noqa: BLE001
        pass


def clients() -> list[dict]:
    """Running MCP servers with their clients; files of ended processes are removed."""
    d = sub("state") / "connections"
    live = processes()
    out = []
    for f in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            c = json.loads(f.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if int(c.get("pid", 0)) not in live:
            f.unlink(missing_ok=True)
            continue
        c["active"] = time.time() - c.get("last_call", 0) < ACTIVE_S
        out.append(c)
    return out


# ------------------------------------------------------------------ inbound network connections
class _TcpRow(ctypes.Structure if IS_WINDOWS else object):
    _fields_ = [] if not IS_WINDOWS else [("state", wt.DWORD), ("laddr", wt.DWORD), ("lport", wt.DWORD), ("raddr", wt.DWORD),
                ("rport", wt.DWORD), ("pid", wt.DWORD)]


def _tcp_table() -> list[tuple[int, str, int, str, int, int]]:
    """(state, local ip, local port, remote ip, remote port, pid) for IPv4 TCP."""
    iph = ctypes.WinDLL("iphlpapi")
    size = wt.DWORD(0)
    iph.GetExtendedTcpTable(None, ctypes.byref(size), False, socket.AF_INET, 5, 0)   # TCP_TABLE_OWNER_PID_ALL
    buf = ctypes.create_string_buffer(size.value + 4096)
    size = wt.DWORD(len(buf))
    if iph.GetExtendedTcpTable(buf, ctypes.byref(size), False, socket.AF_INET, 5, 0) != 0:
        return []
    n = struct.unpack_from("<I", buf.raw)[0]
    rows = (_TcpRow * n).from_buffer_copy(buf.raw[4:4 + n * ctypes.sizeof(_TcpRow)])
    ip = lambda a: socket.inet_ntoa(struct.pack("<I", a))  # noqa: E731
    port = lambda p: socket.ntohs(p & 0xFFFF)  # noqa: E731
    return [(r.state, ip(r.laddr), port(r.lport), ip(r.raddr), port(r.rport), r.pid) for r in rows]


def _loopback(ip: str) -> bool:
    return ip.startswith("127.") or ip in ("::1", "localhost") or ip.startswith("::ffff:127.")


def _kind(name: str, lp: int) -> str:
    k = REMOTE_ACCESS.get(name.lower(), "")
    if not k and lp == RDP_PORT:
        k = "Remote Desktop"
    return k


def inbound() -> list[dict]:
    """Established connections from other machines to a listening port of this PC. (Splashtop sessions that come in
    through its cloud relay look like an outgoing link of SRManager and are not listed here.)"""
    rows = _tcp_table()
    listening = {(lp, pid) for st, la, lp, ra, rp, pid in rows if st == 2}            # MIB_TCP_STATE_LISTEN
    listen_ports = {lp for lp, _ in listening}
    procs = processes()
    out = []
    for st, la, lp, ra, rp, pid in rows:
        if st != 5 or lp not in listen_ports or _loopback(ra) or ra == la:      # 5 = ESTABLISHED
            continue
        name = procs.get(pid, (0, f"pid {pid}"))[1]
        kind = _kind(name, lp)
        out.append({"remote_ip": ra, "remote_port": rp, "local_port": lp, "process": name, "pid": pid,
                    "kind": kind or "other service"})
    return sorted(out, key=lambda c: (c["kind"] == "other service", c["kind"], c["remote_ip"]))


def outgoing() -> list[dict]:
    """Sessions this PC has opened to other machines with remote-access programs (viewer -> remote IP)."""
    procs = processes()
    out, seen = [], set()
    for st, la, lp, ra, rp, pid in _tcp_table():
        name = procs.get(pid, (0, ""))[1]
        kind = REMOTE_VIEWERS.get(name.lower())
        if st != 5 or not kind or _loopback(ra) or (pid, ra, rp) in seen:
            continue
        seen.add((pid, ra, rp))
        out.append({"remote_ip": ra, "remote_port": rp, "process": name, "pid": pid,
                    "kind": kind + (" (cloud link)" if rp in CLOUD_PORTS else "")})
    return sorted(out, key=lambda c: ("cloud link" in c["kind"], c["kind"], c["remote_ip"]))


def listeners() -> list[dict]:
    """Remote-access programs that are listening on this PC (could accept a connection)."""
    procs = processes()
    seen = {}
    for st, la, lp, ra, rp, pid in _tcp_table():
        name = procs.get(pid, (0, ""))[1]
        kind = _kind(name, lp)
        if st == 2 and kind and not la.startswith("127.") and la not in ("::1", "localhost"):
            seen.setdefault((kind, name), set()).add(lp)
    return [{"kind": k, "process": n, "ports": sorted(p)} for (k, n), p in sorted(seen.items())]


def summary() -> dict:
    cs = clients()
    try:
        inb, lis, outg = inbound(), listeners(), outgoing()
    except Exception:  # noqa: BLE001
        inb, lis, outg = [], [], []
    return {"listeners": lis, "outgoing": outg, "mcp_clients": cs, "local": sum(c["origin"] == "this desktop" for c in cs),
            "remote": sum(c["origin"] == "remote" for c in cs), "inbound": inb,
            "remote_access": [c for c in inb if c["kind"] != "other service"]}
