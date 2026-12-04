<h1 align="center">⚡ trimtok</h1>

<p align="center">
  <strong>Deterministic, lossless-retrievable context compression for autonomous AI coding agents</strong>
</p>

<p align="center">
  <a href="https://pypi.org/project/trimtok/"><img src="https://img.shields.io/badge/PyPI-trimtok-blue?style=flat-square" alt="PyPI" /></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.10+-blue?style=flat-square" alt="Python 3.10+" /></a>
  <a href="#how-it-works"><img src="https://img.shields.io/badge/latency-sub--ms_hook_%7C_200ms_guard-10b981?style=flat-square" alt="Latency" /></a>
  <a href="#zero-loss-recovery"><img src="https://img.shields.io/badge/storage-SQLite_WAL_+_Zstd-07405E?style=flat-square" alt="Storage" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-slate?style=flat-square" alt="MIT License" /></a>
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#verified-benchmarks">Benchmarks</a> ·
  <a href="#how-it-works">Architecture</a> ·
  <a href="#zero-loss-recovery">CLI &amp; Write Guard</a> ·
  <a href="#hermes-agent-integration">Hermes</a> ·
  <a href="#verification">Verification</a>
</p>

<p align="center">
  <img src="assets/before-after.svg" width="100%" alt="trimtok — Before vs After Context Shield" />
</p>

Coding agents burn most of their context window on noisy test logs, repeated file reads, verbose JSON, and scraped web boilerplate. **trimtok** compresses tool and terminal output **deterministically in-process** — with no LLM in the hot path, no background daemon, and no open ports — while saving every original byte in a local SQLite WAL + Zstandard vault so agents can recall exact slices (`#ref`) or compute over them without re-inflating the prompt.

---

<a id="quick-start"></a>
## Quick Start

```bash
pip install trimtok
# Optional: enable Tree-sitter AST skeletonization for JS/TS, Go, Rust, Java, C/C++, C#, Bash, YAML, TOML, JSON
pip install "trimtok[multilang]"

# Initialize the local CCR vault and register the MCP server (5 tools) across detected clients
trimtok install
trimtok doctor --json
```

**Supported clients:** Claude Code, Claude Desktop, Cursor, Windsurf, VS Code (Copilot), Codex CLI, Gemini CLI, Antigravity, OpenCode, Cline, and **Hermes Agent**.

> **Hooks vs. MCP:** `trimtok install` registers **5 MCP tools** (`trimtok_compress_terminal`, `trimtok_compress_tool`, `trimtok_retrieve`, `trimtok_exec`, `trimtok_status` with `action="doctor"`) across all 11 clients so the model can compress, retrieve, compute, and run health diagnostics on demand. Automatic in-path compression and write-safety guarding run natively through **Hermes** hooks and the bundled **Antigravity** hook plugin; on any other host, use `trimtok wrap` or `trimtok mcp-proxy` for automatic in-path filtering. Full wiring guide: **[docs/INSTALL.md](docs/INSTALL.md)**.

---

## What It Compresses

| Workload | Mechanism | What Stays Intact |
| :--- | :--- | :--- |
| **Repeated tests & builds** (`pytest`, `cargo test`, `unittest`) | Cross-turn stateful delta (`[tt:delta]`) & passing-test folding | Every failing test, active error (`STILL FAILING`), new/resolved diff, and summary |
| **Source code files** (`read_file`) | Line-anchored AST skeletonizer (stdlib `ast` + optional Tree-sitter), 512 KB `file_large_pointer`, and `lockfile` collapse | Verbatim targeted slices & files below skeleton threshold, imports, classes, signatures, docstrings, causal hotspot functions, and `LINE\|` patch offsets |
| **Tracebacks & error loops** | Framework frame pruning + fault-signature folding | Entry point, user project frames, exact crash site, first/last occurrence + `[template ×N]` |
| **`grep` / `rg` & `search_files`** | File-grouped hit folding & shared directory `@prefix` compression | First/last hits, symbol definitions, error lines, and exact file paths |
| **JSON arrays & envelopes** | Unified lossless TOON v2 (`uniform` → `merged` → `buckets`, shortest verified form) + envelope unwrapping across arrays, objects & `.json` files | Round-trip verified equality; sibling metadata keys unchanged |
| **Skills & catalogues** (`skills_list`, `skill_view`) | Pickable index (`skills_list_index`), repeat session cache (`skill_cache_hit` / `skills_list_cache_hit`), and metadata-only cold clean (`skill_clean`) | Full SOP instructions, rules, examples, and `#ref` to full catalogue |
| **Web pages & search** (`web_extract`, `web_search`, `browser_exec`) | Tiered markdown de-bloating, tracking-URL stripping, snippet trimming | Headings, tables, fenced code blocks, titles, clean URLs, and `#ref` to full text |
| **Giant blobs & wide lines** | `pointer_large` (1–4 line blobs) & wide-line folding (`>= 500` chars) | Head/tail slices for shape, mid-line fault signals, and full byte-identical `#ref` |
| **Noisy CLI output** (`git log`/`status`/`push`/`fetch`, `ls`, `npm`, `pnpm`, `yarn`, `pip`, `find`, `docker ps`/`pull`) | Unified `cmd_filter` command-family summaries | Counts, ranges, summaries, and full original in CCR behind `#ref` |
| **System prompts & MCP schemas** | `trimtok map`, `trimtok mcp-proxy`, `trimtok kv-lock` | Budgeted symbol map, allow/deny filtered tool schemas, KV-cache-stable prompt prefix |

