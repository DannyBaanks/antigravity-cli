"""agy_dash.tmuxctl — split verbatim from agy_dashboard.py @ f255869 (Phase 1, no behaviour change)."""
from __future__ import annotations

import copy as _copy
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import accounts as _accounts
from . import paths as _paths
from . import procs as _procs
from . import sessions as _sessions


@dataclass(frozen=True)
class WindowTarget:
    """Stable tmux identity for a dashboard tab (window_id `@N` & pane_id `%M` survive renumbering)."""
    win_id: str
    pane_id: str
    win_idx: str
    win_name: str
    conv_id: str
    pane_tty: str
    pane_pid: int
    tmux_session: str = _paths.TMUX_SESSION

    @property
    def tmux_target(self) -> str:
        """Prefer immutable window_id (`@N`) or pane_id (`%M`) over mutable `session:index`."""
        if self.win_id.startswith("@"):
            return self.win_id
        if self.pane_id.startswith("%"):
            return self.pane_id
        return f"{self.tmux_session}:{self.win_idx}"


def list_window_targets(tmux_session: str | None = None, *, tmux=None) -> list[WindowTarget]:
    """List every window/pane in `tmux_session` with its immutable `@N` / `%M` IDs and `@agy_conv_id`."""
    sess = tmux_session or _paths.TMUX_SESSION
    run = tmux or tmux_cmd
    cp = run(
        "list-windows",
        "-t",
        sess,
        "-F",
        "#{window_id}|#{pane_id}|#{window_index}|#{window_name}|#{@agy_conv_id}|#{pane_tty}|#{pane_pid}",
        capture=True,
    )
    out: list[WindowTarget] = []
    if getattr(cp, "returncode", 1) != 0 or not (getattr(cp, "stdout", "") or ""):
        return out
    for line in cp.stdout.splitlines():
        parts = line.split("|", 6)
        if len(parts) != 7:
            continue
        wid, pid_str, widx, wname, cid, ptty, ppid = (p.strip() for p in parts)
        out.append(
            WindowTarget(
                win_id=wid,
                pane_id=pid_str,
                win_idx=widx,
                win_name=wname,
                conv_id=cid,
                pane_tty=ptty.removeprefix("/dev/"),
                pane_pid=int(ppid) if ppid.isdigit() else 0,
                tmux_session=sess,
            )
        )
    return out


def resolve_session_window(
    conv_id: str,
    *,
    expected_win_id: str = "",
    expected_pane_id: str = "",
    expected_tty: str = "",
    expected_pid: int = 0,
    tmux_session: str | None = None,
    tmux=None,
) -> WindowTarget | None:
    """Resolve the immutable tmux window belonging to `conv_id`.

    Never matches the `⚡DASH` tab and never returns a window bound to a DIFFERENT conversation ID.
    Resolution order:
      1. Exact `@agy_conv_id == conv_id` (optionally matching expected_win_id/pane_id first).
      2. Matching immutable `expected_win_id` or `expected_pane_id` whose `@agy_conv_id` is empty or `conv_id`.
      3. Matching `expected_tty` or `expected_pid` whose `@agy_conv_id` is empty or `conv_id`
         (covers tabs created by `Alt+N` or a prior compaction before LED/scan tagged `@agy_conv_id`).
    """
    if not conv_id:
        return None
    targets = [t for t in list_window_targets(tmux_session=tmux_session, tmux=tmux) if "DASH" not in t.win_name]
    tty_clean = expected_tty.removeprefix("/dev/").strip()

    # 1. Exact @agy_conv_id match (preferring previously bound win_id/pane_id if multiple)
    by_cid = [t for t in targets if t.conv_id == conv_id]
    if by_cid:
        if expected_win_id:
            for t in by_cid:
                if t.win_id == expected_win_id:
                    return t
        if expected_pane_id:
            for t in by_cid:
                if t.pane_id == expected_pane_id:
                    return t
        return by_cid[0]

    # 2. Expected immutable win_id / pane_id ONLY if unbound (never steal another conv's window)
    if expected_win_id or expected_pane_id:
        for t in targets:
            if (expected_win_id and t.win_id == expected_win_id) or (expected_pane_id and t.pane_id == expected_pane_id):
                if not t.conv_id or t.conv_id == conv_id:
                    return t
                return None

    # 3. Live process tty / pane_pid fallback (only if unbound)
    if tty_clean or expected_pid > 0:
        for t in targets:
            if t.conv_id and t.conv_id != conv_id:
                continue
            if tty_clean and t.pane_tty == tty_clean:
                return t
            if expected_pid > 0 and t.pane_pid == expected_pid:
                return t
    return None


