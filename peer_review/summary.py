"""Short result: the Moderator's summary block and the short view that the CLI prints by default."""
from __future__ import annotations

from typing import Any

from .config import sanitize_single_line, sanitize_terminal_text

SUMMARY_START = "<!-- peer-review:summary -->"
SUMMARY_END = "<!-- /peer-review:summary -->"
MAX_SUMMARY_CHARS = 4000
# The block opens the answer. Text before it (a title line) stays short; a marker that shows up
# later in the answer is a quotation, not the summary.
MAX_CHARS_BEFORE_SUMMARY = 600
MAX_LISTED_FINDING_CHARS = 400

SUMMARY_INSTRUCTION = (
    f"0. **Summary**: Write the line `{SUMMARY_START}` first, then at most 10 lines (the verdict in one "
    "sentence, then the most important points and the next step for the user; no tables), then the line "
    f"`{SUMMARY_END}`. Many readers see only these lines: they must be true on their own, and they must "
    "name the run status when the run is INCOMPLETE.\n"
)


def extract_summary(answer: str) -> str:
    """The text between the two summary markers at the start of a Moderator answer, or "" when unusable."""
    start = answer.find(SUMMARY_START)
    if start < 0 or len(answer[:start].strip()) > MAX_CHARS_BEFORE_SUMMARY:
        return ""
    end = answer.find(SUMMARY_END, start + len(SUMMARY_START))
    if end < 0:
        return ""
    body = answer[start + len(SUMMARY_START) : end].strip()
    if not body or len(body) > MAX_SUMMARY_CHARS:
        return ""
    return sanitize_terminal_text(body)


def render_short_result(summary: str, final_answer: str, adversarial: dict[str, Any], artifact_dir: str) -> str:
    """The default CLI output: warnings, summary, findings that still need the user, path of the full answer.

    Findings that the Moderator fixed are counted, not listed; a finding that is open or was not
    adopted is listed, because the user decides on it.
    """
    lines: list[str] = []
    for line in final_answer.splitlines()[:8]:
        if line.startswith("> **WARNING"):
            lines += [line, ""]
    lines += [summary.strip(), ""]
    if adversarial.get("enabled"):
        counts = adversarial.get("counts") or {}
        judge = adversarial.get("judge") or {}
        status = sanitize_single_line(str(adversarial.get("status", "unknown")), max_len=40)
        head = f"Adversarial review: {status}"
        if judge.get("model_version"):
            head += f" · judge {sanitize_single_line(str(judge['model_version']), max_len=80)}"
        head += (
            f" · fixed {int(counts.get('fixed', 0))} · not adopted {int(counts.get('not_adopted', 0))}"
            f" · open {int(counts.get('open', 0))}"
        )
        lines.append(head)
        for finding in adversarial.get("findings") or []:
            disposition = str(finding.get("disposition", ""))
            if disposition == "fixed":
                continue
            reason = sanitize_single_line(str(finding.get("reason", "")), max_len=MAX_LISTED_FINDING_CHARS)
            note = sanitize_single_line(str(finding.get("note", "")), max_len=MAX_LISTED_FINDING_CHARS)
            label = sanitize_single_line(disposition.upper().replace("_", " ") or "OPEN", max_len=20)
            item = f"- {sanitize_single_line(str(finding.get('finding_id', '?')), max_len=12)} [{label}] {reason}"
            if note:
                item += f" — Moderator: {note}"
            lines.append(item)
        lines.append("")
    full_path = sanitize_single_line(artifact_dir.rstrip("/") + "/final_answer.md", max_len=400)
    lines.append(
        f"Full answer ({len(final_answer.splitlines())} lines, every finding with its outcome): {full_path}"
    )
    return "\n".join(lines)
