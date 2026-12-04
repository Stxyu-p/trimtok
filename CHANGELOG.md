# Changelog

All notable changes to trimtok are documented here.

## [5.12.0] - 2026-12-04

### Added
- **`trimtok cost` — net savings after trimtok's own charges.** IN NET (tokens): `saved/4 − (schema+map chars × active sessions)/4 − retrieved/4`. NOT IN NET: CPU seconds and CCR storage, reported as separate lines because they are not tokens. Without a `state.db` the overhead is labelled *not counted* rather than invented. On this install: **+325,249 tok net**, **9,856 per active session** (383,329 saved − 58,080 overhead across 33 sessions), CPU 16.1 s, storage 24.9 MB — trimtok survives its own audit.
- **Retrieval cost is now measurable.** The `trimtok_retrieve` handler logs `hook=retrieve_out` with the returned char count, so a model pulling an original back shows up in the net instead of being invisible (previously 5 calls in 3,558 events were uncosted).

## [5.11.1] - 2026-12-04

### Performance
- **Codebase map respects a wall-clock cap (`codemap.build_codebase_map(max_ms=)`).** The plugin's `pre_llm_call` map now runs with `max_ms=250` and returns a partial map when it trips, instead of scanning until the output budget filled. Measured on this machine: `~/Workspace` **888 ms -> 251 ms** and a 4,000-file tree **8,072 ms -> 327 ms**, with the same 1,483-char map in both cases — scanning 4,000 files to fill 1,500 chars was waste by construction. A tripped deadline still lists 50 files and scans 25, so the map is never empty. `max_ms=0` (the CLI default) keeps the previous uncapped behaviour.

## [5.11.0] - 2026-12-04

### Added
- **Session-level accounting (`eval/session_accounting.py`):** joins Hermes `state.db` (`session_model_usage` + `messages`) with `usage.jsonl` by session time window, so savings sit next to the bill instead of only next to the payload. Measured on this install: fresh input **50.5%** / cache read **41.2%** / output **8.3%** of quota-equivalent, **1.04 tools/turn**, per-session cache hit P10 **31.2%** / P50 **82.4%** / P90 **95.9%**; trimtok's 1.52M saved chars = **0.038% of the bill** and **1.49% of fresh input on the 22 sessions it actually ran in**.
- **`trimtok gain` reports its own cost:** fixed overhead (MCP schemas + map budget), payback break-even, binary invariants (spill risk vs the host cap, surrogate cleans), and a chars→tokens sensitivity band at 3.0 / 3.5 / 4.0.
- **`host_result_chars` plugin setting:** injects the host's inline cap so HEAD_TAIL folds at the right size instead of a hardcoded 100,000.

### Fixed
- **Lone surrogates no longer reach the host encoder.** `compress_terminal` and `compress_tool_result` pass every return through `utf8_clean` (isascii fast path → encode → one U+FFFD per surrogate). A `surrogateescape`-decoded tool result used to produce a string that raised in `json.dumps(..., ensure_ascii=False).encode("utf-8")`.
- **MCP transport no longer corrupts a retrieved payload.** `_dumps()` falls back to `ensure_ascii=True` when a lone surrogate blocks encoding, so `retrieve` ships `\ud800` escapes rather than the `?` that stdout's `errors="replace"` would have substituted.

### Changed
- **HEAD_TAIL folds at the host cap** (`dedup.host_result_chars()`; precedence `set_host_result_chars()` > `TRIMTOK_HOST_RESULT_CHARS` > host default > 100,000). On a 65k-window host folding now starts at 39,321 chars instead of 100,000: a 40,000-char payload that used to spill to a 1,500-char preview folds to 2,970 chars inline.

## [5.10.0] - 2026-12-02

### Added
- **Auto Page-In (`select_context` CCR hydration):** Upgraded session-scoped FTS5 auto-recall from 80-char hints to prompt-cache-safe **±2-line numbered CCR excerpts** (capped at 380 chars/hit, 800 chars total, max 2 hits) appended only to the trailing user turn while skipping synthetic compaction handoff messages. Measured on real Hermes transcripts: triggers on 27.3% of late queries at avg 5.93 ms and ~420 chars (~105 tokens).
- **Checkpoint anchor salience ranking (`_build_deterministic_checkpoint`):** Replaced first-N truncation with recency + frequency scoring across user, assistant, and tool messages for file paths (including Windows forward-slash paths and `.db`/`.jsonl`/`.log`/`.txt` extensions), `## Key Values`, and a new `## Key Symbols` section. Measured via `eval/engine_bench.py`: checkpoint retention **9.8% -> 13.9%** (`path` 5.7% -> 12.8%, `qty` 9.0% -> 28.0%, `lost` 0.4% -> 0.1%) at ≤ 0.1pp compression cost.
- **Antigravity (`agy-plugin`) PreToolUse enhancements:** Added `read_file` Auto-Skeleton Gate (`agy_pre_read_gate.py`) with 60s repeat-to-override and JSONL telemetry (`gate=ok` / `override_repeat`), persistent cross-turn command delta (`agy_delta/`), native CLI fast-path, sandbox CCR fallback (`%TEMP%/trimtok_ccr`), dynamic version reading from `plugin.json`, and automatic pruning of stale `agy_delta/*.json` (>24h) and `read_gate/*.ts` (>1h) state files.

### Performance & Cleanup
- **Lazy `tiktoken` initialization (`trimtok/signals.py`):** Deferred `cl100k_base` loading until `estimate_bpe_tokens()` is actually called, cutting cold `import trimtok` time by **31.3%** (`564.4 ms -> 387.6 ms`) and `agy_pre_read_gate.py` latency by **~538 ms**.
- **Zero-import `passthrough_small` fast-path (`agy_run_compressed.py`):** Short outputs (`< 2048` chars) skip importing `trimtok` entirely (**514–861 ms -> 0.0 ms** compression overhead) and fixed quote-aware command name parsing.
- **Lean & kind consolidation:** Pruned dead/lossy kinds, unified TOON & `cmd_filter`, removed dead `jiter` fallback and duplicate `fast` optional dependency in `pyproject.toml`, deduplicated `lanes.digest()`, and removed 9 stale `eval/*.json` benchmark snapshots.

### Fixed (context engine — the checkpoint now carries the facts)
- **Measured before/after compaction, first time.** `eval/engine_bench.py` takes anchors a
  later turn needs (paths, long identifiers, quantities, error lines, user request lines),
  compacts a real transcript, and asks where each anchor landed: tail / checkpoint / ref /
  lost. Baseline on 5 sessions: **tail 24.6%, checkpoint 2.3%, ref 72.8%, lost 0.3%** —
  i.e. compaction kept ~1 fact in 40 in view and pushed 73% behind a retrieve the agent
  almost never makes.
- **Checkpoint carries the factual spine.** Paths are now also harvested from tool *content*
  (not just tool-call arguments), quantities get a `## Key Values` section, and every
  section keeps the **most recent** entries instead of the first ones (user requests were
  keeping the 8 oldest turns and dropping the newest).
  After: **checkpoint 2.3% -> 10.2%**, user-request retention in the checkpoint
  **17.5% -> 63.2%** (and its ref-rate 49.1% -> 7.0%), quantities 0.5% -> 9.4%,
  paths 1.2% -> 5.5%, lost unchanged at 0.3%.
  Cost: compression moved 92.9%->92.5%, 91.3%->90.9%, 90.2%->89.6%, 96.8%->96.5%
  (≤0.8pp) for 4.4x more facts kept in view.

### Added
- **`eval/retention_bench.py` — does the fact survive, not the char count.** For real tool
  payloads it picks anchor facts a task could hinge on (mid line, last line, error line,
  a long identifier), compresses through the real entry points at production settings, and
  classifies each anchor `verbatim` (free) / `in_ref` (costs one retrieve turn) / `lost`
  (unrecoverable). Reading on 250 payloads / 502 anchors: **verbatim 99.0%, in_ref 1.0%,
  lost 0.0%**. Two bench bugs were caught by its own tests: a double `#` when resolving
  refs, and a regex too narrow for short aliases like `#c1`.
- **`scripts/noise_report.py` — the honest scoreboard.** Three populations, never mixed:
  noise inventory by class (reasoning share, mechanical redundancy: duplicate/template lines,
  JSON indentation + repeated keys, install noise, ANSI/progress), tool-call behaviour
  (exact repeats, re-calls after a stub/marked/plain result, near-duplicate replies, error
  rate, tiny results), and trimtok's own gates/savings per version. Savings use
  `sum(saved)/sum(before)` only; the `1 - after/before` formula is asserted against in
  `tests/test_noise_report.py` because passthrough rows carry `after=0`.
  Current reading (30 sessions): mechanical noise **8.4%** of tool output vs **18.5%**
  claimed savings, reasoning **58.3%** of all text, stubs re-called **75%** (3/4).

### Fixed (context engine — the largest noise class, measured)
- **Drop past reasoning.** Measured across the live transcript: **reasoning = 22.4M chars,
  40.6% of all active text** (6.6M in the 30 most recent sessions alone), and the engine
  never dropped any of it — every turn re-sent the model's own past chain-of-thought. No
  provider needs it back (DeepSeek-style APIs reject `reasoning_content` on re-send); the
  conclusions live in assistant content and tool results.
  Now `_drop_old_reasoning()` keeps the last 2 assistant turns' reasoning (the live tool
  loop may need its own thinking) and drops the rest.
  Measured on three real transcripts: **2,255,873 -> 98,489 tokens (95.6%, was 94.6%)**,
  residual reasoning 181,632 -> 14,630 chars. Worst session 90.8% -> 93.7%.

### Fixed (context engine — measured on tool-call behaviour, not chars)
- **Per-tool stash policy.** A stashed result the model still needs costs a full re-call.
  Measured across 28 real sessions (11,587 tool calls, 80.7% exact repeats): a first call
  whose result was **stubbed** was repeated later **39.1%** of the time vs **26.5%** when
  the result was plain. By tool: **web_search 100%**, **skill_view 100%**, search_files
  42.9%, read_file 41.7%, terminal 22.3%.
  Now: `web_search`, `web_extract`, `memory_search`, `memory_show`, `memory_list`,
  `skills_list`, `vision_analyze` are never stashed; `skill_view` needs 6x
  `min_stash_chars` and `read_file`/`search_files` 4x before a stub is worth it.
  Measured on four real transcripts: 20 stubs removed (14 vision_analyze, 2 web_search,
  1 skill_view, 1 read_file, 2 more) at **zero compression cost** — 93.8% -> 93.8% and
  91.1% -> 91.1%.

### Fixed (context engine, measured on live Hermes transcripts)
- **CCR TTL 24h -> 168h (7 days).** A `#ref` stub stays in the transcript for weeks, so
  anything older than a day was a promise the store could not keep: measured 30 of
  2,534 refs in active messages still resolved (1.2%). Cost of 7 days: ~106 entries/day
  x ~2KB = ~1.5MB against a 52MB cap. Single source: `ccr.DEFAULT_TTL_HOURS`.
- **Dead refs are tagged, never silently dead.** At compaction the engine checks the refs
  that survive in the tail and rewrites unresolvable ones to `#cXXX(expired)`, so the agent
  does not spend a turn on `trimtok_retrieve` for content that is gone. User content is
  never rewritten; refs created in the live session are skipped (they are known alive).
  Measured: 16 and 38 dead refs tagged on two real 1.5-2.2k-message transcripts, with
  compression unchanged (90.3% / 95.8%).

