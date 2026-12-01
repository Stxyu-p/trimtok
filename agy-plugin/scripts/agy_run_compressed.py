"""Execute a rewritten Antigravity `run_command` payload and compress its output.

Invoked by agy_pre_tool_use.py via PreToolUse `overwrite`:
    & "<python>" "agy_run_compressed.py" "<script.ps1>" "<cwd>"

Runs the original PowerShell command, compresses stdout+stderr with trimtok,
keeps the raw original in CCR, logs one usage row with surface="agy-hook", and
exits with the original command's exit code.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import time

MIN_CHARS = int(os.environ.get("TRIMTOK_AGY_MIN_CHARS", "2048") or 2048)

# Keep AGY's CCR + usage telemetry in its own sandbox-writable vault; never
# fall through to Hermes's ~/.trimtok just because the hook process lacks env.
AGY_TRIMTOK_DIR = r"C:\Users\gugmn\.gemini\antigravity\brain\trimtok_ccr"
os.environ.setdefault("TRIMTOK_DATA_DIR", AGY_TRIMTOK_DIR)


def _command_name(script_text: str) -> str:
    for line in script_text.splitlines():
        line = line.strip()
        if not line or line.startswith("$ErrorActionPreference"):
            continue
        token = line.split()[0].strip("\"'")
        stem = pathlib.Path(token).stem
        if stem and any(ch.isalpha() for ch in stem):
            return stem
        return "powershell"
    return "powershell"


def _log(command: str, raw: str, stats: dict, ms: float) -> None:
    try:
        from trimtok import VERSION, _terminal_shape, _usage

        before = len(raw)
        gate = stats.get("gate")
        after = int(stats.get("after_chars") or 0) if gate == "ok" else before
        if not after:
            after = before
        _usage(
            {
                "hook": "terminal",
                "surface": "agy-hook",
                "cmd": command,
                "kind": stats.get("kind"),
                "shape": _terminal_shape(stats),
                "gate": gate,
                "before": before,
                "after": after,
                "saved": max(0, before - after),
                "hash": str(stats.get("digest") or ""),
                "reason": stats.get("reason"),
                "ms": round(ms, 2),
            }
        )
    except Exception:
        pass


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("usage: agy_run_compressed.py <script.ps1> [cwd]\n")
        return 2
    script = pathlib.Path(sys.argv[1])
    cwd = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2].strip() else None
    try:
        text = script.read_text(encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(f"trimtok: cannot read wrapper script: {exc}\n")
        return 1

    started = time.perf_counter()
    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as exc:
        sys.stderr.write(f"trimtok: cannot start powershell: {exc}\n")
        return 1
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    combined = (proc.stdout or "") + (proc.stderr or "")
    command = _command_name(text)
    compressed, stats = combined, {}
    try:
        from trimtok import compress_terminal
        from trimtok import ccr

        compressed, stats = compress_terminal(
            command, combined, min_chars=MIN_CHARS, exit_code=proc.returncode
        )
        if stats.get("gate") == "ok" and not stats.get("lossless_tier0"):
            ref = ccr.put(combined)
            digest = stats.get("digest")
            if ref and digest:
                compressed = compressed.replace(f"#{digest}", ref)
            elif not ref:
                compressed = combined
    except Exception as exc:  # never lose the real output on a compressor bug
        sys.stderr.write(f"trimtok: compression skipped ({exc})\n")
        compressed = combined

    if compressed and not compressed.endswith("\n"):
        compressed += "\n"
    sys.stdout.write(compressed)
    sys.stdout.flush()
    _log(command, combined, stats, elapsed_ms)
    return int(proc.returncode or 0)


if __name__ == "__main__":
    raise SystemExit(main())
