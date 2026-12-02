"""Antigravity CLI PreToolUse hook: route noisy `run_command` calls through trimtok.

Contract (antigravity.google/docs/hooks):
  * stdin  = JSON payload with toolCall.name / toolCall.args
  * stdout = one JSON object; `overwrite` merges into toolCall.args before exec
  * a non-zero exit or invalid JSON BLOCKS the tool call, so every path here
    prints exactly one JSON object and exits 0.

Policy: wrap only commands that are (a) in the noisy-batch allowlist and
(b) not interactive / long-running. Everything else passes through untouched.
Set TRIMTOK_AGY_DISABLE=1 to disable wrapping for a session.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
RUNNER = HERE / "agy_run_compressed.py"

# Commands whose output is worth compressing (build/test/search/diff/runtime noise).
# Fast, typically short commands (dir/ls/gci/Get-ChildItem/git status) are excluded
# to avoid paying nested-PowerShell startup overhead on passthrough_small calls.
WRAP_RE = re.compile(
    r"(?ix)("
    r"\b("
    r"pytest|unittest|tox|nox|npm|npx|pnpm|yarn|cargo|go|tsc|eslint|ruff|mypy|flake8|"
    r"black|isort|dotnet|msbuild|make|cmake|docker|kubectl|pip|uv|poetry|conda|"
    r"rg|grep|node|python|py"
    r")\b"
    r"|\bgit\s+(diff|log|show|blame|grep|rev-list|ls-files|reflog|shortlog)\b"
    r")"
)

# Never wrap: interactive, paging, streaming, trivial version checks, or already-wrapped.
SKIP_RE = re.compile(
    r"(?ix)("
    r"trimtok|"
    r"\bserve\b|--watch\b|\bwatch\b|tail\s+-f|get-content[^|]*-wait|-wait\b|"
    r"start-process|read-host|\bpause\b|docker\s+run|\bssh\b|\bscp\b|start-job|"
    r"\bnpm\s+(run\s+)?(start|dev)\b|npm\s+init\b|npm\s+login\b|"
    r"git\s+commit(?![^\n]*-m)|git\s+rebase\s+-i|git\s+add\s+-p|git\s+push\s+--force-with-lease\s*$|"
    r"python[^\n]*\s-i\b|(?:^|[;&|]\s*)(?:python|py)\s*$|"
    r"\b(python|py|node|npm|pnpm|git|cargo|go|dotnet)\s+(--version|-v|-V)\s*$|"
    r"while\s*\(|for\s*\(\s*;\s*;\s*\)"
    r")"
)

MAX_CMD = 4000


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()


def _script_dir() -> pathlib.Path:
    base = os.environ.get("PLUGIN_DATA") or tempfile.gettempdir()
    d = pathlib.Path(base) / "trimtok-agy-hooks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _write_script(
    command: str, *, session_id: str = "", transcript_path: str = ""
) -> pathlib.Path:
    meta = json.dumps(
        {"sid": session_id, "transcript": transcript_path, "raw_cmd": command},
        ensure_ascii=False,
    )
    body = (
        f"# __tt_meta__ {meta}\n"
        "$ErrorActionPreference = 'Continue'\n"
        f"{command}\n"
        "$__tt_code = 0\n"
        "if ($LASTEXITCODE -ne $null) { $__tt_code = $LASTEXITCODE }\n"
        "elseif (-not $?) { $__tt_code = 1 }\n"
        "exit $__tt_code\n"
    )
    path = _script_dir() / f"cmd_{int(time.time() * 1000)}_{os.getpid()}.ps1"
    path.write_text(body, encoding="utf-8")
    return path


def _strip(value: object) -> str:
    text = str(value or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def main() -> int:
    allow = {"decision": "allow"}
    try:
        if os.environ.get("TRIMTOK_AGY_DISABLE", "").strip() in {"1", "true", "yes"}:
            _emit(allow)
            return 0
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        call = data.get("toolCall") or {}
        if not isinstance(call, dict) or call.get("name") != "run_command":
            _emit(allow)
            return 0
        args = call.get("args") or {}
        command = _strip(args.get("CommandLine"))
        cwd = _strip(args.get("Cwd"))
        if not cwd:
            paths = data.get("workspacePaths") or []
            if isinstance(paths, (list, tuple)) and paths:
                cwd = _strip(paths[0])
            elif isinstance(paths, str):
                cwd = _strip(paths)
        cwd = cwd if cwd and pathlib.Path(cwd).is_dir() else os.getcwd()
        if (
            not command
            or len(command) > MAX_CMD
            or SKIP_RE.search(command)
            or not WRAP_RE.search(command)
        ):
            _emit(allow)
            return 0
        session_id = _strip(data.get("conversationId"))
        transcript_path = _strip(data.get("transcriptPath"))
        script = _write_script(
            command, session_id=session_id, transcript_path=transcript_path
        )
        # Single-quoted PowerShell call operator: survives agy wrapping this
        # string into `powershell -Command "..."` without quote escaping.
        rewritten = f"& '{sys.executable}' '{RUNNER}' '{script}' '{cwd}'"
        _emit({"decision": "allow", "overwrite": {"CommandLine": rewritten}})
        return 0
    except Exception:  # fail open: never block the agent on our bug
        _emit(allow)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