### Changed (telemetry review, 1,338 production rows)
- **Net-gain floor (`_finalize`, `TRIMTOK_MIN_NET_GAIN=150`):** a fold that saves under
  150 chars now ships the original untouched (`reverted_gate/no_gain`) instead of a
  `[tt:...]` header the reader pays for. 255 of 438 "ok" rows in 4 days saved <150 chars
  for 3,418 chars total — 58% of headers bought 0.7% of the savings.
- **Prose keep floor (`fold_text_structure`):** a doc fold that keeps under 15% of the
  original is refused; runs now keep a 3-line paragraph opening instead of one line.
  Fixes a measured 10,498 -> 404 char read. Data-shaped payloads (jsonl/json) are exempt.
- **Sectioned fold (`fold_sections`, terminal `text`):** when the global fold finds nothing,
  mixed `=== label ===` output folds per section (head 8 / tail 4), keeping fault lines.
  Targets the 47 `no_fold` reverts / 159 KB shipped verbatim in 4 days.
- **TOON legend once per session:** full legend on the first table, compact after.
- **Published corpus number moved down, cause stated:** `eval/` 32-payload reduction
  goes 72.77% -> 72.53% (-2,799 chars) because the net-gain floor refuses those folds.
  That is the trade: 58% of emitted headers bought 0.7% of the savings.

### Added
- **Write-safety guardrail (`trimtok/guard.py`, `pre_tool_call`, `trimtok guard-check`):**
  Detects and blocks writes that would persist `[tt:...]` / `#ref` compression stubs to
  disk across file-edit/skill tools (`write_file`, `patch`, `edit_file`, `skill_manage`),
  and adds `trimtok guard-check <path> --json` for vault/repository audits.
- **Standalone health diagnostics (`trimtok doctor --json`):** Contract 2 JSON health
  report covering SQLite `quick_check`, CCR storage/FTS5 sync, and telemetry gate status;
  also exposed via MCP `trimtok_status(action="doctor")`.

### Fixed & Hardened
- **CCR & SQLite WAL concurrency hardening (`trimtok/ccr.py`):** Explicit WAL retry/busy
  handling on Windows, pinned-chunk protection, TTL eviction, and alias retrieval safety.
- **Instruction-file verbatim policy & deadline parity (`trimtok/policy.py`, `trimtok/mcp_server.py`, `trimtok/ts_skeleton.py`):** Keeps `SKILL.md` / agent rule files byte-exact (`passthrough_policy`), forwards `Deadline(200.0)` consistently through `mcp_server`, and cleans up `_tool_exec` + `exec_lane` / `signals` edge cases.

## [5.9.8] - 2026-11-19

### Fixed
- **Deduplicated Hermes terminal double-hook (`trimtok/__init__.py`, `trimtok/dedup.py`).**
  Hermes fires both `transform_terminal_output` and `transform_tool_result(tool_name="terminal")`
  for the same `tool_call_id` (888 of 909 terminal runs in live telemetry). A bounded LRU
  (`_HANDLED_TERMINAL_CALLS`) now short-circuits the second pass while moving
  `record_hotspots()` into `_on_transform` so causal traceback hotspots stay active.
- **Forwarded cross-turn delta settings into `compress_tool_result("terminal", ...)`**
  (`session_id`, `delta_enabled`, `delta_threshold`, `max_lines`) and stopped incompressible
  terminal envelopes from falling through into generic JSON/volatile minification.
- **Fixed double `##ref` formatting** in `core.py` (`cmd_filter`, `timeout_bounded`) and
  `lanes.py` (`skill_cache`, `skills_list_cache`).
- **Wired `deadline` through `smart_skeletonize_code` and `ts_skeleton.skeletonize_code_full`**
  with periodic checks every 256 AST nodes so large parses honor `guard_ms`.

### Added
- **Wide-line folder (`trimtok/core.py: _fold_wide_lines`):** folds oversized lines (>=500 chars)
  in 5–120 line non-JSON/diff terminal outputs while preserving head/tail, `#ref`, and mid-line
  fault signals. Live replay on 27 `reverted_gate` payloads: 0.0% -> **30.0%** saved (8/27 converted).
- **Terminal `search` lane (`trimtok/core.py`, `trimtok/pruners.py`):** wired `group_search_hits`
  into `_fold_pipeline` for `kind == "search"` and enabled single-file dense grep grouping (>=15 hits).
- **Dedicated `web_search` lane (`trimtok/lanes.py: web_search_fold`):** strips tracking query
  params (`utm_*`, `fbclid`, `gclid`, ...), drops redundant backend metadata on success, and trims
  oversized snippets with `#ref`. Live replay on 8 `web_search` payloads: 4.9% -> **67.2%** saved.
- **512 KB fast-path for `read_file` (`trimtok/dedup.py`):** files > 512 KB skip line-indexing and
  AST parsing, emitting a bounded head+tail `file_large_pointer` backed by CCR (1.6 MB read drops
  from ~2,400 ms to steady-state < 100 ms).
- **Bounded FTS5 indexing (`trimtok/ccr.py: _fts_index_text`):** caps `chunks_fts` plaintext at
  16 KB per chunk (8 KB head + 4 KB mid symbol/fault lines + 4 KB tail, streamed without full
  `splitlines()` allocation) while keeping 100% lossless Zstd originals in `chunks`.
- **ContextEngine stash preview (`trimtok/context_engine.py`):** stashed middle tool results now
  include tool name and an 80-char first-line `Preview:` hint.
- **`trimtok_exec` telemetry (`trimtok/__init__.py`, `trimtok/mcp_server.py`, `trimtok/report.py`):**
  logs `hook="exec"` rows and surfaces `exec: X/Y ok` in `trimtok gain`.

### Verification
- `unittest discover -s tests`: 179/179 passing.
- `eval/eval_real.py` + `eval/audit_honesty.py`: **74.98%** claimed == **74.98%** proven, 0 unproven chars, 0 gate failures.
- `eval/fix_accuracy.py`: **8/8 LOCATE (100%)**, 54.4% tokens saved.
- `eval/decision_eval.py`: **9/9 critical tokens (100%)**, 91.2% mean reduction.

## [5.9.7] - 2026-11-15

### Packaging
- **5.9.6 shipped without its packaging metadata.** The v5.9.6 tag was cut on the
  code fix before the discovery commit landed, so the wheel PyPI received carried
  the old keyword list and no `Project-URL` entries — the package page had no link
  back to the repository. No code changed here: this release exists so the metadata
  reaches PyPI. 16 keywords, four project URLs (Homepage, Repository, Changelog,
  Issues).

## [5.9.6] - 2026-11-15

### Fixed
- **The Drain template lane never fired on structured logs.** `_VALUE_LINE_RE`
  vetoed a line when `=\s*\d+` appeared *anywhere*, so every access-log or
  `key=value` line (`status=200 user=42 dur=12ms`) was excluded from templating.
  That is why 0 of 2,396 telemetry rows ever recorded `intra_template_saved`, while
  the lane is fine when fed a line without an `=` value. The veto now covers only a
  bare assignment (`PORT=8080`) — the config case it was written for — plus the
  existing `port N` shape. Measured through `compress_tool_result` on 149 real CCR
  payloads: 27,430 -> 60,789 chars folded (+122%, 14 -> 20 payloads), and a
  `PORT=8080/9090/7070` set still folds nothing. The terminal path's
  `_template_key` shares the pattern and gets the same fix.

## [5.9.5] - 2026-11-15

### Changed
- **The generic tool lane now names the stage that won.** Its `kind` was empty on
  all 291 rows of that lane, which carried 2.34M chars — 24.3% of every token the
  log has ever seen, the largest single bucket in the system — so the busiest lane
  could only be attributed by summing nine counters by hand. It is now
  `tool_<stage>` (`tool_fold`, `tool_toon`, `tool_minify`, `tool_headtail`,
  `tool_hygiene`, ...) derived from those same counters: no behaviour change, and
  `shape` still falls through to the counters, so no bucket moved.

## [5.9.4] - 2026-11-15

Found by driving the live hooks with real payloads and reading the telemetry
rows they wrote, not by unit tests. Two defects and one label that hid its own
cause.

### Fixed
- **A hotspot range silently disabled the read-file skeleton.** `_handle_read_file_v42`
  passes the traceback hotspot lines it remembers to `smart_skeletonize_code`,
  which preserves verbatim every function a focus line touches. A hotspot set
  spanning the file therefore preserved every body and the skeleton saved
  nothing: a 76 KB / 1,825-line `read_file` shipped 100% verbatim with
  `gate=passthrough_reference reason=below_skeleton_min` and `ms=43.6` (one row
  in the live log, 24% of all tokens ride this lane). The focused skeleton is now
  retried once without focus when it produces no gain. Measured on that exact
  payload: 86,715 -> 19,507 chars (77.5%, was 0%) with a file-wide hotspot set;
  a 10-line hotspot set still keeps its focused functions verbatim (33.2%).
- **The read lane's bail reason hid which of three causes fired.** A read under
  the size threshold, a spent guard budget and a skeleton with nothing to fold
  all reported `below_skeleton_min`, so the 0% above was indistinguishable from
  a normal small-file passthrough. The reasons are now `below_skeleton_min`,
  `skeleton_budget` and `skeleton_no_gain`.
- **Recovered lines were labelled `error line(s)`.** The recovery backstop
  re-appends lines that `_ERROR_RE` matched, and that pattern counts
  `warn(?:ing|ings)?` as a fault, so a window that dropped four `WARN cache: miss`
  lines reported `[tt: 4 error line(s) recovered]` — a false failure signal of
  exactly the kind 5.9.3's polarity fix removed. Now `flagged line(s) recovered`.

### Measured, not changed
- **Raising `guard_ms` does not buy savings here.** A 347 KB read (77.3% saved)
  and a 1.6 MB read (73.0%) both complete under the 200 ms budget because the
  deadline is checked before the skeleton and never after it, so the budget does
  not bound read-lane work at all. The cost is latency, not savings: that 1.6 MB
  read held the hook for 2.4 s. Left as-is deliberately — bounding it needs a
  policy decision (ship verbatim at the deadline vs. spend the time), not a
  silent change.

## [5.9.3] - 2026-11-15

Telemetry attribution note: everything below lands under one version on purpose.
Rows written before this release say 5.9.2 and describe the old behaviour, so an
A/B on `usage.jsonl` can compare `version == "5.9.2"` against `"5.9.3"` instead of
guessing which code path produced a row.

### Fixed
- **The context engine could emit an unresolvable pointer, hide a traceback, and stash
  results too small to repay a retrieval.** `TrimtokContextEngine.compress()` stashed any
  middle tool result over 100 chars, wrote the stub even when `ccr.put` returned `""`, and
  never consulted `is_important`. Since `context.engine` selects this engine wholesale
  (`agent/agent_init._select_context_engine`), all three would have hit every session at
  once. Now: `min_stash_chars` (default 2,048, matching the rest of the pipeline),
  fault-bearing results stay verbatim, a failed store write leaves the original in place,
  and `compression_count` only increments when something was actually stashed.
- **A green test run was announced as "STILL FAILING".** `signals._ERROR_RE` matched the
  fault word anywhere outside `[A-Za-z0-9_]`, so a *test name* that mentions one
  (`PASS log-keeps-error`, `test_..._allows_honest_failure ... ok`) was classified as a
  fault. The delta lane then printed `--- STILL FAILING / ACTIVE ERRORS (12) ---` over 12
  passing lines and the agent reported failures that never happened, re-running green
  tests. `_compute_fault` now rejects a line whose own verdict is a pass (`^PASS`,
  `^ok`, `... ok`) unless the same line also carries a hard failure token. Real payload
  measured: `!#12` -> `!#9`, and the 9 that remain are a genuine traceback.
