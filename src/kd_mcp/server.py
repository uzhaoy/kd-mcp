from __future__ import annotations

import csv
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, ValidationError, model_validator

APP_NAME = "kd-mcp"
mcp = FastMCP(APP_NAME)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Ports used by the legacy single-server layout (kd-server.json); per-target ports must not collide with them.
_LEGACY_PORTS = {50000, 50055}
_TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class TargetConfig(BaseModel):
    """One fixed debug target (guest VM). kdnet_port/key go to the guest, server_port is the host-side remoting listener."""

    host: str
    kdnet_port: int = Field(ge=1, le=65535)
    key: str
    server_port: int = Field(ge=1, le=65535)


class KdConfig(BaseModel):
    kd_exe: str
    symbol_path: str | None = None
    default_transport: str = "net"
    # default_* are legacy single-target fields: still accepted so old configs load, but unused by the target path.
    default_port: int = 50000
    default_key: str | None = None
    default_target: str | None = None
    default_kdnet: str | None = None
    targets: dict[str, TargetConfig] = Field(default_factory=dict)
    state_file: str = r"C:\mcp-state\kd-session.json"
    startup_timeout_sec: int = 30
    command_timeout_sec: int = 60
    output_tail_chars: int = 200000
    auto_initial_break: bool = False
    continue_wait_sec: float = 5.0
    server_port: int = 50055
    remote_server: str = "127.0.0.1"
    server_state_file: str = r"C:\mcp-state\kd-server.json"
    workdir: str = r"C:\mcp-state\kd-work"
    server_startup_wait_sec: float = 1.0

    @model_validator(mode="after")
    def _validate_targets(self) -> "KdConfig":
        # Every kdnet_port and server_port must be unique across targets and must not reuse a legacy port.
        owners: dict[int, str] = {}
        for name, t in self.targets.items():
            if not _TARGET_NAME_RE.match(name):
                raise ValueError(f"Invalid target name {name!r}: use only letters, digits, '_' and '-'")
            for label, port in (("kdnet_port", t.kdnet_port), ("server_port", t.server_port)):
                if port in _LEGACY_PORTS:
                    raise ValueError(f"target {name!r} {label} {port} collides with legacy port (one of {sorted(_LEGACY_PORTS)})")
                if port in owners:
                    raise ValueError(f"target {name!r} {label} {port} is already used by {owners[port]}")
                owners[port] = f"{name!r} {label}"
        return self


class SecurityConfig(BaseModel):
    allowed_command_prefixes: list[str] = Field(default_factory=list)
    denied_patterns: list[str] = Field(default_factory=list)


class Config(BaseModel):
    kd: KdConfig
    security: SecurityConfig = Field(default_factory=SecurityConfig)


@dataclass
class KdSession:
    id: str
    process: subprocess.Popen
    output: list[str] = field(default_factory=list)
    q: queue.Queue[str] = field(default_factory=queue.Queue)
    started_at: float = field(default_factory=time.time)
    last_used: float = field(default_factory=time.time)
    command_line: list[str] = field(default_factory=list)
    command_lock: threading.RLock = field(default_factory=threading.RLock)
    prompt_seen: bool = False
    ready: bool = False


_sessions: dict[str, KdSession] = {}
_config_cache: Config | None = None
_PROMPT_RE = re.compile(r"(?:^|[\r\n])(?:\d+\s*:\s*)?(?:kd|lkd)>\s*", re.IGNORECASE)
_RUN_CONTROL_COMMANDS = {
    "g",
    "gh",
    "gn",
    "gc",
    "gu",
    "p",
    "ph",
    "pa",
    "pc",
    "pt",
    "t",
}


def _load_config() -> Config:
    global _config_cache
    if _config_cache is not None:
        return _config_cache
    cfg_path = os.environ.get("KD_MCP_CONFIG") or "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    try:
        cfg = Config.model_validate(raw)
    except ValidationError as e:
        raise RuntimeError(f"Invalid config file {cfg_path}: {e}") from e
    _config_cache = cfg
    return cfg


def _check_command_allowed(command: str) -> None:
    cfg = _load_config()
    low = command.lower().strip()
    for pat in cfg.security.denied_patterns:
        if pat.lower() in low:
            raise RuntimeError(f"KD command denied by policy: contains pattern {pat!r}")
    prefixes = cfg.security.allowed_command_prefixes
    if prefixes and not any(low.startswith(p.lower()) for p in prefixes):
        raise RuntimeError("KD command denied by policy: not in allowed_command_prefixes")


def _reader(sess: KdSession) -> None:
    assert sess.process.stdout is not None
    while True:
        chunk = sess.process.stdout.read(1)
        if chunk == "" and sess.process.poll() is not None:
            break
        if chunk:
            sess.output.append(chunk)
            sess.q.put(chunk)
            limit = _load_config().kd.output_tail_chars
            joined_len = sum(len(x) for x in sess.output)
            while joined_len > limit and len(sess.output) > 1:
                joined_len -= len(sess.output.pop(0))


def _drain_queue(sess: KdSession) -> None:
    while True:
        try:
            sess.q.get_nowait()
        except queue.Empty:
            return


def _wait_collect(sess: KdSession, timeout: float, prompt_hint: bool = True) -> tuple[str, bool]:
    deadline = time.time() + timeout
    chunks: list[str] = []
    prompt_seen = False
    while time.time() < deadline:
        try:
            item = sess.q.get(timeout=0.2)
            chunks.append(item)
            text = "".join(chunks)
            if prompt_hint and _PROMPT_RE.search(text):
                prompt_seen = True
                sess.prompt_seen = True
                sess.ready = True
                break
        except queue.Empty:
            if sess.process.poll() is not None:
                break
    return "".join(chunks), prompt_seen


def _is_run_control_command(command: str) -> bool:
    stripped = command.strip().lower()
    if not stripped:
        return False
    first = stripped.split()[0]
    return first in _RUN_CONTROL_COMMANDS


def _run_marker_script(sess: KdSession, command: str, timeout: float) -> tuple[str, bool]:
    marker = "KD_MCP_" + uuid.uuid4().hex
    begin = f"__{marker}_BEGIN__"
    done = f"__{marker}_DONE__"
    script = f".prefer_dml 0\n.echo {begin}\n{command.rstrip()}\n.echo {done}\n"
    assert sess.process.stdin is not None
    sess.process.stdin.write(script)
    sess.process.stdin.flush()

    deadline = time.time() + timeout
    chunks: list[str] = []
    found_done = False
    while time.time() < deadline:
        try:
            item = sess.q.get(timeout=0.2)
            chunks.append(item)
            text = "".join(chunks)
            if done in text:
                found_done = True
                sess.ready = True
                if _PROMPT_RE.search(text):
                    sess.prompt_seen = True
                break
        except queue.Empty:
            if sess.process.poll() is not None:
                break

    text = "".join(chunks)
    if begin in text and done in text:
        text = text.split(begin, 1)[1]
        text = text.split(done, 1)[0]
    return text.strip(), found_done