<a id="verified-benchmarks"></a>
### Verified Benchmarks

Numbers from different populations are never mixed:

| Suite | Metric | Verified Result |
| :--- | :--- | :--- |
| **32-payload honesty audit** (`eval/audit_honesty.py`) | Proven vs. claimed reduction | **72.53%** (`823,487 / 1,135,441 chars`), **0 unproven chars**, **0 silent line loss** |
| **32-payload timed gate run** (`eval/eval_real.py`) | Gate contract & latency guard | **0 gate failures**, **72.53%** reduction, **p95 119.6 ms** under the `200 ms` deadline |
| **Fix-locate benchmark** (`eval/fix_accuracy.py`) | Bug still locatable after folding | **8 / 8 (100%)** at **52.7% token reduction** (`57,535 → 27,213 tok`) |
| **Decision equivalence** (`eval/decision_eval.py`) | Critical action tokens retained | **9 / 9 (100%)** across 3 scenarios (**70.3%** mean reduction: `91.2%` / `98.2%` / `21.5%`) |
| **Adversarial torture suite** (`eval/eval_sadist_suite.py`) | 12 hostile attack vectors | **12 / 12 (100%)** (NUL/surrogates, fake sentinels, 500 KB single-line, 100-col TOON, deep AST, 15-thread WAL concurrency, 40 ms deadline, byte-exact roundtrips) |
| **Regression suite** (`pytest` / `unittest`) | Automated unit & contract tests | **379 pytest** / **262 unittest** passing (**0 failures**) |

> Instruction playbooks (`SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`) deliberately pass through verbatim at 0% (`gate=passthrough_policy`) so agents never mistake compressed stubs for authoritative instructions. Inspect your own live savings anytime with `trimtok gain`.

---

## How It Works

```text
  Tier 0: Pre-Flight Context Shield (Zero Disk Footprint)
  ├── trimtok mcp-proxy : Prunes unused MCP tool schemas from tools/list
  ├── trimtok map       : 2k-char task-aware codebase symbol map (--focus)
  └── trimtok kv-lock   : Moves dynamic dates/UUIDs to tail for prompt-cache hits
                                │
                                ▼
  Tier 1: In-Process Hot Path (Deterministic, Fail-Open 200 ms Guard)
  ├── 0. Content Policy Gate  (secrets, security configs, edit patches -> verbatim)
  ├── 1. Cross-Turn Delta     ([tt:delta] on repeated commands, auto re-anchoring)
  ├── 2. Command & Search     (git/npm/pnpm/yarn/pip/docker filters, grep/search_files grouping)
  ├── 3. Tracebacks & Logs    (frame pruning, fault folding, wide-line folding)
  ├── 4. Structured Data      (Unified TOON v2 uniform/merged/buckets, JSON envelopes)
  └── 5. Code, Skills & Web   (AST skeleton + hotspots, 512 KB cap, skill index/cache, web de-bloat)
                                │
                ┌───────────────┴───────────────┐
                ▼                               ▼
       Agent Context Window           Tier 2: Local CCR Vault
     (Dense signal + #ref tags)     (~/.trimtok/trimtok_ccr_v2.sqlite3)
                                    • Zstd lossless originals
                                    • 16 KB-capped FTS5 BM25 index
```

### Core Guarantees

