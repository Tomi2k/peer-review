"""Experimental, opt-in Claude Code `Stop` hook: no verdict from the calling model while a Peer Review runs.

Nothing installs or activates this hook. It runs only when you register it yourself.

The problem: the calling model answers the user's question itself and only then starts (or waits
for) the Peer Review. The user reads an unchecked answer first, and it anchors their judgment.

Three layers work against that. Layer 1 is the rule in the skill. Layer 2 is the start box of
`peer-review run` ("No answer yet"). This hook is layer 3: while a run started from the same
Claude Code session is active, it checks the message the model ends its turn with. A message
longer than a few status lines blocks the stop once, and the model is told to retract it.

Limits, stated plainly:
- A `Stop` hook fires after the message was shown. It cannot take text back, and it cannot force
  the retraction: it asks the model once to mark that text as unverified.
- It checks at the end of a turn, and only while a run is active. A verdict written in the turn
  before the run starts, or after the run ended, is never seen.
- The length rule looks at the form of a message, not at its content. A short verdict passes. A
  long message about an unrelated topic is blocked once; the model then says so in one line.
- While a second run from the same session is still active, it can block the answer that reports
  the result of the first run.
- It acts only on runs whose marker carries this session's ID (`CLAUDE_CODE_SESSION_ID`) and
  lies in the state directory this hook reads (`--state-dir`, else the configured one).
- It never blocks twice in a row (`stop_hook_active`). When another `Stop` hook blocked first,
  the turn therefore ends unchecked. It never blocks on its own errors.

To try it, register it in Claude Code settings (see README, "Claude Code stop gate"):
    python3 -I /path/to/peer_review/stop_gate.py [--state-dir DIR ...] [--config FILE]
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

# Support direct execution via `python3 -I peer_review/stop_gate.py`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from peer_review.config import load_config, read_regular_file_bounded, sanitize_single_line
    from peer_review.progress import (
        ACTIVE_DIRNAME,
        MARKER_LIVE,
        MAX_EXPECTED_SECONDS,
        MAX_MARKER_BYTES,
        marker_state,
    )

    _IMPORT_ERROR: Exception | None = None
except Exception as exc:  # noqa: BLE001 - by design: a broken install must never trap the session
    _IMPORT_ERROR = exc

MAX_STATUS_CHARS = 400
MAX_STATUS_LINES = 3
MAX_MARKER_AGE_SECONDS = 3 * 60 * 60
MAX_STDIN_BYTES = 4 * 1024 * 1024
TRANSCRIPT_TAIL_BYTES = 512 * 1024
# Set by the runner for every reviewer subprocess (see adapters): the gate never acts there.
NESTED_ENV = "PEER_REVIEW_NESTED"
# Characters of an empty frame line of the runner's start box (Unicode and ASCII form).
_FRAME_CHARS = frozenset("┌┐└┘─│+-| \t")


def _is_frame_line(line: str) -> bool:
    return set(line) <= _FRAME_CHARS or line.strip().startswith("```")


def is_status_only(text: str) -> bool:
    """True when the message is short enough to be a status note (or is empty).

    The rule measures length, not content: a short verdict passes, and a long message about
    another topic does not. Lines that hold only box-drawing characters or a code-fence mark are
    not counted, so the runner's start box may be passed on as it is.
    """
    stripped = str(text or "").strip()
    lines = [line for line in stripped.splitlines() if line.strip() and not _is_frame_line(line)]
    return len(stripped) <= MAX_STATUS_CHARS and len(lines) <= MAX_STATUS_LINES


def active_runs(state_dir: str | Path, session_id: str, now: datetime | None = None) -> list[dict[str, Any]]:
    """Markers of live Peer Review runs that were started from the given Claude Code session.

    Oldest start first. A marker that cannot be read or parsed is skipped on its own; it does not
    hide the other markers.
    """
    if not session_id:
        return []
    now = now or datetime.now(timezone.utc)
    active_dir = Path(state_dir).expanduser() / ACTIVE_DIRNAME
    try:
        paths = sorted(active_dir.glob("run-*.json"))
    except OSError:
        return []
    found: list[tuple[datetime, dict[str, Any]]] = []
    for path in paths:
        try:
            marker = json.loads(read_regular_file_bounded(path, MAX_MARKER_BYTES).decode("utf-8"))
            if not isinstance(marker, dict) or str(marker.get("session_id") or "") != session_id:
                continue
            started = datetime.strptime(str(marker.get("started_at_utc")), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc
            )
            if marker_state(path, marker) != MARKER_LIVE:
                continue
        except (OSError, ValueError, RecursionError):
            continue
        age = (now - started).total_seconds()
        if 0 <= age <= MAX_MARKER_AGE_SECONDS:
            found.append((started, marker))
    found.sort(key=lambda item: item[0])
    return [marker for _, marker in found]


def _is_user_prompt(entry: dict[str, Any]) -> bool:
    """True for a transcript entry in which the user wrote. Tool results are `user` entries too."""
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(isinstance(block, dict) and block.get("type") != "tool_result" for block in content)
    return False


def _last_assistant_text(transcript_path: str) -> str:
    """Fallback for clients that do not pass `last_assistant_message`: read the transcript tail.

    Only the current turn is read: the search goes backwards and ends at the last message the user
    wrote, so an answer of an earlier turn is never judged. Returns "" (nothing to judge) when the
    path is not a regular file or when the last entry does not fit into the tail window.
    """
    if not transcript_path:
        return ""
    try:
        # O_NONBLOCK: opening a named pipe must not wait for a writer.
        fd = os.open(Path(transcript_path).expanduser(), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode):
                return ""
            fh.seek(max(0, info.st_size - TRANSCRIPT_TAIL_BYTES))
            tail = fh.read(TRANSCRIPT_TAIL_BYTES).decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return ""
    for line in reversed(tail.splitlines()):
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("type") == "user" and _is_user_prompt(entry):
            return ""
        if entry.get("type") != "assistant":
            continue
        content = (entry.get("message") or {}).get("content") if isinstance(entry.get("message"), dict) else None
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = [str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
            if any(t.strip() for t in texts):
                return "\n".join(texts)
    return ""


def decide(
    hook_input: dict[str, Any],
    state_dir: str | Path | Iterable[str | Path],
    now: datetime | None = None,
) -> dict[str, str] | None:
    """Return the block decision for a `Stop` hook input, or None to let the turn end.

    `state_dir` is one state directory or several. `stop_hook_active` always lets the turn end,
    also when another hook caused the continuation: the gate must not loop.
    """
    if hook_input.get("stop_hook_active"):
        return None
    event = hook_input.get("hook_event_name")
    if event is not None and event != "Stop":
        return None
    session_id = str(hook_input.get("session_id") or "")
    state_dirs = [state_dir] if isinstance(state_dir, (str, os.PathLike)) else list(state_dir)
    runs = [run for one_dir in state_dirs for run in active_runs(one_dir, session_id, now)]
    if not runs:
        return None
    message = hook_input.get("last_assistant_message")
    if not isinstance(message, str):
        message = _last_assistant_text(str(hook_input.get("transcript_path") or ""))
    if is_status_only(message):
        return None
    run = max(runs, key=lambda marker: str(marker.get("started_at_utc", "")))  # the newest run ends last
    started = sanitize_single_line(str(run.get("started_at_utc", "")), max_len=32)
    expected = run.get("expected_seconds")
    duration = ""
    if isinstance(expected, int) and not isinstance(expected, bool) and 0 < expected <= MAX_EXPECTED_SECONDS:
        minutes = max(1, round(expected / 60))
        duration = f", expected duration about {minutes} minute{'' if minutes == 1 else 's'}"
    return {
        "decision": "block",
        "reason": (
            f"A Peer Review run started from this session is still active (started {started}{duration}). "
            "Until the runner prints its result, the peer-review skill allows only short status lines: "
            "no assessment of the task under review and no preliminary answer. Your last message was "
            "longer than a status note. Write ONE short line now. If that message judged or answered "
            "the task under review: tell the user to disregard it, because it is unverified and the "
            "Peer Review result will follow. If it reported the printed result of a Peer Review run "
            "that has finished, or was about a different topic: say that in one line and retract "
            "nothing. Do not repeat or summarize the earlier text. Then wait for the run."
        ),
    }


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="stop_gate", add_help=False, allow_abbrev=False)
    parser.add_argument("--state-dir", action="append", default=[])
    parser.add_argument("--config", default=None)
    return parser.parse_known_args(argv)[0]


def main(argv: list[str] | None = None) -> int:
    """Hook entrypoint. Always exits 0: a broken gate must never trap the session.

    `--state-dir DIR` (repeatable) names the state directories to read. Give it when runs are
    started with their own config; otherwise the hook reads the `state_dir` of `--config FILE`,
    of `PEER_REVIEW_CONFIG`, or of the default config, which may be another directory.
    """
    try:
        if _IMPORT_ERROR is not None or os.environ.get(NESTED_ENV) == "1":
            return 0
        args = _parse_args(list(argv or []))
        raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES:
            return 0
        hook_input = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(hook_input, dict):
            return 0
        state_dirs = args.state_dir or [load_config(args.config)["state_dir"]]
        decision = decide(hook_input, state_dirs)
        if decision is not None:
            sys.stdout.write(json.dumps(decision) + "\n")
    except (Exception, SystemExit):  # noqa: BLE001 - by design: any failure lets the turn end normally
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