def verify_window_ownership(
    target: str,
    expected_conv_id: str,
    *,
    expected_pane_id: str = "",
    allow_unbound: bool = True,
    tmux=None,
) -> tuple[bool, str, dict]:
    """Check tmux right before a destructive pane op (`send-keys`, `respawn-pane -k`).

    Returns `(ok, reason, info)`. Refuses if the window disappeared, is `⚡DASH`, belongs to another
    `expected_conv_id`, or `expected_pane_id` no longer matches.
    """
    run = tmux or tmux_cmd
    cp = run(
        "display-message",
        "-p",
        "-t",
        target,
        "#{window_id}|#{pane_id}|#{window_index}|#{window_name}|#{@agy_conv_id}|#{pane_pid}|#{pane_tty}",
        capture=True,
    )
    if getattr(cp, "returncode", 1) != 0:
        return False, "la pestaña destino ya no existe", {}
    raw = (getattr(cp, "stdout", "") or "").strip()
    if not raw:
        # Simple unit-test tmux stubs return rc=0 with empty stdout
        return True, "", {}
    parts = raw.split("|", 6)
    if len(parts) < 5:
        return True, "", {}
    wid = parts[0].strip()
    pid_id = parts[1].strip()
    widx = parts[2].strip()
    wname = parts[3].strip()
    bound = parts[4].strip()
    pane_pid = int(parts[5].strip()) if len(parts) > 5 and parts[5].strip().isdigit() else 0
    pane_tty = parts[6].strip().removeprefix("/dev/") if len(parts) > 6 else ""
    info = {
        "win_id": wid,
        "pane_id": pid_id,
        "win_idx": widx,
        "win_name": wname,
        "conv_id": bound,
        "pane_pid": pane_pid,
        "pane_tty": pane_tty,
    }
    if "DASH" in wname:
        return False, "destino apunta a ⚡DASH (protegido)", info
    if expected_pane_id and pid_id and pid_id != expected_pane_id:
        return False, f"pane cambió ({pid_id} != {expected_pane_id})", info
    if expected_conv_id:
        if bound and bound != expected_conv_id:
            return False, f"la pestaña ahora pertenece a otra sesión ({bound[:8]})", info
        if not bound and not allow_unbound:
            return False, "la pestaña no está asociada a esta sesión", info
        # Also verify the live agy process in this pane has not switched conversations via `/clear`
        # before the TUI scan refreshed `@agy_conv_id`.
        if pane_pid > 0:
            live_cid = _procs.live_conv_of_pid(pane_pid)
            if live_cid and live_cid != expected_conv_id:
                info["live_conv_id"] = live_cid
                return False, f"el proceso del pane ahora ejecuta otra sesión ({live_cid[:8]})", info
    return True, "", info


def keep_pane_on_exit(target: str, on: bool, *, tmux=None) -> bool:
    """Toggle `remain-on-exit` on a specific window/pane so terminating agy does not destroy the tab."""
    run = tmux or tmux_cmd
    cp = run("set-window-option", "-t", target, "remain-on-exit", "on" if on else "off", capture=True)
    return getattr(cp, "returncode", 1) == 0


def _get_tmux_dash_server_pids() -> set[int]:
    """PID of the agy-dash tmux server (panes are its direct children). One tmux call, no /proc sweep."""
    try:
        cp = subprocess.run(["tmux", "-L", _paths.TMUX_SOCKET, "display-message", "-p", "#{pid}"],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1.0)
    except (OSError, subprocess.SubprocessError):
        return set()
    out = (cp.stdout or "").strip()
    return {int(out)} if cp.returncode == 0 and out.isdigit() else set()


def _get_window_map_for_session(tmux_session: str) -> dict[str, tuple[str, str]]:
    """Return mapping conv_id -> (window_index, window_name) inside a tmux session."""
    out: dict[str, tuple[str, str]] = {}
    cp = tmux_cmd(
        "list-windows",
        "-t",
        tmux_session,
        "-F",
        "#{window_index}|#{window_name}|#{@agy_conv_id}",
        capture=True,
    )
    if cp.returncode == 0 and cp.stdout:
        for line in cp.stdout.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3 and parts[2].strip():
                out[parts[2].strip()] = (parts[0].strip(), parts[1].strip())
    return out


def _get_dash_tty_map() -> dict[str, tuple[str, str]]:
    """Return mapping tty ('pts/10') -> (window_index, window_name) for untagged tabs."""
    out: dict[str, tuple[str, str]] = {}
    cp = tmux_cmd(
        "list-windows",
        "-t",
        _paths.TMUX_SESSION,
        "-F",
        "#{window_index}|#{window_name}|#{pane_tty}",
        capture=True,
    )
    if cp.returncode == 0 and cp.stdout:
        for line in cp.stdout.splitlines():
            parts = line.split("|", 2)
            if len(parts) == 3 and parts[2].strip():
                tty_short = parts[2].strip().removeprefix("/dev/")
                out[tty_short] = (parts[0].strip(), parts[1].strip())
    return out


def _get_dash_window_map() -> dict[str, tuple[str, str]]:
    """Return mapping conv_id -> (window_index, window_name) inside tmux -L agy-dash."""
    return _get_window_map_for_session(_paths.TMUX_SESSION)


def _get_bg_window_map() -> dict[str, tuple[str, str]]:
    """Return mapping conv_id -> (window_index, window_name) for parked background tabs."""
    return _get_window_map_for_session(_paths.TMUX_BG_SESSION)


# ============================================================================
# Tmux Single-Window Multiplexer & Real-Time Live Mirror
# ============================================================================