- **A repeated identical output never reached the delta lane.** `compress_terminal`
  consulted the dead-range cache *before* `delta_engine.try_delta`, so a payload that had
  reverted once shipped in full again on every repeat -- the exact case a delta describes
  best ("nothing changed"). The lookup is now deferred until after the delta attempt
  (policy/secrets still run first). Replaying the 21 distinct `reverted_gate` terminal
  payloads from real telemetry: run 1 stays 4.9%, run 2 goes to **64.8%**, with 20 of 21
  now emitting a delta.

### Added
- **Verbose test-runner folding (`pruners.prune_test_runner`).** `unittest -v` /
  `pytest -v` emit one `... ok` line per test, which `_fold_repeats` and `_fold_templates`
  cannot touch because every test name differs. Runs of >= 8 passing lines now collapse to
  `[tt:tests N passed folded]` while every `FAIL`/`ERROR`/traceback/summary line is kept
  verbatim. Real payload: 5,221 -> 3,322 chars (36.4%) where the previous gate reverted
  with `no_fold`.
- **`skills_list` session cache-hit.** An identical `skills_list` in the same session now
  collapses to a one-line pointer (real payload: 22,786 -> 126 chars, 99.4%); it was
  previously re-sent up to 10 times per session (~128k est. tokens of repeat traffic).
- **`search_files` common-prefix folding.** `{"files": [...]}` with a shared directory
  prefix >= 12 chars is emitted once as `"@prefix"` with relative entries. Paths are
  bucketed by root signature first, because `os.path.commonpath` returns `""` for a list
  mixing `C:/...` and `/c/...`. Real payload: 3,624 -> 1,757 chars (51.5%, was ~1.6%).
- **`session_search` folding.** Long `bookend_start`/`bookend_end`/`messages[].content`
  (>= 800 chars) keep their head and tail around a `[tt:folded N chars #ref]` marker, and
  oversized `tool_calls` collapse to their tool names + ref. `session_id`, `title`,
  `link`, `snippet`, `matched_role` stay verbatim. Real payload: 48,653 -> 15,509 chars
  (68.1%, was ~1.3%).
- **Web intake for JSON web tools.** `web_extract`/`browser_exec` JSON payloads now shave
  each `results[].content` with the web/doc lane instead of falling through to
  `fold_envelope_text` -> `compress_terminal(..., max_lines=60)`, which cut an article in
  half and stamped a terminal header on it. Real payload: 12,291 -> 4,264 chars (65.3%)
  with no fake markers and a resolvable ref.

### Changed
- `fold_text_structure` tracks fenced code blocks, so a command or snippet inside a
  fence is never folded as prose; it also takes `allow_read_file_hint` so web payloads
  do not advertise `read_file(offset=...)` for a URL.
- `shave_tiered` takes the caller's CCR `ref` instead of hashing the inner slice, so a
  folded `skill_view`/`web_extract` body no longer emits a ref that resolves to nothing.
- `json_envelope.fold_envelope_array` omits the target path from `@envelope:{...}` with
  `_omit_path`; the old `(key,) != path` test only worked for top-level keys and re-emitted
  the whole nested array (e.g. `data.web`) next to its own TOON table.
- Cold `read_file` skeletonization keeps helpers up to 15 lines for the 4KB-12KB band
  again: `policy.fold_min_lines(level)` was overwriting the band guard, and
  `skeletonize_code_full` was called without `min_body_lines` (so non-Python files used 8).
  Measured on two real files in that band (`audit_usage.py` 7,478 B, `policy.py` 7,766 B):
  the previous code folded 4 helpers of <=15 lines (`load`, `source_literals`, `table`,
  `level_for_pressure`), the current code folds none. Corpus reduction moves
  75.01% -> 74.79% by design. Those `read_file(offset=...)` markers were the follow-up step
  for 73 of the 77 `read_file(offset=...)` calls that trailed a fold in real telemetry
  (correlation from the usage log, not a production A/B -- the re-read count itself is not
  measured yet).

### Tests
- `tests/test_context_engine.py`: converted from four bare `def test_*` functions (which
  `unittest discover` never collected, so the module had no coverage in the gate) to 10
  `TestCase` cases, and redirected `TRIMTOK_DATA_DIR` before importing trimtok -- the old
  module would have written stashing fixtures into the real `~/.trimtok` store. New cases
  pin the small-result floor, fault preservation, the dead-pointer guard, the
  already-stashed no-op, and that `compression_count` only moves when a stash happens.
- `tests/test_smart_compression.py`: 11 cases pinning the mid-band helper guard, fenced
  code retention, web intake, envelope path omission, the two session caches, prefix
  folding with mixed Windows/MSYS roots, test-runner folding, pass-verdict polarity, a
  green-run delta reporting `!#0`, and a new failure surfacing in the delta's ADDED section.

### Refactor
- **`trimtok/__init__.py` 1,438 -> 1,234 lines.** The four telemetry summaries
  (`_iter_usage_rows`, `_discover_summary`, `_gain_summary`, `_usage_summary`, 222 lines)
  moved to `trimtok/report.py` as functions of an explicit `path` + `lock`. The plugin keeps
  four one-line wrappers that pass `_usage_path()`, which is what preserves the
  `patch.object(trimtok, "_usage_path", ...)` redirection the telemetry tests rely on -- a
  module-global lookup inside `report` would have silently ignored those patches. Verified
  by running `usage`, `discover`, `gain` and `status` against the real `~/.trimtok` snapshot
  from a HEAD worktree and the refactored tree: 80 lines of output, byte-identical.
- **`dedup.compress_tool_result` 550 -> 327 lines.** The five JSON lanes (web intake,
  `skill_view` cache, `skills_list` cache, `search_files` prefix, `session_search` fold)
  moved to `trimtok/lanes.py` as pure `-> (text, stats) | None` steps. The orchestrator is
  now an ordered list of decisions; each lane is testable on its own and imports nothing
  from `dedup` at module scope (the two session caches take the seen-state lock lazily, so
  no import cycle). `tok_pair` moved to `signals.py` (it is a token helper) and `dedup`
  aliases it, which is what lets `lanes` stay cycle-free.
- **`core.compress_terminal` 402 -> 306 lines.** `_command_lanes` (success collapse +
  command filters), `_tier0_small` (512..min_chars tier) and `_fold_pipeline`
  (prune -> fold -> window -> fault-fold) are now named stages, so the entry point reads
  as policy -> delta -> cache -> pipeline -> assemble.
- **`dedup.py` 2,059 -> 1,822 lines** total. No behaviour change: the 32-payload corpus
  reports the same 849,230 saved chars / 286,211 after chars, payload by payload, and the
  real-payload replay is unchanged (`web_extract` 65.3%, `search_files` 51.5%,
  `session_search` 68.1%, `skills_list` repeat 99.4%).

## [5.9.2] - 2026-11-14

### Fixed
- **A secret in the tail of a large payload skipped the verbatim gate.**
  `policy.looks_secret()` only inspected `text[:4096]`, so a credential at the end
  of an env dump, a long config or a stack trace never set `verbatim`, and the
  payload was compressed and written into the CCR vault -- the exact false
  negative the module comment warns about. The scan now covers head and tail
  (<=8192 chars, one extra regex pass over a bounded window). Verified on the real
  API: a 13,138-char payload with a token at the end returns
  `gate=passthrough_policy reason=secret_value` unchanged, while the same payload
  without the token still compresses 13,090 -> 340 chars.
- **A contended CCR write could stall the hook for 33 seconds.**
  `put()` waited the full 10s `busy_timeout` and then retried the whole
  transaction twice more. Production telemetry (481 transforms) showed p50 0.39ms
  but two passthrough events at 5042ms and 931ms on ~2.5KB payloads that
  compressed to nothing, because the cooperative 200ms `Deadline` cannot
  interrupt a blocking `sqlite3` call. Schema setup keeps the 10s budget; steady
  state drops to 250ms (~10x the 26ms a 1MB put costs), and a lock error that
  already burned the budget returns `""` instead of retrying. A fast `BUSY` still
  retries, so `test_ccr_retries_transient_sqlite_lock_and_succeeds` keeps its
  behaviour. Measured: contended put 33,121ms -> 353ms, uncontended 1.9ms, 1MB
  26ms. A 6-process x 40-call soak peaks at 167ms with 0 calls over the guard; the
  same soak with another process holding the write lock for 3s drops calls over 1s
  from 6 to 1 (max 1413ms -> 1003ms). A residual ~350ms per contended store
  attempt remains by design: SQLite's busy handler rounds 250ms up to ~353ms, and
  one compression can store more than once.
- **Usage telemetry reported savings that were never delivered.**
  `_on_tool_result` logged before `_finalize`, so a failed CCR store recorded
  `gate=ok` with `saved_chars` while the caller got the original text back. Rows
  now report delivered sizes: non-ok gates report `saved=0`, and a store failure
  is reported as `passthrough_storage_failure` instead of a phantom saving. Write
  failures are logged rather than swallowed.
- **`trimtok install --remove` did not restore a Codex config.**
  Dropping the `[mcp_servers.<name>]` block left the blank separator line behind,
  so add/remove was not a round trip.

### Tests
- `mcp_install`, which rewrites real editor configs (`~/.claude.json`,
  `~/.codex/config.toml`, `opencode.json`), had no tests: 11 now pin "refuse to
  edit a file we cannot parse" and "never drop a key we do not own".
- `compress_agent_payload`, the documented dict-shaped entry point, has no callers
  inside the package; 6 tests now cover the str, dict, non-str and exception
  paths.
- `test_core`'s rotated-audit-log check asserted `"transforms logged"` and
  `"chars saved"` -- substrings that pass even when the numbers are wrong. Audit
  entries grew by `ts`+`version` (~131B), overflowing the test's artificial 120B
  cap so every row became an `audit_entry_oversize` stub. The cap is now 400B and
  the assertion is pinned to `4 transforms logged, ~34 chars saved`.

### Docs
- README: the 4/5 -> 5/5 fidelity delta is marked `n=5, indicative only` instead
  of "+20.0% accuracy gain".
- `toon_codec` docstring said `<=24 fields` while `MAX_FIELDS` is 128, and the
  `MAX_FIELDS` comment cited a `_try_merged_toon`/`all_keys` cap that no longer
  exists.

## [5.9.1] - 2026-11-09

### Added
- **Native Hermes Context Engine (`trimtok/context_engine.py`).** Implements the
  `agent.context_engine.ContextEngine` contract for Hermes Agent. Replaces lossy
  semantic LLM summarization with zero-loss content-addressed stashing into
  SQLite WAL + Zstandard CCR. Head goals (`protect_first_n: 3`) and recent tail
  turns (`protect_last_n: 20`) remain verbatim; oversized middle tool results are
  compacted into 1-line `#ref` pointers retrievable on demand via `trimtok_retrieve`.
  Registered automatically via `ctx.register_context_engine()`.

## [5.9.0] - 2026-11-09


### Added
- **JSON envelope folding (`trimtok/json_envelope.py`).** Tool results usually
  arrive wrapped -- `{"output": "<30k of terminal text>"}`,
  `{"items": [{...}]}` -- and `minify_json` could only strip whitespace, so
  those payloads sat at 4.5% savings while the inner shape is one trimtok
  already folds well. The wrapper is now unwrapped, the payload compressed with
  the matching pipeline, and the envelope re-emitted with its sibling keys
  unchanged (`json_envelope` / `file_envelope` kinds). Replaying the 306
  object-root payloads in the live CCR store: 1,449,575 -> 1,017,512 chars
  (29.8% saved) against a 5.8% baseline, 347,897 chars (~87k tokens) recovered
  on that sample. Round-trip is verified before the candidate is accepted, and
  every failure mode returns the original text.