- **Zero Data Loss (`#ref`):** Every folded payload writes its exact bytes to SQLite WAL + Zstandard (7-day / `168 h` default TTL) before shipping a `#c...` marker. If the store write fails, trimtok fails open and returns the raw output — never a dead pointer; on compaction, expired tail refs are tagged `#cXXX(expired)` so stale pointers never mislead the model.
- **Factual Integrity:** UUIDs, session IDs, and timestamps remain verbatim (no volatile rewriting); cold `read_file` payloads below the skeleton threshold stay untouched without silent line drops; net-gain and prose keep floors prevent header overhead from erasing small savings.
- **Write-Safety Guardrail (`guard-check` + `pre_tool_call`):** Blocks agents from writing persisted `[tt:...]` / `#ref` compression stubs back into source files or skill playbooks (`write_file`, `patch`, `edit_file`, `skill_manage`), and scans repositories or skill vaults via `trimtok guard-check <path> --json`.
- **Policy-Protected by Default:** Credentials (`.env`, `*.pem`, `*.key`, AWS/GitHub/OpenAI/Slack/JWT tokens — scanned at both head and tail), security-policy files, instruction documents (`SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`), and edit/patch payloads stay byte-exact (`gate=passthrough_policy`).
- **Causal Hotspots:** When a terminal run fails with a traceback, trimtok remembers `(file, line)` per session and keeps the failing function verbatim on the next `read_file` while folding unrelated helpers.
- **Adaptive & Model-Aware:** Scales folding thresholds with `context_pressure` (`light` < 0.35, `normal` 0.35–0.75, `aggressive` > 0.75) and toggles TOON vs. minified JSON via `toon_mode` (`auto` | `always` | `never`).
- **Strictly Bounded Latency:** Monotonic `guard_ms: 200` checks run inside regex/AST loops, files over 512 KB jump directly to a bounded head+tail pointer (`file_large_pointer`), and incompressible payloads hit an LRU dead-range cache.

---

<a id="zero-loss-recovery"></a>
## CLI & Toolbelt

### Retrieve, Search, and Compute Over `#ref`

```bash
# Recall original text or targeted slices from the CCR vault
trimtok retrieve "#c1"
trimtok retrieve "#c1" errors                     # Error lines ± context
trimtok retrieve "#c1" diff                       # Unified diff hunks
trimtok retrieve "#c1" tail --limit 50            # Last 50 lines
trimtok retrieve "#c1" --grep "ConnectionReset"   # Safe bounded regex
trimtok retrieve "#c1" --offset 120 --limit 40    # Line-numbered slice
trimtok retrieve "#c1" --intent "which functions parse JSON" --intent-budget 80

# BM25 full-text search across all cached payloads
trimtok search "AssertionError in auth" --limit 5

# Compute over a stored original WITHOUT loading it back into context
trimtok exec "#c1" --code "import json, os; d=json.load(open(os.environ['TRIMTOK_PAYLOAD'])); print(len(d))"
```

### Host-Agnostic Wrappers & Pre-Flight Tools

```bash
# Wrap any noisy command (preserves exact child exit code + rewrites noisy flags)
trimtok wrap -- pytest tests/
trimtok rewrite -- git log                        # -> git log --oneline -n 25

# Compress a file or stdin directly
trimtok compress build.log --command "cargo build"
cat payload.json | trimtok compress --tool web_search

# Task-aware codebase symbol map (under 2,000 chars)
trimtok map . --focus trimtok/core.py --budget 1500

# Prune bloated MCP server tool schemas in stdio transit
trimtok mcp-proxy --deny "ctx_doctor,ctx_stats" --kv-lock -- npx -y some-mcp-server

# Stabilize system prompt prefixes for Anthropic/Gemini/DeepSeek prompt caching
trimtok kv-lock system_prompt.md
```

### Telemetry, Health & Write-Safety Guard

```bash
trimtok doctor --json                             # Standalone SQLite integrity, FTS sync & telemetry health
trimtok guard-check ~/.agents/skills --json       # Scan files/vaults for persisted [tt:...] stub markers
trimtok status                                    # Vault size, chunk count, recent savings
trimtok gain --days 7                             # Savings by shape/tool/cmd + retrieve & exec stats
trimtok cost --days 7                             # Net tokens after overhead + retrieval charges
trimtok discover                                  # Surface high-volume, low-savings bottlenecks
trimtok purge --older-than 168 --max-mb 50        # Age purge (default 7d) + LRU size ceiling
```

---

<a id="hermes-agent-integration"></a>
## Hermes Agent Integration (Automatic Hooks + Context Engine)

Install as a native Hermes plugin for automatic in-path compression across `transform_terminal_output`, `transform_tool_result`, `pre_tool_call` (write-safety stub blocker), `pre_llm_call` (auto codebase map), `post_llm_call` (turn expiry), and native `trimtok_retrieve` / `trimtok_exec` tools:

```bash
# Windows (PowerShell)
git clone https://github.com/Stxyu-p/trimtok.git "$env:LOCALAPPDATA/hermes/plugins/trimtok"

# macOS / Linux
git clone https://github.com/Stxyu-p/trimtok.git ~/.hermes/plugins/trimtok

hermes plugins enable trimtok
```

