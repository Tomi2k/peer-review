"""Multi-stage Peer Review orchestrator with frozen context packets and fault tolerance."""
from __future__ import annotations

import contextlib
import difflib
import json
import os
import re
import secrets
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .adapters import AdapterError, ModelResponse, invoke_model
from .adversarial import (
    INCOMPLETE_STATUSES,
    LONG_LIST_FILENAME,
    MAX_JUDGE_ATTEMPTS,
    REVISION_DIFF_FILENAME,
    SECTION_FILENAME,
    STATUS_COMPLETED,
    STATUS_DISABLED,
    STATUS_FINDINGS_UNREADABLE,
    STATUS_JUDGE_FAILED,
    STATUS_NO_RIVAL_JUDGE,
    STATUS_REVISION_FAILED,
    STATUS_REVISION_INCOMPLETE,
    STATUS_SKIPPED_CALLER_MODE,
    STATUS_SKIPPED_NO_DRAFT,
    AdversarialReview,
    adversarial_enabled,
    count_raw_candidates,
    describe_judge,
    judge_attempt_record,
    long_list_enabled,
    parse_judge_reply,
    parse_moderator_revision,
    render_adversarial_section,
    revision_changes_answer,
    select_judge_candidates,
)
from .config import (
    ensure_private_dir,
    redact_secrets,
    sanitize_single_line,
    sanitize_terminal_text,
    validate_run_id,
    write_private_file,
)
from .context_packet import ContextPacket, build_context_packet
from .lineup_store import LineupStore
from .models import Lineup, SeatConfig
from .progress import (
    STAGE_ADVERSARIAL,
    STAGE_CLARIFICATION,
    STAGE_CRITIQUE,
    STAGE_MODERATOR,
    STAGE_REVISION,
    STAGE_ROUND1,
    STEP_MODERATOR_REVISION,
    ProgressTracker,
    write_run_timings,
)
from .summary import extract_summary
from .prompts import (
    build_adversarial_judge_prompt,
    build_adversarial_revision_prompt,
    build_clarification_check_prompt,
    build_clarification_round_prompt,
    build_moderator_synthesis_prompt,
    build_peer_critique_prompt,
    build_revision_prompt,
    build_round1_prompt,
)


@dataclass
class RunResult:
    run_id: str
    started_at_utc: str
    finished_at_utc: str
    packet_sha256: str
    complete: bool
    incomplete_reason: str
    frozen_lineup: list[dict[str, Any]]
    round1: dict[str, str] = field(default_factory=dict)
    critiques: dict[str, str] = field(default_factory=dict)
    revisions: dict[str, str] = field(default_factory=dict)
    clarification_triggered: bool = False
    clarification_question: str = ""
    clarifications: dict[str, str] = field(default_factory=dict)
    failed_seats: list[dict[str, str]] = field(default_factory=list)
    final_answer: str = ""
    # The Moderator's summary block (asked for: at most 10 lines), "" when the answer has no usable one.
    summary: str = ""
    artifact_dir: str = ""
    moderator_draft: str = ""
    adversarial: dict[str, Any] = field(default_factory=dict)
    total_seconds: float = 0.0
    stage_timings: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# A line in which the answer itself states the run status as INCOMPLETE, for example
# "Run Status: INCOMPLETE" or "- **Run status:** **INCOMPLETE** (one seat failed)".
_RUN_STATUS_INCOMPLETE_LINE_RE = re.compile(
    r"^[^\n]*\brun[ _-]?status\b[^A-Za-z\n]*incomplete\b", re.IGNORECASE | re.MULTILINE
)


def _states_run_incomplete(answer: str) -> bool:
    """True when the answer carries an explicit run-status line that says INCOMPLETE.

    The word "incomplete" somewhere in the text is not such a line: "the fix is incomplete for
    negative numbers" says nothing about the run, and must not hide the runner's warning.
    """
    return bool(_RUN_STATUS_INCOMPLETE_LINE_RE.search(answer))