- **`reverted_gate` now records why.** The terminal revert path returned no
  `reason`, so 89 of 105 real reverts were unexplained. It now reports
  `no_fold` (nothing was removable) vs `header_cost` (the head ate the gain),
  plus `omitted_lines`, `gross_saved`, and the CCR `digest` of the discarded
  payload so it can be replayed instead of only counted.

### Tests
- `test_dedup_checks_pass` / `test_core_checks_pass` could fail intermittently:
  both assert a module-level `check.failed` counter that any later import or
  shared-store pollution could perturb. They now assert a snapshot taken right
  after their own sequence (`_IMPORT_FAILURES`), and the dedup sequence resets
  turn state first, because every test module sharing `TRIMTOK_DATA_DIR` means
  the first importer's store is everyone's store. Verified with a negative
  control: inverting one module-level check still fails the pytest test.

## [5.8.4] - 2026-11-08

### Added
- **`pointer_large` tier (`trimtok/core.py: _blob_stub`).** 36 of 87 real
  `reverted_gate` events (504,815 chars in 4 days of telemetry) were giant
  single-line payloads -- `gh api .../contents/...` base64 blobs, `cat` of a
  binary, `python -c` dumps. Nine of ten have no newline at all, so nothing
  folds, head/tail line sampling has no lines to sample, and the payload shipped
  raw. A payload with <=4 lines, a line of >=2,000 chars and >=8,192 chars total
  now ships as a ~680-char stub (first/last 300 chars + `#ref`) that
  `trimtok_retrieve` restores byte-identically. Real payload: 54,897 -> 680
  chars (98.8%), retrieve verified identical. Multi-line content (skills, test
  output, READMEs) is excluded by the line-shape test, so corpus reduction is
  unchanged at 76.07% -- the gain is real traffic only (~0.95M tokens/month).

### Docs
- README corrected against measurements instead of memory: corpus headline
  73.2% -> **76.07%**, honesty row 73.19% -> 76.07%, test count 168 -> 198,
  fix-accuracy 53.8% -> 54.0%. Removed the unfalsifiable "~9,000 ms proxy"
  number. Documents the two new lanes (3b fault-signature folding,
  7b `pointer_large`), announces tree-sitter as opt-in (`trimtok[multilang]`,
  now declared in pyproject) instead of implying it ships by default, and warns
  that PyPI can lag the repository.

## [5.8.3] - 2026-11-08

### Fixed
- **`_TS_PREFIX_RE` swallowed every timestamped line without a `]`.** The tail
  `[^\]]*` was unbounded, so `2026-10-25 22:02:43,678 WARNING ... fork` normalised
  to `""`. `_fault_sig()` and `_template_key()` both return `""` for a short key,
  so neither fold could group those lines -- the majority of every log payload.
  The regex now matches only real timestamp tails (`.ms`, `,ms`, `Z`, `+07:00`).
  Corpus: 74.83% -> **76.07%** (-14,169 chars). A/B on the three log payloads
  shows the count of distinct important messages kept in the output is unchanged
  (+0 across all three): only duplicate copies were removed.

## [5.8.2] - 2026-11-08

### Added
- **Fault-signature folding (`trimtok/core.py: _fold_fault_sigs`, `_fault_sig`).**
  `_fold_templates` never folds an important line, so a log that is one traceback
  looped N times kept all N copies: 80% of a 163KB error log is fault lines.
  Repeated faults that differ only by timestamp/session id now fold to their first
  and last occurrence plus a `[template ×N]` count. Digits stay in the signature on
  purpose -- stripping them merged `attempt 2/3` with `attempt 3/3` and separate
  traceback frames, which is the detail the log is read for.

### Changed
- The fold runs **after** the line window, not before. Before it, folding hid lines
  the window would have dropped for free and its markers consumed budget slots
  (163KB log measured 49K -> 58K). After it, only duplicates the sampler chose to
  ship are removed. Corpus: 73.76% -> 74.83% reduction (-12,137 chars), 0 gate
  failures, `audit_honesty` CLAIMED == PROVEN, timing within noise.

## [5.8.1] - 2026-11-08

### Added
- **Cross-Lane Causal Hotspots (`trimtok/signals.py`, `trimtok/dedup.py`, `trimtok/pruners.py`, `trimtok/ts_skeleton.py`).**
  Eliminates the multi-turn retrieval penalty when debugging terminal test/command failures.
  When a terminal execution fails with an error traceback or non-zero exit code, `extract_traceback_hotspots`
  captures `(file_path, line_no)` coordinates into a lightweight session-scoped ring buffer (`_seen(session_id)["hotspots"]`).
  During the subsequent `read_file` call on that file, `_handle_read_file_v42` passes matching `focus_lines`
  to the AST code skeletonizers (`smart_skeletonize_code` and `ts_skeleton.py`), keeping the failing function
  100% verbatim with real line numbers while continuing to fold unrelated functions elsewhere in the file.

## [5.8.0] - 2026-11-08

### Added
- **Delta chain compaction guard.** A `[tt:delta]` chain is only readable while
  the base snapshot it is compared against is still in the agent's context, and
  host-side context compaction can drop that base without telling trimtok.
  `delta_engine.py` now forces one full (base) output after
  `TRIMTOK_DELTA_MAX_TURNS` (default 3, `0` disables) consecutive deltas per
  command family, re-anchoring the chain and ending the desync window.
  Counters are strictly isolated per `(session_id, command)` so interleaving
  unrelated commands does not defeat the compaction guard. A run whose output
  diverges past the similarity threshold (full output delivered) also resets the
  counter, because that full output is the new base.

### Fixed
- **CCR SQLite WAL transient write lock retry.** Diagnosed during Colab Red-Team
  hardening audit: concurrent subagents or rapid-fire parallel writes triggering
  transient `sqlite3.OperationalError: database is locked` on `BEGIN IMMEDIATE`
  previously aborted write transactions immediately and fell open without emitting
  a CCR `#ref`. Implemented bounded exponential backoff retry (up to 3 attempts,
  15ms/30ms) before failing open, eliminating transient lock dropouts.
- **Screaming snake-case error prefixes in `_ERROR_RE`.** Diagnosed during Colab
  Needle-In-A-Haystack (NIAH) testing: log lines starting with `CRITICAL_ALERT_EVENT:`,
  `FATAL_CRITICAL:`, or `ERROR_CODE:` were rejected by the trailing negative lookahead
  `(?![A-Za-z0-9_])`. Extended pattern to explicitly recognize diagnostic/log event
  identifiers ending with a colon or enclosed in brackets without creating false
  positives on benign code variables.

## [5.7.1] - 2026-11-06

### Fixed
- Register `trimtok_exec` tool in `plugin.yaml` and `trimtok/__init__.py` so Hermes agent
  can call it natively alongside `trimtok_retrieve`.

## [5.7.0] - 2026-11-06

### Added
- **`trimtok_exec` / `trimtok exec`: compute over a `#ref` without loading it
  into context.** A ref only supported retrieve(), which puts the whole text
  back into the prompt — the wrong shape for "how many rows", "which shape
  dominates", "does X appear". The payload path arrives in `$TRIMTOK_PAYLOAD`
  and only stdout returns. Measured in the competitor lab, the same 627 KB JSON
  question cost 224,523 bytes as a compressed TOON table and **155 bytes** as a
  script result.
  Python only: trimtok is a Python package, so the interpreter is guaranteed
  present and a shell lane would need two env-var syntaxes for no capability
  Python lacks. Hard 10 s timeout, 4 KB output cap, never raises.

## [5.6.2] - 2026-11-06

### Fixed
- **A 644 KB single-line JSON cost 465 ms of regex scanning for nothing.**
  `_fold_intra_templates` splits on newlines, so a one-line JSON document is a
  single "line"; `is_important()` then ran 30+ regexes over the whole blob even
  though one line can never join a >=3 template group. Lines over 4 KB now skip
  the scan. `compress_tool_result` on a 645 KB telemetry array: **956 ms -> 299 ms**
  (3.2x), same output, same 64.2%.

## [5.6.1] - 2026-11-06

### Changed
- **`trimtok map` now names files, not directories.** A directory-only line
  (`trimtok/: default_dir, compress_agent_payload, ...`) could not tell the
  reader which file defines a symbol, so every lookup cost an extra search
  turn. Measured against Aider's repo map on this repo: Aider emitted 9 file
  headers and 54 symbol lines at 1,024 tokens; trimtok emitted 0 file headers.
  Now one line per file, ranked by the existing `--focus` score, 34 files in
  1,999 chars.

### Fixed
- **The diff lane dropped changed lines.** `_budget_for("git diff", "diff")`
  returns a 200-line window, and `_window` sampled the middle of any larger
  diff: a real 31 KB patch shipped 198 of 453 changed lines while reporting
  `gate=ok`. Every `+`/`-`/`@@` line is now forced and the window widens to fit
  them, so only context is dropped. Measured on the same patch: 0% saved
  before (policy blocked the lane), **18.8% saved with 453/453 changed lines
  kept** after.
- **`policy.classify` blocked every terminal diff.** `patch_payload` fired on
  any text matching a diff header, including `git diff` output, which is a
  report rather than an edit instruction. It now requires a tool name, so tool
  payloads stay byte-exact and terminal diffs reach the (now safe) diff lane.

## [5.6.0] - 2026-11-06

### Added
- **Terminal results inside a JSON envelope are compressed again:** the host
  delivers terminal output as `{"output": "...", "exit_code": N, ...}`, and the
  whole envelope was classified as JSON — a minifier over one long line — so the
  terminal lane never saw the text. That bucket was 37.7% of all measured tool
  traffic at 0.5% saved. The envelope is now unwrapped, the inner text goes
  through `compress_terminal`, and the envelope is repacked as valid JSON with
  `exit_code`/`error` intact. On six real captured payloads the lane now saves
  84.3% (625,849 → 98,027 chars) instead of ~0.5%, and the emitted `#ref`
  resolves to the exact original envelope.

### Removed
- **`trimtok/compaction.py`:** `stash_old_tool_results` had no production
  caller (only its own test), so it was deleted rather than maintained.

### Fixed
- **`trimtok purge --older-than -1` wiped the store:** a negative bound fell
  through to the bare-purge branch, so a typo in a retention command deleted
  every cached original. Negative bounds are now rejected with exit 2.
- **A nonzero exit code could still become `[tt:success]`:** the success-collapse
  lane had an `exit_code` guard that no public entry point ever reached. The
  hook's `returncode`, the `wrap` child status, and the exit code inside the
  terminal envelope are now threaded through to it.
- **MCP could emit a `#ref` that resolves to nothing:** when the CCR write
  failed, `trimtok_compress_terminal` / `trimtok_compress_tool` still shipped a
  marker. They now fall back to the original text, matching the CLI.
- **The MCP file path bypassed policy and the lockfile lane:**
  `trimtok_compress_tool(file_path=...)` never passed the source path, so
  `security/*.yaml` was compressed (it must stay byte-exact) and a 74 KB
  `package-lock.json` compressed to 620 bytes only after the fix.
- **Retrieval failures reported success:** `trimtok retrieve '#nope'` exited 0
  and MCP returned `isError: false`. Both now report the failure.
