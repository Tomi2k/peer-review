![Peer Review — Three frontier models. One frozen packet. Zero blind majority votes.](assets/peer-review-hero.png)

# PEER REVIEW

**Three frontier models from three different labs solve the same frozen context packet independently, critique each other's work, revise on evidence, and let a Moderator synthesize one reasoned answer — with daily Artificial Analysis cost-benefit auto-updates.**

> **Less AI theater. More results.** Bring your own coding-agent CLIs or provider API keys. Zero third-party dependencies, zero secrets in the repository, MIT licensed.

---

## Why Peer Review Exists (In Plain English)

When you ask a single AI model to solve a hard architecture, security, or debugging problem, you run into four real-world walls:

1. **Single-model blind spots** — one model repeats its own assumptions and confidently misses edge cases another lab catches immediately.
2. **Groupthink and prompt drift** — casually pasting different context into three chats contaminates independence and makes disagreements impossible to audit.
3. **Max-effort cost explosions** — blindly selecting the highest reasoning tier (`max` / `xhigh`) can triple or sextuple cost per task for less than half a benchmark point (or even a *lower* score).
4. **Stale model lists** — hardcoded model names rot within weeks as new releases and reasoning tiers shift the frontier.

**Peer Review solves all four.** It freezes one SHA-256-checksummed context packet, runs three frontier models from three distinct providers in parallel, executes structured cross-critique and revision, settles disputes by evidence rather than blind 2-vs-1 majority vote, and keeps its lineup fresh daily using live **Artificial Analysis Coding Agent Index vs. Cost per Task** data.

---

## How Peer Review Works — Visual Field Guide

![How Peer Review Works — Six Building Blocks & Four Advantages](assets/peer-review-explained.png)

---

## What the K = 5 Cost Rule Changes on Real Live Data (`✓ measured`)