# difflib is super-linear on long texts with many similar lines. Above these limits the diff is
# replaced by a one-line note, so an oversized revision cannot stall the run before it is archived.
MAX_DIFF_LINES = 5000
MAX_DIFF_CHARS = 512 * 1024


def _revision_diff(draft: str, revised: str) -> str:
    """Unified diff from the Moderator draft to the revised answer ("" when they are equal).

    Texts above MAX_DIFF_LINES or MAX_DIFF_CHARS get a one-line note in place of the diff.
    """
    if draft == revised:
        return ""
    for text in (draft, revised):
        if len(text) > MAX_DIFF_CHARS or text.count("\n") > MAX_DIFF_LINES:
            return (
                f"diff skipped: a text is longer than {MAX_DIFF_LINES} lines or {MAX_DIFF_CHARS} characters. "
                "Compare moderator_draft.md with the final answer.\n"
            )
    return "".join(
        difflib.unified_diff(
            draft.splitlines(keepends=True),
            revised.splitlines(keepends=True),
            fromfile="moderator_draft.md",
            tofile="revised_answer.md",
        )
    )


def _parse_clarification_decision(raw_text: str) -> tuple[bool, str, str]:
    """Parse strict JSON returned by Moderator clarification check."""
    text = raw_text.strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return False, "", ""
    try:
        obj = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return False, "", ""
    needs = bool(obj.get("needs_clarification", False))
    dispute = str(obj.get("dispute_summary") or "").strip()
    question = str(obj.get("targeted_question") or "").strip()
    if needs and question:
        return True, dispute, question
    return False, "", ""


def _run_parallel_stage(
    seats: list[SeatConfig],
    prompts_by_seat: dict[str, str],
    config: dict[str, Any],
    stage_name: str,
    invoker: Callable[..., ModelResponse],
    cwd: str | None,
    progress: ProgressTracker | None = None,
) -> tuple[dict[str, str], list[dict[str, str]]]:
    """Execute one stage across seats concurrently and isolate failures."""
    outputs: dict[str, str] = {}
    failures: list[dict[str, str]] = []
    if not seats:
        return outputs, failures

    def _call(seat: SeatConfig) -> tuple[str, str]:
        resp = invoker(
            provider=seat.provider,
            backend=seat.backend,
            model_id=seat.model_id,
            effort=seat.effort,
            prompt=prompts_by_seat[seat.seat_id],
            config=config,
            cwd=cwd,
        )
        return seat.seat_id, resp.text

    with ThreadPoolExecutor(max_workers=len(seats)) as pool:
        future_map = {pool.submit(_call, seat): seat for seat in seats}
        for fut in as_completed(future_map):
            seat = future_map[fut]
            if progress is not None:
                progress.unit_done()
            try:
                sid, text = fut.result()
                outputs[sid] = redact_secrets(text)
            except (AdapterError, ValueError, OSError, RuntimeError) as exc:
                if progress is not None:
                    progress.mark_failed()
                failures.append(
                    {
                        "stage": stage_name,
                        "seat_id": seat.seat_id,
                        "creator": seat.creator_name,
                        "model_id": seat.model_id,
                        "effort": seat.effort,
                        "error": redact_secrets(str(exc)),
                    }
                )
    return outputs, failures