- **MCP traffic was invisible to the savings reports:** MCP events logged
  `before_chars`/`saved_chars` while every summary aggregates `before`/`saved`,
  so `usage`, `gain` and `discover` showed zero for MCP. MCP rows now use the
  canonical schema with `surface: "mcp"`.

## [5.5.5] - 2026-11-06

CCR store invariants. Five defects, each reproduced against a throwaway store
before the fix.

### Fixed
- **The TTL sweep reissued dead aliases:** it deleted expired rows from SQLite
  but left them in the RAM LRU, so `put()` kept returning an alias whose row no
  longer existed and the marker resolved to nothing after a restart.
- **`put()` could raise `KeyError` on content it already held:** `unpin()` drops
  the RAM entry but keeps the sha→alias map, and the fast path called
  `move_to_end` on the missing key. The facade swallowed it, so the payload
  silently got no reference. The fast path now requires both maps to agree.
- **The file backend deleted the cache on a read:** `ttl_hours=0` means "no
  expiry" in the SQLite tier, but the legacy file tier computed
  `cutoff = now - 0` and unlinked the file during `get()`, `stats()` and
  `evict()`. All three now skip expiry when `ttl_hours <= 0`.
- **`stats()` and `evict_to_size()` counted characters, not bytes:**
  `LENGTH(content)` returns characters for the TEXT rows used by small
  payloads, so a non-ASCII store reported 140 bytes for 420 real ones and the
  size cap could not be enforced. Both now use `LENGTH(CAST(content AS BLOB))`.

### Removed
- **`trimtok purge --ttl-hours`:** it persisted a value into the store's meta
  table that no read path ever consulted, so it printed success and changed
  nothing. The retention window is configured by `ccr_ttl_hours`.

## [5.5.4] - 2026-11-06

### Fixed
- **The auto-map hook described the wrong directory:** `_pre_llm_call` mapped
  `Path.cwd()`, which inside a host application is that application's own home,
  so every session was handed a 1.5 KB map of its uv cache. The hook now walks
  up to the nearest project marker (`.git`, `pyproject.toml`, `package.json`,
  `go.mod`, …) and injects nothing when there is none. `SKIP_DIRS` also learned
  `site-packages`, `.cache`, `archive-v0`, `bower_components` and `.tox`.

## [5.5.3] - 2026-11-06

Bug-hunt pass. Eight defects, each reproduced before it was fixed and pinned by
a test that fails if the fix is reverted.

### Fixed
- **`minify_lossless` could delete the rest of a file:** a line merely
  *containing* `/*` (a string literal like `COMMENT_START = "/*"`) opened a
  block comment that never closed, and once a later line matched a copyright
  trigger every remaining line was dropped. Only a line that starts a comment
  may open one now, and an unclosed opener is abandoned as soon as the text
  stops looking like comment body.
- **Failed installs were reported as successes:** `collapse_success_output`
  guarded on five literal substrings, so yarn's `error ...` and pnpm's
  `ERR_PNPM_...` slipped through and a failed install collapsed into
  `[tt:success ...]`. The guard now asks `is_important()` per line.
- **Error polarity missed common phrasings:** `cannot stat`, `no such file`,
  `ERR_*`, and request-log 5xx lines (`GET /x 500`) were not treated as faults,
  so the error rails could fold them away without announcing it.
- **`kv_lock` lost values on the second pass:** the date pattern matched across
  a newline, and the appendix parser read one line per value. Month/day
  separators are now `[ \t]+`, and a continuation line is folded back into its
  value.
- **`trimtok wrap` corrupted argument boundaries:** argv was joined into a
  string and re-split with `shlex`, so `pytest -k "not slow"` became four
  arguments and silently selected different tests. Rewriting now works on the
  argv list (`rewrite_argv`).
- **Delta snapshots merged unrelated commands:** `-s`/`-v` were stripped as
  cosmetic, so `git status -s` shared a baseline with `git status` and
  reformatted lines were reported as resolved failures. Only flags that leave
  the output content alone are normalised now.
- **The sentinel guard fired on anything quoting a marker:** an unanchored
  search over the first 2 KB meant any file mentioning `[tt:...]` bypassed
  compression forever. The marker must now be on the first line.
- **Web intake advertised a ref that was never stored:** the prose folder was
  given a literal `#doc`, which resolves to nothing. It now carries the
  payload digest, which the caller rewrites into the real alias.

### Changed
- `decision_recoverable_rate` is `(equivalent + recoverable_only) / total`; it
  was inverted, so a compressor that destroyed every decision scored 100%.

## [5.5.2] - 2026-11-06

### Fixed
- **Backfill could stall the store open:** the one-time index backfill ran each
  insert in autocommit, so a store held by another process re-waited the busy
  timeout per row (minutes for a few hundred chunks). It now runs in a single
  transaction, records `fts_synced` in `meta`, and skips entirely once done.

## [5.5.1] - 2026-11-06

Correctness pass over 5.5.0. The search feature shipped unreachable, blind to
existing payloads and to non-Latin scripts, and the quality gate could go green
on total context loss. All four are fixed and covered by tests that fail if the
fix is reverted.

### Fixed
- **MCP search was uncallable:** `RETRIEVE_SCHEMA` required `hash`, so a
  schema-valid client could never send `query` alone. The schema now accepts
  either (`anyOf`) and the handler branches on a resolved ref instead of the
  raw argument.
- **Existing payloads were invisible to search:** `chunks_fts` was created empty
  and never populated for stores written before 5.5.0. The store now backfills
  every missing alias once per database, in a single transaction, tracked by a
  `fts_synced` meta flag.
- **Non-Latin queries silently returned nothing:** the sanitizer kept only
  `[A-Za-z0-9_\u0E00-\u0E7F]`, dropping CJK, Cyrillic, Greek and accented
  Latin. Tokens are now split on whitespace and quoted, letting FTS5's
  unicode61 tokenizer handle any script.
- **Search offered expired refs:** hits now join `chunks` and respect TTL and
  pinning, so `search()` never returns an alias that `get()` would refuse.
- **The FTS index was unaccounted disk:** `stats()` reported payload bytes only
  while the index kept a plaintext copy. `stats()["bytes"]` is now the real
  footprint (with `payload_bytes` / `fts_bytes` breakdown) and `evict_to_size()`
  enforces the cap against the same number.
- **`--focus` typo degraded the map silently:** a missing focus file now falls
  back to the unfocused ordering, the CLI warns, and the focus file keeps a
  wider symbol slice instead of collapsing to one symbol per file.
- **Go import parsing matched string literals:** only real `import` statements
  and import blocks are read now.

### Changed
- **Decision-equivalence gate is strict:** a scenario counts as preserved only
  when the action is still visible in the emitted text; ref-only recovery is
  reported separately as `recoverable_only`. A run where any scenario was not
  compressed is marked invalid instead of green, `--json` propagates the exit
  code, and the suite writes to a temporary store instead of `~/.trimtok`.
- `pytest` is declared as the `dev` extra, so the documented runner installs.
- Hot-path FTS write no longer issues a redundant full-index delete.

## [5.5.0] - 2026-11-06

Context Intelligence Engine: SQLite FTS5 search across captured payloads,
task-aware dependency codebase mapping, and a decision-equivalence quality
contract.

### Added
- **SQLite FTS5 search in CCR (`trimtok/ccr.py`, `trimtok search`):** embedded FTS5 virtual table (`chunks_fts`) inside the existing `FastCCRStore` WAL database, giving BM25 keyword search across captured terminal and tool outputs in single-digit milliseconds. The index keeps a plaintext copy for snippet generation, so it is counted in `stats()` and in the `ccr_max_bytes` ceiling.
- **MCP `trimtok_retrieve` search capability:** `trimtok_retrieve` accepts an optional `query` parameter to discover relevant stored payloads without an exact hash upfront.
- **Task-aware dependency code mapping (`trimtok/codemap.py`, `trimtok map --focus <path>`):** `--focus <file_path>` parses the target file's imports (Python, JS/TS, Go, Rust) and ranks its dependencies above unrelated modules inside the character budget, in < 50 ms.
- **Decision-equivalence quality contract suite (`eval/decision_eval.py`):** measures whether compression keeps the action and the critical identifiers an agent needs, instead of counting bytes only.

## [5.4.1] - 2026-11-05

Zero-disk-footprint ecosystem shield: Bounded MCP schema proxy, ultra-light codebase mapping, KV-cache prompt stabilizer, and multi-header framing.

### Added
- **KV-Cache Alignment & Prompt Stabilization (`trimtok/kv_lock.py`, `trimtok kv-lock`):** locks system prompt prefixes across sessions by replacing dynamic tokens (dates, times, UUIDs, JWTs) outside of code blocks with stable placeholders and relocating their values to a delimited appendix (`<!-- kv-lock: dynamic context -->`) at the tail. Guarantees identical prefix SHA-256 hashes, unlocking up to 90% prompt-caching cost reductions on Anthropic/Gemini/DeepSeek APIs.
- **Bounded MCP proxy KV-lock (`--kv-lock`):** `trimtok mcp-proxy --kv-lock` automatically stabilizes downstream server instructions during the `initialize` handshake.
- **Ultra-light codebase mapper (`trimtok/codemap.py`, `trimtok map`):** scans repository via `git ls-files` + regex, outputting a 1-line-per-directory summary of top-level functions and classes constrained by a strict character budget (default 2,000 chars, ~38ms execution). Prioritizes core/utils/shared modules so agents comprehend existing code immediately without blind exploratory searches.
- **Hermes auto-map hook:** `pre_llm_call` hook automatically injects the codebase map once per session/workspace directly into Hermes conversation context in-memory with zero disk footprint.
- **Bounded stdio MCP proxy (`trimtok/mcp_proxy.py`, `trimtok mcp-proxy`):** intercepts JSON-RPC 2.0 stdio communication between any coding agent harness and downstream MCP servers. Prunes unused tool schemas from `tools/list` responses using `--allow` or `--deny`, eliminating thousands of wasted system prompt tokens per turn. Supports Content-Length framing, newline framing, UTF-8 BOM stripping, and fail-open passthrough.
- **Native MCP handshake instructions:** `trimtok/mcp_server.py` emits `SERVER_INSTRUCTIONS` inside `InitializeResult.instructions` so connected agents receive lossless CCR retrieval instructions in memory without mutating repo config files.

### Fixed
- **Multi-header LSP framing:** `trimtok/mcp_proxy.py` properly parses multi-line header blocks (e.g. `Content-Type`) and uses `_read_exact` to prevent partial socket read corruption.
- **KV-Lock appendix preservation:** `trimtok/kv_lock.py` merges pre-existing appendix values and preserves trailing text on prompt updates without data loss.

## [5.3.5] - 2026-11-04

Five capabilities, each with a test that can fail.

### Added
- **Content policy (`trimtok/policy.py`):** decides what may be compressed at
  all. Secrets (`.env`, `*.pem`, `*.key`, `.npmrc`, inline AWS/GitHub/OpenAI/
  Slack/JWT/PEM shapes), security-policy data files (`config/auth/*.yaml`,
  `security/*.rego`, `policies/*.json`) and edit payloads (`patch` tool, any
  unified diff) now stay byte-exact and return `gate=passthrough_policy` with a
  named reason. Security *source* code still compresses — the AST lane keeps
  every signature and leaves a ref, so `auth.py` does not become unreadable.
- **Adaptive compression:** `context_pressure` (0..1, from the hook or config)
  maps to `light` (<0.35) / `normal` / `aggressive` (>0.75). It scales the
  terminal line budget (×1.6 / ×1.0 / ×0.55) and the AST fold threshold
  (20 / 8 / 4 body lines). Measured on 400 unique log lines: 195 / 123 / 69
  lines kept. `adaptive_enabled: false` pins it to normal.