# Evidence logs (.logopen <file> ... .logclose in one command) also record this tool's own transport: the marker echoes, the
# .prefer_dml switch, the log open/close lines (host paths) and the remote-client prompt prefix "[HOST\user (tcp ...)] ".
# None of it is debugger output, so it is taken out of the closed file; every other line stays byte for byte.
_LOGOPEN_RE = re.compile(r"\.log(?:open|append)\s+(?:/[a-z]\s+)*(\"[^\"]+\"|[^\s;]+)", re.IGNORECASE)
_REMOTE_PREFIX_RE = re.compile(r"^\[[^\]\r\n]*\(tcp [^)\r\n]*\)\] ", re.MULTILINE)
_TRANSPORT_LINE_RE = re.compile(
    r"^(?:\d+: kd> )?(?:\.prefer_dml 0|\.echo _*KD_MCP_\S*|_*KD_MCP_\S*|\.log(?:open|append|close)\b.*"
    r"|Opened log file .*|Closing open log file .*|DML versions of commands (?:on|off) by default"
    r"|\S+ \(tcp [^)]*\) (?:connected|disconnected) at .*)\s*$",
    re.IGNORECASE,
)


_PREFIX_MIDLINE_RE = re.compile(r"(?m)(?<!^)(?=\[[^\]\r\n]*\(tcp [^)\r\n]*\)\] )")
_LOG_CMD_RE = re.compile(r";\s*\.log(?:open|append|close)\b[^;\r\n]*")


def _scrub_log_text(text: str) -> str:
    bom = "﻿" if text.startswith("﻿") else ""
    text = _PREFIX_MIDLINE_RE.sub("\n", text[len(bom):])   # a prompt glued to output that had no trailing newline
    text = _REMOTE_PREFIX_RE.sub("", text)
    out = []
    for line in text.splitlines(keepends=True):
        if _TRANSPORT_LINE_RE.match(line.rstrip("\r\n")):
            continue
        if re.match(r"\d+: kd> ", line):
            line = _LOG_CMD_RE.sub("", line)               # the echoed command keeps its debugger part only
        out.append(line)
    return bom + "".join(out)


def _scrub_closed_logs(command: str) -> list[str]:
    """Scrub the evidence logs a command opened and closed again (.logopen <file> ... .logclose)."""
    if ".logclose" not in command.lower():
        return []
    head = command[: command.lower().rfind(".logclose")]
    done: list[str] = []
    for m in _LOGOPEN_RE.finditer(head):
        p = Path(m.group(1).strip('"'))
        if p.name.lower().startswith("kd_server") or not p.is_file():
            continue                                   # the server's own running log is not evidence
        try:
            raw = p.read_bytes()
            enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
            text = raw.decode(enc, errors="replace")
            clean = _scrub_log_text(text)
            if clean != text:
                p.write_bytes(clean.encode(enc))
            done.append(str(p))
        except OSError:
            continue
    return done


def _probe_session_ready(sess: KdSession, timeout: float = 5.0) -> tuple[bool, str]:
    output, ok = _run_marker_script(sess, ".echo KD_MCP_READY", timeout)
    return ok, output


def _build_cmd(port: int, key: str, host: str | None = None) -> list[str]:
    cfg = _load_config().kd
    kd_exe = cfg.kd_exe
    if not Path(kd_exe).exists():
        raise RuntimeError(f"kd.exe not found: {kd_exe}")
    transport = _build_kdnet_transport(port, key, host)
    cmd = [kd_exe]
    if cfg.symbol_path:
        cmd += ["-y", cfg.symbol_path]
    cmd += ["-k", transport]
    return cmd


