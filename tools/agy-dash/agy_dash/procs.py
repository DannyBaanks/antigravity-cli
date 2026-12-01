"""agy_dash.procs — split verbatim from agy_dashboard.py @ f255869 (Phase 1, no behaviour change)."""
from __future__ import annotations

import ctypes
import json
import os
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths as _paths
from . import tmuxctl as _tmuxctl


_ZIG_BUILD_FAILED_AT = 0.0  # negative cache: a failed `zig build` is not retried on every ~0.5 s refresh
_ZIG_BUILD_RETRY_SEC = 600.0

# Last process-scan outcome. A failed scan must never look like "no agy running": callers that would open
# a second writer or kill something check `scan_failed()` first.
SCAN_STATE: dict[str, object] = {"failed": False, "reason": ""}


def scan_failed() -> bool:
    return bool(SCAN_STATE.get("failed"))


def _mark_scan(failed: bool, reason: str = "") -> None:
    SCAN_STATE["failed"] = failed
    SCAN_STATE["reason"] = reason


def ensure_zig_core() -> bool:
    """Return True if `agy-fast-core` exists, compiling via `zig build` if missing."""
    global _ZIG_BUILD_FAILED_AT
    if _paths.ZIG_CORE_BIN.is_file() and os.access(_paths.ZIG_CORE_BIN, os.X_OK):
        return True
    if not shutil.which("zig") or not (_paths.ZIG_CORE_DIR / "build.zig").is_file():
        return False
    if _ZIG_BUILD_FAILED_AT and time.time() - _ZIG_BUILD_FAILED_AT < _ZIG_BUILD_RETRY_SEC:
        return False
    try:
        cp = subprocess.run(
            ["zig", "build", "-Drelease"],
            cwd=str(_paths.ZIG_CORE_DIR),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
        )
        built = _paths.ZIG_CORE_DIR / "zig-out" / "bin" / "agy-fast-core"
        if cp.returncode == 0 and built.is_file():
            tmp = _paths.ZIG_CORE_BIN.with_suffix(".tmp")
            shutil.copy2(built, tmp)
            os.chmod(tmp, 0o755)
            os.replace(tmp, _paths.ZIG_CORE_BIN)
            return True
    except Exception:
        pass
    _ZIG_BUILD_FAILED_AT = time.time()
    return False


def enable_ksm_memory_merge() -> bool:
    try:
        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        return libc.prctl(_paths.PR_SET_MEMORY_MERGE, 1, 0, 0, 0) == 0
    except Exception:
        return False


@dataclass
class ProcMemInfo:
    pid: int
    ppid: int = 0
    tty: str = "?"
    rss_kb: int = 0
    pss_kb: int = 0
    pss_anon_kb: int = 0
    shared_clean_kb: int = 0
    ksm_kb: int = 0
    swap_kb: int = 0
    active_children: list[str] = field(default_factory=list)
    in_dash: bool = False
    start_ticks: int = 0  # /proc/<pid>/stat starttime at scan time: a recycled PID never matches


def is_ancestor_pid(target_pid: int) -> bool:
    cur = os.getpid()
    seen: set[int] = set()
    while cur > 1 and cur not in seen:
        if cur == target_pid:
            return True
        seen.add(cur)
        try:
            stat_text = Path(f"/proc/{cur}/stat").read_text()
            after_comm = stat_text.rsplit(")", 1)[1].split()
            cur = int(after_comm[1])
        except Exception:
            break
    return False