- **Model-aware TOON:** `toon_mode: auto|always|never` plus `model_family`.
  `auto` emits TOON for families with a track record on columnar text and falls
  back to minified JSON otherwise. Unknown family keeps TOON so nothing
  regresses silently. The JSON file lane now honours `toon_enabled` — it
  previously emitted TOON even when the caller had turned it off.
- **Explicit CCR retention:** `trimtok purge --older-than H --max-mb M
  --ttl-hours H`. Age purge first, then evict oldest until the store fits the
  byte ceiling; TTL persists in the store's `meta` table. `--max-mb` alone no
  longer wipes the store before measuring it.
- **Fix-accuracy benchmark (`eval/fix_accuracy.py`):** injects a known
  regression into a real module, compresses it, and asks whether the bug is
  still fixable. `LOCATE` (default, no LLM) checks the buggy line, its
  signature, its line number and neighbour context are visible or ref-reachable.
  `--llm` takes the model's corrected line, patches the module, imports it and
  runs a behavioural predicate — PASS means the code works, not that the text
  looks right. Current: 8/8 locate, 53.8% tokens saved.

### Verification
- 94/94 unit tests, including `test_wrong_patch_fails` — a benchmark that cannot
  fail measures nothing.
- Real corpus unchanged at 73.19%, 0 gate failures; honesty audit 73.19%
  claimed = 73.19% proven.
- End-to-end: `.env` / `security/rules.rego` / unified diff all return
  `passthrough_policy` and byte-identical output.

### Known limits
- `--llm` stage needs a live model; the local 9router proxy returned HTTP 429
  throughout this release, so only the deterministic LOCATE stage ran.
- `auto` TOON is a heuristic on model *family*, not a measured capability
  claim: TOON is plain text and every model can read it, some just hold a
  columnar table together better.

## [5.3.4] - 2026-11-04

### Added
- **JSON intake lane for `read_file`:** `.json` files previously fell through
  both the AST and prose lanes and shipped verbatim at any size. They now go
  through TOON (arrays) or whole-doc minify (objects), both round-trip
  verified, with a real `#ref` so the original stays retrievable. Live check:
  GitHub repos 17.6%, JSONPlaceholder comments 28.6%, posts 27.1%, single-dict
  OpenAPI 45.0% (all were 0% before).
- **Wide + deep TOON cells:** uniform tables up to 128 columns now columnarize
  (50 columns: 61% saved), and nested objects longer than the inline cap are
  stored behind an explicit `=` JSON marker instead of rejecting the table
  (this alone unblocked GitHub/Stripe-shaped payloads).
- **`trimtok retrieve --intent` / `--intent-budget`:** free-text retrieval that
  ranks lines by stemmed token overlap, with structural boosts for definition
  and heading lines. Exposed on the CLI, not just the MCP tool.
- **`trimtok rewrite -- <cmd>`:** prints the noise-reduced command for shell
  aliases. Hermes exposes no pre-execution shell hook (`pre_command` is
  observer-only and slash-command-scoped), so this cannot be wired into the
  agent runtime automatically — `trimtok wrap` applies it at execution time.
- **`eval/steps.py`:** per-step token accounting (raw → hook → narrow) over the
  real corpus, no LLM needed. Current totals: 391,665 → 98,532 (74.84%) →
  42,773 tok (89.08%).

### Changed
- Intent ranking now stems terms (`functions`→`function`) and adds one line of
  context under each hit, so a signature arrives with its body.
- `MAX_FIELDS` 64 → 128 for uniform tables (the sparse case is still refused by
  the exact schema-equality check, not by this cap).

### Fixed
- JSON minify lane emits a resolvable `#ref` before shipping, so C1/C5 hold
  (caught by `eval/eval_real.py`: `tool-9router-pkg` C1-lossy(73) + C5-verbatim
  when the lane first shipped headerless).

### Verification
- 72/72 unit tests (11 new in `tests/test_v534_lanes.py`).
- Real corpus: 73.19% reduction, 0 gate failures; honesty audit 73.19% claimed
  = 73.19% proven; 0 silent line loss, 0 unannounced faults.

## [5.3.3] - 2026-11-04

### Added
- **Multi-Language Tree-Sitter Parsers:** Activated prebuilt bindings for JavaScript/TypeScript, Go, Rust, and Python in venv.
- **Docker Command Filter:** Added `_docker_ps_filter` for `docker ps` and `docker container ls` → compact summary of running containers, images, and service names backed by CCR (`[tt:docker_ps]`, ~72% reduction).
- **Pre-execution Rewriting CLI Integration:** Wired `rewrite_command` into `trimtok wrap -- <cmd>` to inject concise flags (`pytest -q --tb=short`, `git log --oneline -n 25`) before execution.

### Fixed
- **Go AST Statement Folding:** Fixed `_skeletonize_ts_core` handling of `statement_list` so closing braces `}` are strictly preserved.
- **Version Uniformity Invariant:** Added `plugin.yaml` to `test_version_sync.py` to prevent version drift between package, plugin, and docs.

### Verification
- 61/61 unit tests passing (0 skipped, 0 failures).
- 18/18 Sadist torture attacks passing (100% pass rate, 11,605 tokens saved).

## [5.3.2] - 2026-11-04

### Fixed
- **Silent Data Loss in Git Diff:** Fixed `_PROGRESS_RE` matching bare `-` as progress spinners which dropped deleted code lines in `git diff`; explicitly protected unified diff hunks and additions/deletions in `compress_terminal`.
- **Sentinel Regex Hardening:** Expanded `SENTINEL_RE` to match all v4/v5 sentinel tags (`[a-z_]+`) ensuring `file_unchanged`, `lockfile`, and `skill_cached` markers are recognized and never re-processed.

### Added
- **Edge-Case Sadist Torture Harness:** Added 18-attack adversarial torture suites across 7 hostile taxonomies (`eval/eval_sadist_suite.py` and `eval/eval_sadist_wave2.py`).
- **README Dashboard & Anchors:** Replaced plain TOC with 3-column navigation grid and explicit `<a id="...">` anchors for 100% verified link resolution; added Before vs After visual SVG banner.

## [5.3.1] - 2026-10-31

### Added
- **Test suite hardening:** `test_core.py`, `test_dedup.py`, `test_torture.py` wrapped in `unittest.TestCase` for proper discovery; 1MB bounded-time threshold relaxed to 5000 ms (measured baseline ~2.5 s) to eliminate flaky CI failures.

### Changed
- Version bumped to 5.3.1 (core.py + pyproject.toml single-source).
- Dead-code audit: confirmed zero unused internal functions in `trimtok/`; all three strategy modules (`lossless_min`, `tiered_shave`, `rtk_strip`) remain imported and in use.
- Duplicate-test audit: confirmed no exact duplicate test files (`tiered_strategy` vs `tiered_integration` are complementary entry-point tests, kept).

### Verification
- Full suite: 59/59 tests pass (~1.2 s).
- 1MB terminal payload: ~2.5 s, never raises, saves > 0 chars.

## [5.3.0] - 2026-10-30

### Added
- **Command-Specific Filters:**
  - 6 command-specific filters: `git log`, `git status`, `ls`, `npm`, `pip`, `find` → compact summary + CCR `#ref` for full retrieval.
  - `discover` command: scans telemetry → identifies low-savings shapes/tools → suggests targeted filters.
  - `gain` command: detailed savings breakdown by shape, tool, cmd + bottleneck analysis.
  - `recall` command: ergonomic alias for `retrieve` with section filters.
- **Multi-Language AST Code Skeletonizer:**
  - tree-sitter based skeletonizer for JavaScript/TypeScript, Go, Rust, Java, C, C++ (Python uses existing ast-based).
  - Preserves signatures/braces, folds only function bodies ≥ 8 lines.
  - Integrated into `compress_tool_result` pipeline alongside existing Python skeletonizer.
- **Merged-Schema TOON:**
  - Single-table merge for heterogeneous JSON arrays with null-filled missing fields.
  - Tries merged before bucketed; exact reconstruction verified.
- **Telemetry Coverage Upgrade:**
  - Added `toon_saved`, `toon_kind`, `toon_used` fields to terminal and tool telemetry.
  - Updated shape classifiers for `json_toon_merged`, `cmd_filter` kinds.

### Changed
- Version bumped to 5.3.0 (core.py + pyproject.toml single-source).
- Expanded skeleton trigger condition to include non-Python code patterns.

## [5.2.0] - 2026-10-29

### Added
- **Tiered Web & File Intake Pipeline (`trimtok.strategies.tiered_shave`):**
  - **Inline URL De-bloat (`_LINK_DEBLOAT_RE`):** Strips redundant URL targets from markdown links (`[Anchor](https://...)` -> `Anchor`), cutting 35–45% of token bloat on web search and documentation pages in < 4 ms without losing a single semantic concept.
  - **Web Noise & Boilerplate Purging:** Automatically prunes cookie consent banners, breadcrumbs (`Home > ...`), social share links, and citation metadata tags.
  - **Heading + 2-Line Factsheet Digest:** Retains all headings, markdown tables, code fences, and the first 2 descriptive lines per section, folding excessive narrative paragraphs into line-anchored CCR `#ref` stubs. Measured on live Wikipedia, Python 3 official docs, and MDN Web Docs with **76.8% – 96.1% token reduction in 2.5 – 4.5 ms**.
  - **100% Patch-Safe Small Code Minification:** For source files < 14KB, automatically strips bulky open-source license headers, copyright notices, and decorative ASCII divider banners without modifying or shifting a single executable statement.
- **Empirical Comparative Benchmark Suite (`eval/eval_read_file_bench.py`):**
  - 16 authentic payloads across 4 key domains (web docs, specifications, small code, large code) in Python, JS, TS, and Go.
  - Rigorous automated verification of Token Reduction %, In-Process Latency (ms), Patch Line-Safety (Zero Offset Drift), and Single-Turn Comprehension.
- **Single-Source Version Authority Sync:** `trimtok/core.py` is the single source of truth; package root imports `VERSION` directly and tests assert uniformity against `pyproject.toml` and `plugin.yaml`.

## [5.1.0] - 2026-10-29

### Added
- **Standalone `trimtok wrap -- <cmd>` CLI:** Run commands directly in shell or CI pipelines outside Hermes; wraps child process, preserves exact exit codes, stores full uncompressed output into SQLite CCR, and emits compact delta summaries.
- **Official Simplified Vector & Brand Logo Assets.**

## [5.0.0] - 2026-10-28

### Added
- **High-ROI Groups 1 & 2 Optimizations:**
  - Non-code structural fold for markdown, yaml, and jsonl files.
  - Skill view session cache hit: repeated `skill_view` calls in the same session collapse to a 1-line pointer.
  - Success collapse on monotonic CLI verbs (`npm install`, `docker pull`, `git push`) with exit code 0.
- **Pre-execution Command Rewriting (`prerewrite`):** Injects concise flags into noisy CLI tools.
- **Runtime Thrash Guard & Loop Detection:** Detects repeated tool execution loops and provides steering indicators.
- **Anti-lossy Compaction Stash Hook:** Stashes raw tool outputs into CCR before `/compact`.

Real savings on traffic that used to pass through untouched, measured on a real
corpus (`eval/`, 32 payloads / 1.13MB, no mocks): **60.45% -> 72.45%** with zero
accuracy-gate failures (was 2 before this release).

