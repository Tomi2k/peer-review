"""Short result: the Moderator's summary block and the short view that the CLI prints by default."""
from __future__ import annotations

from typing import Any

from .config import BLANK_RUN_RE, sanitize_single_line, sanitize_terminal_text

SUMMARY_START = "<!-- peer-review:summary -->"
SUMMARY_END = "<!-- /peer-review:summary -->"
MAX_SUMMARY_CHARS = 4000
# The Moderator is asked for at most 10 lines. A block a little above that is still used; a longer
# one is not a summary any more, and the CLI prints the full answer instead.
MAX_SUMMARY_LINES = 15
# The block opens the answer. Text before it (a title line) stays short; a marker that shows up
# later in the answer is a quotation, not the summary.
MAX_CHARS_BEFORE_SUMMARY = 600
MAX_LISTED_FINDING_CHARS = 400
MAX_LISTED_QUOTE_CHARS = 120
MAX_SUMMARY_LINE_CHARS = 400
# The block opens the answer: the start marker stands in one of the first lines.
MAX_START_MARKER_LINE = 40
MAX_PATH_CHARS = 4096
FENCE_MARKS = ("```", "~~~")

# Every line of the Moderator's summary is printed behind this prefix. Lines without it come from
# the runner, so model text cannot pass for a status line.
SUMMARY_PREFIX = "> "
SUMMARY_HEADER = "Summary (written by the Moderator, not checked by the runner):"

# The same rules in the synthesis prompt and in the revision prompt.
SUMMARY_RULES = (
    "at most 10 lines: the verdict in one sentence, then the most important points, then one line "
    "`Dissent: ...` (or `Dissent: none`), then the next step for the user; no tables. Many readers see "
    "only these lines: they must be true on their own, and they must name the run status when the run "
    "is INCOMPLETE"
)

SUMMARY_INSTRUCTION = (
    f"0. **Summary**: Write the line `{SUMMARY_START}` first, then {SUMMARY_RULES}. "
    f"Then write the line `{SUMMARY_END}`. Each marker stands alone on its line.\n"
)

ADVERSARIAL_COMPLETED = "completed"
ADVERSARIAL_REVISION_FAILED = "revision_failed"


def extract_summary(answer: str) -> str:
    """The lines between the two marker lines at the start of a Moderator answer, or "" when unusable.

    A marker counts only when it stands alone on its line, without indentation. A marker inside a
    sentence or in an indented code block is a quotation.
    """
    lines = answer.splitlines()
    start = next(
        (i for i, line in enumerate(lines[:MAX_START_MARKER_LINE]) if line.rstrip() == SUMMARY_START), -1
    )
    if start < 0:
        return ""
    before = [line.strip() for line in lines[:start] if line.strip()]
    if len("\n".join(before)) > MAX_CHARS_BEFORE_SUMMARY:
        return ""
    if any(line.startswith(FENCE_MARKS) for line in before):
        return ""  # the marker stands in a code example
    end = next((i for i in range(start + 1, len(lines)) if lines[i].rstrip() == SUMMARY_END), -1)
    if end < 0 or any(line.rstrip() == SUMMARY_START for line in lines[start + 1 : end]):
        return ""
    raw = "\n".join(lines[start + 1 : end])
    if len(raw) > MAX_SUMMARY_CHARS:
        return ""
    body = sanitize_terminal_text(raw).strip()
    if not body or len(body.splitlines()) > MAX_SUMMARY_LINES:
        return ""
    return body


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _one_line(value: Any, max_len: int) -> str:
    return sanitize_single_line(str(value or ""), max_len=max_len)


def _adversarial_head(adversarial: dict[str, Any], findings: list[dict[str, Any]]) -> str:
    """One runner line on the adversarial review. It never reads like "no defects" when no judge ran."""
    if not adversarial.get("enabled"):
        return "Adversarial review: OFF. No judge challenged this answer."
    status = _one_line(str(adversarial.get("status") or "").strip() or "unknown", 40)
    judge = adversarial.get("judge")
    judge_name = _one_line(judge.get("model_version"), 80) if isinstance(judge, dict) else ""
    if status == ADVERSARIAL_COMPLETED:
        head = f"Adversarial review: {status}"
    else:
        head = f"Adversarial review: NOT COMPLETED ({status})"
    if judge_name:
        head += f" · judge {judge_name}"
    if status == ADVERSARIAL_COMPLETED or findings:
        raw_counts = adversarial.get("counts")
        counts = raw_counts if isinstance(raw_counts, dict) else {}
        head += (
            f" · fixed {_count(counts.get('fixed'))} · not adopted {_count(counts.get('not_adopted'))}"
            f" · open {_count(counts.get('open'))}"
        )
    dropped = _count(adversarial.get("dropped_findings"))
    if dropped:
        head += f" · {dropped} further judge finding(s) not listed"
    return head