def _decode_bytes(data: bytes) -> str:
    for enc in ("utf-8", "utf-16-le", "cp949", "cp932", "latin-1"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode("utf-8", errors="replace")


def _state_dir() -> Path:
    # Per-target state files live next to the legacy kd-server.json (C:\mcp-state by default).
    return Path(_load_config().kd.server_state_file).parent


def _target_names() -> list[str]:
    return list(_load_config().kd.targets.keys())


def _resolve_target(target: str | None = None, session_id: str | None = None, allow_none: bool = False) -> str:
    """Map an explicit target (or a session_id equal to a target name) to a configured target name.

    There is deliberately no global "selected target": parallel agents drive different VMs at the same time.
    With no name, resolution succeeds only when exactly one target is configured (or returns "" if allow_none).
    A per-VM MCP entry pins its target with env KD_MCP_TARGET; an explicit different name is then refused.
    """
    targets = _load_config().kd.targets
    if not targets:
        raise RuntimeError("No targets configured. Add a kd.targets table to config.yaml.")
    pinned = os.environ.get("KD_MCP_TARGET") or None
    if pinned:
        if pinned not in targets:
            raise RuntimeError(f"KD_MCP_TARGET {pinned!r} is not a configured target; valid targets: {', '.join(targets)}")
        for given in (target, session_id):
            if given and given != pinned:
                raise RuntimeError(f"This kd-mcp instance is pinned to target {pinned!r}; {given!r} is not reachable from it.")
        return pinned
    name = target or session_id
    if target and session_id and target != session_id:
        raise RuntimeError(f"Conflicting target {target!r} and session_id {session_id!r}; session_id is the target name.")
    if not name:
        if len(targets) == 1:
            return next(iter(targets))
        if allow_none:
            return ""
        raise RuntimeError(f"target is required; valid targets: {', '.join(targets)}")
    if name not in targets:
        raise RuntimeError(f"Unknown target {name!r}; valid targets: {', '.join(targets)}")
    return name


def _target_cfg(name: str) -> TargetConfig:
    return _load_config().kd.targets[name]


def _server_state_path(target: str) -> Path:
    return _state_dir() / f"kd-server-{target}.json"


def _session_state_path(target: str) -> Path:
    # Written by winrm-mcp configure_kdnet() for the matching per-VM config.
    return _state_dir() / f"kd-session-{target}.json"


def _target_workdir(target: str) -> Path:
    return Path(_load_config().kd.workdir) / target


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _load_server_state(target: str) -> dict[str, Any]:
    return _read_json_file(_server_state_path(target))


def _load_legacy_state() -> dict[str, Any]:
    # Read-only: the pre-multi-target kd-server.json is reported but never written or killed from here.
    return _read_json_file(Path(_load_config().kd.server_state_file))


def _save_server_state(target: str, state: dict[str, Any]) -> None:
    path = _server_state_path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _port_from_kdnet(kdnet: str | None) -> int | None:
    m = re.search(r"port=(\d+)", kdnet or "")
    return int(m.group(1)) if m else None


def _state_ports(state: dict[str, Any]) -> set[int]:
    ports: set[int] = set()
    kport = state.get("kdnet_port") or _port_from_kdnet(state.get("kdnet"))
    if kport:
        ports.add(int(kport))
    if state.get("server_port"):
        ports.add(int(state["server_port"]))
    return ports


def _find_port_conflicts(target: str, kdnet_port: int | None, server_port: int) -> list[dict[str, Any]]:
    """Return running servers of other targets (and the legacy server) that already use these ports."""
    mine = {server_port}
    if kdnet_port:
        mine.add(int(kdnet_port))
    others: list[tuple[str, dict[str, Any]]] = [(n, _load_server_state(n)) for n in _target_names() if n != target]
    others.append(("legacy", _load_legacy_state()))
    conflicts: list[dict[str, Any]] = []
    for name, st in others:
        pid = st.get("server_pid")
        if not pid or not _is_pid_running(int(pid)):
            continue
        shared = sorted(mine & _state_ports(st))
        if shared:
            conflicts.append({"target": name, "server_pid": pid, "ports": shared})
    return conflicts


def _build_kdnet_transport(port: int, key: str, host: str | None = None) -> str:
    transport = f"net:port={port},key={key}"
    if host:
        transport += f",target={host}"
    return transport


def _build_remote_spec(
    remote_server: str | None = None,
    server_port: int | None = None,
    remote_spec: str | None = None,
    default_server_port: int | None = None,
) -> str:
    if remote_spec:
        return remote_spec
    cfg = _load_config().kd
    return f"tcp:server={remote_server or cfg.remote_server},port={int(server_port or default_server_port or cfg.server_port)}"


def _build_target_kdnet(target: str, port: int | None = None, key: str | None = None) -> str:
    # Table-driven KDNET string. No target= suffix: the guest may send from another NIC and port uniqueness is enough.
    t = _target_cfg(target)
    return _build_kdnet_transport(port or t.kdnet_port, key or t.key)


def _is_pid_running(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        cp = subprocess.run(
            ["tasklist", "/FI", f"PID eq {int(pid)}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=False,
            timeout=5,
        )
        out = _decode_bytes(cp.stdout)
        return str(pid) in out and "INFO:" not in out
    except Exception:
        return False


def _kill_pid(pid: int, force: bool = True) -> tuple[bool, str]:
    args = ["taskkill", "/PID", str(pid), "/T"]
    if force:
        args.append("/F")
    cp = subprocess.run(args, capture_output=True, text=False, timeout=15)
    output = (_decode_bytes(cp.stdout) + _decode_bytes(cp.stderr)).strip()
    return cp.returncode == 0, output


def _tail_file(path: Path, max_bytes: int = 65536) -> str:
    if not path.is_file():
        return ""
    size = path.stat().st_size
    with path.open("rb") as f:
        if size > max_bytes:
            f.seek(size - max_bytes)
        return _decode_bytes(f.read())


def _list_processes_by_names(names: list[str]) -> list[dict[str, Any]]:
    targets = {name.lower() for name in names}
    try:
        cp = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=False, timeout=10)
        rows = list(csv.reader(_decode_bytes(cp.stdout).splitlines()))
    except Exception as exc:
        return [{"error": str(exc)}]

    results: list[dict[str, Any]] = []
    for row in rows:
        if len(row) < 2:
            continue
        image = row[0].strip()
        pid_text = row[1].strip()
        if image.lower() not in targets:
            continue
        item: dict[str, Any] = {"image_name": image}
        if pid_text.isdigit():
            item["pid"] = int(pid_text)
        if len(row) > 3:
            item["session_name"] = row[2]
            item["session_num"] = row[3]
        if len(row) > 4:
            item["mem_usage"] = row[4]
        results.append(item)
    return results


def _reader_thread_bytes(stream: Any, outq: queue.Queue[bytes]) -> None:
    try:
        while True:
            chunk = stream.readline()
            if not chunk:
                break
            outq.put(chunk)
    except Exception as exc:
        outq.put(f"\n[reader-error] {exc}\n".encode("utf-8", errors="replace"))


def _send_ctrl_break_to_console_process(pid: int) -> tuple[bool, str]:
    # AttachConsole(pid) deadlocks when kd.exe holds the console lock inside
    # ReadConsoleInputW.  Instead inject a remote thread into kd.exe that calls
    # GenerateConsoleCtrlEvent(1, 0) from within its own console context.
    # kd.exe registers a Ctrl+Break handler that forwards the break to the hidden
    # owner over the KD remoting TCP channel.
    helper = (
        "import ctypes,struct,sys,time;"
        "pid=int(sys.argv[1]);"
        "k=ctypes.WinDLL('kernel32',use_last_error=True);"
        "k.GetModuleHandleW.restype=ctypes.c_void_p;"
        "k.GetProcAddress.restype=ctypes.c_void_p;"
        "k.GetProcAddress.argtypes=[ctypes.c_void_p,ctypes.c_char_p];"
        "hmod=k.GetModuleHandleW('kernel32.dll');"
        "fn=k.GetProcAddress(hmod,b'GenerateConsoleCtrlEvent')\n"
        "if not fn: print('GetProcAddress failed',ctypes.get_last_error()); sys.exit(4)\n"
        # x64 shellcode: sub rsp,0x28; mov ecx,1; xor edx,edx; movabs rax,<fn>; call rax; add rsp,0x28; xor eax,eax; ret
        "sc=bytearray([0x48,0x83,0xEC,0x28,0xB9,0x01,0x00,0x00,0x00,0x33,0xD2,0x48,0xB8]);"
        "sc+=struct.pack('<Q',fn);"
        "sc+=bytearray([0xFF,0xD0,0x48,0x83,0xC4,0x28,0x33,0xC0,0xC3]);"
        "k.OpenProcess.restype=ctypes.c_void_p;"
        "k.VirtualAllocEx.restype=ctypes.c_void_p;"
        "k.CreateRemoteThread.restype=ctypes.c_void_p;"
        "hp=k.OpenProcess(0x1F0FFF,False,pid)\n"
        "if not hp: print('OpenProcess failed',ctypes.get_last_error()); sys.exit(4)\n"
        "mem=k.VirtualAllocEx(hp,None,len(sc),0x3000,0x40)\n"
        "if not mem: k.CloseHandle(ctypes.c_void_p(hp)); print('VAlloc failed',ctypes.get_last_error()); sys.exit(4)\n"
        "wr=ctypes.c_size_t(0);"
        "k.WriteProcessMemory(hp,ctypes.c_void_p(mem),bytes(sc),len(sc),ctypes.byref(wr));"
        "ht=k.CreateRemoteThread(hp,None,0,ctypes.c_void_p(mem),None,0,None)\n"
        "if not ht: k.VirtualFreeEx(hp,ctypes.c_void_p(mem),0,0x8000); k.CloseHandle(ctypes.c_void_p(hp)); print('CRT failed',ctypes.get_last_error()); sys.exit(4)\n"
        "k.WaitForSingleObject(ctypes.c_void_p(ht),2000);"
        "k.CloseHandle(ctypes.c_void_p(ht));"
        "k.VirtualFreeEx(hp,ctypes.c_void_p(mem),0,0x8000);"
        "k.CloseHandle(ctypes.c_void_p(hp));"
        "print('injected GenerateConsoleCtrlEvent(1,0) into pid',pid);"
        "time.sleep(0.3)"
    )
    # stdin=DEVNULL: see _send_ctrl_break_to_server.
    cp = subprocess.run(
        [sys.executable, "-c", helper, str(pid)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=False,
        timeout=8,
        creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
    )
    output = (_decode_bytes(cp.stdout) + _decode_bytes(cp.stderr)).strip()
    if cp.returncode in (0, 0xC000013A, -1073741510):
        return True, output or f"GenerateConsoleCtrlEvent(1,0) injected into pid {pid}; helper exit {cp.returncode}"
    return False, output or f"helper exit {cp.returncode}: {output}"


def _send_ctrl_break_to_server(pid: int) -> tuple[bool, str]:
    # The hidden owner runs -noio with stdin from NUL, so it never holds the console input lock and AttachConsole is
    # safe here (unlike a visible -remote client). The owner was started with CREATE_NEW_PROCESS_GROUP, so its pid is
    # the group id; CTRL_BREAK to that group makes kd.exe send a KDNET break-in to the running target.
    helper = (
        "import ctypes,sys;"
        "pid=int(sys.argv[1]);"
        "k=ctypes.WinDLL('kernel32',use_last_error=True);"
        "k.FreeConsole()\n"
        "if not k.AttachConsole(pid): print('AttachConsole failed',ctypes.get_last_error()); sys.exit(4)\n"
        "k.SetConsoleCtrlHandler(None,True);"
        "ok=k.GenerateConsoleCtrlEvent(1,pid);"
        "err=ctypes.get_last_error();"
        "k.FreeConsole();"
        "print('GenerateConsoleCtrlEvent(CTRL_BREAK,%d) ok=%d err=%d'%(pid,ok,err));"
        "sys.exit(0 if ok else 4)"
    )
    # stdin=DEVNULL is required: otherwise the helper inherits this MCP server's stdio pipe, on which the MCP reader
    # thread has a synchronous ReadFile pending, and the helper's Python startup blocks querying stdin until the next
    # MCP message arrives (surfaced as the 8 s "helper timed out" even though the helper code is fine).
    try:
        cp = subprocess.run(
            [sys.executable, "-c", helper, str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=False,
            timeout=8,
            creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
        )
    except subprocess.TimeoutExpired:
        return False, f"server console break helper timed out (pid {pid})"
    output = (_decode_bytes(cp.stdout) + _decode_bytes(cp.stderr)).strip()
    return cp.returncode == 0, output or f"helper exit {cp.returncode}"


def _start_process(cmd: list[str]) -> KdSession:
    sid = uuid.uuid4().hex
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    p = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=flags,
    )
    sess = KdSession(id=sid, process=p, command_line=cmd)
    _sessions[sid] = sess
    t = threading.Thread(target=_reader, args=(sess,), daemon=True)
    t.start()
    return sess


def _session(session_id: str) -> KdSession:
    if session_id not in _sessions:
        raise RuntimeError("Unknown KD session_id")
    sess = _sessions[session_id]
    sess.last_used = time.time()
    return sess


def _server_session_summary(target: str, state: dict[str, Any] | None = None) -> dict[str, Any]:
    active_state = state if state is not None else _load_server_state(target)
    pid = active_state.get("server_pid")
    running = _is_pid_running(int(pid)) if pid else False
    t = _target_cfg(target)
    return {
        "session_id": target,
        "target": target,
        "host": t.host,
        "kdnet_port": t.kdnet_port,
        "server_port": t.server_port,
        "state_file": str(_server_state_path(target)),
        "server_pid": pid,
        "server_running": running,
        "remote_spec": active_state.get("remote_spec"),
        "kdnet": active_state.get("kdnet"),
        "log_path": active_state.get("log_path"),
        "started_at_unix": active_state.get("started_at_unix"),
        "last_remote_client_pid": active_state.get("last_remote_client_pid"),
    }


def _legacy_summary() -> dict[str, Any] | None:
    """Read-only summary of the pre-multi-target kd-server.json, or None if it has no tracked server."""
    state = _load_legacy_state()
    pid = state.get("server_pid")
    if not pid:
        return None
    return {
        "session_id": "kd-server",
        "legacy": True,
        "read_only": True,
        "server_pid": pid,
        "server_running": _is_pid_running(int(pid)),
        "remote_spec": state.get("remote_spec"),
        "kdnet": state.get("kdnet"),
        "server_port": state.get("server_port"),
        "log_path": state.get("log_path"),
        "started_at_unix": state.get("started_at_unix"),
        "state_file": _load_config().kd.server_state_file,
    }


def _require_tracked_server(target: str | None = None, session_id: str | None = None) -> tuple[str, dict[str, Any]]:
    name = _resolve_target(target, session_id)
    state = _load_server_state(name)
    pid = state.get("server_pid")
    if not pid:
        raise RuntimeError(f"No tracked KD remoting server for target {name!r}. Call start_kd(target={name!r}) or start_from_state(target={name!r}) first.")
    if not _is_pid_running(int(pid)):
        raise RuntimeError(f"Tracked KD remoting server pid {pid} for target {name!r} is not running. Restart it with start_kd(target={name!r}, restart_existing=true).")
    return name, state


def _probe_remoting_ready(target: str, timeout_sec: float = 3.0, command: str = ".echo KD_MCP_READY") -> dict[str, Any]:
    """Probe whether the hidden remoting owner is currently in a command-ready break state."""
    return kd_server_command(command=command, timeout_sec=timeout_sec, target=target)


@mcp.tool()
def health_check() -> dict[str, Any]:
    """Verify kd-mcp config and report the tracked remoting-owner state of every configured target."""
    cfg = _load_config().kd
    return {
        "ok": Path(cfg.kd_exe).exists() and bool(cfg.targets),
        "architecture": "remoting-first",
        "kd_exe": cfg.kd_exe,
        "symbol_path": cfg.symbol_path,
        "continue_wait_sec": cfg.continue_wait_sec,
        "remote_server": cfg.remote_server,
        "state_dir": str(_state_dir()),
        "target_names": _target_names(),
        "targets": {name: _server_session_summary(name) for name in cfg.targets},
        "legacy": _legacy_summary(),
        "legacy_direct_sessions": list(_sessions.keys()),
        "note": "Primary flow is hidden kd.exe -server ownership plus disposable/visible kd.exe -remote clients, one owner per target.",
    }


@mcp.tool()
def start_kd(
    port: int | None = None,
    key: str | None = None,
    target: str | None = None,
    kdnet: str | None = None,
    restart_existing: bool = False,
    break_on_connect: bool | None = None,
) -> dict[str, Any]:
    """Start the hidden kd.exe owner for one target (name from kd.targets). port/key/kdnet are optional overrides.
    break_on_connect defaults to config kd.auto_initial_break (kd -b). -b only breaks when the target connects while
    booting (reboot the guest after start_kd for an initial break); to stop an already running target call break_in()."""
    name = _resolve_target(target)
    if break_on_connect is None:
        break_on_connect = _load_config().kd.auto_initial_break
    res = start_kd_server(
        kdnet=kdnet,
        port=port,
        key=key,
        target=name,
        restart_existing=restart_existing,
        break_on_connect=break_on_connect,
        hidden=True,
        noio=True,
    )
    ready = False
    startup_probe: dict[str, Any] | None = None
    if res.get("status") == "started" and break_on_connect:
        try:
            startup_probe = _probe_remoting_ready(name, timeout_sec=max(3.0, float(_load_config().kd.command_timeout_sec) / 6.0), command=".echo KD_MCP_START_BREAK_READY")
            ready = startup_probe.get("status") == "ok"
        except Exception as exc:
            startup_probe = {"status": "probe_error", "error": str(exc)}
    res["session_id"] = name
    res["target"] = name
    res["mode"] = "remoting-owner"
    res["ready"] = ready
    res["prompt_seen"] = False
    res["startup_probe"] = startup_probe
    res["hint"] = (
        "The hidden owner does not expose a visible kd> prompt. Use ready/startup_probe or break_in() to confirm break state."
    )
    return res


def _read_session_state(name: str, state_file: str | None = None) -> tuple[Path, dict[str, Any]]:
    """Read and validate kd-session-<target>.json (winrm-kd-session-v1) against the target table."""
    path = Path(state_file) if state_file else _session_state_path(name)
    if not path.is_file():
        raise RuntimeError(f"State file not found: {path}")
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("schema") != "winrm-kd-session-v1":
        raise RuntimeError("Unsupported state file schema")
    t = _target_cfg(name)
    if state.get("guest_host") != t.host:
        raise RuntimeError(f"State file guest_host {state.get('guest_host')!r} does not match target {name!r} host {t.host!r}: {path}")
    if int(state.get("port", -1)) != t.kdnet_port:
        raise RuntimeError(f"State file port {state.get('port')!r} does not match target {name!r} kdnet_port {t.kdnet_port}: {path}")
    return path, state


@mcp.tool()
def start_from_state(target: str | None = None, state_file: str | None = None, restart_existing: bool = False) -> dict[str, Any]:
    """Start the hidden remoting owner for a target using kd-session-<target>.json written by winrm-mcp configure_kdnet."""
    name = _resolve_target(target)
    path, state = _read_session_state(name, state_file)
    res = start_kd(
        port=int(state["port"]),
        key=str(state["key"]),
        target=name,
        restart_existing=restart_existing,
    )
    res["state_file"] = str(path)
    res["state"] = {k: v for k, v in state.items() if k != "key"}
    if str(state["key"]) != _target_cfg(name).key:
        res["warning_key_mismatch"] = "State file key differs from kd.targets key; the state file key was used."
    return res


@mcp.tool()
def kd_command(
    session_id: str | None = None,
    command: str = "",
    timeout_sec: int | None = None,
    keep_client_on_timeout: bool = False,
    target: str | None = None,
) -> dict[str, Any]:
    """Run a command through a disposable kd.exe -remote client against the target's tracked hidden owner."""
    if not command.strip():
        raise RuntimeError("command is required")
    _check_command_allowed(command)
    name, _ = _require_tracked_server(target, session_id)
    res = kd_server_command(
        command=command,
        timeout_sec=float(timeout_sec) if timeout_sec is not None else None,
        keep_client_on_timeout=keep_client_on_timeout,
        target=name,
    )
    res["session_id"] = name
    res["target"] = name
    res["ready"] = res.get("status") == "ok"
    if res.get("status") != "ok" and not _is_run_control_command(command):
        res["hint"] = "If the target is still running, call break_in() first and then rerun the inspection command."
    return res


@mcp.tool()
def break_in(
    session_id: str | None = None,
    open_client_if_needed: bool = True,
    connect_wait_sec: float = 1.5,
    probe_timeout_sec: float = 3.0,
    probe_retries: int = 3,
    target: str | None = None,
) -> dict[str, Any]:
    """Break a running target: Ctrl+Break to the hidden owner's console (primary), then through a visible kd.exe -remote
    client (fallback), probing after each whether the server is command-ready."""
    name, state = _require_tracked_server(target, session_id)

    def probe_ready() -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
        attempts: list[dict[str, Any]] = []
        last: dict[str, Any] | None = None
        if probe_timeout_sec <= 0:
            return False, None, attempts
        time.sleep(max(connect_wait_sec, 0.5))
        for attempt in range(max(1, probe_retries)):
            last = kd_server_command(command=".echo KD_MCP_BREAK_READY", timeout_sec=probe_timeout_sec, target=name)
            attempts.append({"attempt": attempt + 1, "status": last.get("status"), "client_pid": last.get("client_pid")})
            if last.get("status") == "ok":
                return True, last, attempts
            time.sleep(0.5)
        return False, last, attempts

    methods: list[dict[str, Any]] = []
    ok, message = _send_ctrl_break_to_server(int(state["server_pid"]))
    ready, probe, probe_attempts = probe_ready() if ok else (False, None, [])
    methods.append({"method": "server_console_ctrl_break", "sent": ok, "ready": ready, "message": message})
    sent: dict[str, Any] = {}
    if not ready:
        try:
            sent = break_remote_client(
                client_pid=None,
                open_client_if_needed=open_client_if_needed,
                connect_wait_sec=connect_wait_sec,
                target=name,
            )
        except Exception as exc:
            sent = {"status": "failed", "message": str(exc)}
        if sent.get("status") == "sent":
            ready, probe, probe_attempts = probe_ready()
        methods.append({"method": "remote_client_ctrl_break", "sent": sent.get("status") == "sent", "ready": ready,
                        "message": sent.get("message")})
    used = next((m for m in methods if m["ready"]), methods[-1])
    return {
        "session_id": name,
        "target": name,
        "status": "sent" if used["sent"] else "failed",
        "sent_break": used["sent"],
        "ready": ready,
        "prompt_seen": False,
        "break_method": used["method"],
        "methods_tried": methods,
        "client_pid": sent.get("client_pid"),
        "opened_client": sent.get("opened_client"),
        "message": used["message"],
        "probe": probe,
        "probe_attempts": probe_attempts,
        "note": "The hidden owner has no visible kd> prompt. ready=true means a remote probe command completed after break. "
                "The target stays paused (WinRM down) until continue_go().",
    }


@mcp.tool()
def continue_go(session_id: str | None = None, wait_sec: float | None = None, timeout_sec: float = 2.0, target: str | None = None) -> dict[str, Any]:
    """Send the KD 'g' command through a disposable remote client, then optionally wait before returning."""
    name, _ = _require_tracked_server(target, session_id)
    cfg = _load_config().kd
    wait = cfg.continue_wait_sec if wait_sec is None else wait_sec
    raw = kd_server_command(command="g", timeout_sec=timeout_sec, target=name)
    if wait and wait > 0:
        time.sleep(wait)
    return {
        "session_id": name,
        "target": name,
        "status": "continued" if raw.get("status") in {"ok", "timeout"} else raw.get("status"),
        "command_result": raw,
        "ready": False,
        "waited_sec": wait,
        "note": "Target continued. The disposable remote client may time out after g; that is expected.",
        "winrm_hint": "Retry WinRM only after the guest has resumed and the wait has elapsed.",
    }


@mcp.tool()
def resume_for_winrm(session_id: str | None = None, wait_sec: float | None = None, timeout_sec: float = 2.0, target: str | None = None) -> dict[str, Any]:
    """Continue from a KD break/bp state and wait so WinRM has time to respond again."""
    cfg = _load_config().kd
    wait = cfg.continue_wait_sec if wait_sec is None else wait_sec
    res = continue_go(session_id=session_id, wait_sec=wait, timeout_sec=timeout_sec, target=target)
    res["winrm_retry_hint"] = "KD break state pauses the guest kernel and network stack. Retry WinRM after this wait."
    return res


@mcp.tool()
def read_output(session_id: str | None = None, tail_chars: int | None = None, target: str | None = None) -> dict[str, Any]:
    """Return the hidden owner log tail instead of a direct-console buffer."""
    name, state = _require_tracked_server(target, session_id)
    active_log_path = state.get("log_path")
    if not active_log_path:
        raise RuntimeError(f"Tracked KD server for target {name!r} has no log_path recorded.")
    text = _tail_file(Path(active_log_path), max_bytes=65536)
    if tail_chars:
        text = text[-tail_chars:]
    return {
        "session_id": name,
        "target": name,
        "log_path": active_log_path,
        "output": text,
        "server_running": True,
        "prompt_seen": False,
        "ready": False,
    }


@mcp.tool()
def stop_kd(session_id: str | None = None, terminate_target: bool = False, force: bool = True, target: str | None = None) -> dict[str, Any]:
    """Stop the target's tracked hidden owner process without sending q into the shared debug session."""
    name = _resolve_target(target, session_id)
    res = stop_kd_server(force=force, target=name)
    res["session_id"] = name
    res["target"] = name
    if terminate_target:
        res["note"] = "terminate_target is ignored in remoting-first mode to avoid sending q/qd into a shared session."
    return res


@mcp.tool()
def list_sessions() -> dict[str, Any]:
    """List the remoting owner of every configured target, the read-only legacy kd-server.json entry, and leftover legacy direct sessions."""
    sessions: list[dict[str, Any]] = [_server_session_summary(name) for name in _target_names()]
    legacy = _legacy_summary()
    if legacy:
        sessions.append(legacy)
    sessions.extend(
        {
            "session_id": sid,
            "pid": s.process.pid,
            "alive": s.process.poll() is None,
            "started_at_unix": s.started_at,
            "last_used_unix": s.last_used,
            "command_line": s.command_line,
            "prompt_seen": s.prompt_seen,
            "ready": s.ready,
            "mode": "legacy-direct",
        }
        for sid, s in _sessions.items()
    )
    return {"sessions": sessions}


@mcp.tool()
def start_kd_server(
    kdnet: str | None = None,
    port: int | None = None,
    key: str | None = None,
    target: str | None = None,
    server_port: int | None = None,
    remote_server: str | None = None,
    symbol_path: str | None = None,
    hidden: bool = True,
    noio: bool = True,
    break_on_connect: bool | None = None,
    restart_existing: bool = False,
    startup_wait_sec: float | None = None,
    initial_commands: str | list[str] | None = None,
    log_path: str | None = None,
    workdir: str | None = None,
) -> dict[str, Any]:
    """Start a hidden kd.exe owner process with debugger remoting enabled for one target (name from kd.targets).
    break_on_connect defaults to config kd.auto_initial_break."""
    cfg = _load_config().kd
    name = _resolve_target(target)
    if break_on_connect is None:
        break_on_connect = cfg.auto_initial_break
    tcfg = _target_cfg(name)
    state = _load_server_state(name)

    kd_path = cfg.kd_exe
    if not Path(kd_path).exists():
        raise RuntimeError(f"kd.exe not found: {kd_path}")

    # Table-driven KDNET string; an explicit kdnet override wins, port/key override individual fields.
    kdnet_value = kdnet or _build_target_kdnet(name, port, key)
    active_kdnet_port = _port_from_kdnet(kdnet_value)
    active_server_port = int(server_port or tcfg.server_port)

    old_pid = state.get("server_pid")
    old_running = bool(old_pid) and _is_pid_running(int(old_pid))
    if old_running and not restart_existing:
        return {
            "status": "already_running",
            "session_id": name,
            "target": name,
            "mode": "remoting-owner",
            "server_pid": old_pid,
            "state": state,
            "hint": "Pass restart_existing=true to replace the tracked kd server.",
        }

    # Another target's (or the legacy) running server must not share a kdnet/remoting port.
    conflicts = _find_port_conflicts(name, active_kdnet_port, active_server_port)
    if conflicts:
        raise RuntimeError(f"Port conflict starting target {name!r} (kdnet_port={active_kdnet_port}, server_port={active_server_port}): {conflicts}")

    if old_running:
        _kill_pid(int(old_pid), force=True)
        time.sleep(0.5)

    active_workdir = Path(workdir) if workdir else _target_workdir(name)
    active_workdir.mkdir(parents=True, exist_ok=True)
    logs_dir = active_workdir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir = active_workdir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    active_remote_server = remote_server or cfg.remote_server
    server_transport = f"tcp:port={active_server_port}"
    remote_spec = _build_remote_spec(active_remote_server, active_server_port, None)
    active_log_path = Path(log_path) if log_path else logs_dir / f"kd_server_{time.strftime('%Y-%m-%d_%H-%M-%S')}.log"
    active_log_path.parent.mkdir(parents=True, exist_ok=True)

    cmd = [kd_path, "-server", server_transport]
    if noio:
        cmd.append("-noio")
    if symbol_path or cfg.symbol_path:
        cmd.extend(["-y", symbol_path or cfg.symbol_path or ""])
    if break_on_connect:
        cmd.append("-b")
    if initial_commands:
        init = initial_commands if isinstance(initial_commands, str) else "; ".join(str(x) for x in initial_commands)
        cmd.extend(["-c", init])
    cmd.extend(["-k", kdnet_value, "-logo", str(active_log_path)])

    creationflags = CREATE_NEW_PROCESS_GROUP
    creationflags |= CREATE_NO_WINDOW if hidden else CREATE_NEW_CONSOLE
    proc = subprocess.Popen(
        cmd,
        cwd=str(active_workdir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )

    new_state = {
        "target": name,
        "host": tcfg.host,
        "server_pid": proc.pid,
        "kd_path": kd_path,
        "kdnet": kdnet_value,
        "kdnet_port": active_kdnet_port,
        "server_port": active_server_port,
        "remote_server": active_remote_server,
        "remote_spec": remote_spec,
        "workdir": str(active_workdir),
        "log_path": str(active_log_path),
        "hidden": hidden,
        "noio": noio,
        "started_at_unix": time.time(),
        "command_line": cmd,
    }
    _save_server_state(name, new_state)
    time.sleep(startup_wait_sec if startup_wait_sec is not None else cfg.server_startup_wait_sec)
    return {
        "status": "started" if _is_pid_running(proc.pid) else "exited_early",
        "session_id": name,
        "mode": "remoting-owner",
        "server_pid": proc.pid,
        "remote_spec": remote_spec,
        "log_path": str(active_log_path),
        "command_line": cmd,
        "log_tail": _tail_file(active_log_path, 8192),
        "target": name,
        "target_host": tcfg.host,
        "kdnet": kdnet_value,
        "warning": "Do not attach another KD owner directly to the same KDNET target while this hidden server is running.",
    }


@mcp.tool()
def start_kd_server_from_state(
    target: str | None = None,
    state_file: str | None = None,
    server_port: int | None = None,
    remote_server: str | None = None,
    restart_existing: bool = False,
    hidden: bool = True,
    noio: bool = True,
) -> dict[str, Any]:
    """Start the hidden kd.exe remoting server for a target using kd-session-<target>.json from winrm-mcp."""
    name = _resolve_target(target)
    path, state = _read_session_state(name, state_file)
    res = start_kd_server(
        port=int(state["port"]),
        key=str(state["key"]),
        target=name,
        server_port=server_port,
        remote_server=remote_server,
        restart_existing=restart_existing,
        hidden=hidden,
        noio=noio,
    )
    res["state_file"] = str(path)
    res["state"] = {k: v for k, v in state.items() if k != "key"}
    if str(state["key"]) != _target_cfg(name).key:
        res["warning_key_mismatch"] = "State file key differs from kd.targets key; the state file key was used."
    return res


@mcp.tool()
def kd_server_status(target: str | None = None) -> dict[str, Any]:
    """Return tracked hidden kd.exe server state and local process status. Without target, report every target plus the read-only legacy entry."""
    if not target:
        return {
            "targets": {name: _server_session_summary(name) for name in _target_names()},
            "legacy": _legacy_summary(),
            "known_kd_processes": _list_processes_by_names(["kd.exe", "windbg.exe"]),
        }
    name = _resolve_target(target)
    state = _load_server_state(name)
    status = dict(state)
    pid = state.get("server_pid")
    status["session_id"] = name
    status["target"] = name
    status["server_running"] = _is_pid_running(int(pid)) if pid else False
    status["server_state_file"] = str(_server_state_path(name))
    status["known_kd_processes"] = _list_processes_by_names(["kd.exe", "windbg.exe"])
    if state.get("log_path"):
        status["log_tail"] = _tail_file(Path(state["log_path"]), 8192)
    return status


@mcp.tool()
def stop_kd_server(pid: int | None = None, force: bool = True, target: str | None = None) -> dict[str, Any]:
    """Stop a target's tracked hidden kd.exe server process. An explicit pid may be given instead of a target."""
    if pid and not target:
        # Explicit pid: clear whichever target's state tracked it, if any.
        name = next((n for n in _target_names() if _load_server_state(n).get("server_pid") == int(pid)), None)
    else:
        name = _resolve_target(target)
    state = _load_server_state(name) if name else {}
    active_pid = int(pid or state.get("server_pid") or 0)
    if not active_pid:
        return {"status": "no_tracked_server", "session_id": name, "target": name}
    if pid and name:
        # Never kill another target's tracked server through this target's name.
        for other in _target_names():
            if other != name and _load_server_state(other).get("server_pid") == active_pid:
                raise RuntimeError(f"pid {active_pid} is the tracked server of target {other!r}, not {name!r}")
    if not _is_pid_running(active_pid):
        if name and state.get("server_pid") == active_pid:
            state["server_pid"] = None
            state["last_remote_client_pid"] = None
            _save_server_state(name, state)
        return {"status": "not_running", "session_id": name, "target": name, "server_pid": active_pid}
    ok, output = _kill_pid(active_pid, force=force)
    if ok and name and state.get("server_pid") == active_pid:
        state["server_pid"] = None
        state["last_remote_client_pid"] = None
        _save_server_state(name, state)
    return {"status": "stopped" if ok else "failed", "session_id": name, "target": name, "server_pid": active_pid, "output": output}


@mcp.tool()
def kd_server_command(
    command: str,
    timeout_sec: float | None = None,
    remote_spec: str | None = None,
    remote_server: str | None = None,
    server_port: int | None = None,
    keep_client_on_timeout: bool = False,
    append_quit: bool = False,
    target: str | None = None,
) -> dict[str, Any]:
    """Run a debugger command through a disposable kd.exe -remote client against the target's hidden owner."""
    # An explicit remote_spec/server_port fully addresses a server, so a target is optional only then.
    # remote_server alone would fall back to a default port, which is never safe with several targets.
    explicit_addr = bool(remote_spec or server_port)
    name = _resolve_target(target, allow_none=explicit_addr)
    state = _load_server_state(name) if name else {}
    if not explicit_addr and not remote_server:
        _require_tracked_server(name)
    kd_path = _load_config().kd.kd_exe
    if not Path(kd_path).exists():
        raise RuntimeError(f"kd.exe not found: {kd_path}")
    default_port = _target_cfg(name).server_port if name else None
    active_remote_spec = _build_remote_spec(
        remote_server or state.get("remote_server"),
        server_port or state.get("server_port"),
        remote_spec or (None if (remote_server or server_port) else state.get("remote_spec")),
        default_port,
    )
    timeout = timeout_sec if timeout_sec is not None else _load_config().kd.command_timeout_sec
    marker = "KD_MCP_" + uuid.uuid4().hex
    begin = f"__{marker}_BEGIN__"
    done = f"__{marker}_DONE__"
    script = f".prefer_dml 0\n.echo {begin}\n{command}\n.echo {done}\n"
    if append_quit:
        script += "q\n"

    proc = subprocess.Popen(
        [kd_path, "-remote", active_remote_spec],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
    )
    assert proc.stdin is not None
    assert proc.stdout is not None
    outq: queue.Queue[bytes] = queue.Queue()
    reader = threading.Thread(target=_reader_thread_bytes, args=(proc.stdout, outq), daemon=True)
    reader.start()
    proc.stdin.write(script.encode("utf-8"))
    proc.stdin.flush()

    deadline = time.monotonic() + timeout
    raw = bytearray()
    found_begin = False
    found_done = False
    timed_out = False

    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        try:
            chunk = outq.get(timeout=min(0.2, remaining))
            raw.extend(chunk)
            text = _decode_bytes(bytes(raw))
            found_begin = found_begin or begin in text
            if done in text:
                found_done = True
                break
        except queue.Empty:
            if proc.poll() is not None:
                break

    if keep_client_on_timeout and timed_out:
        client_status = "left_running"
    else:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
        client_status = "terminated"

    try:
        while True:
            raw.extend(outq.get_nowait())
    except queue.Empty:
        pass

    scrubbed = _scrub_closed_logs(command)

    return {
        "scrubbed_logs": scrubbed,
        "status": "ok" if found_done else ("timeout" if timed_out else "ended_without_marker"),
        "session_id": name or None,
        "target": name or None,
        "remote_spec": active_remote_spec,
        "client_pid": proc.pid,
        "client_status": client_status,
        "exit_code": proc.poll(),
        "found_begin": found_begin,
        "found_done": found_done,
        "timed_out": timed_out,
        "timeout_sec": timeout,
        "command": command,
        "output": _decode_bytes(bytes(raw)),
        "warning": "Commands like 'g' can naturally run until the next break and may time out when executed through disposable remote clients.",
    }


@mcp.tool()
def kd_server_script(
    script_text: str | None = None,
    script_path: str | None = None,
    timeout_sec: float | None = None,
    remote_spec: str | None = None,
    remote_server: str | None = None,
    server_port: int | None = None,
    workdir: str | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    """Run a WinDbg script through the target's hidden remoting server."""
    explicit_addr = bool(remote_spec or server_port)
    name = _resolve_target(target, allow_none=explicit_addr)
    state = _load_server_state(name) if name else {}
    if workdir:
        active_workdir = Path(workdir)
    elif state.get("workdir"):
        active_workdir = Path(state["workdir"])
    elif name:
        active_workdir = _target_workdir(name)
    else:
        active_workdir = Path(_load_config().kd.workdir)
    scripts_dir = active_workdir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    if script_text:
        active_script_path = scripts_dir / f"kd_mcp_script_{time.strftime('%Y-%m-%d_%H-%M-%S')}_{uuid.uuid4().hex[:8]}.txt"
        active_script_path.write_text(script_text, encoding="utf-8")
    elif script_path:
        active_script_path = Path(script_path)
    else:
        raise RuntimeError("script_text or script_path is required")
    res = kd_server_command(
        command=f"$$><{active_script_path}",
        timeout_sec=timeout_sec,
        remote_spec=remote_spec,
        remote_server=remote_server,
        server_port=server_port,
        target=name or None,
    )
    res["script_path"] = str(active_script_path)
    return res


@mcp.tool()
def read_kd_server_log(log_path: str | None = None, max_bytes: int = 65536, target: str | None = None) -> dict[str, Any]:
    """Tail the hidden kd.exe server log of a target (or an explicit log_path)."""
    name = _resolve_target(target, allow_none=bool(log_path))
    active_log_value = log_path or _load_server_state(name).get("log_path")
    if not active_log_value:
        raise RuntimeError(f"No log_path supplied and no tracked server log exists for target {name!r}.")
    active_log_path = Path(active_log_value)
    return {"target": name or None, "log_path": str(active_log_path), "max_bytes": max_bytes, "text": _tail_file(active_log_path, max_bytes)}


@mcp.tool()
def open_remote_client(
    remote_spec: str | None = None,
    remote_server: str | None = None,
    server_port: int | None = None,
    workdir: str | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    """Open a visible kd.exe -remote client without owning the KDNET session."""
    name, state = _require_tracked_server(target)
    kd_path = _load_config().kd.kd_exe
    active_remote_spec = _build_remote_spec(
        remote_server or state.get("remote_server"),
        server_port or state.get("server_port"),
        remote_spec or (None if (remote_server or server_port) else state.get("remote_spec")),
        _target_cfg(name).server_port,
    )
    active_workdir = Path(workdir or state.get("workdir") or _target_workdir(name))
    active_workdir.mkdir(parents=True, exist_ok=True)
    cmd = [kd_path, "-remote", active_remote_spec]
    proc = subprocess.Popen(cmd, cwd=str(active_workdir), creationflags=CREATE_NEW_CONSOLE | CREATE_NEW_PROCESS_GROUP)
    state["last_remote_client_pid"] = proc.pid
    state["last_remote_client_started_at_unix"] = time.time()
    _save_server_state(name, state)
    return {"status": "opened", "session_id": name, "target": name, "client_pid": proc.pid, "remote_spec": active_remote_spec, "command_line": cmd}


@mcp.tool()
def break_remote_client(
    client_pid: int | None = None,
    open_client_if_needed: bool = True,
    connect_wait_sec: float = 1.0,
    remote_spec: str | None = None,
    remote_server: str | None = None,
    server_port: int | None = None,
    target: str | None = None,
) -> dict[str, Any]:
    """Send Ctrl+Break through a visible remote kd client. The hidden server remains the owner."""
    name, state = _require_tracked_server(target)
    active_pid = client_pid or state.get("last_remote_client_pid")
    opened = None
    if not active_pid or not _is_pid_running(int(active_pid)):
        if open_client_if_needed:
            opened = open_remote_client(remote_spec=remote_spec, remote_server=remote_server, server_port=server_port, target=name)
            active_pid = opened["client_pid"]
            time.sleep(connect_wait_sec)
        else:
            raise RuntimeError("No running remote client is available for Ctrl+Break.")
    ok, message = _send_ctrl_break_to_console_process(int(active_pid))
    return {
        "status": "sent" if ok else "failed",
        "session_id": name,
        "target": name,
        "client_pid": int(active_pid),
        "opened_client": opened,
        "message": message,
        "note": "This sends Ctrl+Break to a visible remote kd client. The hidden kd server remains the session owner.",
    }


@mcp.tool()
def list_kd_processes() -> dict[str, Any]:
    """List local kd.exe and WinDbg processes, labeled with the target (or legacy server) whose tracked owner pid they are."""
    owners: dict[int, str] = {}
    for name in _target_names():
        pid = _load_server_state(name).get("server_pid")
        if pid:
            owners[int(pid)] = name
    legacy_pid = _load_legacy_state().get("server_pid")
    if legacy_pid:
        owners[int(legacy_pid)] = "legacy"
    processes = _list_processes_by_names(["kd.exe", "windbg.exe"])
    for p in processes:
        if p.get("pid") in owners:
            p["owner_target"] = owners[p["pid"]]
    return {"processes": processes}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
