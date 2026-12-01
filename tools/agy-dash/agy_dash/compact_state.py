"""Per-session compaction state machine, atomic locking, durable queue, and sanitized event log.

Designed to stay ultra-lightweight (stdlib + paths/procs only) so the PreInvocation hook stays <15ms.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path

from . import paths as _paths
from . import procs as _procs


_LOCK_TLS = threading.local()


STATES = (
    "IDLE",
    "REQUESTED",
    "QUIESCING",
    "SNAPSHOTTING",
    "COMPACTING",
    "HANDOFF_COMMITTED",
    "RELAUNCHING",
    "RESTORING_CONTEXT",
    "DELIVERING_PENDING_MESSAGES",
    "READY",
    "FAILED",
)

ACTIVE_STATES = frozenset({
    "REQUESTED",
    "QUIESCING",
    "SNAPSHOTTING",
    "COMPACTING",
    "HANDOFF_COMMITTED",
    "RELAUNCHING",
    "RESTORING_CONTEXT",
    "DELIVERING_PENDING_MESSAGES",
})

TERMINAL_STATES = frozenset({"IDLE", "READY", "FAILED"})


def _safe_id(conv_id: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(conv_id or ""))[:128] or "unknown"


def lock_file(conv_id: str) -> Path:
    return _paths.COMPACTED_DIR / f".lock_{_safe_id(conv_id)}"


def op_file(conv_id: str) -> Path:
    return _paths.COMPACTED_DIR / f".op_{_safe_id(conv_id)}.json"


def running_file(conv_id: str) -> Path:
    return _paths.COMPACTED_DIR / f".running_{_safe_id(conv_id)}.json"


def queue_file(conv_id: str) -> Path:
    return _paths.COMPACTED_DIR / f".queued_{_safe_id(conv_id)}.jsonl"


def events_file() -> Path:
    return _paths.COMPACTED_DIR / ".compact_events.jsonl"


@contextlib.contextmanager
def session_lock(conv_id: str, *, blocking: bool = True):
    """Per-session exclusive advisory lock (never global: different sessions compact in parallel).

    Reentrant within the same thread (nested helpers never self-deadlock on Linux flock),
    while remaining strictly mutually exclusive across threads and processes.
    """
    lf = lock_file(conv_id)
    lf.parent.mkdir(parents=True, exist_ok=True)
    key = str(lf.resolve(strict=False))
    held: dict[str, int] = getattr(_LOCK_TLS, "held", None)
    if held is None:
        held = {}
        _LOCK_TLS.held = held
    if held.get(key, 0) > 0:
        held[key] += 1
        try:
            yield lf
        finally:
            held[key] -= 1
        return
    with lf.open("a", encoding="utf-8") as fh:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh, flags)
        held[key] = 1
        try:
            yield lf
        finally:
            held.pop(key, None)
            fcntl.flock(fh, fcntl.LOCK_UN)


def new_operation_id() -> str:
    return f"op-{uuid.uuid4().hex[:12]}"


def _norm(text: str) -> str:
    return " ".join(str(text or "").split())


def prompt_hash(text: str) -> str:
    n = _norm(text)
    return hashlib.sha256(n.encode("utf-8", errors="replace")).hexdigest()[:16] if n else ""


def pid_runs_compaction(
    pid: int,
    conv_id: str,
    *,
    expected_start_ticks: int = 0,
    proc_root: Path = Path("/proc"),
) -> bool:
    """Verify that `pid` is still the live compaction worker for `conv_id` (not dead, not recycled)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if expected_start_ticks > 0:
        cur_ticks = _procs.proc_start_ticks(pid, proc_root=proc_root)
        if cur_ticks == 0 or cur_ticks != expected_start_ticks:
            return False
    try:
        argv = (proc_root / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return False
    joined = [a.decode("utf-8", "replace") for a in argv]
    # Check both worker modes (`self-compact` and `compact --_bg-worker`)
    is_worker = ("self-compact" in joined) or ("compact" in joined and "--_bg-worker" in joined)
    if not is_worker:
        return False
    return conv_id in joined or (len(conv_id) >= 8 and conv_id[:8] in joined)


def load_op(conv_id: str) -> dict | None:
    p = op_file(conv_id)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save_op(conv_id: str, op: dict) -> None:
    p = op_file(conv_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    _paths.atomic_write_text(p, json.dumps(op, ensure_ascii=False, indent=2), mode=0o600)


def active_op(
    conv_id: str,
    *,
    proc_root: Path = Path("/proc"),
    reconcile: bool = True,
    now: float | None = None,
) -> dict | None:
    """Return the live in-flight operation for `conv_id`, reconciling crashed workers when detected."""
    op = load_op(conv_id)
    if op is not None:
        state = str(op.get("state") or "")
        if state in ACTIVE_STATES:
            pid = int(op.get("worker_pid") or 0)
            ticks = int(op.get("worker_start_ticks") or 0)
            # A freshly claimed op may be between REQUESTED and spawn for milliseconds while holding lock,
            # or have a live worker pid verified by cmdline + start_ticks.
            if pid > 0 and pid_runs_compaction(pid, conv_id, expected_start_ticks=ticks, proc_root=proc_root):
                return op
            if reconcile:
                ts = time.time() if now is None else float(now)
                prev_state = state
                op["state"] = "FAILED"
                op["reason"] = "worker_dead_reconciled"
                op["updated_at"] = ts
                save_op(conv_id, op)
                emit_event(
                    "reconciled_stale_op",
                    session_id=conv_id,
                    operation_id=str(op.get("operation_id") or ""),
                    handoff_id=str(op.get("handoff_id") or ""),
                    pane_id=str(op.get("target_pane_id") or ""),
                    pid=pid,
                    generation=ticks,
                    prev_state=prev_state,
                    new_state="FAILED",
                    reason="worker_dead",
                    outcome="recovered",
                    ts=ts,
                )
        return None

    # Legacy compatibility: `.running_<conv_id>.json` written before `.op_<conv_id>.json`
    rf = running_file(conv_id)
    if rf.is_file():
        try:
            info = json.loads(rf.read_text(encoding="utf-8"))
            pid = int(info.get("pid") or 0)
            ticks = int(info.get("start_ticks") or 0)
            if pid > 0 and pid_runs_compaction(pid, conv_id, expected_start_ticks=ticks, proc_root=proc_root):
                return {
                    "operation_id": str(info.get("operation_id") or f"legacy-{pid}"),
                    "session_id": conv_id,
                    "state": "COMPACTING",
                    "worker_pid": pid,
                    "worker_start_ticks": ticks,
                    "resume_prompt": str(info.get("resume_prompt") or ""),
                    "created_at": float(info.get("at") or 0.0),
                    "updated_at": float(info.get("at") or 0.0),
                }
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    return None


def transition_op(
    conv_id: str,
    op_id: str,
    new_state: str,
    *,
    reason: str = "",
    outcome: str = "ok",
    updates: dict | None = None,
    event: str = "state_transition",
    now: float | None = None,
) -> dict | None:
    """Atomically transition `conv_id`'s operation if `op_id` matches (rejects stale generations)."""
    ts = time.time() if now is None else float(now)
    with session_lock(conv_id):
        op = load_op(conv_id)
        if op is None:
            return None
        if op_id and op.get("operation_id") and op.get("operation_id") != op_id:
            emit_event(
                "stale_op_rejected",
                session_id=conv_id,
                operation_id=op_id,
                prev_state=str(op.get("state") or ""),
                new_state=new_state,
                reason=f"active_op={op.get('operation_id')}",
                outcome="rejected",
                ts=ts,
            )
            return None
        prev_state = str(op.get("state") or "IDLE")
        op["state"] = new_state
        op["updated_at"] = ts
        if reason:
            op["reason"] = reason
        if updates:
            op.update(updates)
        save_op(conv_id, op)
        emit_event(
            event,
            session_id=conv_id,
            operation_id=str(op.get("operation_id") or op_id),
            handoff_id=str(op.get("handoff_id") or ""),
            win_id=str(op.get("target_win_id") or ""),
            pane_id=str(op.get("target_pane_id") or ""),
            pid=int(op.get("worker_pid") or os.getpid()),
            generation=int(op.get("worker_start_ticks") or 0),
            prev_state=prev_state,
            new_state=new_state,
            reason=reason,
            outcome=outcome,
            pending_messages=count_queued(conv_id),
            compactor_calls=int(op.get("compactor_calls") or 0),
            relaunch_attempts=int(op.get("relaunch_attempts") or 0),
            ts=ts,
        )
        return op


def record_cut_prompt(conv_id: str, text: str, timestamp: float) -> None:
    """Remember a prompt hash cut by PreInvocation so idle detection does not wait 600s on it."""
    h = prompt_hash(text)
    if not h:
        return
    try:
        with session_lock(conv_id):
            op = load_op(conv_id)
            if op is None:
                return
            hashes = list(op.get("cut_prompt_hashes") or [])
            if h not in hashes:
                hashes.append(h)
            op["cut_prompt_hashes"] = hashes[-32:]
            op["last_cut_at"] = float(timestamp)
            op["updated_at"] = float(timestamp)
            save_op(conv_id, op)
    except OSError:
        pass


def known_cut_hashes(conv_id: str) -> set[str]:
    hashes: set[str] = set()
    op = load_op(conv_id)
    if isinstance(op, dict):
        for h in op.get("cut_prompt_hashes") or []:
            if isinstance(h, str) and h:
                hashes.add(h)
        rp = str(op.get("resume_prompt") or "")
        if rp:
            hashes.add(prompt_hash(rp))
    rf = running_file(conv_id)
    if rf.is_file():
        try:
            info = json.loads(rf.read_text(encoding="utf-8"))
            if isinstance(info, dict) and info.get("resume_prompt"):
                hashes.add(prompt_hash(str(info["resume_prompt"])))
        except (OSError, ValueError, TypeError):
            pass
    for item in peek_queue(conv_id):
        h = prompt_hash(item.get("text", ""))
        if h:
            hashes.add(h)
    hashes.discard("")
    return hashes


# ---------------------------------------------------------------------------
# Durable pending message queue (peek + ack, never drops messages on relaunch fail)
# ---------------------------------------------------------------------------

def _read_queue_records(conv_id: str) -> list[dict]:
    f = queue_file(conv_id)
    if not f.is_file():
        return []
    out: list[dict] = []
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for idx, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        text = str(obj.get("text") or "").strip()
        if not text:
            continue
        mid = str(obj.get("id") or f"legacy-{idx}-{prompt_hash(text)}")
        out.append({"id": mid, "at": float(obj.get("at") or 0.0), "text": text})
    return out


def peek_queue(conv_id: str) -> list[dict]:
    """Read deduplicated pending messages in FIFO order WITHOUT deleting them."""
    recs = _read_queue_records(conv_id)
    out: list[dict] = []
    seen: set[str] = set()
    for r in recs:
        key = _norm(r["text"])
        if key and key not in seen:
            seen.add(key)
            out.append(r)
    return out


def count_queued(conv_id: str) -> int:
    return len(peek_queue(conv_id))


def enqueue_message(conv_id: str, text: str, timestamp: float, *, extra_known: set[str] | None = None) -> tuple[bool, str]:
    """Atomically enqueue `text` under session_lock unless already carried. Returns (added, message_id)."""
    clean = str(text or "").strip()
    norm_text = _norm(clean)
    if not norm_text:
        return False, ""
    with session_lock(conv_id):
        known: set[str] = set(extra_known or ())
        op = load_op(conv_id)
        if isinstance(op, dict) and op.get("resume_prompt"):
            known.add(_norm(str(op["resume_prompt"])))
        rf = running_file(conv_id)
        if rf.is_file():
            try:
                info = json.loads(rf.read_text(encoding="utf-8"))
                if isinstance(info, dict) and info.get("resume_prompt"):
                    known.add(_norm(str(info["resume_prompt"])))
            except (OSError, ValueError, TypeError):
                pass
        existing = _read_queue_records(conv_id)
        for rec in existing:
            known.add(_norm(rec["text"]))
        if norm_text in known:
            return False, ""
        mid = f"msg-{uuid.uuid4().hex[:10]}"
        f = queue_file(conv_id)
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": mid, "at": float(timestamp), "text": clean}, ensure_ascii=False) + "\n")
            fh.flush()
        return True, mid


def ack_queue(conv_id: str, message_ids: list[str] | set[str]) -> int:
    """Remove acknowledged messages from the durable queue AFTER verified relaunch delivery."""
    if not message_ids:
        return 0
    ack_set = set(message_ids)
    with session_lock(conv_id):
        f = queue_file(conv_id)
        if not f.is_file():
            return 0
        recs = _read_queue_records(conv_id)
        remaining = [r for r in recs if r["id"] not in ack_set]
        removed = len(recs) - len(remaining)
        if not remaining:
            with contextlib.suppress(OSError):
                f.unlink()
        else:
            payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in remaining)
            _paths.atomic_write_text(f, payload, mode=0o600)
        return removed


def drain_queue_texts(conv_id: str) -> list[str]:
    """Consume all queued messages atomically and return deduplicated texts in FIFO order."""
    with session_lock(conv_id):
        items = peek_queue(conv_id)
        f = queue_file(conv_id)
        with contextlib.suppress(OSError):
            f.unlink()
        return [it["text"] for it in items]


# ---------------------------------------------------------------------------
# Sanitized structured event log (no secrets, no raw private prompts)
# ---------------------------------------------------------------------------

_MAX_EVENTS_BYTES = 2 * 1024 * 1024  # rotate at 2 MiB


def emit_event(
    event: str,
    *,
    session_id: str = "",
    operation_id: str = "",
    handoff_id: str = "",
    pane_id: str = "",
    win_id: str = "",
    pid: int = 0,
    generation: int = 0,
    hook_event: str = "",
    prev_state: str = "",
    new_state: str = "",
    reason: str = "",
    outcome: str = "",
    pending_messages: int | None = None,
    compactor_calls: int | None = None,
    relaunch_attempts: int | None = None,
    ts: float | None = None,
) -> None:
    """Append a single sanitized JSONL trace event to `.compact_events.jsonl`."""
    try:
        ef = events_file()
        ef.parent.mkdir(parents=True, exist_ok=True)
        if ef.is_file() and ef.stat().st_size > _MAX_EVENTS_BYTES:
            bak = ef.with_suffix(".jsonl.prev")
            with contextlib.suppress(OSError):
                os.replace(ef, bak)
        rec: dict[str, object] = {
            "ts": round(time.time() if ts is None else float(ts), 3),
            "event": event,
            "session_id": session_id,
            "operation_id": operation_id,
            "handoff_id": handoff_id,
            "win_id": win_id,
            "pane_id": pane_id,
            "pid": int(pid or 0),
            "generation": int(generation or 0),
            "hook_event": hook_event,
            "prev_state": prev_state,
            "new_state": new_state,
            "reason": str(reason or "")[:160],
            "outcome": str(outcome or "")[:80],
        }
        if pending_messages is not None:
            rec["pending_messages"] = int(pending_messages)
        if compactor_calls is not None:
            rec["compactor_calls"] = int(compactor_calls)
        if relaunch_attempts is not None:
            rec["relaunch_attempts"] = int(relaunch_attempts)
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with ef.open("a", encoding="utf-8") as fh:
            fh.write(line)
        with contextlib.suppress(OSError):
            os.chmod(ef, 0o600)
    except OSError:
        pass
