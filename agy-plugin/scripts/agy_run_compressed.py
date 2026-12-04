"""Execute a rewritten Antigravity `run_command` payload and compress its output.

Invoked by agy_pre_tool_use.py via PreToolUse `overwrite`:
    & "<python>" "agy_run_compressed.py" "<script.ps1>" "<cwd>"

Capabilities:
  * Fast-path direct execution for simple native CLI commands (skips nested PowerShell)
  * Adaptive context pressure derived from AGY transcript size
  * Persistent cross-turn command delta keyed by AGY conversationId + command
  * Sandbox-aware CCR + usage vault fallback (%TEMP%/trimtok_ccr when brain/ is read-only)
  * Automatic cleanup of ephemeral cmd_*.ps1 wrapper scripts
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

MIN_CHARS = int(os.environ.get("TRIMTOK_AGY_MIN_CHARS", "2048") or 2048)
# ~600 KB transcript roughly maps to high context pressure (~150K tokens).
PRESSURE_FULL_BYTES = int(os.environ.get("TRIMTOK_AGY_PRESSURE_BYTES", "600000") or 600000)

# Prefer AGY's dedicated CCR vault when writable; inside AGY Standard Sandbox
# (where brain/trimtok_ccr is outside the conversation's writable scope), fall
# back to a sandbox-writable temp directory so compression stays lossless and
# telemetry never pollutes command output with PermissionError.
AGY_TRIMTOK_DIR = os.environ.get("TRIMTOK_AGY_DIR") or str(Path.home() / ".gemini" / "antigravity" / "brain" / "trimtok_ccr")

_PRELUDE_CMDS = frozenset(
    {
        "cd",
        "sl",
        "set-location",
        "pushd",
        "push-location",
        "popd",
        "pop-location",
        "chcp",
        "clear",
        "cls",
        "clear-host",
    }
)

# PowerShell / shell metacharacters that require running through PowerShell.
_SHELL_META_RE = re.compile(r"[\r\n|;&><$`(){}*?]")


def _is_writable_dir(path: pathlib.Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / f".tt_probe_{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _configure_data_dir() -> pathlib.Path:
    preferred = pathlib.Path(os.environ.get("TRIMTOK_DATA_DIR") or AGY_TRIMTOK_DIR)
    if _is_writable_dir(preferred):
        os.environ["TRIMTOK_DATA_DIR"] = str(preferred)
        return preferred
    fallback = pathlib.Path(tempfile.gettempdir()) / "trimtok_ccr"
    _is_writable_dir(fallback)
    os.environ["TRIMTOK_DATA_DIR"] = str(fallback)
    return fallback


DATA_DIR = _configure_data_dir()


def _parse_meta(script_text: str) -> dict[str, str]:
    first_line = script_text.splitlines()[0] if script_text else ""
    prefix = "# __tt_meta__ "
    if first_line.startswith(prefix):
        try:
            obj = json.loads(first_line[len(prefix) :])
            if isinstance(obj, dict):
                return {str(k): str(v or "") for k, v in obj.items()}
        except Exception:
            pass
    return {}


def _compute_pressure(transcript_path: str) -> float:
    if not transcript_path:
        return 0.0
    try:
        size = pathlib.Path(transcript_path).stat().st_size
        if size <= 0 or PRESSURE_FULL_BYTES <= 0:
            return 0.0
        return round(min(1.0, size / float(PRESSURE_FULL_BYTES)), 3)
    except OSError:
        return 0.0


def _try_native_argv(raw_cmd: str) -> list[str] | None:
    """Return direct argv if raw_cmd is a simple single-line native CLI command."""
    cmd = (raw_cmd or "").strip()
    if not cmd or _SHELL_META_RE.search(cmd):
        return None
    try:
        tokens = shlex.split(cmd, posix=False)
    except ValueError:
        return None
    if not tokens:
        return None
    cleaned: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in "\"'":
            cleaned.append(tok[1:-1])
        else:
            cleaned.append(tok)
    exe = cleaned[0]
    # Avoid PowerShell cmdlets / aliases (e.g. Verb-Noun) or drive-relative scripts.
    if "-" in pathlib.Path(exe).stem and not exe.lower().endswith((".exe", ".cmd", ".bat")):
        return None
    resolved = shutil.which(exe)
    if not resolved:
        return None
    # Skip .ps1 scripts: they must run via PowerShell.
    if resolved.lower().endswith(".ps1"):
        return None
    cleaned[0] = resolved
    return cleaned


def _split_top_level_segments(command: str) -> list[str]:
    """Split a command on `;` or `&&` only outside single/double quotes."""
    out: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote and (i == 0 or command[i - 1] != "`"):
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch == ";" or ch == "\n":
            out.append("".join(buf))
            buf = []
            i += 1
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            out.append("".join(buf))
            buf = []
            i += 2
            continue
        buf.append(ch)
        i += 1
    if buf:
        out.append("".join(buf))
    return out


def _command_name(script_text: str, raw_cmd: str = "") -> str:
    """Extract the real target command, skipping PowerShell setup/cd preludes."""
    source = raw_cmd.strip() or script_text
    candidates: list[str] = []
    for segment in _split_top_level_segments(source):
        seg = segment.strip()
        if (
            not seg
            or seg.startswith("#")
            or seg.startswith("$ErrorActionPreference")
            or seg.startswith("$__tt_code")
            or seg.startswith("if ($LASTEXITCODE")
            or seg.startswith("elseif (-not $?)")
            or seg.startswith("exit $__tt_code")
        ):
            continue
        # Skip variable assignments / env setups like `$env:FOO = 'bar'`
        if re.match(r"^\$[A-Za-z0-9_:]+\s*=", seg):
            continue
        # Strip leading PowerShell call operator `& `
        if seg.startswith("& "):
            seg = seg[2:].strip()
        if not seg:
            continue
        token = seg.split()[0].strip("\"'")
        stem = pathlib.Path(token).stem
        if not stem or not any(ch.isalpha() for ch in stem):
            continue
        candidates.append(stem)
        if stem.lower() not in _PRELUDE_CMDS:
            return stem
    return candidates[-1] if candidates else "powershell"


def _plugin_version() -> str:
    try:
        meta = json.loads((pathlib.Path(__file__).resolve().parents[1] / "plugin.json").read_text(encoding="utf-8"))
        return str(meta.get("version") or "0.0.0")
    except Exception:
        return "0.0.0"


def _prune_stale_files(directory: pathlib.Path, pattern: str, max_age_secs: float) -> None:
    try:
        cutoff = time.time() - max_age_secs
        for p in directory.glob(pattern):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _delta_file(session_id: str, norm_cmd: str) -> pathlib.Path:
    digest = hashlib.sha1(f"{session_id}|{norm_cmd}".encode("utf-8", "replace")).hexdigest()[:16]
    d = DATA_DIR / "agy_delta"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{digest}.json"


def _seed_delta_state(session_id: str, command: str) -> tuple[str, pathlib.Path] | None:
    """Load prior snapshot for (session_id, command) into StatefulDeltaEngine."""
    if not session_id or not command:
        return None
    try:
        from trimtok import delta_engine as de

        norm_cmd = de._normalize_command(command)
        path = _delta_file(session_id, norm_cmd)
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
            prev_text = saved.get("text")
            prev_turns = int(saved.get("turns") or 0)
            if isinstance(prev_text, str) and prev_text:
                lines = [ln.rstrip("\r") for ln in prev_text.split("\n")]
                faults = [ln for ln in dict.fromkeys(lines) if de.is_important(ln)]
                key = (str(session_id), norm_cmd)
                with de._ENGINE._lock:
                    de._ENGINE._state[key] = (prev_text, lines, faults)
                    de._ENGINE._turns[key] = prev_turns
        return norm_cmd, path
    except Exception:
        return None


def _persist_delta_state(session_id: str, norm_cmd: str, path: pathlib.Path) -> None:
    """Persist updated snapshot + consecutive delta turn count for next invocation."""
    try:
        from trimtok import delta_engine as de

        key = (str(session_id), norm_cmd)
        with de._ENGINE._lock:
            entry = de._ENGINE._state.get(key)
            turns = int(de._ENGINE._turns.get(key, 0))
        if not entry:
            return
        raw_text = entry[0]
        if not isinstance(raw_text, str) or len(raw_text) > de._MAX_SNAPSHOT_CHARS:
            return
        payload = json.dumps({"text": raw_text, "turns": turns}, ensure_ascii=False)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)
        _prune_stale_files(path.parent, "*.json", 86_400.0)
    except Exception:
        pass


def _log_fast(command: str, before: int, ms: float) -> None:
    """Zero-import telemetry write for passthrough_small (avoids ~550ms trimtok import)."""
    try:
        row = {
            "hook": "terminal",
            "surface": "agy-hook",
            "cmd": command,
            "kind": None,
            "shape": "mixed",
            "gate": "passthrough_small",
            "before": before,
            "after": before,
            "saved": 0,
            "hash": "",
            "reason": "below_min_chars",
            "ms": round(ms, 2),
            "ts": int(time.time()),
            "version": _plugin_version(),
        }
        with (DATA_DIR / "usage.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _log(command: str, raw: str, stats: dict, ms: float) -> None:
    try:
        from trimtok import _terminal_shape, _usage

        before = len(raw)
        gate = stats.get("gate")
        after = int(stats.get("after_chars") or 0) if gate == "ok" else before
        if not after:
            after = before
        # Never let telemetry I/O warnings leak into tool stdout/stderr.
        with contextlib.redirect_stderr(io.StringIO()):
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
        try:
            text = script.read_text(encoding="utf-8")
        except OSError as exc:
            sys.stderr.write(f"trimtok: cannot read wrapper script: {exc}\n")
            return 1

        meta = _parse_meta(text)
        raw_cmd = meta.get("raw_cmd", "")
        session_id = meta.get("sid", "")
        pressure = _compute_pressure(meta.get("transcript", ""))

        native_argv = _try_native_argv(raw_cmd)
        if native_argv:
            exec_cmd = native_argv
        else:
            exec_cmd = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script),
            ]

        try:
            proc = subprocess.run(
                exec_cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as exc:
            sys.stderr.write(f"trimtok: cannot start command: {exc}\n")
            return 1

        combined = (proc.stdout or "") + (proc.stderr or "")
        command = _command_name(text, raw_cmd=raw_cmd)
        delta_cmd = raw_cmd or command
        compressed, stats = combined, {}
        compress_started = time.perf_counter()
        if len(combined) < MIN_CHARS:
            compress_ms = (time.perf_counter() - compress_started) * 1000.0
            if compressed and not compressed.endswith("\n"):
                compressed += "\n"
            sys.stdout.write(compressed)
            sys.stdout.flush()
            _log_fast(command, len(combined), compress_ms)
            return int(proc.returncode or 0)
        try:
            from trimtok import ccr, compress_terminal

            delta_ctx = _seed_delta_state(session_id, delta_cmd)
            compressed, stats = compress_terminal(
                delta_cmd,
                combined,
                min_chars=MIN_CHARS,
                session_id=session_id,
                delta_enabled=bool(session_id),
                pressure=pressure,
                exit_code=proc.returncode,
            )
            if delta_ctx is not None:
                _persist_delta_state(session_id, delta_ctx[0], delta_ctx[1])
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
        compress_ms = (time.perf_counter() - compress_started) * 1000.0

        if compressed and not compressed.endswith("\n"):
            compressed += "\n"
        sys.stdout.write(compressed)
        sys.stdout.flush()
        _log(command, combined, stats, compress_ms)
        return int(proc.returncode or 0)
    finally:
        # Clean up ephemeral hook wrapper scripts so temp dir never accumulates clutter.
        if script.parent.name == "trimtok-agy-hooks" and script.name.startswith("cmd_"):
            try:
                script.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