### Added
- **Structural fold for non-code `read_file` payloads.** The only structural lane
  was a Python AST skeleton, so markdown / yaml / rst / jsonl fell through to a
  verbatim passthrough (`reason=below_skeleton_min`) — 16.6% of all production
  tokens at ~1.5% saving. `pruners.fold_text_structure` keeps headings, fences,
  tables and key lines with their exact original `LINE|` prefix and replaces prose
  runs with a marker naming the real line range (`[tt:prose L120-L138 (19L)]`), so
  a patch by offset still works. Records are never swallowed whole: the first line
  of every distinct JSON key shape survives. Code extensions are deliberately
  excluded. Corpus effect: README 0->39.6%, CHANGELOG 0->66.5%, skill files
  0->51-72%, usage.jsonl 0->97.4% (11 distinct record shapes kept).
- **`tests/test_real_corpus.py`** — 243 assertions over every corpus payload,
  driven through the real entry points. Asserts no exception escapes, no payload
  inflates, every added `#ref` resolves in the CCR, dropped fault lines are
  announced, prose ranges stay inside the file, headings and top-level symbols
  survive. Refuses to touch `~/.trimtok` (temp data dir) and runs in ~1.4s.

### Fixed
- **Fault lines were hidden without saying so.** With more fault lines than the
  window budget, `_window` kept the *first* `budget` of them, so every later error
  vanished silently — the errors that end a run live at the tail. It now samples
  the fault set evenly and always keeps its tail, and the header carries
  `errors_hidden=K` (tier 0 is forced up to tier 2 so the count is never lost).
  Masked faults were counted by multiset, not by set: five identical errors with
  one kept used to report zero hidden.
- **A 435KB log was killed by its own guard and shipped raw.** The 200ms guard was
  applied regardless of payload size, so a 435KB log (222ms of honest work) went
  out at 0% saved. The guard now scales with size above 100KB (capped at 3x), and
  a genuine timeout still ships the ANSI-stripped text instead of the raw payload.
- **Passthrough gates named themselves but carried no `reason`**
  (`passthrough_small`, `passthrough_sentinel`), so consumers could not tell a
  size cutoff from a sentinel skip.

## [4.2.6] - 2026-10-26

Measurement honesty + the real hot path. No compression algorithm changed.

### Fixed
- **usage.jsonl reported passthrough gates as 100% saved.** `after_chars` was
  written as 0 for every passthrough gate, so any aggregate of
  `1 - after/before` counted ~2.6M untouched tokens as fully eliminated. The
  published headline (48.5% terminal / 38.7% tool) was inflated ~3.5x; real
  production values over 4,323 events are **13.7% terminal / 7.5% tool (9.5%
  overall)**. Passthrough rows now record `after == before`.
- **`_classify` / `_ERROR_RE` cost 42us per 70-char line.** The `looks_suspicious`
  prefilter carried loose hints ("status", "sig", "memory", "http") so every
  info log line reached the 614-char case-insensitive alternation. A 20,000-line
  dump took 1.3s of pure regex (and blew the fail-open deadline). The prefilter
  now asserts the literal prefix first (`_STATUS5_RE`, `_HTTP5_RE`,
  `_HEX_FRAME_RE`) and stays a strict superset of `_ERROR_RE`: 0 rejected lines
  out of 88,890 that the regex would match. `_classify` 1206ms -> 118ms on
  20,000 lines; a 1.56MB payload compresses in 163ms instead of 751ms.
- **`OOMKilled` and `npm ERR!` were not detected as fault lines** and could be
  folded away.

### Changed
- **`guard_ms` default 50 -> 200.** Real p99 is 63ms, worst observed 145ms; at 50
  every payload over ~9K tokens hit the deadline and saved nothing (20 events /
  188,686 tokens in the sample). The deadline is still fail-open.
- **Gate reasons are recorded** (`reason` in usage.jsonl): `small`,
  `targeted_slice`, `anti_poison`, `below_skeleton_min`, `no_gain_fold`,
  `header_cost`, `deadline`, `sentinel`, plus the exception text. The
  `passthrough_reference` gate has four distinct causes and was indistinguishable
  in telemetry.
- **`shape="ref-verbatim"`** for the read_file passthrough band, which previously
  hid 14.7% of all tokens inside `shape="mixed"`.
- **Tests no longer write production telemetry.** Mocked-gate rows (`gate="small"`,
  fixtures like `git statusx`) polluted the real usage.jsonl and skewed every
  real-world number.

## [4.2.3] - 2026-10-24

### Changed
- **Zero Model / Zero Daemon Architecture Documentation**:
  - Re-affirmed standalone context compression architecture: operates 100% via heuristic AST analysis, BPE token estimation, differential patching, and lossless Zstandard CCR caching.
  - Requires zero embedding models, zero GPU/ONNX runtimes, zero external daemons, and zero network calls.
  - Hardened cross-platform SQLite WAL concurrency and file-locking on Windows NTFS.

## [4.2.2] - 2026-10-21

The v4.2 stateful read-file lane never fired in real Hermes: 1,078 `read_file`
calls / 5.83M characters were passed through with 0% reduction. Argon 4 reviewed
the code and confirmed the root cause plus four more co-killers; all five are
fixed here. `tests/test_v422_hermes_read_lane.py` reproduces the real runtime
(`offset=1, limit=2000` defaults and `LINE|CONTENT` payloads) and was verified
to fail against the pre-fix code.

### Fixed
- **Hermes' default pagination no longer defeats the engine** (`trimtok/dedup.py`) -
  Hermes always sends `offset=1, limit=2000`, so the old Rule 0 rejected every
  call as a "targeted slice". A read is now treated as targeted only when it
  really starts inside the file (`offset > 1`, first line number > 1) or when the
  caller deliberately capped a small window - decided from the payload and the
  arguments alone, without touching the filesystem.
- **Numbered payloads are unwrapped before analysis** (`trimtok/dedup.py`,
  `trimtok/pruners.py`) - Hermes returns every line as `LINE|CONTENT`, which
  broke `ast.parse()`, the outline detector and the line-number diff. The
  payload is unwrapped to raw source, analysed there, and the original `LINE|`
  prefixes are re-attached to every kept line; skeleton markers now carry the
  real file line numbers.
- **The file cache survives a patch** (`trimtok/dedup.py`) - the mutating-tool
  handler dropped the cached body, so the contextual-delta lane could never fire
  in a real read -> patch -> re-read loop. The body is now kept and flagged.
- **The file cache survives multi-step agent loops** (`trimtok/dedup.py`) -
  `expire_old_turns` aged file bodies out after two tool steps; they now live
  for eight, matching how long a read -> search -> terminal -> read loop runs.
- **`read_file_extra` reaches the engine** (`trimtok/dedup.py`,
  `trimtok/signals.py`, `trimtok/__init__.py`) - the second Hermes read tool was
  dropped by a hardcoded tool-name check, and read tools are no longer treated
  as verbatim-only.

### Added
- **Anti-loop rail** (`trimtok/dedup.py`) - a re-read that already received a stub
  or a skeleton returns the real file instead of another pointer.
- **Cheap token gate** (`trimtok/dedup.py`) - the BPE pass only runs when the
  candidate is close in size to the original; the char ratio already proves the
  token count dropped otherwise.
- **Fail-open on the guard budget** (`trimtok/dedup.py`) - a file read that is
  out of time ships the verbatim file instead of blowing the deadline.
- **Work log** (`reports/CHANGELOG_TH.md`) - one living changelog per topic with
  the measured numbers; the raw Argon reviews live in `reports/raw/`.

### Measured
- `read_file` cold-read band: 240,202 -> 115,155 characters (52.1% reduction;
  0% before) - benchmark `RESULT: PASS`, all acceptance gates met.
- Test suite: 31 passed (27 previous + 4 new Hermes-fidelity tests).
- Latency, read_file band: p50 6.49 ms, p95 74.83 ms (43 KB file).

## [4.2.1] - 2026-10-21

Argon 4 reviewed the v4.2 diff in the original planning thread and returned
**REQUEST CHANGES** with five blockers. All five are fixed here, and each fix has
a regression test (`tests/test_v42_argon_fixes.py`) that was verified to fail
against the pre-fix code.

### Fixed
- **Syntax corruption in the AST skeletonizer** (`trimtok/pruners.py`) - a method
  whose docstring was followed by a blank line read its indentation from that
  blank line and emitted `pass` at the wrong depth (`IndentationError`), and a
  nested decorated `def` left its `@decorator` above the `pass` (`SyntaxError`).
  The indentation now comes from the first folded statement, a nested decorator
  is folded with its `def`, and the fold range stays contiguous so the retrieval
  coordinates in the marker still match the file.
- **A re-read after a cold skeleton no longer lies** (`trimtok/dedup.py`) - the
  first read of a file over 12 KB returns a skeleton; the next read used to answer
  "identical to prior read in active context" with an outline even though the
  agent had never seen the body. The cache now records that only a skeleton was
  delivered, and a repeat read returns the real file.
- **A unified diff is no longer corrupted** (`trimtok/core.py`, `trimtok/dedup.py`) -
  `hygiene()` stripped the single space that a diff context line carries, and the
  512-2047 char band skipped the clean path whenever the payload had repeated
  lines. Diff payloads now skip `hygiene()` entirely, and a payload with repeated
  lines is folded and marked instead of being dropped to a passthrough.
- **The adaptive tool header is wired in** (`trimtok/dedup.py`, `trimtok/signals.py`) -
  `compress_tool_result` used the fixed v4.1 header with no token gate and no
  rescue. It now scales the header by the saving, gates on real token counts, and
  downgrades to the nano header before reverting. The tier order was also
  corrected: Tier 2 was longer than Tier 3.
- **Shell mutations invalidate the cached body** (`trimtok/core.py`) -
  `invalidate_shell_mutations` was written but never called, so a `git checkout`
  or `sed -i` left a stale "file unchanged" entry behind.
- **Cached file bodies now expire with their turn** (`trimtok/dedup.py`,
  `trimtok/__init__.py`) - `expire_old_turns` marked the fold index but not the
  file cache, and a verbatim read was never noted, so a file could be served as
  "unchanged" long after it had left the context window.
- **The delta header now advertises a retrievable ref** (`trimtok/dedup.py`) -
  `#prev_ref` pointed at content that was never written to the CCR, so
  `trimtok_retrieve` on it failed with "Not found or expired".

### Added
- `tests/test_v42_argon_fixes.py` - eight regression tests, one per blocker plus
  the contract checks that must keep holding.

### Changed
- The read-file delta path is limited to files of at most 1500 lines; above that
  the file is skeletonized instead, because `SequenceMatcher` on lines does not
  fit the guard budget.

## [4.2.0] - 2026-10-20

### Added
- **Three-Tier Stateful File Engine (`trimtok/dedup.py`)**:
  - Implemented `_handle_read_file_v42` to eliminate the 0% compression bottleneck on `read_file` (1,107 calls, 5,966,692 characters previously passed through uncompressed across 9,303 telemetry events).
  - Tier 1 (Unchanged Repeat): Emits a content-addressed reference stub (`[tt:file_unchanged #digest]`) with a structural AST outline when file content is identical across turns within active context.
  - Tier 2 (Mutated Re-Read): Emits a contextual line-numbered delta displaying modified hunks with plus-or-minus 15 lines of surrounding context when a file is edited and re-read.
  - Tier 3 (Cold Oversize Read): Skeletonizes cold files exceeding 12,000 characters using line-anchored body folds, while files under 12,000 characters and targeted reads (`offset`/`limit`) remain 100% verbatim for single-turn patch safety.
  - Added deterministic file cache invalidation on file mutation tools (`patch`, `write_file`, `edit_file`, `replace_in_file`, `apply_patch`, `multi_edit`) and shell modification commands (`git checkout`, `git reset`, `sed -i`).
