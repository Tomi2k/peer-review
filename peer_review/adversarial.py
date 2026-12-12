"""Adversarial clean-context review: judge selection, strict parsing, and the deterministic ledger.

After the Moderator has written its draft, one Hostile Judge from a different provider attacks
that draft in one new model call. It gets the frozen context packet and the draft, and no separate
debate transcript. This module holds the parts that must not depend on any model: who may judge,
how model output is parsed and bounded, and how the final "what happened to every finding" section
is rendered. The runner renders that section itself, so no model can drop or rewrite a finding.

Limits that this module cannot remove (they are stated in the rendered section and the README):
- The draft itself summarizes the debate ("Key Peer Review Corrections", "Models & Provenance"),
  so the judge's context is clean of the transcript, not of every trace of the debate.
- `fixed` is the Moderator's own statement. Code checks only that the revised answer differs from
  the draft, not that the change answers the finding.
- A candidate rank is the position the judge gave a candidate in its own output. Code cannot see
  the order in which the judge found its candidates, and it does not check that a finding matches
  the candidate it points to.

Idea credit: the "Model A builder -> new clean chat -> rival Model B hostile judge (weak claim,
logic leap, missing step) -> your final call" habit shown in a YouTube video by @gumirovbrothers
("SpaceX Engineer Revealed How The Top 1% Uses...", slide "Habit 2/6").
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

from .config import redact_secrets, sanitize_single_line, sanitize_terminal_text
from .models import SeatConfig
from .prompts import MAX_ADVERSARIAL_FINDINGS, MAX_LONG_LIST_CANDIDATES, MIN_LONG_LIST_CANDIDATES

FINDING_TYPE_LABELS = {
    "weak_claim": "Weak claim",
    "logic_leap": "Logic leap",
    "missing_step": "Missing step",
    "unexamined_fence": "Unexamined fence",
    "other": "Other objection",
}
KNOWN_FINDING_TYPES = ("weak_claim", "logic_leap", "missing_step", "unexamined_fence")
DISPOSITION_LABELS = {
    "fixed": "FIXED",
    "not_adopted": "NOT ADOPTED",
    "open": "OPEN",
}

MAX_JUDGE_ATTEMPTS = 2
MAX_POSITION_CHARS = 1500
MAX_QUOTE_CHARS = 400
MAX_REASON_CHARS = 800
MAX_NOTE_CHARS = 800
MAX_CANDIDATE_DISPLAY_CHARS = 200
UNREADABLE_CANDIDATE = "(unreadable entry)"
LONG_LIST_FILENAME = "adversarial_long_list.json"
SECTION_FILENAME = "adversarial_review.md"
REVISION_DIFF_FILENAME = "adversarial_revision.diff"
SECTION_HEADING = "Adversarial Clean-Context Review"

STATUS_DISABLED = "disabled"
STATUS_COMPLETED = "completed"
STATUS_JUDGE_FAILED = "judge_failed"
STATUS_NO_RIVAL_JUDGE = "no_rival_judge"
STATUS_FINDINGS_UNREADABLE = "judge_findings_unreadable"
STATUS_REVISION_FAILED = "revision_failed"
STATUS_REVISION_INCOMPLETE = "revision_incomplete"
STATUS_SKIPPED_NO_DRAFT = "skipped_no_draft"
STATUS_SKIPPED_CALLER_MODE = "skipped_caller_mode"

# Statuses that mean "the step was switched on, a draft existed, and the step did not finish".
INCOMPLETE_STATUSES = frozenset(
    {
        STATUS_JUDGE_FAILED,
        STATUS_NO_RIVAL_JUDGE,
        STATUS_FINDINGS_UNREADABLE,
        STATUS_REVISION_FAILED,
        STATUS_REVISION_INCOMPLETE,
    }
)

# Why a finding has no usable candidate rank (long list only). "" means the rank is usable.
RANK_MISSING = "missing"
RANK_NOT_INTEGER = "not_integer"
RANK_OUT_OF_RANGE = "out_of_range"
RANK_BEYOND_CUT = "beyond_cut"
RANK_PLACEHOLDER = "placeholder"
RANK_DUPLICATE = "duplicate"
_RANK_ISSUE_TEXT = {
    RANK_MISSING: "no rank given",
    RANK_NOT_INTEGER: "the rank is not an integer",
    RANK_OUT_OF_RANGE: "the rank lies outside the candidate list",
    RANK_BEYOND_CUT: f"the rank lies beyond the {MAX_LONG_LIST_CANDIDATES} stored candidates",
    RANK_PLACEHOLDER: "the rank points at an unreadable candidate",
    RANK_DUPLICATE: "more than one finding names this rank",
}
RANK_SEMANTICS = (
    "position of the candidate in the judge's own output list (self-report); "
    "not an observed order of discovery, and not checked against the finding's content"
)

# Names under which one vendor appears as provider key, API style, CLI type, or creator slug.
# "openai-compatible" is a wire format shared by several vendors, so it is never an identity.
_VENDOR_ALIASES = {
    "anthropic": "anthropic",
    "claude": "anthropic",
    "claude-code": "anthropic",
    "openai": "openai",
    "codex": "openai",
    "google": "google",
    "gemini": "google",
    "agy": "google",
    "antigravity": "google",
    "antigravity-cli": "google",
    "xai": "xai",
    "grok": "xai",
    "grok-build": "xai",
}
_NON_IDENTITY_STYLES = frozenset({"openai-compatible"})

# A Markdown heading line that carries the title of the section only the runner may write.
_OWN_SECTION_HEADING_RE = re.compile(
    rf"^[ \t]{{0,3}}#{{1,6}}[^\n]*{re.escape(SECTION_HEADING)}", re.IGNORECASE | re.MULTILINE
)


@dataclass
class AdversarialFinding:
    finding_id: str
    type: str
    quote: str
    reason: str
    quote_found_in_draft: bool
    disposition: str = "open"  # "fixed" | "not_adopted" | "open"
    note: str = ""
    # Long list only. `candidate_rank` is the 1-based position of this finding in the judge's
    # candidate list, kept only when it is usable (see `rank_issue`). It is the judge's own
    # statement about its output list, not an observed order of discovery.
    candidate_rank: int | None = None
    # What the judge wrote as rank: the integer, or a short text of any other value.
    candidate_rank_raw: int | str | None = None
    # "" or one of the RANK_* reasons why `candidate_rank` is None.
    rank_issue: str = ""
    # The first position at which the same candidate text stands (equal to `candidate_rank`
    # unless the judge listed one text twice). The late/early count uses this rank.
    earliest_rank: int | None = None


@dataclass
class JudgeReply:
    """One parsed Hostile Judge answer."""

    opposing_position: str
    findings: list[AdversarialFinding]
    dropped_malformed: int = 0
    dropped_over_limit: int = 0
    candidates: list[str] = field(default_factory=list)
    candidate_count_raw: int = 0


@dataclass
class AdversarialReview:
    enabled: bool
    status: str
    detail: str = ""
    judge: dict[str, str] = field(default_factory=dict)
    moderator_provider: str = ""
    opposing_position: str = ""
    findings: list[AdversarialFinding] = field(default_factory=list)
    # Judge findings that are not listed: unreadable ones and those above the limit (sum of both).
    dropped_findings: int = 0
    dropped_malformed: int = 0
    dropped_over_limit: int = 0
    # True/False once a Moderator revision was applied; None when the draft was never revised.
    answer_changed: bool | None = None
    # Every judge call of this run, also the failed ones (seat, outcome, kind of error).
    judge_attempts: list[dict[str, Any]] = field(default_factory=list)
    # Long list (default): the judge's 30 to 50 candidates in the order the judge wrote them.
    long_list: bool = False
    candidates: list[str] = field(default_factory=list)
    # Length of the judge's list before the cut at MAX_LONG_LIST_CANDIDATES.
    candidate_count_raw: int = 0

    def counts(self) -> dict[str, int]:
        out = {"fixed": 0, "not_adopted": 0, "open": 0}
        for item in self.findings:
            out[item.disposition if item.disposition in out else "open"] += 1
        return out

    def long_list_protocol(self) -> dict[str, Any]:
        """The long-list record: the candidate rank of every finding and of every adopted one.

        "Adopted" means the Moderator reported that it changed the answer (`fixed`). `open` and
        `not_adopted` are both "not adopted" and are counted separately. "Late" means rank 13 or
        later (rank > `first_page_size`). When the judge listed one candidate text twice, the late
        counts use the first position of that text (`earliest_rank`, `adopted_counted_ranks`);
        `candidate_rank` and `adopted_ranks` keep the rank the judge stated.

        What the numbers do NOT show: a rank is the position the judge gave a candidate in its own
        output list (a self-report). Code cannot observe the order of discovery. A late rank also
        does not show that a judge without the candidate list would have missed the point: that
        judge reports its most severe findings, not its first twelve ideas.

        `valid_for_measurement` is False whenever the record cannot be counted as it stands; the
        reasons are in `invalid_reasons`. This check does not depend on the findings.
        """
        first_page = MAX_ADVERSARIAL_FINDINGS
        counts = self.counts()
        adopted = [item for item in self.findings if item.disposition == "fixed"]
        readable = sum(1 for text in self.candidates if text != UNREADABLE_CANDIDATE)
        raw_count = max(self.candidate_count_raw, len(self.candidates))
        truncated = raw_count > len(self.candidates)
        meets_minimum = readable >= MIN_LONG_LIST_CANDIDATES
        rank_issues: dict[str, int] = {}
        for item in self.findings:
            if item.rank_issue:
                rank_issues[item.rank_issue] = rank_issues.get(item.rank_issue, 0) + 1

        def _counted_rank(item: AdversarialFinding) -> int | None:
            return item.earliest_rank if item.earliest_rank is not None else item.candidate_rank

        def _late(items: list[AdversarialFinding]) -> int:
            return sum(1 for item in items if (_counted_rank(item) or 0) > first_page)

        def _unranked(items: list[AdversarialFinding]) -> int:
            return sum(1 for item in items if item.candidate_rank is None)

        invalid_reasons: list[str] = []
        if self.status != STATUS_COMPLETED:
            invalid_reasons.append(f"adversarial_status:{self.status}")
        if not self.candidates:
            invalid_reasons.append("no_candidate_list")
        elif not meets_minimum:
            invalid_reasons.append("below_minimum")
        if truncated:
            invalid_reasons.append("candidates_truncated")
        if self.dropped_malformed:
            invalid_reasons.append("findings_unreadable")
        if counts["open"]:
            invalid_reasons.append("open_findings")
        invalid_reasons.extend(f"rank_{issue}" for issue in sorted(rank_issues))

        return {
            "enabled": self.long_list,
            "rank_semantics": RANK_SEMANTICS,
            "candidate_count": len(self.candidates),
            "candidate_count_raw": raw_count,
            "candidates_truncated": truncated,
            "candidates_readable": readable,
            "candidates_duplicate_text": duplicate_candidate_ranks(self.candidates),
            "candidate_minimum": MIN_LONG_LIST_CANDIDATES,
            "candidate_maximum": MAX_LONG_LIST_CANDIDATES,
            "meets_minimum": meets_minimum,
            "first_page_size": first_page,
            "late_from_rank": first_page + 1,
            "findings": [
                {
                    "id": item.finding_id,
                    "candidate_rank": item.candidate_rank,
                    "disposition": item.disposition,
                    "candidate_rank_raw": item.candidate_rank_raw,
                    "rank_issue": item.rank_issue,
                    "earliest_rank": item.earliest_rank,
                }
                for item in self.findings
            ],
            "selected_total": len(self.findings),
            "selected_late": _late(self.findings),
            "selected_unranked": _unranked(self.findings),
            "adopted_total": len(adopted),
            "adopted_late": _late(adopted),
            "adopted_unranked": _unranked(adopted),
            "adopted_ranks": sorted(item.candidate_rank for item in adopted if item.candidate_rank is not None),
            "adopted_counted_ranks": sorted(
                rank for rank in (_counted_rank(item) for item in adopted) if rank is not None
            ),
            "not_adopted_total": counts["not_adopted"],
            "open_total": counts["open"],
            "dropped_malformed": self.dropped_malformed,
            "dropped_over_limit": self.dropped_over_limit,
            "rank_issues": rank_issues,
            "valid_for_measurement": not invalid_reasons,
            "invalid_reasons": invalid_reasons,
        }

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["counts"] = self.counts()
        if self.long_list:
            data["long_list_protocol"] = self.long_list_protocol()
        return data


def adversarial_enabled(config: dict[str, Any]) -> bool:
    """Read `review.adversarial_review` (default: on). Only a JSON boolean is accepted."""
    raw = (config.get("review") or {}).get("adversarial_review", True)
    if not isinstance(raw, bool):
        raise ValueError("review.adversarial_review must be true or false")
    return raw


def long_list_enabled(config: dict[str, Any], *, force_long: bool = False, force_short: bool = False) -> bool:
    """Whether the judge writes its candidate list first (default: yes).

    Order: `force_short` (CLI `--short-list`) and `force_long` (CLI `--long-list`) win over
    `review.adversarial_long_list` (default: true). Only a JSON boolean is accepted in the config.
    """
    if force_long and force_short:
        raise ValueError("Choose either the long list or the short list, not both")
    raw = (config.get("review") or {}).get("adversarial_long_list", True)
    if not isinstance(raw, bool):
        raise ValueError("review.adversarial_long_list must be true or false")
    if force_short:
        return False
    return True if force_long else raw


def _vendor(name: Any) -> str:
    norm = str(name or "").strip().lower()
    return _VENDOR_ALIASES.get(norm, norm)


def provider_identities(provider: str, config: dict[str, Any]) -> set[str]:
    """All vendor names one configured provider key stands for (key, api_style, cli_type)."""
    provider_cfg = (config.get("providers") or {}).get(provider) or {}
    raw = [provider, provider_cfg.get("api_style"), provider_cfg.get("cli_type")]
    return {
        _vendor(item)
        for item in raw
        if item and str(item).strip().lower() not in _NON_IDENTITY_STYLES
    }


def select_judge_candidates(
    seats: list[SeatConfig],
    moderator_provider: str,
    config: dict[str, Any],
    failed_seat_ids: set[str],
) -> list[SeatConfig]:
    """Seats allowed to act as Hostile Judge, best first.

    A rival is a frozen-lineup seat whose vendor differs from the Moderator's vendor. Seats that
    have not failed in this run come first, then the higher Coding Agent Index, then lineup order.
    """
    moderator_ids = provider_identities(moderator_provider, config)
    rivals = [
        seat
        for seat in seats
        if not (
            (provider_identities(seat.provider, config) | {_vendor(seat.creator_slug)}) & moderator_ids
        )
    ]
    indexed = list(enumerate(rivals))
    indexed.sort(
        key=lambda pair: (
            pair[1].seat_id in failed_seat_ids,
            -(pair[1].coding_agent_index if pair[1].coding_agent_index is not None else -1.0),
            pair[0],
        )
    )
    return [seat for _, seat in indexed]


def describe_judge(seat: SeatConfig) -> dict[str, str]:
    return {
        "seat_id": sanitize_single_line(seat.seat_id, 64),
        "creator": sanitize_single_line(seat.creator_name, 80),
        "provider": sanitize_single_line(seat.provider, 64),
        "model_id": sanitize_single_line(seat.model_id, 128),
        "model_version": sanitize_single_line(seat.model_version, 160),
        "effort": sanitize_single_line(seat.effort, 24),
    }


def judge_attempt_record(
    seat: SeatConfig,
    outcome: str,
    *,
    error_kind: str = "",
    error: Any = "",
    candidate_count_raw: int | None = None,
) -> dict[str, Any]:
    """One line of the judge log: which seat was called and what came of it.

    `outcome` is "accepted" or "failed". `error_kind` is "call_failed" (no answer arrived) or
    "output_rejected" (an answer arrived and the parser refused it).
    """
    return {
        "seat_id": sanitize_single_line(seat.seat_id, 64),
        "provider": sanitize_single_line(seat.provider, 64),
        "model_id": sanitize_single_line(seat.model_id, 128),
        "outcome": outcome,
        "error_kind": error_kind,
        "error": sanitize_single_line(redact_secrets(str(error or "")), max_len=200),
        "candidate_count_raw": candidate_count_raw,
    }


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """`json.loads` keeps the last value of a repeated key without a word; refuse such objects."""
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """The JSON object between the first `{` and the last `}`; None when it is not usable.

    Text around the object (a code fence, a preface) is tolerated. An object that repeats a key at
    any depth is refused, because the reader could not tell which value the model meant.
    """
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(text[start : end + 1], object_pairs_hook=_reject_duplicate_keys)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _clean(value: Any, max_len: int) -> str:
    """Model text shown to the user: redacted, one line, no control characters, bounded.

    Only a JSON string counts as text. `false`, `0`, a list, or an object is not a reason, a note,
    or a candidate, so it becomes "" (unreadable) instead of the text "False" or "0".
    """
    if not isinstance(value, str):
        return ""
    # sanitize_single_line turns backticks into spaces; keep quoted code readable instead.
    return sanitize_single_line(redact_secrets(value).replace("`", "'"), max_len=max_len)


def _squash(text: str) -> str:
    return " ".join(str(text).split())


def _candidates_from(obj: dict[str, Any] | None) -> tuple[list[str], int]:
    """(stored candidates, length of the judge's list before the cut). Raises ValueError."""
    if obj is None or not isinstance(obj.get("candidates"), list):
        raise ValueError("Hostile Judge returned no candidates list (long list)")
    raw = obj["candidates"]
    kept = [_clean(item, MAX_CANDIDATE_DISPLAY_CHARS) or UNREADABLE_CANDIDATE for item in raw[:MAX_LONG_LIST_CANDIDATES]]
    if not raw:
        raise ValueError("Hostile Judge returned an empty candidates list (long list)")
    if all(text == UNREADABLE_CANDIDATE for text in kept):
        raise ValueError("Hostile Judge returned no readable candidate (long list)")
    return kept, len(raw)


def parse_judge_candidates(raw_text: str) -> list[str]:
    """Long list: the judge's candidate list, positions kept (rank N is entry N-1).

    An unreadable entry keeps its slot as a placeholder so later ranks do not shift. Entries above
    the maximum are cut; a finding that points there has no usable rank (`beyond_cut`). Raises
    ValueError when the list is missing, empty, or holds no readable entry, so the runner records
    a judge failure instead of a run without a usable list.
    """
    return _candidates_from(_extract_json_object(str(raw_text)))[0]


def count_raw_candidates(raw_text: str) -> int | None:
    """Length of the `candidates` list in a judge answer, or None when there is no such list."""
    obj = _extract_json_object(str(raw_text))
    if obj is None or not isinstance(obj.get("candidates"), list):
        return None
    return len(obj["candidates"])


def _candidate_key(text: str) -> str:
    return _squash(text).casefold()


def duplicate_candidate_ranks(candidates: list[str]) -> list[list[int]]:
    """Groups of ranks whose candidate text is the same after whitespace and case are ignored.

    Only literal repeats are found. Two candidates that say the same thing in different words look
    different to this check.
    """
    groups: dict[str, list[int]] = {}
    for rank, text in enumerate(candidates, start=1):
        if text != UNREADABLE_CANDIDATE:
            groups.setdefault(_candidate_key(text), []).append(rank)
    return [ranks for ranks in groups.values() if len(ranks) > 1]


def _rank_raw(raw: Any) -> int | str | None:
    if raw is None:
        return None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return sanitize_single_line(redact_secrets(str(raw)), max_len=40)


def _assign_ranks(
    findings: list[AdversarialFinding],
    raw_ranks: list[Any],
    kept_count: int,
    raw_count: int,
    candidates: list[str] | None,
) -> None:
    """Check every finding's stated rank and keep it only when it is usable.

    A rank that two findings name is kept for neither: no finding "wins", because the code cannot
    tell which one the judge meant.
    """
    for finding, raw in zip(findings, raw_ranks):
        finding.candidate_rank_raw = _rank_raw(raw)
        finding.candidate_rank = None
        finding.earliest_rank = None
        if raw is None:
            finding.rank_issue = RANK_MISSING
        elif isinstance(raw, bool) or not isinstance(raw, int):
            finding.rank_issue = RANK_NOT_INTEGER
        elif raw < 1 or raw > raw_count:
            finding.rank_issue = RANK_OUT_OF_RANGE
        elif raw > kept_count:
            finding.rank_issue = RANK_BEYOND_CUT
        elif candidates is not None and candidates[raw - 1] == UNREADABLE_CANDIDATE:
            finding.rank_issue = RANK_PLACEHOLDER
        else:
            finding.rank_issue = ""
            finding.candidate_rank = raw

    seen: dict[int, int] = {}
    for finding in findings:
        if finding.candidate_rank is not None:
            seen[finding.candidate_rank] = seen.get(finding.candidate_rank, 0) + 1
    earliest: dict[int, int] = {}
    for ranks in duplicate_candidate_ranks(candidates or []):
        for rank in ranks:
            earliest[rank] = ranks[0]
    for finding in findings:
        rank = finding.candidate_rank
        if rank is None:
            continue
        if seen[rank] > 1:
            finding.candidate_rank = None
            finding.rank_issue = RANK_DUPLICATE
        else:
            finding.earliest_rank = earliest.get(rank, rank)


def _findings_from(obj: dict[str, Any] | None, draft: str) -> tuple[str, list[AdversarialFinding], list[Any], int, int]:
    """(position, findings, stated ranks, dropped as unreadable, dropped above the limit)."""
    if obj is None:
        raise ValueError("Hostile Judge returned no parseable JSON object")
    position = _clean(obj.get("opposing_position"), MAX_POSITION_CHARS)
    if not position:
        raise ValueError("Hostile Judge named no opposing position")
    raw_findings = obj.get("findings")
    if not isinstance(raw_findings, list):
        raise ValueError("Hostile Judge returned no findings list")

    squashed_draft = _squash(draft)
    findings: list[AdversarialFinding] = []
    raw_ranks: list[Any] = []
    malformed = 0
    over_limit = 0
    for item in raw_findings:
        if len(findings) >= MAX_ADVERSARIAL_FINDINGS:
            over_limit += 1
            continue
        if not isinstance(item, dict):
            malformed += 1
            continue
        reason = _clean(item.get("reason"), MAX_REASON_CHARS)
        if not reason:
            malformed += 1
            continue
        raw_quote = item.get("quote")
        raw_quote = raw_quote if isinstance(raw_quote, str) else ""
        squashed_quote = _squash(raw_quote)
        raw_type = str(item.get("type") or "").strip().lower().replace("-", "_").replace(" ", "_")
        findings.append(
            AdversarialFinding(
                finding_id=f"A{len(findings) + 1}",
                type=raw_type if raw_type in KNOWN_FINDING_TYPES else "other",
                quote=_clean(raw_quote, MAX_QUOTE_CHARS),
                reason=reason,
                quote_found_in_draft=bool(squashed_quote) and squashed_quote in squashed_draft,
            )
        )
        raw_ranks.append(item.get("candidate_rank"))
    if raw_findings and not findings:
        # Findings were sent and none can be read: that is not "no material finding".
        raise ValueError(f"Hostile Judge returned {len(raw_findings)} finding(s) and none is readable")
    return position, findings, raw_ranks, malformed, over_limit


def parse_judge_output(
    raw_text: str, draft: str, candidate_count: int = 0
) -> tuple[str, list[AdversarialFinding], int]:
    """Parse the Hostile Judge's strict JSON into (opposing position, findings, dropped count).

    Raises ValueError when the output is unusable, so the runner records a judge failure instead
    of presenting an unchallenged draft as challenged. An empty findings list is a valid result;
    a list in which no entry is readable is not. The dropped count is the sum of unreadable
    findings and findings above the limit; `parse_judge_reply` reports both apart.
    `candidate_count` > 0 (long list) keeps each finding's `candidate_rank` when it points into
    the candidate list and no other finding names the same rank.
    """
    position, findings, raw_ranks, malformed, over_limit = _findings_from(_extract_json_object(str(raw_text)), draft)
    if candidate_count > 0:
        _assign_ranks(findings, raw_ranks, candidate_count, candidate_count, None)
    return position, findings, malformed + over_limit


def parse_judge_reply(raw_text: str, draft: str, long_list: bool) -> JudgeReply:
    """Parse one Hostile Judge answer completely. Raises ValueError when it is unusable.

    Unusable means: no JSON object, a repeated JSON key, no opposing position, no findings list,
    findings of which none is readable, or (long list) a missing, empty, or fully unreadable
    candidate list. An empty findings list stays a valid result.
    """
    obj = _extract_json_object(str(raw_text))
    candidates: list[str] = []
    raw_count = 0
    if long_list:
        candidates, raw_count = _candidates_from(obj)
    position, findings, raw_ranks, malformed, over_limit = _findings_from(obj, draft)
    if long_list:
        _assign_ranks(findings, raw_ranks, len(candidates), raw_count, candidates)
    return JudgeReply(
        opposing_position=position,
        findings=findings,
        dropped_malformed=malformed,
        dropped_over_limit=over_limit,
        candidates=candidates,
        candidate_count_raw=raw_count,
    )


def revision_changes_answer(revised: str, draft: str) -> bool:
    """Exact comparison of the two answers after terminal sanitizing (indentation counts)."""
    return sanitize_terminal_text(revised).strip() != sanitize_terminal_text(draft).strip()


def _status_word(raw: Any) -> str:
    return str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")


def parse_moderator_revision(
    raw_text: str, marker: str, findings: list[AdversarialFinding], draft: str | None = None
) -> str:
    """Split the Moderator's revision into (revised answer) and dispositions; fill the findings.

    Returns the revised answer. A finding without a valid status, with `not_adopted`/`fixed` but
    no note, or with two entries that name different statuses stays `open`.

    Raises ValueError when the output cannot stand in for the draft: the marker is not on a line
    of its own or stands on more than one line, no answer precedes it, the JSON is missing, the
    answer carries its own "Adversarial Clean-Context Review" heading, or (with `draft`) the
    draft's "Final Answer" heading is gone. With `draft`, a revision that is identical to the
    draft turns every `fixed` into `open`: nothing was changed.

    `fixed` remains the Moderator's own statement. This parser cannot check that a change answers
    the finding it is credited to.
    """
    lines = str(raw_text).splitlines()
    marker_lines = [index for index, line in enumerate(lines) if line.strip().strip("`*") == marker]
    if not marker_lines:
        raise ValueError("Moderator revision is missing the dispositions marker on a line of its own")
    if len(marker_lines) > 1:
        raise ValueError("Moderator revision repeats the dispositions marker")
    cut = marker_lines[0]
    revised = "\n".join(lines[:cut]).strip()
    if not revised:
        raise ValueError("Moderator revision contains no revised answer before the marker")
    obj = _extract_json_object("\n".join(lines[cut + 1 :]))
    if obj is None or not isinstance(obj.get("dispositions"), list):
        raise ValueError("Moderator revision contains no parseable dispositions JSON")
    if _OWN_SECTION_HEADING_RE.search(revised):
        raise ValueError(
            "Moderator revision is structurally unusable: it writes its own adversarial review section"
        )
    if draft is not None and "final answer" in draft.casefold() and "final answer" not in revised.casefold():
        raise ValueError(
            "Moderator revision is structurally unusable: the Final Answer section of the draft is missing"
        )

    by_id: dict[str, dict[str, Any]] = {}
    statuses_by_id: dict[str, set[str]] = {}
    for item in obj["dispositions"]:
        if isinstance(item, dict):
            key = str(item.get("id") or "").strip().upper()
            # The first entry of an ID stays the one that is read; a second entry with another
            # status makes the finding `open` below instead of being dropped without a word.
            by_id.setdefault(key, item)
            statuses_by_id.setdefault(key, set()).add(_status_word(item.get("status")))

    unchanged = draft is not None and not revision_changes_answer(revised, draft)
    for finding in findings:
        item = by_id.get(finding.finding_id)
        if item is None:
            finding.disposition = "open"
            finding.note = "The Moderator returned no disposition for this finding."
            continue
        status = _status_word(item.get("status"))
        note = _clean(item.get("note"), MAX_NOTE_CHARS)
        if len(statuses_by_id[finding.finding_id]) > 1:
            finding.disposition = "open"
            finding.note = "Conflicting dispositions: the Moderator returned more than one status for this finding."
        elif status not in ("fixed", "not_adopted"):
            finding.disposition = "open"
            finding.note = note or "The Moderator returned no valid status for this finding."
        elif not note:
            finding.disposition = "open"
            finding.note = f"The Moderator answered `{status}` without giving a reason."
        elif status == "fixed" and unchanged:
            finding.disposition = "open"
            finding.note = (
                "The Moderator answered `fixed`, but the revised answer is identical to the draft. "
                f"Its note: {note}"
            )[:MAX_NOTE_CHARS]
        else:
            finding.disposition = status
            finding.note = note
    return revised


def _md(text: str) -> str:
    """Model text inside the runner's section: no HTML tag or comment, no Markdown link, and no
    image can start in it.

    Escapes the backslash, `<` (HTML tags, comments, autolinks) and `[` (links and images). The
    text is already one line without backticks, so it cannot open a block or a code span either.
    A bare URL stays as it is; a renderer that links bare URLs on its own still does so.
    """
    return str(text).replace("\\", "\\\\").replace("<", "\\<").replace("[", "\\[")


def _rank_line(item: AdversarialFinding, candidates: list[str]) -> str:
    if item.candidate_rank is None:
        raw = item.candidate_rank_raw
        stated = "" if raw is None else f"; the judge wrote {_md(str(raw))}"
        why = _RANK_ISSUE_TEXT.get(item.rank_issue)
        detail = f": {why}{stated}" if why else ""
        return f"- Candidate rank: unknown (the judge named no valid rank){detail}"
    line = f"- Candidate rank: {item.candidate_rank} of {len(candidates)}"
    if 1 <= item.candidate_rank <= len(candidates):
        line += f' · listed as: "{_md(candidates[item.candidate_rank - 1])}"'
    if item.earliest_rank is not None and item.earliest_rank != item.candidate_rank:
        line += f" · same text as candidate {item.earliest_rank}, so it counts as rank {item.earliest_rank}"
    return line


def render_adversarial_section(review: AdversarialReview, packet_sha256: str) -> str:
    """Render the section appended to the final answer. Written by code, never by a model.

    Model text (position, passage, objection, note, candidates) is escaped with `_md`. The section
    still shares one Markdown document with the model's answer above it: an unclosed code fence or
    HTML comment in that answer can change how a renderer shows this section. Therefore the runner
    also stores the section alone (`adversarial_review.md`), and the status that counts is the one
    in `run_result.json`.
    """
    lines = ["---", "", f"## {SECTION_HEADING}", ""]
    judge = review.judge
    if judge:
        lines.append(
            f"- **Hostile Judge:** {_md(judge.get('creator', ''))} — {_md(judge.get('model_version', ''))} "
            f"(effort: {_md(judge.get('effort', ''))}, id: {_md(judge.get('model_id', ''))}, "
            f"seat: {_md(judge.get('seat_id', ''))}). Provider differs from the Moderator "
            f"({_md(sanitize_single_line(review.moderator_provider, 64))})."
        )
        lines.append(
            f"- **Judge input:** one new model call with the frozen context packet (SHA-256 `{packet_sha256}`, "
            "re-verified) and the Moderator draft only. No separate debate transcript; the draft itself "
            "summarizes the debate."
        )
    counts = review.counts()
    if review.status == STATUS_COMPLETED:
        lines.append(
            f"- **Result:** COMPLETED — {len(review.findings)} finding(s): {counts['fixed']} fixed, "
            f"{counts['not_adopted']} not adopted, {counts['open']} open."
        )
    else:
        lines.append(
            f"- **Result:** NOT COMPLETED (`{review.status}`) — "
            f"{_md(sanitize_single_line(review.detail, max_len=400))}"
        )
    if review.dropped_findings:
        lines.append(
            f"- **Note:** {review.dropped_findings} further judge finding(s) are not listed: "
            f"{review.dropped_malformed} unreadable (malformed), {review.dropped_over_limit} above the "
            f"limit of {MAX_ADVERSARIAL_FINDINGS}."
        )
    if review.findings and review.answer_changed is not None:
        lines.append(
            "- **Revision:** "
            + (
                "the revised answer differs from the draft. "
                if review.answer_changed
                else "the revised answer is identical to the draft. "
            )
            + "`FIXED` is the Moderator's own statement: code checked only whether the text changed, not "
            "whether a change answers the finding."
        )

    if review.long_list and review.judge:
        protocol = review.long_list_protocol()
        unreadable = protocol["candidate_count"] - protocol["candidates_readable"]
        readable = f", {protocol['candidates_readable']} of them readable" if unreadable else ""
        shortfall = "" if protocol["meets_minimum"] else f" (below the minimum of {protocol['candidate_minimum']})"
        cut = (
            f" The judge listed {protocol['candidate_count_raw']}; the first {protocol['candidate_count']} are kept."
            if protocol["candidates_truncated"]
            else ""
        )
        lines.append(
            f"- **Long list:** {protocol['candidate_count']} candidate(s){readable}{shortfall}.{cut} "
            f"From rank {protocol['late_from_rank']} or later: {protocol['selected_late']} of "
            f"{protocol['selected_total']} finding(s), {protocol['adopted_late']} of {protocol['adopted_total']} "
            "adopted (fixed) finding(s). A rank is the judge's own list position (self-report), not an "
            "observed order of discovery; a late rank does not show that a judge without the list would "
            f"have missed the point. Record: `{LONG_LIST_FILENAME}` in the run directory."
        )
        if protocol["invalid_reasons"]:
            lines.append(
                "- **Long list check:** do not count these numbers as a measurement "
                f"({', '.join(protocol['invalid_reasons'])})."
            )
    elif review.long_list:
        lines.append(
            f"- **Long list:** no candidate list was recorded. Record: `{LONG_LIST_FILENAME}` in the run "
            "directory (judge attempts and reason)."
        )

    if review.opposing_position:
        lines.extend(
            ["", f"**Strongest opposing position (stated by the judge):** {_md(review.opposing_position)}"]
        )

    for item in review.findings:
        label = FINDING_TYPE_LABELS.get(item.type, FINDING_TYPE_LABELS["other"])
        outcome = DISPOSITION_LABELS.get(item.disposition, DISPOSITION_LABELS["open"])
        lines.extend(["", f"**{item.finding_id} · {label} · {outcome}**"])
        if item.quote:
            suffix = "" if item.quote_found_in_draft else " (not found word for word in the draft)"
            lines.append(f'- Passage: "{_md(item.quote)}"{suffix}')
        else:
            lines.append("- Passage: (the judge quoted no passage)")
        if review.long_list:
            lines.append(_rank_line(item, review.candidates))
        lines.append(f"- Objection: {_md(item.reason)}")
        lines.append(f"- Moderator: {_md(item.note) if item.note else 'No disposition recorded.'}")

    if review.long_list and review.candidates:
        # A rank that a finding names is "selected" even when the rank is not usable (duplicate,
        # placeholder): the candidate is then not presented as one the judge passed over.
        selected = {
            rank
            for item in review.findings
            for rank in (item.candidate_rank, item.candidate_rank_raw)
            if isinstance(rank, int) and not isinstance(rank, bool)
        }
        rest = [(rank, text) for rank, text in enumerate(review.candidates, start=1) if rank not in selected]
        if rest:
            lines.extend(
                [
                    "",
                    "**Candidates the judge did not select (listed only: no evidence, not handled by the "
                    "Moderator):**",
                ]
            )
            lines.extend(f"- {rank}. {_md(text)}" for rank, text in rest)

    lines.extend(
        [
            "",
            "**Your final call:** The judge is adversarial by design and can be wrong. Every finding is "
            "listed above with what happened to it. You may ignore any of them; the decision stays with "
            "you. The unchallenged draft is archived as `moderator_draft.md` in the run directory.",
        ]
    )
    return "\n".join(lines)