def proc_start_ticks(pid: int, proc_root: Path = Path("/proc")) -> int:
    """Kernel start time of `pid` (field 22 of /proc/<pid>/stat); 0 if it does not exist or already exited
    (a zombie keeps its /proc entry until reaped, but it is dead)."""
    try:
        fields = (proc_root / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return 0 if fields[0] in ("Z", "X") else int(fields[19])
    except (OSError, ValueError, IndexError):
        return 0


def proc_identity(pid: int, proc_root: Path = Path("/proc")) -> tuple[str, str] | None:
    """(comm, starttime) or None if the process is gone or zombie."""
    try:
        stat = (proc_root / str(pid) / "stat").read_text()
    except OSError:
        return None
    lpar, rpar = stat.find("("), stat.rfind(")")
    if lpar < 0 or rpar < 0:
        return None
    comm = stat[lpar + 1 : rpar]
    fields = stat[rpar + 2 :].split()
    if len(fields) < 20 or fields[0] in ("Z", "X"):
        return None
    return comm, fields[19]


@dataclass
class ShellProc:
    pid: int
    age_s: float
    command: str


def _clk_tck() -> int:
    try:
        return os.sysconf("SC_CLK_TCK")
    except (ValueError, OSError):
        return 100


def proc_age_s(pid: int, proc_root: Path = Path("/proc")) -> float:
    ident = proc_identity(pid, proc_root)
    if ident is None:
        return 0.0
    try:
        uptime = float((proc_root / "uptime").read_text().split()[0])
        return max(0.0, uptime - int(ident[1]) / _clk_tck())
    except (OSError, ValueError, IndexError):
        return 0.0


_MCP_CFG_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], list[tuple[str, tuple[str, ...]]]]] = {}
_BUILTIN_NON_BLOCKING_BASES = frozenset({"isymcp-hub", "agy-fast-core"})
_BUILTIN_MCP_TOKENS = frozenset({"reverseport"})


def _mcp_config_paths() -> list[Path]:
    out = [_paths.HOME / ".gemini" / "config" / "mcp_config.json"]
    if _paths.ACCOUNTS_DIR.is_dir():
        try:
            for p in sorted(_paths.ACCOUNTS_DIR.glob("*/home/.gemini/config/mcp_config.json")):
                if p not in out:
                    out.append(p)
        except OSError:
            pass
    return out


def _load_mcp_server_signatures() -> list[tuple[str, tuple[str, ...]]]:
    """Return [(command_basename, args_tuple)] for configured stdio MCP servers (mtime-cached)."""
    cfg_paths = _mcp_config_paths()
    sig_list: list[tuple[str, int, int]] = []
    for p in cfg_paths:
        try:
            st = p.stat()
            sig_list.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    sig = tuple(sig_list)
    cached = _MCP_CFG_CACHE.get("all")
    if cached and cached[0] == sig:
        return cached[1]
    entries: list[tuple[str, tuple[str, ...]]] = []
    for p_str, _, _ in sig:
        try:
            data = json.loads(Path(p_str).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        if not isinstance(servers, dict):
            continue
        for srv in servers.values():
            if not isinstance(srv, dict) or srv.get("disabled"):
                continue
            cmd = str(srv.get("command") or "").strip()
            args = tuple(str(a) for a in (srv.get("args") or []) if str(a).strip())
            if cmd:
                entries.append((Path(cmd).name, args))
    _MCP_CFG_CACHE["all"] = (sig, entries)
    return entries


def is_mcp_server_argv(argv: list[str]) -> bool:
    """True if `argv` is an MCP stdio server / internal AGY helper (not a user background shell)."""
    if not argv:
        return False
    base = Path(argv[0]).name
    if base in _BUILTIN_NON_BLOCKING_BASES:
        return True
    # Match configured mcp_config.json stdio servers (e.g. `node .../reverseport mcp`, `isymcp-hub connect`)
    rest = argv[1:]
    for cfg_base, cfg_args in _load_mcp_server_signatures():
        if base == cfg_base:
            if not cfg_args:
                return True
            if len(rest) >= len(cfg_args) and all(
                rest[i] == cfg_args[i] or Path(rest[i]).name == Path(cfg_args[i]).name
                for i in range(len(cfg_args))
            ):
                return True
    # Fallback heuristic for node/python-launched MCP stdio servers like `.../reverseport mcp`
    if len(argv) >= 2:
        script_base = Path(argv[1]).name.lower()
        if script_base in _BUILTIN_MCP_TOKENS and ("mcp" in [a.lower() for a in argv[2:]]):
            return True
    return False


def live_conv_of_pid(pid: int, proc_root: Path = Path("/proc")) -> str:
    """Read `/proc/<pid>/fd/*` to find the live `presence/<conv_id>.lock` held by an `agy` process."""
    if not isinstance(pid, int) or pid <= 0:
        return ""
    fd_dir = proc_root / str(pid) / "fd"
    try:
        entries = list(fd_dir.iterdir())
    except OSError:
        return ""
    for fd in entries:
        try:
            target = os.readlink(fd)
        except OSError:
            continue
        if target.endswith(".lock") and "/presence/" in target:
            stem = Path(target).name[:-5]
            if len(stem) >= 8:
                return stem
    return ""


def _read_cmdline_argv(pid: int, proc_root: Path = Path("/proc")) -> list[str] | None:
    try:
        raw = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]


