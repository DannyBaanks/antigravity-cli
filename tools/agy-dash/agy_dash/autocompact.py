"""Compactación automática previa a la invocación del modelo de AGY.

Verificado con agy 1.5.11 (2026-11-18, workspace desechable con .agents/hooks.json):
``invocationNum`` es 0 en la primera llamada al modelo de un turno y 1, 2… tras cada
herramienta; el payload trae ``lastUserInput`` (texto del prompt) aunque la doc embebida
no lo liste; ``terminationBehavior: "terminate"`` + ``errorMessage`` corta el turno sin
llamar al modelo (``agy -p`` sale con código 3). Solo se actúa en ``invocationNum == 0``
para no cortar nunca un turno a medias.

2026-11-27 (paridad con claude-dash): activo por defecto (``AGY_DASH_MACHINE_COMPACT=0`` lo
apaga); mientras una compactación de la conversación sigue viva, cada prompt se corta antes del
modelo y se guarda en cola (``compacted/.queued_<id>.jsonl``) para entregarlo al continuar, en vez
de mandarle al modelo el contexto gigante.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

from . import compact as _compact
from . import compact_state as _state
from . import paths as _paths
from . import procs as _procs


_TRANSCRIPT_TAIL_BYTES = 256 * 1024
_DEBOUNCE_SECONDS = 600
_COMPACT_COMMAND = "/compactnvidia"
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)


def last_user_input(transcript_path: str | Path) -> str:
    """Devuelve el último USER_INPUT válido leyendo solo la cola de 256 KiB."""
    try:
        path = Path(transcript_path)
        size = path.stat().st_size
        with path.open("rb") as transcript:
            transcript.seek(max(0, size - _TRANSCRIPT_TAIL_BYTES), os.SEEK_SET)
            tail = transcript.read().decode("utf-8", errors="replace")
    except (OSError, TypeError, ValueError):
        return ""

    last_content = ""
    for raw_line in tail.splitlines():
        try:
            event = json.loads(raw_line)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(event, dict) or event.get("type") != "USER_INPUT":
            continue
        content = event.get("content")
        if not isinstance(content, str):
            continue
        match = _USER_REQUEST_RE.search(content)
        last_content = (match.group(1) if match else content).strip()
    return last_content


def _spawn_detached(argv: list[str]) -> subprocess.Popen:
    """Lanza un worker separado con salida en `.last_self_compact.log` (respaldo DEVNULL)."""
    log_fh = None
    try:
        _paths.COMPACTED_DIR.mkdir(parents=True, exist_ok=True)
        log_fh = (_paths.COMPACTED_DIR / ".last_self_compact.log").open("ab")
    except OSError:
        log_fh = None
    try:
        return subprocess.Popen(
            argv,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log_fh if log_fh is not None else subprocess.DEVNULL,
            stderr=log_fh if log_fh is not None else subprocess.DEVNULL,
        )
    finally:
        if log_fh is not None:
            log_fh.close()


def running_file(conv_id: str) -> Path:
    return _state.running_file(conv_id)


def queue_file(conv_id: str) -> Path:
    return _state.queue_file(conv_id)


def _pid_runs_compaction(
    pid: int,
    conv_id: str,
    proc_root: Path = Path("/proc"),
    *,
    expected_start_ticks: int = 0,
) -> bool:
    """The worker started for ``conv_id`` is still alive (cmdline + start_ticks verify ownership)."""
    return _state.pid_runs_compaction(
        pid, conv_id, expected_start_ticks=expected_start_ticks, proc_root=proc_root
    )


def compaction_running(conv_id: str, proc_root: Path = Path("/proc")) -> bool:
    op = _state.active_op(conv_id, proc_root=proc_root, reconcile=True)
    if op is not None:
        return True
    try:
        info = json.loads(running_file(conv_id).read_text(encoding="utf-8"))
        pid = int(info.get("pid") or 0)
        ticks = int(info.get("start_ticks") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    return pid > 0 and _pid_runs_compaction(pid, conv_id, proc_root, expected_start_ticks=ticks)


def _norm(text: str) -> str:
    return _state._norm(text)


def _known_prompts(conv_id: str) -> set[str]:
    """Prompts this compaction already carries: its ``resume_prompt`` plus everything queued."""
    known: set[str] = set()
    op = _state.load_op(conv_id)
    if isinstance(op, dict) and op.get("resume_prompt"):
        known.add(_norm(str(op["resume_prompt"])))
    try:
        info = json.loads(running_file(conv_id).read_text(encoding="utf-8"))
        if isinstance(info, dict) and info.get("resume_prompt"):
            known.add(_norm(info["resume_prompt"]))
    except (OSError, ValueError, TypeError):
        pass
    for item in _state.peek_queue(conv_id):
        known.add(_norm(item.get("text", "")))
    known.discard("")
    return known


def enqueue(conv_id: str, text: str, timestamp: float) -> bool:
    """Queue ``text`` atomically unless this compaction already carries it. Returns True if added.

    AGY re-fires PreInvocation every ~140 ms with the same ``lastUserInput`` after a terminate
    (2026-11-27: 56 copies of one prompt in 8 s), so the same text must never be queued twice.
    """
    added, _mid = _state.enqueue_message(conv_id, text, timestamp)
    return added


def peek_queue(conv_id: str) -> list[dict]:
    """Read deduplicated queued prompts in FIFO order without removing them."""
    return _state.peek_queue(conv_id)


def ack_queue(conv_id: str, message_ids: list[str] | set[str]) -> int:
    """Consume only the messages confirmed delivered after verified relaunch."""
    return _state.ack_queue(conv_id, message_ids)


def drain_queue(conv_id: str) -> list[str]:
    """Prompts that arrived while compacting, oldest first; the file is consumed."""
    return _state.drain_queue_texts(conv_id)


_SILENT_REPEATS = 25


def _bump_repeats(conv_id: str) -> int:
    f = _paths.COMPACTED_DIR / f".repeats_{conv_id}"
    try:
        n = int(f.read_text(encoding="utf-8").strip() or 0) + 1
    except (OSError, ValueError):
        n = 1
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        _paths.atomic_write_text(f, str(n))
    except OSError:
        pass
    return n


def _recently_compacted(marker: Path, timestamp: float) -> bool:
    try:
        previous = float(marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    age = timestamp - previous
    return 0 <= age < _DEBOUNCE_SECONDS


def decide(
    payload: dict,
    *,
    env: dict | None = None,
    measure: Callable | None = None,
    spawn: Callable | None = None,
    now: float | Callable[[], float] | None = None,
    running: Callable[[str], bool] | None = None,
    proc_root: Path | None = None,
) -> dict:
    """Decide si el hook debe terminar el turno y comenzar una compactación.

    Solo dispara en la primera invocación del turno (``invocationNum`` 0 o ausente).
    El texto del usuario sale de ``lastUserInput``; el transcript es respaldo.
    Usa exclusión atómica por sesión (`session_lock`) para que ráfagas concurrentes de
    hooks produzcan exactamente UNA operación de compactación y UN relanzamiento.
    Las excepciones se convierten en ``{}`` para que un fallo del hook no interrumpa AGY.
    """
    try:
        active_env = os.environ if env is None else env
        if active_env.get("AGY_DASH_MACHINE_COMPACT", "1") == "0":
            return {}

        invocation_num = payload.get("invocationNum", 0)
        if int(invocation_num) != 0:
            return {}

        conv_id = str(payload.get("conversationId") or "").strip()
        if not conv_id:
            return {}

        transcript_value = payload.get("transcriptPath")
        transcript_path = Path(transcript_value) if transcript_value else None
        user_input = str(payload.get("lastUserInput") or "")
        if not user_input and transcript_path:
            user_input = last_user_input(transcript_path)
        command_input = user_input.lstrip()
        forced = command_input.startswith(_COMPACT_COMMAND)

        clock_value = now() if callable(now) else now
        timestamp = time.time() if clock_value is None else float(clock_value)

        # Acquire per-session lock so concurrent hook invocations serialize cleanly without
        # blocking other sessions.
        with _state.session_lock(conv_id):
            is_running = (running or compaction_running)(conv_id)
            if is_running:
                cur_op = _state.load_op(conv_id) or {}
                cur_op_id = str(cur_op.get("operation_id") or "")
                text = "" if forced else user_input.strip()
                if text:
                    _state.record_cut_prompt(conv_id, text, timestamp)
                added = False
                if text:
                    added, _mid = _state.enqueue_message(conv_id, text, timestamp)
                if text and not added:
                    # Same prompt again: AGY re-firing the hook, not Danny typing.
                    # Cut silently; past _SILENT_REPEATS emit a rate-limited visible error
                    # (every _SILENT_REPEATS retries, never flooding 34 lines in a row).
                    n_rep = _bump_repeats(conv_id)
                    if n_rep <= _SILENT_REPEATS or ((n_rep - (_SILENT_REPEATS + 1)) % _SILENT_REPEATS != 0):
                        if n_rep in (1, _SILENT_REPEATS):
                            _state.emit_event(
                                "request_deduplicated",
                                session_id=conv_id,
                                operation_id=cur_op_id,
                                hook_event="PreInvocation",
                                reason=f"refire_silent_n={n_rep}",
                                outcome="deduplicated",
                                pending_messages=_state.count_queued(conv_id),
                                ts=timestamp,
                            )
                        return {"terminationBehavior": "terminate"}
                    _state.emit_event(
                        "request_deduplicated",
                        session_id=conv_id,
                        operation_id=cur_op_id,
                        hook_event="PreInvocation",
                        reason=f"refire_visible_fallback_n={n_rep}",
                        outcome="deduplicated_visible",
                        pending_messages=_state.count_queued(conv_id),
                        ts=timestamp,
                    )
                else:
                    _state.emit_event(
                        "request_deduplicated",
                        session_id=conv_id,
                        operation_id=cur_op_id,
                        hook_event="PreInvocation",
                        reason="queued_new_prompt" if added else "forced_while_running",
                        outcome="queued" if added else "deduplicated",
                        pending_messages=_state.count_queued(conv_id),
                        ts=timestamp,
                    )
                note = ("tu mensaje queda en cola y se entrega al continuar" if text
                        else "ya está en curso; no hace falta pedirla otra vez")
                return {
                    "injectSteps": [{"errorMessage": {"userMessage":
                                     f"🗜 compactando con NVIDIA: {note}. Esta pestaña se relanza sola."}}],
                    "terminationBehavior": "terminate",
                }

            marker = _paths.HEARTBEATS_DIR / f"{conv_id}.autocompact"
            if _recently_compacted(marker, timestamp):
                return {}

            threshold = int(active_env.get("AGY_DASH_AUTO_COMPACT_TOKENS", "250000"))
            if threshold <= 0 and not forced:
                return {}
            model_name = str(payload.get("modelName") or "")
            measure_fn = measure or _compact.measure_session_context
            metrics = measure_fn(
                conv_id,
                transcript_path=transcript_path,
                model_name=model_name,
            )
            used_tokens = int(metrics.get("used_tokens") or 0)
            if not forced and used_tokens < threshold:
                return {}

            if forced:
                resume_prompt = command_input[len(_COMPACT_COMMAND) :].strip() or "continúa"
            else:
                resume_prompt = user_input.strip() or "continúa"
            cwd = str(payload.get("cwd") or "").strip()
            if not cwd:
                ws_list = payload.get("workspacePaths")
                if isinstance(ws_list, list) and ws_list:
                    cwd = str(ws_list[0] or "").strip()
            argv = [
                sys.executable,
                str(_paths.SELF_PATH),
                "self-compact",
                conv_id,
                "--hook-cut",
                "--resume-prompt",
                resume_prompt,
            ]
            if cwd:
                argv.extend(["--cwd", cwd])

            op_id = _state.new_operation_id()
            _state.emit_event(
                "request_received",
                session_id=conv_id,
                operation_id=op_id,
                handoff_id=conv_id[:8],
                hook_event="PreInvocation",
                prev_state="IDLE",
                new_state="REQUESTED",
                reason=f"forced={forced} tokens={used_tokens} threshold={threshold}",
                outcome="accepted",
                ts=timestamp,
            )

            marker.parent.mkdir(parents=True, exist_ok=True)
            _paths.atomic_write_text(marker, str(timestamp))
            try:
                (_paths.COMPACTED_DIR / f".repeats_{conv_id}").unlink()
            except OSError:
                pass
            try:
                proc = (spawn or _spawn_detached)(argv)
                pid = getattr(proc, "pid", 0)
                worker_pid = pid if isinstance(pid, int) and pid > 0 else 0
                if worker_pid > 0:
                    if proc_root is not None:
                        worker_ticks = _procs.proc_start_ticks(worker_pid, proc_root=proc_root)
                    elif spawn is None:
                        worker_ticks = _procs.proc_start_ticks(worker_pid)
                    else:
                        worker_ticks = 0
                else:
                    worker_ticks = 0
                cut_hashes = [h for h in (_state.prompt_hash(user_input), _state.prompt_hash(resume_prompt)) if h]
                if worker_pid > 0:
                    rf = running_file(conv_id)
                    rf.parent.mkdir(parents=True, exist_ok=True)
                    _paths.atomic_write_text(
                        rf,
                        json.dumps(
                            {
                                "pid": worker_pid,
                                "start_ticks": worker_ticks,
                                "operation_id": op_id,
                                "at": timestamp,
                                "resume_prompt": resume_prompt,
                            },
                            ensure_ascii=False,
                        ),
                        mode=0o600,
                    )
                    _state.save_op(
                        conv_id,
                        {
                            "operation_id": op_id,
                            "session_id": conv_id,
                            "state": "REQUESTED",
                            "trigger": "explicit" if forced else "auto",
                            "worker_pid": worker_pid,
                            "worker_start_ticks": worker_ticks,
                            "resume_prompt": resume_prompt,
                            "cut_prompt_hashes": cut_hashes,
                            "last_cut_at": timestamp,
                            "target_win_id": "",
                            "target_pane_id": "",
                            "target_tty": "",
                            "orig_agy_pid": 0,
                            "orig_agy_start_ticks": 0,
                            "handoff_id": conv_id[:8],
                            "handoff_path": "",
                            "compactor_calls": 0,
                            "relaunch_attempts": 0,
                            "created_at": timestamp,
                            "updated_at": timestamp,
                        },
                    )
            except Exception:
                try:
                    marker.unlink()
                except OSError:
                    pass
                _state.emit_event(
                    "request_failed",
                    session_id=conv_id,
                    operation_id=op_id,
                    hook_event="PreInvocation",
                    prev_state="REQUESTED",
                    new_state="FAILED",
                    reason="spawn_failed",
                    outcome="error",
                    ts=timestamp,
                )
                raise

        reason = (
            f"/compactnvidia (contexto {used_tokens} tokens)"
            if forced and used_tokens < threshold
            else f"contexto {used_tokens} tokens ≥ {threshold}"
        )
        message = (
            f"{reason}: compactando con NVIDIA sin pasar por el modelo; "
            "esta pestaña se relanza sola ya compactada y tu mensaje va como siguiente paso."
        )
        return {
            "injectSteps": [{"errorMessage": {"userMessage": message}}],
            "terminationBehavior": "terminate",
        }
    except Exception:
        return {}


def hook_main(stdin_text: str, env: dict | None = None) -> str:
    """Parsea la entrada del hook y serializa la decisión, sin propagar fallos."""
    try:
        payload = json.loads(stdin_text)
        if not isinstance(payload, dict):
            return "{}"
        return json.dumps(decide(payload, env=env), ensure_ascii=False)
    except Exception:
        return "{}"