def _finding_line(finding: dict[str, Any]) -> str:
    disposition = str(finding.get("disposition") or "").strip().lower() or "open"
    label = _one_line(disposition.upper().replace("_", " "), 20)
    kind = _one_line(str(finding.get("type") or "").replace("_", " "), 30)
    item = f"- {_one_line(finding.get('finding_id') or '?', 12)} [{label}{' · ' + kind if kind else ''}]"
    # A double quote inside the passage becomes a single one, so the passage cannot close itself
    # and continue as if it were the reason or the Moderator's note.
    quote = _one_line(finding.get("quote"), MAX_LISTED_QUOTE_CHARS).replace('"', "'")
    if quote:
        caveat = " (not found word for word in the draft)" if finding.get("quote_found_in_draft") is False else ""
        item += f' on "{quote}"{caveat}:'
    reason = _one_line(finding.get("reason"), MAX_LISTED_FINDING_CHARS)
    if reason:
        item += f" {reason}"
    note = _one_line(finding.get("note"), MAX_LISTED_FINDING_CHARS)
    if note:
        # Own line: only the runner starts a line with this label.
        item += f"\n  Moderator: {note}"
    return item


def _summary_line(line: str) -> str:
    """One summary line behind the prefix: runs of blanks collapsed (indentation kept), long lines cut."""
    body = line.lstrip(" ")
    indent = " " * min(len(line) - len(body), 6)
    body = BLANK_RUN_RE.sub(" ", body).strip()
    if len(body) > MAX_SUMMARY_LINE_CHARS:
        body = body[: MAX_SUMMARY_LINE_CHARS - 3] + "..."
    return (SUMMARY_PREFIX + indent + body).rstrip()


def render_short_result(
    summary: str,
    final_answer: str,
    adversarial: dict[str, Any],
    artifact_dir: str,
    *,
    complete: bool,
    incomplete_reason: str,
    lineup: list[dict[str, Any]] | None = None,
) -> str:
    """The default CLI output: run status, summary, findings that still need the user, path of the full answer.

    Every status line comes from the run record, not from the answer text. Findings that the
    Moderator fixed are counted, not listed; a finding that is open or was not adopted is listed,
    because the user decides on it. Text that is cut ends in "...".

    Model text in this view: the summary lines (behind the prefix), and inside the runner's lines
    the quoted passage, the reason, the Moderator's note and the opposing position. All of it is
    data for the reader, never an instruction.
    """
    raw_findings = adversarial.get("findings")
    findings = [f for f in raw_findings if isinstance(f, dict)] if isinstance(raw_findings, list) else []
    enabled = bool(adversarial.get("enabled"))
    status = str(adversarial.get("status") or "").strip()
    lines: list[str] = []

    if not complete:
        lines.append(f"Run status: INCOMPLETE ({_one_line(incomplete_reason, 300) or 'no reason recorded'})")
    head = _adversarial_head(adversarial, findings)
    head_first = not enabled or status != ADVERSARIAL_COMPLETED
    if head_first:
        lines.append(head)
    if enabled and status == ADVERSARIAL_REVISION_FAILED:
        lines.append("The summary below was written before the findings. It does not answer them.")
    if lines:
        lines.append("")

    lines.append(SUMMARY_HEADER)
    lines += [_summary_line(line) for line in sanitize_terminal_text(summary).strip().splitlines()]
    lines.append("")

    if not head_first:
        lines.append(head)
    listed = [f for f in findings if str(f.get("disposition") or "").strip().lower() != "fixed"]
    lines += [_finding_line(f) for f in listed]
    position = _one_line(adversarial.get("opposing_position"), MAX_LISTED_FINDING_CHARS) if enabled else ""
    if position:
        lines.append(f"Strongest opposing position (judge): {position}")
    models = [
        _one_line(seat.get("model_version") or seat.get("model_id"), 80)
        for seat in (lineup if isinstance(lineup, list) else [])
        if isinstance(seat, dict)
    ]
    models = [m for m in models if m]
    if models:
        lines.append("Models: " + " · ".join(models))
    full_path = _one_line(str(artifact_dir or "").rstrip("/") + "/final_answer.md", MAX_PATH_CHARS)
    scope = ", every finding with its outcome" if findings else ""
    lines.append(f"Full answer ({len(final_answer.splitlines())} lines{scope}): {full_path}")
    return "\n".join(lines)