def _extract_shell_cmd(argv: list[str]) -> str:
    if not argv or is_mcp_server_argv(argv):
        return ""
    base = Path(argv[0]).name
    if len(argv) >= 3 and base in ("bash", "sh", "zsh") and argv[1] in ("-c", "-lc"):
        return " ".join(argv[2].split())
    return " ".join(" ".join(argv).split())


def shells_of(
    pid: int,
    active_children: list[str] | None = None,
    proc_root: Path = Path("/proc"),
) -> list[ShellProc]:
    """Child shells/commands that `pid` (an agy process) is running right now, oldest first."""
    kpids: set[int] = set()
    for item in active_children or []:
        if "(" in item and item.endswith(")"):
            cname, _, rest = item.rpartition("(")
            if cname in _BUILTIN_NON_BLOCKING_BASES:
                continue
            try:
                kpids.add(int(rest[:-1]))
            except ValueError:
                pass
    task_dir = proc_root / str(pid) / "task"
    if task_dir.is_dir():
        for cf in task_dir.glob("*/children"):
            try:
                for tok in cf.read_text().split():
                    kpids.add(int(tok))
            except (OSError, ValueError):
                continue
    out: list[ShellProc] = []
    for kpid in sorted(kpids):
        argv = _read_cmdline_argv(kpid, proc_root)
        if not argv:
            continue
        cmd = _extract_shell_cmd(argv)
        if cmd:
            out.append(ShellProc(kpid, proc_age_s(kpid, proc_root), cmd))
    out.sort(key=lambda sp: -sp.age_s)
    return out


def has_blocking_children(proc: ProcMemInfo, proc_root: Path = Path("/proc")) -> bool:
    """True if `proc` has active child processes that are NOT MCP servers, sandbox wrappers, or viewers."""
    if not proc.active_children:
        return False
    from . import sandbox as _sandbox
    sh = shells_of(proc.pid, proc.active_children, proc_root=proc_root)
    if sh:
        return any(_sandbox.blocks_close(s.command) for s in sh)
    # Only fall back to label inspection for synthetic unit-test children whose /proc/<kpid>/cmdline
    # does not exist; if a real child PID was read and filtered out as an MCP server, it does NOT block.
    for item in proc.active_children:
        if "(" in item and item.endswith(")"):
            cname, _, rest = item.rpartition("(")
            if cname in _BUILTIN_NON_BLOCKING_BASES:
                continue
            kpid_str = rest[:-1]
            if kpid_str.isdigit():
                argv = _read_cmdline_argv(int(kpid_str), proc_root)
                if argv is not None:
                    # Live process was readable and already filtered by shells_of (MCP/helper)
                    continue
        if _sandbox.blocks_close(item):
            return True
    return False