Configure in `~/.hermes/config.yaml` (all keys match `plugin.yaml`):

```yaml
plugins:
  entries:
    trimtok:
      settings:
        enabled: true
        phase2_enabled: true
        guard_ms: 200
        min_chars: 2048
        max_lines: 120
        host_result_chars: 0     # 0 = auto; set the host's inline cap for small-window models
        delta_enabled: true
        delta_threshold: 0.65
        toon_enabled: true
        toon_mode: auto          # auto | always | never
        model_family: ""         # e.g. claude, gpt, qwen (empty keeps TOON on)
        policy_enabled: true
        allow_stub_write: false
        adaptive_enabled: true
        mask_enabled: true
        mask_keep_turns: 2
        ccr_ttl_hours: 168       # 7 days
        ccr_max_bytes: 52428800  # 50 MB (payload + FTS5 index)
        ccr_max_entries: 1000
        exclude_commands: []
        exclude_tools: []

# Optional: replace lossy LLM history summarization with deterministic 3-layer CCR compaction
context:
  engine: "trimtok"
```

When `context.engine: "trimtok"` is enabled, trimtok runs a **3-Layer Hybrid Compaction + Factual Spine** engine with zero LLM calls:
- **Tier 0 (`prune_tool_results_only`):** Proactively stashes old tool results into CCR with Ghost-Skill reload markers for pruned `skill_view` payloads.
- **Tier 1 (`compress` fast pass):** Applies a per-tool stash policy derived from measured re-call rates — never stashing high-recall tools (`web_search`, `web_extract`, `memory_*`, `skills_list`, `vision_analyze`) and enforcing higher size multiples for `read_file`, `search_files`, and `skill_view`.
- **Tier 2 (`compress` deep pass) & Tier 3 (Anti-Thrash):** Drops stale assistant reasoning (keeps last 2 assistant turns), tags unresolvable tail refs as `#cXXX(expired)`, runs prompt-cache-safe **Auto Page-In** (`select_context` hydrates ±2-line numbered CCR excerpts on matching user queries), builds an offline deterministic checkpoint carrying a **recency + frequency ranked factual spine** (latest user requests, active file paths, `## Key Symbols`, `## Key Values`, and error lines), and guards against compaction loops.

**In-chat slash commands:** `/trimtok status` · `/trimtok stats` · `/trimtok doctor` · `/trimtok usage` · `/trimtok gain` · `/trimtok discover` · `/trimtok recall <#ref> [section]` · `/trimtok purge`

---

<a id="verification"></a>
## Verification

Every claim in this repository is locally reproducible:

```bash
python -m unittest discover -s tests   # Unittest regression suite
python -m pytest tests/ -q             # Full pytest suite
python eval/eval_real.py               # 32-payload fixed corpus (live 200 ms deadline)
python eval/audit_honesty.py           # Recomputes claimed vs. proven chars from CCR
python eval/fix_accuracy.py            # LOCATE accuracy over real modules (no LLM needed)
python eval/decision_eval.py           # Decision-equivalence gate
python eval/eval_sadist_suite.py       # 12 adversarial torture vectors
python eval/retention_bench.py         # Per-payload factual anchor survival
python eval/engine_bench.py            # Context-engine compaction factual retention
python eval/session_accounting.py      # Session turns/quota/cache vs trimtok's savings
python scripts/noise_report.py         # Live Hermes noise taxonomy, re-call rate & mechanism scoreboard
```

---

## Documentation & Ecosystem

- **[Install & Client Wiring](docs/INSTALL.md)** — Every install channel (`pip`, `pipx`, `uv`, `uvx`), exact config paths for all 11 clients, and the venv-interpreter trap.
- **[Competitive Comparison](docs/COMPARISON.md)** — Head-to-head table against LLMLingua, claw-compactor, leanctx, squeez, token-crunch, glyphdown, and cctx — including where trimtok is weaker.
- **[Changelog](CHANGELOG.md)** — Per-release engineering notes with measured before/after numbers.
- **[llms.txt](llms.txt)** — Machine-readable summary for AI assistants.

Works standalone or alongside two zero-daemon companions:

| Tool | Hub | Role |
| :--- | :--- | :--- |
| **[trimtok](https://github.com/Stxyu-p/trimtok)** | `~/.trimtok` | In-process context shield + write-safety guard + lossless `#ref` vault |
| **[MemCore](https://github.com/Stxyu-p/memcore)** | `~/.memcore` | Bitemporal shared memory with SQL scope boundaries and lexical recall |
| **[Skill Proof](https://github.com/Stxyu-p/skill-proof)** | `~/.agents/skills` | Deterministic stdlib skill router and canonical vault |

---

## License

MIT — see [LICENSE](LICENSE).