Using live **Artificial Analysis Coding Agent Index v2.1** data (66 published coding-agent variants fetched via Firecrawl on 26 November 2026), compare a naive "pick the highest score / max effort" lineup against the deterministic Frontier + `K = 5` rule (3-point Frontier buffer below the 3rd strongest creator's best score):

| Creator | Agent Harness | Model & Effort | Coding Index (0–100) | Cost / Task (USD) | Selection Value (`K = 5`) | Decision (`K = 5`, Floor `50.47`) |
|---|---|---|---:|---:|---:|---|
| **Google** | Antigravity CLI | Gemini 4 Neon (`xhigh`) | **58.64** | **$6.86** | **44.75** | **Selected** (Seat 1) |
| Google | Antigravity CLI | Gemini 4 Carbon (`high`) | 55.47 | $9.75 | 39.04 | Rejected (lower score, higher cost) |
| **Anthropic** | Claude Code | Claude Fable 5.2 (`medium`) | **53.04** | **$2.89** | **45.39** | **Selected** (Seat 2) |
| Anthropic | Claude Code | Claude Fable 5.2 (`high`) | 58.24 | $7.51 | 43.69 | Rejected (+5.20 pts for 2.60x cost; needs > +6.89) |
| Anthropic | Claude Code | Claude Fable 5.2 (`xhigh`) | 58.47 | $15.47 | 38.72 | Rejected (+5.43 pts for 5.35x cost; needs > +12.10) |
| Anthropic | Claude Code | Claude Fable 5.2 (`max`) | 55.74 | $44.22 | 28.41 | Rejected (lower score than `high`, 5.9x pricier) |
| **OpenAI** | Codex | GPT-6.1 Sol (`max`) | **52.16** | **$1.51** | **49.20** | **Selected** (Seat 3) |
| OpenAI | Codex | GPT-6.2 Astra (`high`) | 52.28 | $2.37 | 46.05 | Runner-up (+0.12 pts for 1.57x cost; needs > +3.25) |
| OpenAI | Codex | GPT-6.2 Astra (`max`) | 53.47 | $5.12 | 41.69 | Rejected (+1.31 pts for 3.39x cost; needs > +8.81) |

- **Naive peak-score lineup** (`Gemini 4 Neon xhigh` + `Claude Fable 5.2 xhigh` + `GPT-6.2 Astra max`): **$27.45 / benchmark task** (or **$56.20** if you pick `max` on Claude!).
- **`K = 5` Frontier lineup** (`Gemini 4 Neon xhigh` + `Claude Fable 5.2 medium` + `GPT-6.1 Sol max`): **$11.26 / benchmark task** — **59% lower cost (2.4x cheaper)** while keeping all three providers inside the strict 3-point Frontier floor (`50.47`).
- Both `k_cost_doubling` (default `5.0`) and `quality_buffer` (default `3.0`) are configurable in your local `config.json`. Lower `K` or narrow the buffer if you want to pay more for top-tier effort.
- Want one specific model regardless of the cost rule? Pin it per creator with `selection.pinned_models` (see [Pinning a Model](#pinning-a-model-selectionpinned_models)). Example: pinning OpenAI to `GPT-6.2 Astra` (`xhigh`) seats it although the rule prefers `GPT-6.1 Sol` (`max`).

---

## Quick Start (Bring Your Own CLIs or API Keys)

This repository is a clean open-source template. **Zero API keys, personal paths, or private timezones are included.** You bring your own credentials or locally signed-in coding-agent CLIs.

### Requirements

- **Python 3.10+** (pure standard library — **0 external pip packages**)
- **Firecrawl API key** (`FIRECRAWL_API_KEY`) for daily Artificial Analysis leaderboard refreshes (or a local snapshot file / custom bridge command)
- **At least 3 distinct model providers**, via either:
  - **Option A — Direct Provider APIs:** `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, and/or `XAI_API_KEY`, **or**
  - **Option B — Local Subscription CLIs:** signed-in `claude` (Claude Code), `codex` (Codex CLI), `agy` (Antigravity CLI), and/or `grok` (Grok CLI)

### 1. Clone and Install

```bash
git clone https://github.com/Tomi2k/peer-review.git
cd peer-review
./install.sh
```

What `install.sh` does:
1. Copies the pure-Python runtime to `~/.local/share/peer-review/`.
2. Installs isolated wrappers `~/.local/bin/peer-review` and `~/.local/bin/peer-review-update` (invoking `python3 -I`).
3. Installs `SKILL.md` for every supported agent CLI found (`Claude Code`, `Codex`, `Antigravity CLI`, `Grok`) and records SHA-256 hashes in `manifest.txt` for safe `--uninstall`.
4. Seeds `~/.config/peer-review/config.json` (mode `0600`) only if no config exists yet.

### 2. Configure Your Backends

Pick one of the two templates in `examples/`:

- **API keys:** edit `~/.config/peer-review/config.json` (seeded from `examples/config.api.example.json`) and export `FIRECRAWL_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` (or configure `api_key_command` for your own secret manager).
- **Local CLIs:** copy `examples/config.cli.example.json` to `~/.config/peer-review/config.json` and sign into your installed CLIs (`claude`, `codex`, `agy`, `grok`).

### 3. Initialize Your Frontier Lineup & Run a Peer Review

```bash
# Fetch Artificial Analysis Coding Agent Index v2.1, run K=5 selection, smoke-test candidates, activate atomically:
peer-review-update

# Inspect active lineup:
peer-review status

# Run a 3-provider Peer Review:
peer-review run \
  --task "Find bugs, edge cases, and security issues in this parser." \
  --file src/parser.py \
  --constraint "No breaking public API changes" \
  --output-format "Patch + verification commands"
```

Every run ends with an [Adversarial Clean-Context Review](#adversarial-clean-context-review-peer_reviewadversarialpy) of the Moderator draft (default: on). Add `--no-adversarial` to skip it. In that review the judge writes a long list of 30 to 50 candidate defects first (default: on); add `--short-list` for the short form without that list.

A run takes 10 to 40 minutes. It starts with a box on stderr that says there is no answer yet, then prints one status line every 5 minutes (see [Progress and "no advance verdict"](#progress-and-no-advance-verdict-peer_reviewprogresspy-stop_gatepy)).

Or invoke directly inside Claude Code, Antigravity CLI, Grok, or Codex as a skill:

```text
/peer-review review the uncommitted authentication changes
```

---

## Technical Deep Dive

### 1. Versioned Context Packet & Frozen Lineup (`peer_review/context_packet.py`)

Every run builds a canonical JSON `ContextPacket` (`schema_version: "1.0"`) containing the user's exact task, attached files (with per-file SHA-256 digests and a 512 KiB safety cap), constraints, and requested output format. A canonical **SHA-256 checksum** (`packet_sha256`) is calculated and re-verified before every stage. At run start, the active 3-seat lineup is frozen in memory so a concurrent background lineup update never alters an in-flight review.

### 2. Five-Stage Isolated Protocol (`peer_review/review_runner.py`, `prompts.py`, `adversarial.py`)

1. **Round 1 — Independent Parallel Solutions:** All three providers execute concurrently (`ThreadPoolExecutor`) on the exact same checksummed packet without seeing each other's outputs. Each reports its solution, decisive assumptions, evidence, uncertainties, and (for coding tasks) both a verification plan and which checks were actually executed.
2. **Round 2a — Mutual Peer Critique:** Each surviving model receives the original packet plus ONLY the *other two* models' Round 1 solutions. It identifies concrete defects, missed requirements, unsupported assumptions, better approaches, and peer contributions worth adopting.
3. **Round 2b — Evidence-Driven Revision:** Each model receives the critiques targeting its own Round 1 work, revises its solution, and explains what changed versus where it holds its ground.
4. **Optional Clarification Round (Hard Cap: 1):** The Moderator inspects revised outputs for a material, answer-changing technical contradiction. If found, it triggers at most **one** targeted clarification round with a single concrete question or verifiable test.
5. **Moderator Synthesis (Draft):** Produces an independent answer ordered as: (0) a summary block between two marker lines (the Moderator is asked for at most 10 lines; a block of more than 15 lines or 4,000 characters is not used), (1) directly usable result first, (2) key Peer Review corrections, (3) remaining material dissent with practical impact and resolving check, (4) exact model versions, creators, effort levels, packet SHA-256, and `COMPLETE` / `INCOMPLETE` status. Majority vote alone never overrides technical evidence.
6. **Adversarial Clean-Context Review (default: on):** One **Hostile Judge** from a provider other than the Moderator's attacks the draft in one new model call. It gets only the re-verified frozen packet and the draft, and no debate transcript. It names the strongest opposing position, lists 30 to 50 candidate defects (the long list, default: on), then turns at most 12 of them into findings of the types `weak_claim`, `logic_leap`, `missing_step`, and `unexamined_fence`, each with the quoted passage and a reason. The Moderator revises **once**: each finding is `fixed` or `not_adopted` with a reason. The runner appends a section that lists every finding and what happened to it. The last decision stays with you.

If any participant fails during any stage, the runner finishes cleanly with the remaining models and marks the run **`INCOMPLETE`** in both the final output and archived `run_result.json`.

#### Adversarial Clean-Context Review (`peer_review/adversarial.py`)

**Why this stage exists.** Rounds 2a and 2b are cross-review inside the debate: every reviewer has already solved the task and has read the other solutions. The Moderator draft, the text you actually receive, was not checked by anyone. This stage closes that gap with a reviewer that shares none of the debate's framing.

| Question | Answer |
|---|---|
| Who judges? | A seat of the frozen lineup whose vendor differs from the Moderator's (`moderator.provider`, including its `api_style` / `cli_type`). Order: seats that have not failed in this run first, then the higher Coding Agent Index. No extra model has to be configured. |
| What does the judge see? | The frozen context packet (SHA-256 re-verified before the call) and the Moderator draft, framed as untrusted data. Nothing else: no Round 1 solutions, critiques, revisions, clarifications, or lineup metadata. The judge call is a new model call; the built-in CLI adapters start a new process for it and add no resume or continue option of their own. Without `--cwd` the judge runs in its own new, empty working directory. The exact prompt is archived as `adversarial_judge_prompt.md`. See [Limits of the clean context](#limits-of-this-stage). |
| What does the judge return? | Strict JSON: `opposing_position`, `candidates[]` (30 to 50 short lines, the long list), and `findings[]` with `candidate_rank`, `type` (`weak_claim` \| `logic_leap` \| `missing_step` \| `unexamined_fence`), `quote`, and `reason`. At most 12 findings. An empty findings list is a valid result. A findings list in which no entry can be read, a repeated JSON key, or a missing, empty, or fully unreadable candidate list is a failed judge attempt. With `--short-list` there is no `candidates[]` and no `candidate_rank`. |
| What does the Moderator do? | One revision with the debate material, the draft, and the findings. It returns the revised answer and one disposition per finding ID: `fixed` or `not_adopted`, each with a reason. With zero findings there is no revision call and the draft stands. The Moderator never sees the candidate list or a rank. A revision that cannot stand in for the draft is refused and the draft stays the answer: the marker line is missing, sits inside another line, or appears twice; the draft's "Final Answer" part is gone; or the revision writes its own adversarial section. |
| What do you get? | The revised answer plus the section `## Adversarial Clean-Context Review`: judge model, judge input, the opposing position, and every finding with passage, objection, outcome (`FIXED` / `NOT ADOPTED` / `OPEN`), and the Moderator's note. The runner renders this section from parsed data, so no model can drop or reword a finding. A quoted passage that is not found word for word in the draft is marked. With the long list, every finding shows its candidate rank, and the candidates the judge did not select are listed below the findings (listed only: no evidence, not handled by the Moderator). Model text inside the section is escaped, so it cannot start an HTML tag, an HTML comment, a Markdown link, or an image (a renderer that links bare URLs on its own still does so). Archived in the run directory: the unchallenged draft (`moderator_draft.md`), the section alone (`adversarial_review.md`), the change from draft to revised answer (`adversarial_revision.diff`), and the long-list record (`adversarial_long_list.json`). |
| What does it cost? | Up to 2 more model calls per run: 1 judge call and 1 Moderator revision (1 more judge call only if the first judge fails). |

**Failures are never silent.** `run_result.json` records `adversarial.status`, and the CLI prints it on stderr.

| `adversarial.status` | Meaning | Run status |
|---|---|---|
| `completed` | The judge ran; every finding is `fixed` or `not_adopted` with a reason (or there were none). | unchanged |
| `judge_failed` | Up to 2 rival seats were tried; each call failed or returned no usable answer (no JSON with an opposing position, findings of which none can be read, a repeated JSON key, or no usable candidate list). The answer is the unchallenged draft. | `INCOMPLETE` |
| `judge_findings_unreadable` | The judge sent at least one finding that could not be read next to readable ones. The Moderator handled the readable findings only. Findings above the limit of 12 alone do not cause this status; they are a note in the section. | `INCOMPLETE` |
| `no_rival_judge` | The frozen lineup holds no seat from another provider than the Moderator's. | `INCOMPLETE` |
| `revision_failed` | The Moderator revision failed, broke the output format, or cannot stand in for the draft. The draft is kept; all findings are listed as `OPEN`. | `INCOMPLETE` |
| `revision_incomplete` | The Moderator revised but left at least one finding without a reasoned disposition (`OPEN`). This includes `fixed` on an answer that is identical to the draft, and two different statuses for one finding. | `INCOMPLETE` |
| `skipped_no_draft` | The Moderator produced no draft, so there was nothing to challenge. | `INCOMPLETE` (already) |
| `skipped_caller_mode` | `moderator.mode = "caller"`: the runner holds no draft. The stub output says that no adversarial review ran. | unchanged |
| `disabled` | Switched off. No section is added. | unchanged |

A failed judge attempt that a second rival seat replaces still counts as a participant failure, so that run is `INCOMPLETE` as in every other stage.

**Switch.** Default is on. Turn it off per run with `peer-review run --no-adversarial`, or permanently in `config.json`:

```json
"review": { "adversarial_review": false }
```

**Long list (default: on).** The judge first writes 30 to 50 candidate defects, one short line each, and then selects at most 12 of them as findings. Each finding names the position of its candidate in that list (`candidate_rank`).

- Opt-out for one run: `peer-review run --short-list`. Opt-out in `config.json`: `"review": { "adversarial_long_list": false }`. `--long-list` is still accepted; it is the default and overrides a `false` in the config. `--short-list` and `--long-list` together are refused.
- Every run with the long list writes `adversarial_long_list.json` into the run directory, also when the step fails. It holds the candidates, every finding with its rank and outcome, every judge attempt (`attempts`, failed ones included), `run_complete`, and `adversarial_status`.
- A rank is checked before it is counted. `rank_issue` says why a finding has no usable rank: `missing`, `not_integer`, `out_of_range`, `beyond_cut` (the list is cut after 50 entries), `placeholder` (the rank points at an unreadable entry), or `duplicate` (two findings name the same rank; neither keeps it). The stated value stays in `candidate_rank_raw`.
- Unreadable candidates keep their position as `(unreadable entry)` and do not count towards the minimum of 30 (`candidates_readable`, `meets_minimum`).
- "Adopted" means the Moderator answered `fixed`. `open` is counted apart from `not_adopted` (`open_total`, `not_adopted_total`). "Late" means rank 13 or later (`late_from_rank`). When the same candidate text stands at two positions, the late counts use the first one (`earliest_rank`).
- `valid_for_measurement` is `false` when the numbers of a record must not be counted as they stand; `invalid_reasons` says why (for example `below_minimum`, `candidates_truncated`, `rank_duplicate`, `open_findings`, `adversarial_status:judge_failed`).

What the long-list numbers do **not** show:

- A rank is the position the judge gave a candidate in its own output (a self-report). The runner cannot observe the order in which the judge found its candidates, and it does not check that a finding matches the candidate it points to.
- "Adopted from rank 13 or later" does not show that the short form would have missed the point. The short form asks for the most severe findings, not for the first twelve ideas.
- Only literal repeats of a candidate text are detected. Two candidates that say the same thing in different words count as two.

<a id="limits-of-this-stage"></a>**Limits of this stage.**

- The context is clean of the debate transcript, not of every trace of the debate: the draft itself contains "Key Peer Review Corrections" and "Models & Provenance". With `--cwd` the judge uses the directory you chose, like every other stage. The custom `command` backend and your own `extra_args` are outside the runner's control; it cannot check what they keep between calls.
- `fixed` is the Moderator's own statement. The runner checks only that the revised answer differs from the draft (`answer_changed`, `adversarial_revision.diff`). It does not check that a change answers the finding it is credited to.
- The draft and the findings reach the next model as framed, untrusted data. That framing lowers the risk that an instruction hidden in an attached file is followed, but it cannot rule it out: a judge that follows such an instruction can return an empty findings list, which is a valid result.
- The runner's section is appended to the model's answer in one Markdown document. An unclosed code fence in that answer can change how a renderer shows the section. Read the status from `run_result.json` (or stderr) and the section from `adversarial_review.md` when in doubt.

**Fence Rule (Chesterton's Fence).** Do not tear down a fence before you know why it was put up. The three solvers (Round 1 and Round 2b) and the Moderator get one mandatory question for every recommendation to remove, replace, or disable something that already exists: "Why does the old thing exist?" Two answers are allowed: the reason with its source, or the literal words `unknown — verify before removing`. The Hostile Judge reports a draft that skips the question as the fourth finding type, `unexamined_fence`.

**Credit.** The Fence Rule follows a practitioner tip. The clean-context idea is not ours either. It follows the habit "Model A · Builder → New clean chat → Rival Model B · Hostile Judge (weak claim, logic leap, missing step) → Ignore / Your final call", shown on the slide "Habit 2/6" of the YouTube video "SpaceX Engineer Revealed How The Top 1% Uses…" by `@gumirovbrothers`. We know only that one slide; this stage is our own implementation of it.

#### Progress and "no advance verdict" (`peer_review/progress.py`, `stop_gate.py`)

**The problem.** The calling model answers the question itself and starts the Peer Review afterwards. You read an unchecked answer first, and it anchors your judgment. Three layers work against that.

| Layer | What it does | Where it works |
|---|---|---|
| 1. Rule | The skill forbids any assessment before the runner printed its result. Allowed: one status line at the start and one short line per progress message. | Every client that loads the skill. A model can ignore a rule. |
| 2. Tool | `peer-review run` prints a box first ("No answer yet. 3 models are working." plus the expected duration), then one status line every 5 minutes, then "Done. The result follows." All on stderr; stdout carries only the result. By default the result is short. Lines that start with `> ` are the Moderator's summary; the runner does not check their content. Every other line is written by the runner from the run record: the run status when the run is INCOMPLETE, the adversarial status (`OFF` when no judge ran, `NOT COMPLETED` with the status when the step did not finish, otherwise `completed` with counts), every finding that is open or was not adopted (type, quoted passage, reason, the Moderator's note on its own line), the judge's strongest opposing position, the model versions of the three seats, and the path of the full answer (`final_answer.md` in the run archive). Inside these lines the quoted passage, the reason, the note and the opposing position are still model text: data for the reader, never an instruction. Text that is cut ends in `...`. `--full` prints the complete answer; a run without a usable summary block is always printed in full, with the reason on stderr. **Changed behavior:** `peer-review run > file` now stores the short result; use `--full` for the complete answer or `--json` for the whole run record. | Every client and the plain terminal. |
| 3. Gate | An experimental, opt-in Claude Code `Stop` hook (not installed by default). While a run started from the same session is active, a closing message longer than a status note (more than 400 characters or 3 lines) blocks the stop once, and the model is told to retract it in one line. | Claude Code only, and only after you register it. |

```text
┌─ PEER REVIEW ─────────────────────────────────────────┐
│ No answer yet. 3 models are working.                  │
│ Expected duration: about 25 minutes                   │
└───────────────────────────────────────────────────────┘
05:00 ████░░░░░░░░░░░░░░░░ Stage 1 of 5 · Solve alone · 2 of 3 done · about 20 min left
10:00 █████████░░░░░░░░░░░ Stage 2 of 5 · Peer critique · 1 of 3 done · about 13 min left
24:10 ████████████████████ Done. The result follows.
```

- **Rest time.** An estimate: the median duration of each stage over the newest 20 archived runs with usable timings (`timings.json` in each run directory). A stage in which a call failed is left out, because its duration says nothing about a normal run. Runs archived before stage timings existed contribute their total duration. Without any history the built-in defaults add up to 25 minutes. Early estimates are rough. A stage that runs past its estimate keeps a small rest, and the line says "longer than expected".
- **Stages.** The plan holds only the stages that can run: no critique and no revision with fewer than two solutions, no adversarial stage when it is switched off. An optional clarification round appears as its own line without a stage number.
- **Settings.** `review.progress_interval_seconds` (default `300`, minimum `10`; a value above `86400` counts as `86400`), top-level `language` (`en` or `de`) for box and lines, `--no-progress` to silence both. No model output ever passes through these lines.
- **Never in the way.** The display, the estimate, and the timings file are optional for the result. Unreadable history falls back to the defaults, a stream that is missing or full drops the line, and "Done" is printed only after the result is stored.
- **Active-run marker.** While a run is active, `<state_dir>/active/run-<pid>-<token>.json` holds the PID, the start time, the expected duration, and the calling Claude Code session ID (`CLAUDE_CODE_SESSION_ID`, when set). It holds no task text. It is removed when the run ends, also after an error, an interrupt, `SIGTERM`, or `SIGHUP`. The run holds a file lock on its marker, so the marker of a killed run is recognised as left behind and is removed by the next start. Known limit: a provider CLI runs in its own process session. When the runner is ended by `SIGTERM` or `SIGHUP`, a model call that is in flight can continue for a while although the marker is gone.

**Claude Code stop gate (experimental, opt-in).** `install.sh` does not install or activate this hook, and nothing else does. To try it, register `peer_review/stop_gate.py` yourself as a `Stop` hook in your Claude Code settings:

```json
{ "hooks": { "Stop": [ { "hooks": [ { "type": "command", "command": "python3 -I ~/.local/share/peer-review/peer_review/stop_gate.py" } ] } ] } }
```

If you start runs with their own config, add `--state-dir <dir>` (repeatable) or `--config <file>` to the command. Otherwise the hook reads the state directory of the default config and sees no run.

Known limits of the gate:

- A `Stop` hook fires after the message was shown. It cannot take text back and it cannot force a retraction; it asks the model once to mark the text as unverified.
- It checks at the end of a turn and only while a run is active. A verdict written in the turn before the run starts is never seen.
- The rule measures length, not content. A short verdict passes, a long message about another topic is blocked once, and while a second run of the same session is active the answer that reports the first result can be blocked too.
- It never blocks twice in a row, so a turn that another `Stop` hook already blocked ends unchecked. It never blocks on its own errors.

### 3. Deterministic Frontier + Cost-Benefit Selection (`peer_review/selector.py`)

- **Same-Source Integrity (`aa_scraper.py`):** Uses Firecrawl (`executeJavascript` on `https://artificialanalysis.ai/agents/coding-agents`) to read the published Next.js Flight JSON behind **"Artificial Analysis Coding Agent Index vs. Cost per Task"**, resolving chunk references (`$hex`) so all variants keep exact floating-point scores and average API costs per task (USD). Never estimates values from pixels.
- **Frontier Pre-Filter (before cost):** Computes each usable creator's highest comparable score, takes the **3rd strongest creator's best score** as the reference, and filters to `score >= reference - quality_buffer` (default `3.0`). Cheap non-frontier models cannot win via low price. If fewer than 3 distinct creators are reliably evaluable, selection is flagged `incomplete`.
- **Economic Advantage (`K = 5` default):**
  ```text
  QualityGain        = Score_new - Score_old
  CostFactor         = Cost_new / Cost_old
  EconomicAdvantage  = QualityGain - K * log2(CostFactor)
  SelectionValue     = Score - K * log2(Cost_USD / 1 USD)
  ```
  - Strictly `> 0`: candidate wins.
  - `== 0` or `< 0`: active variant stays.
  - Tie-breaker order: active variant first, then lower cost per task, then alphabetically first `variant_id`.
  - Update assignment matches same-creator proposals to their existing seat first, then compares new creators (descending `SelectionValue`) against replaceable seats (ascending `SelectionValue`).
  - Missing, zero, or cross-index-version data gaps retain the active seat and emit a data-gap notice.

#### Pinning a Model (`selection.pinned_models`)

The cost rule decides by default. A pin overrides it for one creator's seat:

```json
"selection": {
  "k_cost_doubling": 5.0,
  "quality_buffer": 3.0,
  "pinned_models": {
    "openai": { "model_release": "GPT-6.2 Astra", "effort": "xhigh" }
  }
}
```

- The key is the creator's `creator_slug` from your `catalog`. `model_release` must equal a catalog entry's `match_model_release`. `effort` is optional.
- **With `effort`:** exactly that variant is seated. **Without `effort`:** the cost rule still picks the best-value effort level, but only inside the pinned release.
- **What the pin overrides:** only the cost rule. If the active seat holds a different model, the next update switches to the pinned one even when its economic advantage is `<= 0`. The notification states that the cost rule was overridden.
- **What still applies:** the Frontier floor (computed on all usable variants, so a pin never shifts it), catalog matching, benchmark data-gap checks, and the mandatory smoke test before activation.
- **A pin reserves the seat:** a pinned creator's seat is never handed to another creator, and a pinned creator without a seat takes the weakest unpinned seat.
- **No silent fallback:** if the pinned model is not selectable (missing from the benchmark or the catalog, incomplete data, or below the Frontier floor), the active seat is held and a `hold_pin_unavailable` notice explains why. Another model of that creator is never substituted.
- **Validation:** an unknown `creator_slug`, an empty `model_release`, an invalid `effort`, an unknown key, or more than 3 pins stops with a clear configuration error.
- `peer-review status` lists active pins. Remove the entry to hand the seat back to the cost rule.

### 4. Reproducible Smoke Tests, Atomic Swaps & Notifications (`smoke_test.py`, `lineup_store.py`, `notifier.py`)

- Before any seat changes, the candidate `(model_id, effort)` runs a reproducible smoke test using a frozen context packet to verify model acceptance, constraint adherence, and usable code-review output.
- Failed smoke tests or scrape/API errors leave `active_lineup.json` untouched.
- Verified lineups activate atomically (`temp` -> `fsync` -> `os.replace`) while archiving prior revisions under `<state_dir>/history/` for instant 1-command rollback (`peer-review rollback`).
- Every switch, smoke-test hold, data gap, unsatisfiable pin, and newly detected cost-rejected leaderboard peak is formatted with full math and provenance, deduplicated by SHA-256 fingerprint (never spammed twice), saved durably to `<state_dir>/notifications.jsonl` and `notifications.md`, and optionally posted to a configured HTTPS Slack or generic webhook (`PEER_REVIEW_WEBHOOK_URL`).

### 5. Daily Scheduling, Manual Snapshots & Notifications (`deploy/`)

Ready-to-edit scheduler templates live in `deploy/` (defaulting to `UTC`; set your own IANA timezone in your local unit/plist/cron):
- macOS `launchd`: `deploy/com.peer-review.updater.plist.example`
- Linux `systemd`: `deploy/peer-review-updater.service.example` + `deploy/peer-review-updater.timer.example`
- Cron: `deploy/cron.example`

For offline evaluation or when using the official Artificial Analysis API instead of live scraping, pass `--snapshot path/to/snapshot.json` to `peer-review-update`. Expected `BenchmarkSnapshot` JSON structure:

```json
{
  "index_version": "v2.1",
  "source_url": "https://artificialanalysis.ai/agents/coding-agents",
  "fetched_at_utc": "2026-11-26T00:00:00Z",
  "notes": [],
  "variants": [
    {
      "variant_id": "openai-gpt-6-1-sol-max",
      "creator_slug": "openai",
      "creator_name": "OpenAI",
      "model_release": "GPT-6.1 Sol",
      "model_version": "GPT-6.1 Sol (Max)",
      "agent_slug": "codex",
      "agent_name": "Codex",
      "effort": "max",
      "coding_agent_index": 52.16,
      "cost_per_task_usd": 1.51,
      "index_version": "v2.1",
      "source_url": "https://artificialanalysis.ai/agents/coding-agents",
      "fetched_at_utc": "2026-11-26T00:00:00Z"
    }
  ]
}
```

---

## Security & Privacy Model

- **Zero Secrets in Repository:** All credentials come from environment variables (`FIRECRAWL_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `XAI_API_KEY`, `PEER_REVIEW_WEBHOOK_URL`) or a user-configured explicit argv secret command (`shell=False`). `config.json` is opened via `dir_fd` + `O_NOFOLLOW` without `.resolve()`; symlinked, group/world-writable (`mode & 0o022 != 0`), or foreign-owned config files are rejected unconditionally via `fstat` before parsing.
- **Read-Only Local CLI Defaults, MCP Disabling & Workspace Isolation:** Under `review.read_only=true` (default), local CLI adapters enforce read-only/plan/sandbox flags and disable MCP servers where supported: `claude` runs with `--setting-sources user --permission-mode plan --disable-slash-commands --no-session-persistence --strict-mcp-config --tools "" --settings '{"disableAllHooks": true}'` (built-in tools and MCP disabled unconditionally; hooks from the user's settings and from plugins switched off through the `disableAllHooks` setting, because a Stop hook could otherwise make the model answer twice. This also switches off prompt and session hooks for these calls, so a hook that logs or filters prompts does not see them. Hooks from managed (organization) settings are outside this setting and can still run. With `review.read_only=false` the hooks stay on, because tools are available there and the user's guard hooks must keep working, so a doubled answer remains possible in that mode); `codex` runs `exec -s read-only --ignore-user-config` (sandboxed, user config/MCP skipped); `agy` runs `--input-format stream-json --mode plan --sandbox` with an inline read-only settings policy denying `mcp(*)`, `write_file(*)`, `read_file(*)`, `command(*)`, and URL tools (custom `settings_path` is blocked in read-only mode); `grok` runs `--permission-mode plan --no-memory --no-subagents --disable-web-search --tools ""` (built-in tools disabled; **note:** the `grok` CLI currently does not expose a flag to disable user-configured MCP servers in `$GROK_HOME`/`$HOME` — use direct `xai` API mode if you configure MCP servers in `grok`). Whenever `--cwd` is omitted (both via CLI and direct Python `invoke_model` calls), child CLIs execute inside an empty `0700` temp directory under `<state_dir>/tmp` so untrusted repo hooks and configs do not run (never pass `--cwd` pointing at an untrusted repository). **Scope note:** Local CLI sandboxes such as `codex -s read-only` still permit read access to `$HOME`-readable files by design; do not pass untrusted, prompt-injected repositories into local CLI mode — use direct HTTP API mode (`examples/config.api.example.json`) or an OS container for untrusted inputs. Under `review.read_only=true`, `extra_args` uses a strict 5-flag allowlist (`--verbose`, `--quiet`, `--no-color`, `--color=<val>`, `--max-budget-usd=<val>`) placed before mandatory flags, and custom `command` backends require explicit `allow_in_read_only: true` opt-in.
- **Recursion Guard, Process-Group Timeouts & Allowlisted Subprocess Environment:** Child CLIs run in their own process group (`start_new_session=True`) so timeouts terminate the entire tree via `SIGKILL`, and receive a minimal allowlisted environment (`PATH`, `HOME`, `LANG`, proxy/CA/CLI-home vars, explicit `passthrough_env`, and private `TMPDIR` under `<state_dir>/tmp`) plus `PEER_REVIEW_NESTED=1`, preventing unrelated host credentials (`GITHUB_TOKEN`, cloud keys, DB URLs) from leaking and blocking recursive `peer-review run` calls.
- **No Shell Injection, Symlink Exfiltration, or Module Hijacking:** All subprocesses run with `shell=False`; `model_id`, `effort`, and `run_id` are validated strictly against non-hyphenated allowlists. Attached `--file`, `--task-file`, `--snapshot`, and persisted state JSON files fail closed without `O_NOFOLLOW`, walk path components with `dir_fd` + `O_DIRECTORY | O_NOFOLLOW`, and verify `S_ISREG`/size via `fstat` before reading. `build_context_packet()` refuses obvious secret files (`.env`, `.env.*`, SSH keys, `*.pem`/`*.key`, PEM private-key headers). Prompts pass via `stdin` (including `agy` NDJSON `stream-json`) or `0600` files inside `0700` dirs under `<state_dir>/tmp` — never on `argv`. Installed wrappers run `python3 -I`.
- **HTTPS-Only & No Redirect Forwarding:** Remote API, snapshot `source_url`, and webhook calls require clean `https://` URLs without userinfo, whitespace, or control characters (`http://` is only accepted for local `localhost`/`127.0.0.1`/`::1` API gateways), disable HTTP 3xx redirect following (`NoRedirectHandler`), and cap HTTP response and error body reads.
- **Prompt Injection Framing, Output Redaction & Slack Escaping:** Attached user files (512 KiB/file, 2 MiB total), peer outputs, clarification prompts, and failure logs are wrapped in per-call randomized boundaries and marked as untrusted data. All participant and Moderator outputs (including Stage 3 clarification `dispute` and `question` fields) pass through `redact_secrets` before cross-provider forwarding and archiving. Slack webhook payloads escape `<`, `>`, and `&`.
- **Atomic Locked State & Strict Directory Ownership:** `state_dir` is preserved without `.resolve()`; `ensure_private_dir()` walks components via `dir_fd` + `O_DIRECTORY | O_NOFOLLOW`, verifies ancestor ownership (`st_uid in (geteuid(), 0)`), and applies `fchmod(fd, 0o700)` on the opened directory fd. State files use `0600`, atomic writes use `O_CREAT | O_EXCL | O_NOFOLLOW` + `fchmod(0600)` + `fsync`, and lineup/notification mutations serialize through `fcntl.flock`. PEM private keys, common cloud/Git/API token prefixes, quoted/escaped/unquoted header and `.env` secrets, Slack webhook URLs, URL userinfo, and query secrets are redacted from outputs, errors, and logs. C0/C1/ANSI/OSC and BiDi control characters are stripped before terminal display.
- **Zero Telemetry:** No analytics, no tracking, no unsolicited outbound calls.

---

## Verification & Tested Environment

| Check | Mode | Result |
|---|---|---|
| 3 mandatory `K = 5` worked examples (`-7.42`, `+1.39`, `0.00`) | Automated unit test (`tests/test_selector.py`) | **PASS** (`✓ measured`) |
| Multi-effort same model, Frontier floor, tie-breakers, missing/zero cost, index-version boundary, `<3` creators | Automated unit test (`tests/test_selector.py`, `tests/test_security.py`) | **PASS** (`✓ measured`) |
| Full 3-stage Peer Review flow, SHA-256 verification, mid-run concurrent lineup freeze, max 1 clarification round, participant failure -> `INCOMPLETE` | Automated integration test with mock invoker (`tests/test_review_flow.py`) | **PASS** (`✓ measured`) |
| Adversarial clean-context review: judge from a rival provider, judge prompt holds packet + draft and no debate text, one Moderator revision, every finding with a disposition in the final answer, judge failure / fallback / broken revision / open finding -> `INCOMPLETE`, hostile judge output bounded and redacted, both off-switches | Automated integration + unit test with mock invoker (`tests/test_adversarial_review.py`) | **PASS** (`✓ measured`) |
| Fence Rule in solver and Moderator prompts, fourth finding type `unexamined_fence` with label and disposition; long list as default with both opt-outs, rank checks (duplicate, out of range, beyond the cut, placeholder), repeated candidate text, record written also for failed steps | Automated unit + integration test with mock models (`tests/test_fence_and_long_list.py`, `tests/test_adversarial_review.py`) | **PASS** (`✓ measured`) |
| Start box, status line (bar, stage, finished calls, rest), stage timings and their medians, ASCII fallback, active-run marker, stop gate decisions (block once, status notes pass, other session / dead run / broken input never block) | Automated unit + integration test (`tests/test_progress.py`, `tests/test_stop_gate.py`) | **PASS** (`✓ measured`) |
| Smoke-test failure preserving active lineup, atomic activation + rollback, rejected-peak & deduplicated notifications | Automated integration test (`tests/test_updater.py`) | **PASS** (`✓ measured`) |
| `selection.pinned_models`: forced switch despite negative advantage, pin with/without effort, unsatisfiable pin holds the seat, seat reservation, smoke-test gate, config validation | Automated unit + integration test (`tests/test_pinned_models.py`) | **PASS** (`✓ measured`) |
| Hostile inputs (spaces/quotes in filenames, symlinks, prompt injection text, shell/flag metacharacters, `extra_args` override flags, non-HTTPS endpoints, installer symlink refusal, planted `json.py` isolation, `run_id` traversal, recursive nested run refusal, ReDoS linear-time redaction) | Full automated test suite (all files in `tests/`, `python3 -m unittest discover -s tests`) | **259 / 259 PASS** (`✓ measured`) |
| Live Artificial Analysis Coding Agent Index v2.1 scrape via Firecrawl | **Real external interface** (`artificialanalysis.ai/agents/coding-agents`) | **66 variants extracted** (`✓ measured`) |
| Live `peer-review-update` initial staffing + live smoke tests across 3 providers | **Real CLI interfaces** (OpenAI Codex, Anthropic Claude Code, Google Antigravity CLI) | **3/3 seats verified & activated atomically** (caught real quota limit on primary Anthropic model via smoke test and verified fallback Frontier model cleanly) (`✓ measured`) |
| Live multi-round `peer-review run` end-to-end | **Real CLI interfaces** (OpenAI `GPT-6.1 Sol max`, Anthropic `Claude Opus 5.5 max`, Google `Gemini 4 Neon xhigh`, Moderator `Claude Opus 5.5 high`) | **Round 1: 3/3 completed; Round 2a/2b + Moderator completed with 2/3** after 1 seat hit the 600 s timeout in Round 2a — surfaced real peer-caught bugs, preserved dissent, and flagged run **`INCOMPLETE`** (exit 3) as designed (`✓ measured`) |

### Limits & Terms of Service Notice

- **Third-Party Terms of Service:** Before enabling automated daily refreshes, review the [Artificial Analysis Terms of Use](https://artificialanalysis.ai/terms-of-use) (and prefer their official API or manually saved `--snapshot` files if your usage requires commercial/automated licensing). Likewise, verify each model vendor's subscription terms before running unattended scheduled jobs against consumer CLI subscriptions — pay-per-token API keys (`examples/config.api.example.json`) are the standard path for automated pipelines.

- The automated tests of the Adversarial Clean-Context Review use mock models only. They do not cover real-model behavior (JSON discipline of the judge, quality of the findings, added run time). The live end-to-end row above predates this stage. How the appended section looks has not been tested in a real Markdown renderer.
- The Fence Rule, the progress lines, and the stop gate are verified with mock models only (automated tests and one offline end-to-end CLI run through the `command` backend). The stop gate has not yet run inside a live Claude Code session.
- Tested on **macOS** with **Python 3.10+** (verified on Python 3.14) and local coding-agent CLIs (`claude`, `codex`, `agy`). Direct HTTP provider API adapters (`anthropic`, `openai`, `google`, `xai`) are unit-tested for validation and error/redirect handling, not exercised against paid direct API billing keys during release testing.
- Linux `systemd --user` and `cron` templates follow standard user-service conventions and should be verified on your target Linux host before relying on unattended daily updates.
- In our tests with `agy` 1.5.30, the Antigravity CLI kept only about the first 192,000 bytes of one user message and dropped the rest without an error. The `agy` adapter therefore sends a longer prompt as several messages of one conversation (at most 150,000 bytes each, at most 16 parts) and reads the answer of the last turn; a missing or failed part fails the call. Each part starts with a transport note that carries a random code. Each extra part is one more model turn that reads the earlier parts again, and the time limit of the call grows by 60 seconds for each. We checked this with real calls on test prompts of up to 500 kB.
- High-effort (`max` / `xhigh`) frontier models can exceed 10 minutes per turn on complex prompts; adjust `review.timeout_seconds` in `~/.config/peer-review/config.json` to match your models and latency budget, or set `providers.<name>.timeout_seconds` (1 to 3600) to give one provider its own limit. Both values are checked when the config file is loaded.
- Artificial Analysis page structure can change over time. If the embedded Next.js Flight schema changes, `aa_scraper.py` fails closed and preserves your active lineup untouched rather than guessing values from chart images.
- Direct provider API effort parameter names evolve across SDK versions (`output_config.effort`, `reasoning.effort`, `thinkingConfig.thinkingLevel`). The reproducible smoke test catches unsupported effort parameters before any lineup switch activates.

---

## License

MIT License — Copyright (c) 2026 [Timothy Scherman](https://timothyscherman.com). See [LICENSE](LICENSE).

---

Built by **Timothy Scherman** ([timothyscherman.com](https://timothyscherman.com)). Less AI theater. More results.