def _proc_is_agy(pid: int, proc_root: Path = Path("/proc")) -> bool:
    try:
        argv = (proc_root / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    # Exact basename: `agy-dash`, `agy-fast-core`, `agy-limited`, `agy_dashboard.py` are NOT agy.
    names = {"agy", Path(_paths.AGY_BIN).name}
    return any(Path(a.decode("utf-8", "replace")).name in names for a in argv[:2] if a)


def terminate_verified(
    proc: "ProcMemInfo",
    *,
    timeout_s: float = 8.0,
    proc_root: Path = Path("/proc"),
    kill_fn=None,
) -> tuple[bool, str]:
    """SIGTERM `proc` only if it is still the same `agy` process the scan saw, then wait until it is gone.

    Never kills an ancestor of this process, a recycled PID (start time changed) or a non-agy binary,
    and never escalates to SIGKILL: an agy that ignores SIGTERM is reported, not destroyed."""
    pid = proc.pid
    if pid <= 1 or (proc_root == Path("/proc") and is_ancestor_pid(pid)):
        return False, f"PID {pid} es esta misma sesión"
    cur = proc_start_ticks(pid, proc_root=proc_root)
    if cur == 0:
        return True, f"PID {pid} ya no existía"
    if not proc.start_ticks:
        return False, f"PID {pid}: hora de arranque desconocida en el escaneo; no se toca"
    if cur != proc.start_ticks:
        return False, f"PID {pid} fue reutilizado por otro proceso; no se toca"
    if not _proc_is_agy(pid, proc_root=proc_root):
        return False, f"PID {pid} ya no es agy; no se toca"
    killer = kill_fn or os.kill
    try:
        killer(pid, signal.SIGTERM)
    except OSError as e:
        return False, f"PID {pid}: {e}"
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if proc_start_ticks(pid, proc_root=proc_root) != cur:
            return True, f"PID {pid} cerrado"
        time.sleep(0.1)
    return False, f"PID {pid} no terminó en {timeout_s:.0f}s (sigue vivo)"


def zig_scan() -> tuple[int, dict[str, int], dict[str, list[ProcMemInfo]]]:
    """Call `agy-fast-core scan` (Zig) and parse its JSON in Python."""
    dash_server_pids = _tmuxctl._get_tmux_dash_server_pids()
    reason = "agy-fast-core no disponible (ni compilable)"
    if ensure_zig_core():
        try:
            cp = subprocess.run(
                [str(_paths.ZIG_CORE_BIN), "scan"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if cp.returncode == 0 and cp.stdout.strip():
                data = json.loads(cp.stdout)
                scan_us = int(data.get("scan_us", 0))
                ksm = data.get("ksm", {"run": 1, "pages_shared": 0, "pages_sharing": 0, "pages_scanned": 0})
                by_conv: dict[str, list[ProcMemInfo]] = {}
                for p in data.get("procs", []):
                    cid = p.get("conv_id") or ""
                    if not cid:
                        continue
                    kids: list[str] = []
                    for c in p.get("children", []):
                        if c.startswith("agy-fast-core("):
                            continue
                        if "(" in c and c.endswith(")"):
                            cname, _, rest = c.rpartition("(")
                            if cname in _BUILTIN_NON_BLOCKING_BASES:
                                continue
                            kpid_str = rest[:-1]
                            if kpid_str.isdigit():
                                kargv = _read_cmdline_argv(int(kpid_str))
                                if kargv and is_mcp_server_argv(kargv):
                                    continue
                        kids.append(c)
                    ppid = int(p.get("ppid", 0))
                    pinfo = ProcMemInfo(
                        pid=int(p["pid"]),
                        ppid=ppid,
                        tty=str(p.get("tty", "?")),
                        rss_kb=int(p.get("rss_kb", 0)),
                        pss_kb=int(p.get("pss_kb", 0)),
                        pss_anon_kb=int(p.get("pss_anon_kb", 0)),
                        shared_clean_kb=int(p.get("shared_clean_kb", 0)),
                        ksm_kb=int(p.get("ksm_kb", 0)),
                        swap_kb=int(p.get("swap_kb", 0)),
                        active_children=kids,
                        in_dash=(ppid in dash_server_pids),
                        start_ticks=proc_start_ticks(int(p["pid"])),
                    )
                    by_conv.setdefault(cid, []).append(pinfo)
                _mark_scan(False)
                return scan_us, ksm, by_conv
            reason = f"agy-fast-core scan rc={cp.returncode}"
        except subprocess.TimeoutExpired:
            reason = "agy-fast-core scan tardó >1.5s"
        except Exception as exc:
            reason = f"agy-fast-core scan: {type(exc).__name__}"
    _mark_scan(True, reason)
    return 0, {"run": 1, "pages_shared": 0, "pages_sharing": 0, "pages_scanned": 0}, {}