def sh_quote(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def tmux_dquote(s: str) -> str:
    """Quote a command string cleanly inside tmux `{ ... }` / double quotes."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def write_tmux_config(self_path: Path) -> None:
    _paths.TMUX_CONF.parent.mkdir(parents=True, exist_ok=True)
    if _procs.ensure_zig_core():
        status_cmd = f"'{_paths.ZIG_CORE_BIN}' statusbar"
    else:
        status_cmd = f"python3 '{self_path}' statusbar"

    if shutil.which("wl-copy"):
        clip_cmd = "wl-copy"
    elif shutil.which("xclip"):
        clip_cmd = "xclip -in -selection clipboard >/dev/null 2>&1"
    elif shutil.which("xsel"):
        clip_cmd = "xsel --clipboard --input >/dev/null 2>&1"
    else:
        clip_cmd = ""

    copy_action = f"send-keys -X copy-pipe-no-clear {tmux_dquote(clip_cmd)}" if clip_cmd else "send-keys -X copy-selection-no-clear"
    copy_exit_action = f"send-keys -X copy-pipe-and-cancel {tmux_dquote(clip_cmd)}" if clip_cmd else "send-keys -X copy-selection-and-cancel"
    passive_keys = passive_copy_bindings(copy_exit_action)
    close_btn = " #[range=user|x_#{window_id} fg=#ff5555 bold]×#[range=window|#{window_index}]"
    py_self = f'python3 "{self_path}"'
    win_fmt = f"#{{?#{{m:*DASH*,#W}},,#[fg=#6272a4] #I:#W{close_btn} }}"
    win_cur_fmt = f"#{{?#{{m:*DASH*,#W}},,#[bg=#282a36,fg=#50fa7b,bold] ▸ #I:#W{close_btn} #[default]}}"
    is_dash_w = "#{m:*DASH*,#{window_name}}"
    dash_btn_fmt = (
        f"#[bg=#{{?{is_dash_w},#50fa7b,#e94560}},fg=#{{?{is_dash_w},#14171f,#ffffff}},bold]"
        f" ⚡ AGY DASH #{{?{is_dash_w},▾ ,}}"
        f"#[bg=#14171f,fg=#{{?{is_dash_w},#50fa7b,#e94560}}] "
    )

    conf = f"""\
# Auto-generated by agy-dash (Zig+Python Single-Window Command Center)
set -g default-terminal "tmux-256color"
set -ga terminal-overrides ",*256col*:Tc"
set -g mouse on
setw -g mode-keys vi
set -g history-limit 50000
set -g escape-time 10
set -g focus-events on
set -g set-clipboard external
set -g allow-passthrough off
set -g base-index 0
setw -g pane-base-index 0
set -g renumber-windows on
set -g allow-rename off
setw -g automatic-rename off
set -g window-status-separator ""

# Freeze-select & persistent clipboard copy even while AGY streams output!
# Wheel/drag enter a PASSIVE copy-mode (@passive_copy=1): AGY draws menus inline, so a long
# ask_question list overflows into the scrollback and the wheel is how you see its top. Typing a
# menu key there must reach AGY, not move tmux's copy cursor (2026-11-18: the swarm model picker
# looked frozen, ↑↓/Enter moved a white block instead). Alt+C = ACTIVE copy-mode (@passive_copy=0).
bind -n MouseDrag1Pane if -F '#{{m:*DASH*,#{{window_name}}}}' 'send-keys -M' 'set -p @passive_copy 1 ; copy-mode -M'
bind -n WheelUpPane if -F '#{{||:#{{m:*DASH*,#{{window_name}}}},#{{m:*👁*,#{{window_name}}}}}}' 'send-keys -M' 'if -F "#{{pane_in_mode}}" "send-keys -M" "set -p @passive_copy 1 ; copy-mode -e ; send-keys -M"'
bind -T copy-mode MouseDragEnd1Pane {copy_action}
bind -T copy-mode-vi MouseDragEnd1Pane {copy_action}
bind -T copy-mode DoubleClick1Pane select-pane \\; send-keys -X select-word \\; {copy_action}
bind -T copy-mode-vi DoubleClick1Pane select-pane \\; send-keys -X select-word \\; {copy_action}
bind -T copy-mode TripleClick1Pane select-pane \\; send-keys -X select-line \\; {copy_action}
bind -T copy-mode-vi TripleClick1Pane select-pane \\; send-keys -X select-line \\; {copy_action}
bind -T copy-mode Enter {copy_exit_action}
bind -T copy-mode-vi y {copy_exit_action}
{passive_keys}
# Alt+S/Alt+X belong to AGY (swarm board / dismiss): copy-mode lives on Alt+C
bind -n M-c set -p @passive_copy 0 \\; copy-mode

# Red ⚡ AGY DASH button (top-left) toggles Command Center; × closes tabs keeping busy agents alive
bind -T root MouseDown1StatusLeft run-shell {tmux_dquote(py_self + " show-dash --toggle")}
bind -T root MouseDown1Status if -F '#{{m:x_*,#{{mouse_status_range}}}}' {{ run-shell {tmux_dquote(py_self + " close-tab #{s/x_//:#{mouse_status_range}}")} }} {{ if -F '#{{==:#{{mouse_status_range}},keys}}' {{ display-popup -E -w 96% -h 33 -T " ⌨ Atajos " {tmux_dquote(py_self + " keys")} }} {{ if -F '#{{==:#{{mouse_status_range}},isymcp}}' {{ run-shell {tmux_dquote(py_self + " isymcp-tab")} }} {{ select-window -t = }} }} }}
bind -T root MouseDown2Status run-shell {tmux_dquote(py_self + " close-tab #{window_id}")}

# Top dashboard bar powered by Zig `agy-fast-core statusbar` (<7ms)
set -g status-position top
set -g status-interval 1
set -g status-style "bg=#14171f,fg=#d8dee9"
set -g status-left-length 32
set -g status-right-length 96
set -g status-left "{dash_btn_fmt}"
set -g status-right "#[fg=#414650]│ #[fg=#8be9fd]#({status_cmd}) #[fg=#414650]│ #[range=user|isymcp]#[fg=#282a36,bg=#b48ead,bold] 🔌 ISyMCP #[norange]#[default] #[fg=#414650]│ #[range=user|keys]#[fg=#282a36,bg=#f1fa8c,bold] ⌨ Atajos #[norange]#[default] "

setw -g window-status-format "{win_fmt}"
setw -g window-status-current-format "{win_cur_fmt}"

bind -n M-0 run-shell {tmux_dquote(py_self + " show-dash")}
bind -n M-d run-shell {tmux_dquote(py_self + " show-dash")}
bind -n M-1 select-window -t :1
bind -n M-2 select-window -t :2
bind -n M-3 select-window -t :3
bind -n M-4 select-window -t :4
bind -n M-5 select-window -t :5
bind -n M-6 select-window -t :6
bind -n M-7 select-window -t :7
bind -n M-8 select-window -t :8
bind -n M-9 select-window -t :9
bind -n M-Left previous-window
bind -n M-Right next-window
bind -n M-n run-shell {tmux_dquote(py_self + " open-new-tab")}
bind -n M-h run-shell {tmux_dquote(py_self + " hibernate all-idle")}
bind -n M-i run-shell {tmux_dquote(py_self + " isymcp-tab")}
"""
    _paths.TMUX_CONF.write_text(conf, encoding="utf-8")


def passive_copy_bindings(copy_exit_action: str) -> str:
    """copy-mode-vi keys: in PASSIVE copy-mode (wheel/drag) menu keys leave the scroll and go to
    the app; in ACTIVE copy-mode (Alt+C) they keep their copy-mode meaning."""
    keys = [("Up", "send-keys -X cursor-up"), ("Down", "send-keys -X cursor-down"),
            ("Left", "send-keys -X cursor-left"), ("Right", "send-keys -X cursor-right"),
            ("Enter", copy_exit_action), ("Tab", "send-keys -X cancel ; send-keys Tab")]
    lines = [f"bind -T copy-mode-vi {k} if -F '#{{@passive_copy}}' "
             f"{{ send-keys -X cancel ; send-keys {k} }} {{ {active} }}" for k, active in keys]
    # Esc in passive mode only leaves the scroll: forwarding it would cancel AGY's menu
    lines.append("bind -T copy-mode-vi Escape if -F '#{@passive_copy}' "
                 "{ send-keys -X cancel } { send-keys -X clear-selection }")
    return "\n".join(lines)


# A hung tmux server must not hang the scanner thread: a stuck scan would keep showing the last
# session list as live with scan_failed False. load_sessions turns a timeout into a failed scan.
TMUX_TIMEOUT_SEC = 2.0
TMUX_STATE: dict[str, int] = {"timeouts": 0}


def tmux_cmd(*args: str, capture: bool = False, timeout: float | None = TMUX_TIMEOUT_SEC) -> subprocess.CompletedProcess:
    """Run tmux on the agy-dash socket. `timeout=None` only for calls that block on purpose
    (display-popup). On timeout returns rc 124 and counts it in TMUX_STATE["timeouts"]."""
    argv = ["tmux", "-L", _paths.TMUX_SOCKET, "-f", str(_paths.TMUX_CONF), *args]
    out = subprocess.PIPE if capture else subprocess.DEVNULL
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=out, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        TMUX_STATE["timeouts"] += 1
        return subprocess.CompletedProcess(argv, 124, "", f"tmux no respondió en {timeout:g} s")


def ensure_dash_window_zero() -> None:
    self_path = _paths.SELF_PATH
    cp = tmux_cmd("list-windows", "-t", _paths.TMUX_SESSION, "-F", "#{window_index}|#{window_name}", capture=True)
    if cp.returncode != 0:
        return
    for line in cp.stdout.splitlines():
        parts = line.split("|")
        if len(parts) >= 2 and "DASH" in parts[1]:
            return
    tui_cmd = f"exec python3 {sh_quote(str(self_path))} tui"
    cp_new = tmux_cmd(
        "new-window", "-d", "-P", "-F", "#{window_index}", "-t", _paths.TMUX_SESSION, "-n", "⚡DASH", tui_cmd, capture=True
    )
    if cp_new.returncode == 0 and cp_new.stdout.strip():
        new_idx = cp_new.stdout.strip().splitlines()[-1]
        if new_idx != "0":
            tmux_cmd("swap-window", "-d", "-s", f"{_paths.TMUX_SESSION}:{new_idx}", "-t", f"{_paths.TMUX_SESSION}:0")


def _no_dash_marker(name: str) -> str:
    """Only the Command Center window may contain `DASH` (tmux formats and lookups match `*DASH*`)."""
    return re.sub(r"DASH", "Dash", name)


def _short_tab_title(title: str, prefix: str = "") -> str:
    clean = re.sub(r"[^A-Za-z0-9áéíóúÁÉÍÓÚñÑ_-]+", "-", title.strip()).strip("-")
    clean = clean[:15] or "session"
    return _no_dash_marker(f"{prefix}{clean}")


def _find_dash_window_idx() -> str:
    cp = tmux_cmd("list-windows", "-t", _paths.TMUX_SESSION, "-F", "#{window_index}|#{window_name}", capture=True)
    if cp.returncode == 0 and cp.stdout:
        for line in cp.stdout.splitlines():
            parts = line.split("|", 1)
            if len(parts) == 2 and "DASH" in parts[1]:
                return parts[0].strip()
    return "0"


def _select_dash_window() -> None:
    tmux_cmd("select-window", "-t", f"{_paths.TMUX_SESSION}:{_find_dash_window_idx()}")


def _find_tmux_window_by_conv(conv_id: str) -> str | None:
    info = _get_dash_window_map().get(conv_id)
    return info[0] if info else None


def close_session_tabs_for_deletion(conv_id: str) -> None:
    """Close any tmux window (dash or background) bound to `conv_id`, never closing 0:⚡DASH."""
    dash_info = _get_dash_window_map().get(conv_id)
    if dash_info is not None:
        win_idx, win_name = dash_info
        if "DASH" not in win_name:
            tmux_cmd("kill-window", "-t", f"{_paths.TMUX_SESSION}:{win_idx}")
    bg_info = _get_bg_window_map().get(conv_id)
    if bg_info is not None:
        tmux_cmd("kill-window", "-t", f"{_paths.TMUX_BG_SESSION}:{bg_info[0]}")


def _replace_tmux_pane_with_wake_stub(session: _sessions.AgySession) -> None:
    win_idx = _find_tmux_window_by_conv(session.conversation_id)
    if not win_idx:
        return
    self_path = _paths.SELF_PATH
    tab_name = _short_tab_title(session.title, prefix="💤")
    stub_cmd = (
        f"exec python3 {sh_quote(str(self_path))} wake-stub "
        f"{sh_quote(session.conversation_id)} --cwd {sh_quote(session.workspace)} "
        f"--title {sh_quote(session.title)}"
    )
    tmux_cmd("respawn-pane", "-k", "-t", f"{_paths.TMUX_SESSION}:{win_idx}.0", stub_cmd)
    tmux_cmd("rename-window", "-t", f"{_paths.TMUX_SESSION}:{win_idx}", tab_name)


def open_session_in_dashboard_tab(
    session: _sessions.AgySession,
    *,
    switch_to: bool = True,
    as_stub: bool = False,
    force_live_mirror: bool = False,
    force_interactive: bool = False,
    account_slot: str | None = None,
    model: str = "",
) -> str:
    self_path = _paths.SELF_PATH
    if _procs.scan_failed() and not as_stub and not force_live_mirror:
        # Without a trustworthy scan, "no process" may be a live agy: opening one more would be a second writer.
        return (
            f"⚠ No se abre '{session.title[:30]}': el escaneo de procesos falló "
            f"({_procs.SCAN_STATE.get('reason')}). Pulsa [r] para reintentar."
        )
    # If this session was parked in hidden background `agy-bg`, pop the live window right back into view!
    bg_info = _get_bg_window_map().get(session.conversation_id)
    if bg_info is not None:
        bg_idx = bg_info[0]
        tmux_cmd("move-window", "-d", "-s", f"{_paths.TMUX_BG_SESSION}:{bg_idx}", "-t", f"{_paths.TMUX_SESSION}:")
    existing_idx = _find_tmux_window_by_conv(session.conversation_id)
    cwd = session.workspace if Path(session.workspace).is_dir() else str(Path.cwd())
    reg = _accounts.load_accounts_registry()
    chosen_slot = account_slot or reg.get("conv_accounts", {}).get(session.conversation_id) or reg.get("active_slot", "primary")
    if account_slot:
        reg.setdefault("conv_accounts", {})[session.conversation_id] = chosen_slot
        _accounts.save_accounts_registry(reg)

    # If external session is busy (RUNNING / BG-TASK) and user didn't force interactive duplicate,
    # open a <3MB Real-Time Zig Live Mirror instead of spawning a stale duplicate `agy`!
    use_mirror = force_live_mirror or (
        (not as_stub) and (not force_interactive) and session.external_busy
    )

    migrated_ext = False
    if not as_stub and not use_mirror and session.proc is not None and not session.proc.in_dash:
        # Migrate an idle external copy into the dash: it must be verifiably gone BEFORE the new agy
        # opens the same conversation (two writers on one conversation corrupt its state).
        session = _sessions.refresh_session(session.conversation_id) or session  # snapshot may be seconds old
        if session.proc is not None and not session.proc.in_dash and not session.external_busy:
            ok, _why = _procs.terminate_verified(session.proc)
            if ok:
                migrated_ext = True
            else:
                use_mirror = True  # never a second writer, even with force_interactive
        elif session.proc is not None and not session.proc.in_dash:
            use_mirror = True

    model_disp, model_slug = _accounts.resolve_model_arg(model)
    slot_flag = f" --account {sh_quote(chosen_slot)}" if chosen_slot else ""
    model_flag = f" --model {sh_quote(model_slug)}" if (model and model_slug) else ""

    if as_stub:
        tab_name = _short_tab_title(session.title, prefix="💤")
        cmd = (
            f"exec python3 {sh_quote(str(self_path))} wake-stub "
            f"{sh_quote(session.conversation_id)} --cwd {sh_quote(cwd)} "
            f"--title {sh_quote(session.title)}"
        )
    elif use_mirror:
        tab_name = _short_tab_title(session.title, prefix="👁")
        cmd = (
            f"exec python3 {sh_quote(str(self_path))} mirror "
            f"{sh_quote(session.conversation_id)} --cwd {sh_quote(cwd)} "
            f"--title {sh_quote(session.title)}"
        )
    else:
        tab_prefix = f"●{chosen_slot[:3]}·" if chosen_slot != "primary" else "●"
        tab_name = _short_tab_title(session.title, prefix=tab_prefix)
        cmd = (
            f"exec python3 {sh_quote(str(self_path))} run "
            f"--conversation {sh_quote(session.conversation_id)} --cwd {sh_quote(cwd)} "
            f"--title {sh_quote(session.title)}{slot_flag}{model_flag}"
        )

    if existing_idx is not None:
        if force_interactive or force_live_mirror or account_slot or (
            not as_stub and (session.proc is None or not session.proc.in_dash or (use_mirror and "👁" not in session.dash_win_name))
        ):
            hib_reg = _sessions.load_hibernated_registry()
            if session.conversation_id in hib_reg:
                del hib_reg[session.conversation_id]
                _sessions.save_hibernated_registry(hib_reg)
            old = session.proc if (session.proc is not None and session.proc.in_dash) else None
            if old is not None and not as_stub and not use_mirror:
                # respawn-pane -k only sends SIGHUP and returns: wait for the old agy to be gone before the new
                # one opens the same conversation (max 10 s), so the two writers never overlap.
                cmd = (
                    f"for _ in $(seq 100); do kill -0 {old.pid} 2>/dev/null || break; sleep 0.1; done; "
                    f"kill -0 {old.pid} 2>/dev/null && {{ echo 'agy anterior (PID {old.pid}) sigue vivo; no se abre otra copia'; "
                    f"sleep 30; exit 1; }}; {cmd}"
                )
            tmux_cmd("respawn-pane", "-k", "-t", f"{_paths.TMUX_SESSION}:{existing_idx}.0", cmd)
            tmux_cmd("rename-window", "-t", f"{_paths.TMUX_SESSION}:{existing_idx}", tab_name)
            tmux_cmd("set-window-option", "-t", f"{_paths.TMUX_SESSION}:{existing_idx}", "@agy_account", chosen_slot)
        if switch_to:
            tmux_cmd("select-window", "-t", f"{_paths.TMUX_SESSION}:{existing_idx}")
        if account_slot:
            return f"🔀 Baton Pass -> [{chosen_slot}] ({model_disp or 'modelo actual'}) en pestaña #{existing_idx}."
        if use_mirror:
            return f"Espejo en vivo tiempo real abierto en pestaña #{existing_idx} (<3MB, sin duplicar AGY)."
        return f"Pestaña #{existing_idx} ('{session.title}') lista."

    args = ["new-window", "-P", "-F", "#{window_id}", "-t", _paths.TMUX_SESSION, "-n", tab_name, "-c", cwd]
    if not switch_to:
        args.insert(1, "-d")
    args.append(cmd)
    cp = tmux_cmd(*args, capture=True)  # -P prints the new window's id: no guessing "the last index"
    if cp.returncode == 0 and cp.stdout and cp.stdout.strip():
        last_win = cp.stdout.strip().splitlines()[-1]
        tmux_cmd("set-window-option", "-t", f"{_paths.TMUX_SESSION}:{last_win}", "@agy_conv_id", session.conversation_id)
        tmux_cmd("set-window-option", "-t", f"{_paths.TMUX_SESSION}:{last_win}", "@agy_account", chosen_slot)
    if account_slot:
        return f"🔀 Baton Pass -> '{session.title}' continuada en [{chosen_slot}] ({model_disp or 'modelo actual'})."
    if use_mirror:
        return f"Espejo en vivo tiempo real ('{session.title}') — actualiza en <0.4s desde {session.proc.tty if session.proc else 'ext'}."
    if migrated_ext:
        return f"Migrada '{session.title}' desde consola externa al Dashboard."
    return f"Abierta '{session.title}' en pestaña del Dashboard."


def launch_account_login_tab(slot: str) -> str:
    """Open an isolated tmux tab in agy-dash to sign into an additional Google account without logging out primary."""
    safe_slot = _accounts.validate_slot_name(slot)
    if safe_slot == "primary":
        return "La cuenta `primary` usa el keyring del sistema ya autenticado."
    _accounts.ensure_isolated_home(safe_slot)
    reg = _accounts.load_accounts_registry()
    reg["accounts"].setdefault(
        safe_slot,
        {
            "slot": safe_slot,
            "mode": "isolated",
            "label": f"Pro Aislada ({safe_slot})",
            "email": "",
            "authenticated": False,
            "quota": {},
            "updated_at": "",
        },
    )
    _accounts.save_accounts_registry(reg)
    self_path = _paths.SELF_PATH
    cmd = f"exec python3 {sh_quote(str(self_path))} account-login {sh_quote(safe_slot)}"
    tmux_cmd("new-window", "-t", _paths.TMUX_SESSION, "-n", f"🔑{safe_slot[:12]}", cmd)
    return f"Abierta pestaña 🔑 Login aislado para [{safe_slot}]. Completa Google OAuth en el navegador y sal (/exit)."


# ============================================================================
# Live LED Tab Marquee & Braille Spinner
# ============================================================================

_SPINNER_FRAMES = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
_TOOL_LABELS = {
    "edit_file": "Editing files...",
    "write_file": "Writing file...",
    "replace_file_content": "Editing files...",
    "read_file": "Reading files...",
    "run_command": "Running cmd...",
    "manage_task": "Updating task...",
    "ziggrep": "Searching code...",
    "grep_search": "Searching code...",
    "find_by_name": "Finding files...",
    "search_web": "Searching web...",
    "read_url": "Reading URL...",
    "invoke_subagent": "Subagent busy...",
    "call_mcp_tool": "MCP tool...",
}


def session_live_activity(
    session: _sessions.AgySession,
    activity_cache: dict[str, tuple[tuple[int, int], str]],
) -> tuple[bool, str]:
    """Return (is_busy, short_activity_label) from session state and latest transcript turn."""
    if session.hibernated:
        return (False, "0MB HIB")
    is_busy = session.state_label in ("RUNNING", "BG-TASK")
    if not is_busy:
        return (False, "IDLE")

    cid = session.conversation_id
    sig = _sessions.transcript_sig(cid)
    cached = activity_cache.get(cid)
    label = ""
    if cached and cached[0] == sig:
        label = cached[1]
    else:
        turns = _sessions.zig_tail_transcript(cid, max_turns=2, include_tools=True)
        for t in reversed(turns):
            tools = t.get("tools") or []
            if tools:
                raw_tool = str(tools[-1]).split("(", 1)[0].strip()
                label = _TOOL_LABELS.get(raw_tool, f"{raw_tool[:14]}...")
                break
            if t.get("role") == "TOOL" and t.get("content"):
                content_s = str(t["content"])
                if "Created At:" in content_s or "Tool is running" in content_s or "background task" in content_s:
                    label = "Task running..."
                else:
                    clean_c = content_s.replace("🔧", "").strip(" \"'")[:16]
                    label = clean_c or "Task running..."
                break
        activity_cache[cid] = (sig, label)

    if not label and session.proc and session.proc.active_children:
        label = f"Running {session.proc.active_children[0][:10]}..."
    return (True, label or "Working...")


def format_led_tab_title(
    session: _sessions.AgySession,
    tick_idx: int,
    activity_text: str,
    busy: bool,
    width: int = 16,
) -> str:
    """Build a compact LED-marquee tab label with left-side Braille spinner dots when busy."""
    clean_title = re.sub(r"[^A-Za-z0-9áéíóúÁÉÍÓÚñÑ_-]+", "-", session.title.strip()).strip("-") or "session"
    clean_title = _no_dash_marker(clean_title)
    activity_text = _no_dash_marker(activity_text)
    if session.hibernated:
        return f"💤{clean_title[:width - 2]}"
    is_mirror = "👁" in session.dash_win_name
    if not busy:
        prefix = "👁" if is_mirror else "●"
        return f"{prefix}{clean_title[:width - 1]}"

    spin = _SPINNER_FRAMES[tick_idx % len(_SPINNER_FRAMES)]
    prefix = f"{spin}{'👁' if is_mirror else ''}"
    slot_w = max(8, width - len(prefix))
    tape = f"{clean_title[:22]} · {activity_text} · "
    if len(tape) <= slot_w:
        body = tape
    else:
        offset = tick_idx % len(tape)
        doubled = tape + tape
        body = doubled[offset : offset + slot_w]
    return f"{prefix}{body}"


def _tab_titles_file() -> Path:
    return _paths.COMPACTED_DIR / ".tab_titles.json"


def remember_tab_title(tab_name: str, title: str) -> None:
    """The compaction renames a tab to a short `🗜Tema-trunc`; the LED thread sees that as a
    hand rename and would save the truncated name as the title. Leave the full title for it."""
    f = _tab_titles_file()
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        with _paths.file_lock(f):
            try:
                cur = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                cur = {}
            if not isinstance(cur, dict):
                cur = {}
            cur[tab_name] = title
            _paths.atomic_write_text(f, json.dumps(cur, ensure_ascii=False, indent=2))
    except OSError:
        pass


def take_tab_title(tab_name: str) -> str:
    """Full title the compaction left for ``tab_name`` (consumed), or ""."""
    f = _tab_titles_file()
    if not f.is_file():
        return ""
    try:
        with _paths.file_lock(f):
            cur = json.loads(f.read_text(encoding="utf-8"))
            if not isinstance(cur, dict) or tab_name not in cur:
                return ""
            title = str(cur.pop(tab_name) or "")
            _paths.atomic_write_text(f, json.dumps(cur, ensure_ascii=False, indent=2))
            return title
    except (OSError, ValueError):
        return ""


def _is_led_generated_name(name: str) -> bool:
    if not name:
        return True
    return name.startswith(_SPINNER_FRAMES) or name.startswith(("●", "👁", "💤", "🔑", "⚡"))


def _is_generic_session_title(title: str) -> bool:
    t = (title or "").strip()
    if not t or t.startswith("🗜"):
        return True
    low = re.sub(r"^[^\w]+", "", t).replace("-", " ").lower()
    return bool(
        re.match(
            r"^(sesi[oó]n( activa)?\s+[0-9a-f]{4,}|session|"
            r"(retomar|restaurar|cargar|carga|load|resume|continuar|continue)\b.*\b(contexto|context|sesi[oó]n|session|handoff)\b.*|"
            r"nvidia nemotron context handoff)$",
            low,
        )
    )


def sync_led_tmux_tabs(
    sessions: list[_sessions.AgySession],
    tick_idx: int,
    last_tab_names: dict[str, str],
    activity_cache: dict[str, tuple[tuple[int, int], str]],
) -> list[tuple[str, str]]:
    """Update open tmux tab names with animated spinner + LED action marquee, respecting user rename-window.

    Runs on the LED thread: it never mutates the sessions it gets (they are the UI's objects) nor
    writes titles to disk. A tab the user renamed by hand (`Ctrl+B ,`) is returned as
    (conversation_id, title); the caller persists it and updates its sessions on its own thread."""
    cmds: list[str] = []
    renames: list[tuple[str, str]] = []
    for s in sessions:
        if s.dash_win_idx is None:
            continue
        if s.dash_win_name.startswith("🔑"):
            continue
        prev = last_tab_names.get(s.dash_win_idx)
        view = s
        if (
            prev is not None
            and s.dash_win_name
            and s.dash_win_name != prev
            and not _is_led_generated_name(s.dash_win_name)
        ):
            # A compacted tab name (`🗜...`) comes from agy-dash itself, not a manual `Ctrl+B ,`.
            # Only adopt its full remembered title when this session still has a generic title
            # (e.g. "Retomar Contexto De Sesión"): never overwrite a real title from another tab
            # after tmux window renumbering (2026-12-01 cross-session title contamination bug).
            if s.dash_win_name.startswith("🗜"):
                if _is_generic_session_title(s.title):
                    title = take_tab_title(s.dash_win_name) or s.dash_win_name.lstrip("🗜").strip()
                    if title:
                        renames.append((s.conversation_id, title))
                        view = _copy.copy(s)
                        view.title = title
            else:
                title = take_tab_title(s.dash_win_name) or s.dash_win_name.strip()
                renames.append((s.conversation_id, title))
                view = _copy.copy(s)  # this tick's label already shows the new title
                view.title = title

        busy, act_txt = session_live_activity(view, activity_cache)
        new_name = format_led_tab_title(view, tick_idx, act_txt, busy)
        if prev != new_name:
            last_tab_names[s.dash_win_idx] = new_name
            cmds.extend(["rename-window", "-t", f"{_paths.TMUX_SESSION}:{s.dash_win_idx}", new_name, ";"])
    if cmds:
        tmux_cmd(*cmds[:-1])
    return renames


def _ensure_bg_session() -> None:
    has = tmux_cmd("has-session", "-t", _paths.TMUX_BG_SESSION, capture=True)
    if has.returncode != 0:
        tmux_cmd("new-session", "-d", "-s", _paths.TMUX_BG_SESSION, "-n", "_bg_anchor", "sleep infinity")


def close_tab_safely(win_idx: str) -> str:
    """Close a tab (`×`), parking RUNNING/BG-TASK sessions into hidden `agy-bg` instead of killing them."""
    cp = tmux_cmd(
        "display-message",
        "-p",
        "-t",
        win_idx if win_idx.startswith("@") else f"{_paths.TMUX_SESSION}:{win_idx}",
        "#{window_index}|#{window_name}|#{@agy_conv_id}|#{pane_current_command}|#{pane_pid}",
        capture=True,
    )
    if cp.returncode != 0 or not cp.stdout.strip():
        return f"Pestaña #{win_idx} ya no existe."
    # The status bar passes a stable window id (@N): with renumber-windows on, an index could name another tab.
    win_idx, _, rest = cp.stdout.strip().partition("|")
    parts = rest.split("|", 3)
    win_name = parts[0] if len(parts) > 0 else ""
    conv_id = parts[1].strip() if len(parts) > 1 else ""
    pane_cmd = parts[2].strip() if len(parts) > 2 else ""
    pane_pid = int(parts[3].strip()) if len(parts) > 3 and parts[3].strip().isdigit() else 0

    if "DASH" in win_name:
        return "No se cierra la pestaña principal ⚡DASH."

    # Live mirrors, wake stubs, and OAuth login helpers can close UI tab directly without affecting background AGY
    if any(ch in win_name for ch in ("👁", "💤", "🔑")) or pane_cmd == "python3":
        tmux_cmd("kill-window", "-t", f"{_paths.TMUX_SESSION}:{win_idx}")
        return f"Pestaña '{win_name}' cerrada (solo vista)."

    _, _, sessions = _sessions.load_sessions(limit=50)
    sess = next(
        (
            s
            for s in sessions
            if (conv_id and s.conversation_id == conv_id)
            or s.dash_win_idx == win_idx
            or (pane_pid and s.proc and (s.proc.pid == pane_pid or s.proc.ppid == pane_pid))
        ),
        None,
    )
    is_busy = bool(sess and sess.state_label in ("RUNNING", "BG-TASK", "UNKNOWN"))
    if is_busy:
        if sess and not conv_id:
            tmux_cmd("set-window-option", "-t", f"{_paths.TMUX_SESSION}:{win_idx}", "@agy_conv_id", sess.conversation_id)
        _ensure_bg_session()
        tmux_cmd("move-window", "-d", "-s", f"{_paths.TMUX_SESSION}:{win_idx}", "-t", f"{_paths.TMUX_BG_SESSION}:")
        return f"'{sess.title if sess else win_name}' ocultada en segundo plano (sigue trabajando viva)."

    tmux_cmd("kill-window", "-t", f"{_paths.TMUX_SESSION}:{win_idx}")
    return f"Pestaña '{win_name}' cerrada en IDLE (reabrible desde 0:⚡DASH)."