- **Line-Anchored Smart AST Skeletonizer (`trimtok/pruners.py`)**:
  - Implemented `smart_skeletonize_code` using pure Python standard library `ast.parse`.
  - Preserves 100% of imports, module-level constants, decorators, complete function signatures, type annotations, first docstring lines, and terminal return/raise statements.
  - Retains functions of 15 lines or fewer completely verbatim; folds longer bodies into valid Python syntax comment stubs with exact 1-indexed line coordinates (`Lstart-Lend`) and content-addressed `#cN` retrieval references.
- **Four-Tier Adaptive Header Scaling (`trimtok/signals.py`)**:
  - Added `adaptive_terminal_head` and `adaptive_tool_head` to dynamically scale marker overhead based on payload size and net character savings.
  - Tier 0: Headerless output (`0 chars` / `0 tokens`) for lossless operations with zero hidden or dropped lines.
  - Tier 1: Nano header (`[tt:#c1 -18L]`, 13–16 chars / ~4 tokens) for payloads 500 to 4,096 chars or savings under 240 chars.
  - Tier 2: Compact one-line header (`48–68 chars` / `~14 tokens`) for payloads 4,097 to 8,192 chars with savings of 240 chars or more.
  - Tier 3: Full diagnostic header and legend (`160–180 chars` / `~48 tokens`) for payloads exceeding 8,192 chars.
  - Added Cascade Gate Rescue: automatically downscales header tiers (Tier 3 to Tier 1 to Tier 0) before rejecting candidates, targeting a reduction of the 6.0% `reverted_gate` failure rate (558 events) to under 0.8%.
- **Sub-Millisecond Micro-Minification Fast Lane (`trimtok/dedup.py`, `trimtok/core.py`)**:
  - Implemented `micro_minify_tool` and terminal micro-minification for payloads in the 512 to 2,047 character band (previously bypassed as `passthrough_small` across 1,306 events or 24.1% of telemetry).
  - Performs lossless ANSI stripping, whitespace and blank-line hygiene, in-memory JSON minification, and adjacent repeat folding (>= 4 lines) in under 0.25 ms without header bloat.
- **Telemetry Acceptance Verification Suite (`tests/test_v42_telemetry_gates.py`)**:
  - Added verification test suite asserting 100% fault preservation, AST syntax validity, multi-turn file lifecycle compression, elimination of 2KB–3KB `reverted_gate` failures, and sub-millisecond micro-minification latency.

### Changed
- **Pipeline Tool Argument Propagation (`trimtok/__init__.py`)**:
  - Updated `_on_tool_result` to forward invocation arguments (`args`) to `compress_tool_result`, enabling file path, offset, and limit awareness in downstream dedup handlers.
- **CCR Storage Optimization (`trimtok/__init__.py`)**:
  - Bypassed SQLite CCR disk persistence for `lossless_tier0` operations where no content lines are hidden or dropped, reducing unnecessary disk I/O and database lock contention.
- **Turn Masking Expiration (`trimtok/dedup.py`)**:
  - Updated `expire_old_turns` to mark cached file entries as expired when they exceed `mask_keep_turns`, preventing stale file references to contents no longer in context.

### Fixed
- **Repeated Tool Output Short-Circuit (`trimtok/dedup.py`)**:
  - Fixed `raw_hashes` bug where identical tool results across turns triggered `passthrough_repeat` and emitted uncompressed raw text; separated failed hashes (`failed_raw`) from active span tracking so repeated identical outputs fold correctly into `[tt:seen N lines #c1]`.
- **Post-implementation review fixes (verified against the v4.1.0 baseline):**
  - `NameError: raw_hashes` — two leftover `raw_hashes.add()` calls survived the rewrite, so *every* large tool result returned `passthrough_exception` and compression was silently dead. The failed-hash path now records into `failed_hashes`; the success-path add is gone.
  - `passthrough_exception` now carries the exception type and message in the stats dict. A swallowed exception here disables all tool-result compression and was previously invisible in telemetry.
  - Unchanged-repeat stub hint shortened (`Outline (read_file offset/limit for exact lines):`), which brings the cache-hit lane from 79.6% to >80% saved.
  - `micro_minify_tool` no longer calls `estimate_tokens()` (a real BPE pass, ~0.19 ms per 1.6 KB, twice per call). The lane gates on character reduction instead, taking p95 from 0.39 ms to 0.12 ms against the 0.25 ms target.
  - Exact-repeat results are now re-compressed rather than passed through raw (the old path re-sent the whole payload); `tests/test_benchmark.py` asserts the new "smaller, never larger" contract.

## [4.1.0] - 2026-10-20

### Added
- **PyPI Release Workflow** (`.github/workflows/release.yml`): automated build, twine verification, and Trusted Publishing to PyPI on GitHub release.
- **Hermes Plugin Entry Point Fix** (`__init__.py`): re-exported `register` attribute on the root module object so host loaders that maintain namespaced module references can locate `register` directly.

## [4.0.0] - 2026-10-18

### Added
- **Universal Stdio MCP Server & Multi-Client Installer (`mcp_server.py`, `mcp_install.py`, `__main__.py`)**:
  - Exposes `trimtok_compress_terminal`, `trimtok_compress_tool`, `trimtok_retrieve`, and `trimtok_status` over newline-delimited JSON-RPC 2.0 (`msgspec`-accelerated when available).
  - One-command `trimtok install` / `trimtok clients` / `trimtok uninstall` auto-registers across Claude Code, Claude Desktop, Gemini CLI, Antigravity, Antigravity IDE, OpenAI Codex CLI, OpenCode, and VS Code (GitHub Copilot).
- **Direct On-Disk `file_path` Compression (`mcp_server.py`)**:
  - `trimtok_compress_terminal` and `trimtok_compress_tool` now accept an optional `file_path` argument to read, compress/skeletonize, and cache large log files, JSON payloads, or source code directly from disk without loading raw bytes into the LLM context window first.
- **Zero-Willpower Agent Habit & MCP Instructions (`SERVER_INSTRUCTIONS`)**:
  - Returns `instructions` in the MCP `initialize` handshake and automatically provisions `~/.gemini/antigravity-cli/mcp/trimtok/instructions.md` plus `~/.skill-proof/skills/trimtok/SKILL.md` during `trimtok install`.
- **AST Code Skeletonization & Zstandard CCR v3 (`code_skeleton.py`, `ccr.py`)**:
  - Structural AST folding for large source files alongside TOON v2 tabular JSON encoding and SQLite WAL + Zstandard blob storage.

## [3.0.0] - 2026-10-16

### Added
- **True-BPE Token Gate & Fast Ingestion (`bpe_estimator.py`)**: Singleton offline `tiktoken` (cl100k_base / o200k_base) and Rust `jiter` fast parser with seamless Python stdlib fallbacks. Non-inflation token gate actively blocks token bloating.
- **TOON v2 Hierarchical & Nested Columnar Codec (`toon_codec.py`)**: Dot-notation unnesting for wrapper payloads (`@data.results[N]{fields}:`), compact inline JSON cells for small lists/dicts (<= 120 chars), and recursive in-memory type-strict equality without string serialization. Achieves 70–78% reduction on nested tool results.
- **Two-Stage Fuzzy Stateful Delta Engine (`delta_engine.py`)**: Safe command family normalization (strips cosmetic `-v`, `-q`, `--tb=...` flags while preserving scope/targets like `-k`), $O(N)$ skeleton match (`_skeleton`) for shifted line numbers/timestamps, and `rapidfuzz` fuzzy line alignment. Preserves recurring faults in `STILL FAILING` (98.5% token reduction).
- **Structured Traceback & Semantic Diff Pruning (`traceback_pruner.py`, `diff_engine.py`)**: Collapses intermediate framework frames in Python and Node/JS while preserving 100% of entrypoints, user frames, crash sites, and exception lines. Evaluated before classifier to guarantee harmony with Quality Gate (zero `reverted_quality`). Diff engine preserves file headers, hunk headers with scope, and change lines while collapsing middle context.
- **Targeted Context-Aware CCR v3 Section Retrieval (`__init__.py`)**: Read-time slicing in `trimtok_retrieve` supporting `section="errors"`, `"diff"`, `"summary"`, `"tail"`, with configurable `context_lines` (default 3), achieving >77% token savings on retrieval without touching SQLite schema.
- Comprehensive test suite `tests/test_v3_upgrade.py` with 86 new checks, bringing test coverage to 376 checks (10 suites, 100% PASS, 0 FAIL).

## [0.10.0] - 2026-10-15

### Added
- Cross-turn command delta engine: a repeated terminal command (pytest, git status, git diff) whose output overlaps the previous run by at least 65% collapses to an Added / Removed / STILL FAILING view. Per-session LRU state, snapshots stored lazily so refs resolve, 0.61 ms median delta step on the 200-line class.
- STILL FAILING rail: a fault present in both runs is always re-emitted (regression blindness canary); newly failing lines are ordered faults-first.

### Changed
- Fault classification memoized (LRU, short lines): repeat scans of a 2,000-line output drop from about 10 ms to about 1.3 ms.
- Command delta refs always resolve to store aliases (`#cN`) in the packaged plugin.

### Fixed
- The packaged plugin no longer builds a second `ccr_v2` module instance (previously caused transient lock errors that degraded refs to raw hashes, plus a leaked sqlite handle). The runtime test now asserts alias refs.

## [0.9.0] - 2026-10-15

### Added
- Lossless JSON to TOON columnar codec: type-strict round-trip verification gates every fold, and a fold applies only with at least 4 BPE tokens of net gain (Token-Gain Gate). A 1,000-row JSON table shrinks by 74.3%.

## [0.8.0] - 2026-10-15

### Added
- Fault-polarity single source (`polarity.py`) with HTTP 5xx coverage: `status=500`, `HTTP/1.1 502`, `bad gateway`.
- Scoped search grouping: multi-file grep results group per file with definition headers.

### Fixed
- Template folds can no longer swallow a fault line inside a repeated block.

## [0.7.0] - 2026-10-15

### Added
- Two-tier CCR store: SQLite index with short `#ref` aliases, stable per content, on top of the local file store.
- Fail-open deadline guard (`guard_ms`, default 50 ms): a hook that exceeds its budget returns the original text.
- Compact pointer stubs (`[@#ref xN]`) and legacy reference migration.

## [0.6.2] - 2026-10-15

### Added
- Polarity-locked error guard (English and Thai rails) in the tool-result pipeline.
- In-memory LRU tier for the retrieval store.

## [0.6.1] - 2026-10-13

### Fixed
- `/trimtok` registered through `ctx.register_command` (the previous call target did not exist on the host).

## [0.6.0] - 2026-10-13

### Added
- Drain-style template fold (`×N` plus a verbatim sample), shingle near-dedup (Jaccard at least 0.8), HEAD_TAIL stubs for large unique documents, the `marker.py` module, usage logging, and a quality gate with partial overflow mode.

### Changed
- Terminal reduction on the mixed 5-turn fixture improved from 30.0% to 61.2%.

## [0.5.2] - 2026-10-12

### Added
- `trimtok_retrieve` pagination and regex filtering, balanced windowing, single-pass CCR eviction, session lifecycle memory reclamation, and opt-out controls with runtime coverage.

## [0.5.0] - 2026-10-11

### Added
- Initial release: terminal reduction (ANSI strip, adjacent-repeat fold, balanced windowing, per-command budgets), cross-turn tool-result fold, and the content-addressed retrieval cache.