def run_peer_review(
    *,
    task: str,
    config: dict[str, Any],
    file_paths: list[str | Path] | None = None,
    constraints: list[str] | None = None,
    output_format: str = "",
    extra_context: str = "",
    task_type: str = "coding",
    lineup: Lineup | None = None,
    cwd: str | None = None,
    invoker: Callable[..., ModelResponse] = invoke_model,
    skip_clarification: bool = False,
    skip_adversarial: bool = False,
    adversarial_long_list: bool = False,
    adversarial_short_list: bool = False,
    progress: ProgressTracker | None = None,
) -> RunResult:
    """Execute a full 3-provider Peer Review with frozen context packet and frozen lineup.

    Long list (default: on, `review.adversarial_long_list`): the Hostile Judge lists 30 to 50
    candidates first, then at most 12 findings with their candidate rank. `adversarial_short_list`
    switches it off for this run; `adversarial_long_list` switches it on for this run even when
    the config says false. Both together are refused.
    `progress` receives the stage changes; without one the run still measures its stage durations.
    """
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_adversarial = adversarial_enabled(config) and not skip_adversarial
    long_list = (
        long_list_enabled(config, force_long=bool(adversarial_long_list), force_short=bool(adversarial_short_list))
        and run_adversarial
    )
    if progress is None:
        progress = ProgressTracker()
    store = LineupStore(config["state_dir"])
    active_lineup = lineup or store.load_active()
    if active_lineup is None or not active_lineup.seats:
        raise RuntimeError(
            "No active lineup configured. Run `peer-review-update` first to initialize the 3-provider lineup."
        )

    # Freeze lineup snapshot in memory for the ENTIRE run (immune to concurrent lineup updates).
    frozen_seats = list(active_lineup.seats)
    distinct_creators = {s.creator_slug for s in frozen_seats}

    packet: ContextPacket = build_context_packet(
        task=task,
        seats=frozen_seats,
        file_paths=file_paths,
        constraints=constraints,
        output_format=output_format,
        extra_context=extra_context,
        task_type=task_type,
    )
    packet.verify_checksum()

    mod_cfg = config.get("moderator", {})
    mod_mode = str(mod_cfg.get("mode") or "provider").strip().lower()
    stages = [STAGE_ROUND1]
    if len(frozen_seats) >= 2:  # critique and revision need at least two solutions
        stages += [STAGE_CRITIQUE, STAGE_REVISION]
    if mod_mode != "caller":
        stages.append(STAGE_MODERATOR)
        if run_adversarial:
            stages.append(STAGE_ADVERSARIAL)

    failed_seats: list[dict[str, str]] = []
    incomplete_reasons: list[str] = []
    if len(distinct_creators) < 3 or active_lineup.incomplete:
        incomplete_reasons.append(
            active_lineup.incomplete_reason
            or f"Active lineup has only {len(distinct_creators)} distinct provider(s); 3 required."
        )

    # Isolate child CLIs in an empty 0700 temp directory under state_dir when --cwd is omitted,
    # preventing untrusted workspace hooks/configs (.claude, .codex, .gemini) from executing.
    with contextlib.ExitStack() as stack:
        # Whatever leaves this block, also an exception, stops the periodic status line.
        stack.callback(progress.close)
        progress.begin(stages, participants=len(frozen_seats))
        if cwd is None:
            tmp_root = str(ensure_private_dir(Path(config["state_dir"]) / "tmp"))
            effective_cwd = stack.enter_context(
                tempfile.TemporaryDirectory(prefix="peer-review-run-", dir=tmp_root)
            )
            os.chmod(effective_cwd, 0o700)
        else:
            effective_cwd = cwd

        # Stage 1: Independent initial solutions in parallel (strictly isolated).
        packet.verify_checksum()
        r1_prompt = build_round1_prompt(packet)
        r1_prompts = {s.seat_id: r1_prompt for s in frozen_seats}
        progress.start_stage(STAGE_ROUND1, units=len(frozen_seats))
        round1, r1_fail = _run_parallel_stage(
            frozen_seats, r1_prompts, config, "round1_independent", invoker, effective_cwd, progress
        )
        failed_seats.extend(r1_fail)

        surviving_r1 = [s for s in frozen_seats if s.seat_id in round1]

        # Stage 2a: Mutual Peer Critique (only if >= 2 solutions exist to cross-review).
        critiques: dict[str, str] = {}
        if len(surviving_r1) >= 2:
            packet.verify_checksum()
            crit_prompts = {
                s.seat_id: build_peer_critique_prompt(packet, s.seat_id, round1)
                for s in surviving_r1
            }
            progress.start_stage(STAGE_CRITIQUE, units=len(surviving_r1))
            critiques, c_fail = _run_parallel_stage(
                surviving_r1, crit_prompts, config, "round2_peer_critique", invoker, effective_cwd, progress
            )
            failed_seats.extend(c_fail)
        else:
            progress.skip_stages(STAGE_CRITIQUE, STAGE_REVISION)

        # Stage 2b: Revision based on peer critiques.
        revisions: dict[str, str] = {}
        surviving_r2 = [s for s in surviving_r1 if s.seat_id in critiques]
        if len(surviving_r2) >= 2:
            packet.verify_checksum()
            rev_prompts: dict[str, str] = {}
            for seat in surviving_r2:
                incoming = {
                    other_id: crit_text
                    for other_id, crit_text in critiques.items()
                    if other_id != seat.seat_id
                }
                rev_prompts[seat.seat_id] = build_revision_prompt(
                    packet, round1[seat.seat_id], incoming
                )
            progress.start_stage(STAGE_REVISION, units=len(surviving_r2))
            revisions, rev_fail = _run_parallel_stage(
                surviving_r2, rev_prompts, config, "round2_revision", invoker, effective_cwd, progress
            )
            failed_seats.extend(rev_fail)
        else:
            progress.skip_stages(STAGE_REVISION)
            revisions = dict(round1)

        max_clar = min(1, max(0, int(config.get("review", {}).get("max_clarification_rounds", 1))))

        def _call_moderator(prompt: str) -> str:
            resp = invoker(
                provider=str(mod_cfg["provider"]),
                backend=str(mod_cfg["backend"]),
                model_id=str(mod_cfg["model_id"]),
                effort=str(mod_cfg.get("effort", "high")),
                prompt=prompt,
                config=config,
                cwd=effective_cwd,
            )
            return redact_secrets(resp.text)

        # Stage 3 (optional): At most ONE Moderator-triggered targeted clarification round.
        clarification_triggered = False
        clarification_question = ""
        clarifications: dict[str, str] = {}
        if (
            not skip_clarification
            and max_clar == 1
            and mod_mode == "provider"
            and len(revisions) >= 2
        ):
            try:
                packet.verify_checksum()
                check_raw = _call_moderator(build_clarification_check_prompt(packet, revisions))
                needs, dispute, question = _parse_clarification_decision(check_raw)
                dispute = redact_secrets(dispute)
                question = redact_secrets(question)
                if needs and question:
                    clarification_triggered = True
                    clarification_question = question
                    clar_seats = [s for s in frozen_seats if s.seat_id in revisions]
                    clar_prompt = build_clarification_round_prompt(packet, question, dispute)
                    clar_prompts = {s.seat_id: clar_prompt for s in clar_seats}
                    progress.start_stage(STAGE_CLARIFICATION, units=len(clar_seats))
                    clarifications, cl_fail = _run_parallel_stage(
                        clar_seats, clar_prompts, config, "round3_clarification", invoker, effective_cwd, progress
                    )
                    failed_seats.extend(cl_fail)
            except (AdapterError, ValueError, OSError, RuntimeError) as exc:
                progress.mark_failed()
                failed_seats.append(
                    {
                        "stage": "round3_clarification_check",
                        "seat_id": "moderator",
                        "creator": str(mod_cfg.get("provider", "moderator")),
                        "model_id": str(mod_cfg.get("model_id", "")),
                        "effort": str(mod_cfg.get("effort", "")),
                        "error": redact_secrets(str(exc)),
                    }
                )

        if failed_seats:
            names = ", ".join(f"{f['seat_id']}@{f['stage']}" for f in failed_seats)
            incomplete_reasons.append(f"Participant failure(s): {names}")

        is_complete = (len(incomplete_reasons) == 0) and (len(revisions) >= 3)
        incomplete_reason = "; ".join(incomplete_reasons)
        if not is_complete and not incomplete_reason:
            incomplete_reason = f"Only {len(revisions)} of 3 participants completed revisions."

        # Stage 4: Moderator synthesis.
        # The Moderator is told the status the runner computed, also when no participant failed
        # (for example a lineup with fewer than three providers). No raw error text is in it.
        status_reason = "" if is_complete else incomplete_reason
        packet.verify_checksum()
        synth_prompt = build_moderator_synthesis_prompt(
            packet=packet,
            revisions=revisions,
            critiques=critiques,
            clarifications=clarifications if clarification_triggered else None,
            lineup_summary=packet.frozen_lineup,
            failed_seats=failed_seats,
            run_incomplete_reason=status_reason,
        )

        mod_provider = str(mod_cfg.get("provider", ""))
        moderator_draft = ""
        judge_prompt = ""
        judge_outputs: list[str] = []
        adv_revision_prompt = ""
        adv_revision_output = ""
        adv_revision_diff = ""
        adversarial_section = ""
        summary = ""
        adversarial = AdversarialReview(
            enabled=run_adversarial,
            status=STATUS_DISABLED,
            detail="Switched off (review.adversarial_review=false or --no-adversarial).",
            moderator_provider=mod_provider,
            # Set here, not in stage 5: a run that never reaches the judge still gets its record.
            long_list=long_list,
        )

        if not revisions:
            progress.skip_stages(STAGE_MODERATOR, STAGE_ADVERSARIAL)
            final_answer = (
                "## Run Status: INCOMPLETE\n\n"
                "All participants failed during Round 1. No peer-reviewed answer could be produced.\n\n"
                f"Failures: {json.dumps(failed_seats, indent=2)}\n"
            )
            if run_adversarial:
                adversarial.status = STATUS_SKIPPED_NO_DRAFT
                adversarial.detail = "No Moderator draft exists, so there was nothing to challenge."
        elif mod_mode == "caller":
            if run_adversarial:
                adversarial.status = STATUS_SKIPPED_CALLER_MODE
                adversarial.detail = (
                    "moderator.mode=caller: the runner holds no draft. The caller writes the answer "
                    "and must state that no adversarial review ran."
                )
            final_answer = (
                "<!-- MODERATOR_MODE=caller: synthesize using the bundle saved in artifact_dir -->\n"
                f"Run ID: {packet.run_id}\n"
                f"Packet SHA-256: {packet.packet_sha256}\n"
                f"Status: {'COMPLETE' if is_complete else 'INCOMPLETE — ' + incomplete_reason}\n"
                + (
                    "Adversarial review: NOT RUN (moderator.mode=caller; the runner holds no draft to challenge)\n"
                    if run_adversarial
                    else ""
                )
            )
        else:
            progress.start_stage(STAGE_MODERATOR)
            try:
                moderator_draft = sanitize_terminal_text(redact_secrets(_call_moderator(synth_prompt)))
                if not moderator_draft.strip():
                    moderator_draft = ""
                    raise ValueError("Moderator returned an empty answer")
            except (AdapterError, ValueError, OSError, RuntimeError) as exc:
                progress.mark_failed()
                progress.skip_stages(STAGE_ADVERSARIAL)
                safe_err = sanitize_single_line(redact_secrets(str(exc)), max_len=300)
                is_complete = False
                incomplete_reason = (incomplete_reason + "; " if incomplete_reason else "") + f"Moderator failed: {safe_err}"
                final_answer = (
                    f"> **WARNING — RUN INCOMPLETE (Moderator failed):** {safe_err}\n\n"
                    "Raw revised solutions are archived in the run directory.\n"
                )
                if run_adversarial:
                    adversarial.status = STATUS_SKIPPED_NO_DRAFT
                    adversarial.detail = "No Moderator draft exists, so there was nothing to challenge."

        if moderator_draft:
            answer_body = moderator_draft
            adv_reasons: list[str] = []

            # Stage 5 (default on): Adversarial review in a clean context, then ONE Moderator revision.
            if run_adversarial:
                progress.start_stage(STAGE_ADVERSARIAL)
                adv_failures: list[dict[str, str]] = []
                candidates = select_judge_candidates(
                    frozen_seats, mod_provider, config, {f["seat_id"] for f in failed_seats}
                )[:MAX_JUDGE_ATTEMPTS]
                judged = False
                if not candidates:
                    adversarial.status = STATUS_NO_RIVAL_JUDGE
                    adversarial.detail = (
                        "The frozen lineup holds no seat from a provider other than the Moderator's. "
                        "The answer above is the Moderator draft and was NOT challenged."
                    )
                else:
                    # The judge sees ONLY the re-verified frozen packet and the draft: no debate transcript.
                    packet.verify_checksum()
                    judge_prompt = build_adversarial_judge_prompt(packet, moderator_draft, long_list=long_list)
                    # A new, empty working directory for the judge: no file that the CLI of an earlier
                    # stage may have left behind is within its reach. A user-given --cwd is used as it is.
                    if cwd is None:
                        judge_cwd = stack.enter_context(
                            tempfile.TemporaryDirectory(prefix="peer-review-judge-", dir=tmp_root)
                        )
                        os.chmod(judge_cwd, 0o700)
                    else:
                        judge_cwd = effective_cwd
                    for seat in candidates:
                        raw_judge_text: str | None = None
                        try:
                            resp = invoker(
                                provider=seat.provider,
                                backend=seat.backend,
                                model_id=seat.model_id,
                                effort=seat.effort,
                                prompt=judge_prompt,
                                config=config,
                                cwd=judge_cwd,
                            )
                            raw_judge_text = str(resp.text)
                            judge_outputs.append(
                                f"## Attempt {len(judge_outputs) + 1}: {sanitize_single_line(seat.seat_id, 64)}\n\n"
                                + sanitize_terminal_text(redact_secrets(raw_judge_text))
                            )
                            reply = parse_judge_reply(raw_judge_text, moderator_draft, long_list)
                        except (AdapterError, ValueError, OSError, RuntimeError) as exc:
                            adv_failures.append(
                                {
                                    "stage": "adversarial_judge",
                                    "seat_id": seat.seat_id,
                                    "creator": seat.creator_name,
                                    "model_id": seat.model_id,
                                    "effort": seat.effort,
                                    "error": redact_secrets(str(exc)),
                                }
                            )
                            # Every attempt is kept, also the failed ones: a record that lists only
                            # the judges that got through would hide what the step costs.
                            adversarial.judge_attempts.append(
                                judge_attempt_record(
                                    seat,
                                    "failed",
                                    error_kind="call_failed" if raw_judge_text is None else "output_rejected",
                                    error=exc,
                                    candidate_count_raw=(
                                        count_raw_candidates(raw_judge_text)
                                        if long_list and raw_judge_text is not None
                                        else None
                                    ),
                                )
                            )
                            continue
                        adversarial.judge_attempts.append(
                            judge_attempt_record(
                                seat, "accepted", candidate_count_raw=reply.candidate_count_raw if long_list else None
                            )
                        )
                        adversarial.judge = describe_judge(seat)
                        adversarial.opposing_position = reply.opposing_position
                        adversarial.findings = reply.findings
                        adversarial.dropped_malformed = reply.dropped_malformed
                        adversarial.dropped_over_limit = reply.dropped_over_limit
                        adversarial.dropped_findings = reply.dropped_malformed + reply.dropped_over_limit
                        adversarial.candidates = reply.candidates
                        adversarial.candidate_count_raw = reply.candidate_count_raw
                        judged = True
                        break
                    if not judged:
                        adversarial.status = STATUS_JUDGE_FAILED
                        adversarial.detail = (
                            f"All {len(candidates)} Hostile Judge attempt(s) failed. "
                            "The answer above is the Moderator draft and was NOT challenged."
                        )

                if judged and not adversarial.findings:
                    adversarial.status = STATUS_COMPLETED
                    adversarial.detail = "The judge reported no material finding. The draft stands unchanged."
                elif judged:
                    marker = f"<<<DISPOSITIONS_{secrets.token_hex(8)}>>>"
                    try:
                        packet.verify_checksum()
                        adv_revision_prompt = build_adversarial_revision_prompt(
                            packet=packet,
                            moderator_draft=moderator_draft,
                            opposing_position=adversarial.opposing_position,
                            findings=[
                                {"id": f.finding_id, "type": f.type, "quote": f.quote, "reason": f.reason}
                                for f in adversarial.findings
                            ],
                            dispositions_marker=marker,
                            revisions=revisions,
                            critiques=critiques,
                            clarifications=clarifications if clarification_triggered else None,
                            lineup_summary=packet.frozen_lineup,
                            failed_seats=failed_seats + adv_failures,
                            run_incomplete_reason=status_reason,
                        )
                        progress.set_step(STEP_MODERATOR_REVISION)
                        adv_revision_output = _call_moderator(adv_revision_prompt)
                        # The parser raises before it touches a finding when the output cannot stand
                        # in for the draft; the draft then stays the answer (see `except` below).
                        revised = sanitize_terminal_text(
                            parse_moderator_revision(
                                adv_revision_output, marker, adversarial.findings, draft=moderator_draft
                            )
                        )
                        adversarial.answer_changed = revision_changes_answer(revised, moderator_draft)
                        adv_revision_diff = _revision_diff(moderator_draft, revised)
                        answer_body = revised
                        open_count = adversarial.counts()["open"]
                        if open_count:
                            adversarial.status = STATUS_REVISION_INCOMPLETE
                            adversarial.detail = (
                                f"The Moderator revised the answer but left {open_count} of "
                                f"{len(adversarial.findings)} finding(s) without a reasoned disposition (marked OPEN)."
                            )
                        elif adversarial.dropped_malformed:
                            # Findings above the limit are only a note. Findings that could not be
                            # read are a gap: nobody handled them, so the step is not complete.
                            adversarial.status = STATUS_FINDINGS_UNREADABLE
                            adversarial.detail = (
                                f"The judge sent {adversarial.dropped_malformed} finding(s) that could not be read. "
                                "The Moderator handled the readable finding(s) only."
                            )
                        else:
                            adversarial.status = STATUS_COMPLETED
                            adversarial.detail = "Every finding was fixed or rejected with a reason."
                    except (AdapterError, ValueError, OSError, RuntimeError) as exc:
                        adv_failures.append(
                            {
                                "stage": "adversarial_revision",
                                "seat_id": "moderator",
                                "creator": mod_provider or "moderator",
                                "model_id": str(mod_cfg.get("model_id", "")),
                                "effort": str(mod_cfg.get("effort", "")),
                                "error": redact_secrets(str(exc)),
                            }
                        )
                        for finding in adversarial.findings:
                            finding.disposition = "open"
                            finding.note = "The Moderator revision failed; this finding was not worked into the answer."
                        adversarial.status = STATUS_REVISION_FAILED
                        adversarial.detail = (
                            "The Moderator revision failed. The answer above is the unrevised Moderator draft; "
                            "the findings below were NOT worked into it."
                        )

                if adv_failures:
                    progress.mark_failed(STAGE_ADVERSARIAL)
                    failed_seats.extend(adv_failures)
                    names = ", ".join(f"{f['seat_id']}@{f['stage']}" for f in adv_failures)
                    adv_reasons.append(f"Participant failure(s): {names}")
                if adversarial.status in INCOMPLETE_STATUSES:
                    adv_reasons.append(f"Adversarial review not completed ({adversarial.status})")

            final_answer = answer_body
            summary = extract_summary(answer_body)
            # No second warning when the answer already carries its own run-status line. A loose word
            # ("the fix is incomplete for negative numbers") does not count as such a line.
            if not is_complete and not _states_run_incomplete(answer_body):
                final_answer = (
                    f"> **WARNING — RUN INCOMPLETE:** {sanitize_single_line(incomplete_reason, max_len=300)}\n\n" + final_answer
                )
            if adv_reasons:
                # The draft was written before this stage and may still call the run COMPLETE.
                is_complete = False
                adv_reason = "; ".join(adv_reasons)
                incomplete_reason = (incomplete_reason + "; " if incomplete_reason else "") + adv_reason
                final_answer = (
                    f"> **WARNING — RUN INCOMPLETE (adversarial review):** {sanitize_single_line(adv_reason, max_len=300)}\n\n"
                    + final_answer
                )
            if run_adversarial:
                # The section shares one Markdown document with the model's answer above it, so it
                # is also archived alone; the status that counts is the one in run_result.json.
                adversarial_section = sanitize_terminal_text(
                    render_adversarial_section(adversarial, packet.packet_sha256)
                )
                final_answer = final_answer.rstrip("\n") + "\n\n" + adversarial_section + "\n"

    # The measurement ends here. The final line is printed only after the result is stored.
    progress.stop_clock()
    final_answer = sanitize_terminal_text(final_answer)
    incomplete_reason = sanitize_single_line(incomplete_reason, max_len=300)
    finished = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stage_timings = {key: round(value, 1) for key, value in progress.stage_seconds().items()}
    total_seconds = round(progress.total_seconds(), 1)
    safe_run_id = validate_run_id(packet.run_id)
    runs_root = ensure_private_dir(Path(config["state_dir"]) / "runs")
    run_dir = runs_root / safe_run_id
    if run_dir.parent != runs_root:
        raise ValueError(f"Refusing run_id outside runs directory: {packet.run_id!r}")
    ensure_private_dir(run_dir)

    result = RunResult(
        run_id=packet.run_id,
        started_at_utc=started,
        finished_at_utc=finished,
        packet_sha256=packet.packet_sha256,
        complete=is_complete,
        incomplete_reason=incomplete_reason,
        frozen_lineup=packet.frozen_lineup,
        round1=round1,
        critiques=critiques,
        revisions=revisions,
        clarification_triggered=clarification_triggered,
        clarification_question=clarification_question,
        clarifications=clarifications,
        failed_seats=failed_seats,
        final_answer=final_answer,
        summary=summary,
        artifact_dir=str(run_dir),
        moderator_draft=moderator_draft,
        adversarial=adversarial.to_dict(),
        total_seconds=total_seconds,
        stage_timings=stage_timings,
    )

    write_private_file(run_dir / "context_packet.json", json.dumps(packet.to_dict(), indent=2, ensure_ascii=False) + "\n")
    write_private_file(run_dir / "moderator_prompt.md", synth_prompt)
    if moderator_draft:
        write_private_file(run_dir / "moderator_draft.md", moderator_draft + "\n")
    if judge_prompt:
        write_private_file(run_dir / "adversarial_judge_prompt.md", judge_prompt)
    if judge_outputs:
        write_private_file(run_dir / "adversarial_judge_output.md", "\n\n".join(judge_outputs) + "\n")
    if adv_revision_prompt:
        write_private_file(run_dir / "adversarial_revision_prompt.md", adv_revision_prompt)
    if adv_revision_output:
        write_private_file(
            run_dir / "adversarial_revision_output.md", sanitize_terminal_text(adv_revision_output) + "\n"
        )
    if adv_revision_diff:
        write_private_file(run_dir / REVISION_DIFF_FILENAME, adv_revision_diff)
    if adversarial_section:
        write_private_file(run_dir / SECTION_FILENAME, adversarial_section + "\n")
    if adversarial.long_list:
        # Written for every run with the long list switched on, also when no judge got through:
        # a set of records that holds only the successful runs would overstate the step.
        record = {
            "run_id": packet.run_id,
            "packet_sha256": packet.packet_sha256,
            "run_complete": is_complete,
            "adversarial_status": adversarial.status,
            "judge": adversarial.judge,
            "attempts": adversarial.judge_attempts,
            "answer_changed": adversarial.answer_changed,
            **adversarial.long_list_protocol(),
            "candidates": adversarial.candidates,
        }
        write_private_file(run_dir / LONG_LIST_FILENAME, json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    write_private_file(run_dir / "run_result.json", json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n")
    write_private_file(run_dir / "final_answer.md", final_answer + "\n")
    # The timings file only feeds later estimates. It comes after the result and never fails the run.
    try:
        write_run_timings(
            run_dir,
            run_id=packet.run_id,
            complete=is_complete,
            total_seconds=total_seconds,
            stages=stage_timings,
            failed_stages=progress.failed_stages(),
        )
    except Exception:  # noqa: BLE001 - by design: an optional file must not cost the result
        pass
    progress.announce_done()
    return result
