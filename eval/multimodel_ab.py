"""Does compression keep the model as smart, across several models at once?

Same corpus, same prompts, same max_tokens, temperature 0. Each task is asked
twice per model -- once on the RAW tool output, once on the COMPRESSED view --
and scored against a ground-truth token. The point is the per-model delta, not
one headline number: a compressor that survives on a 120B model and collapses on
a 4B model is telling you where its margin actually is.

Any OpenAI-compatible endpoint works (9router locally, vLLM/Ollama on Colab):

    python eval/multimodel_ab.py --models qwen3.5:9b,qwen3.5:4b \
        --base-url http://localhost:11434/v1 --json out.json

Exit code 1 if any model loses a task it got right on raw input.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "eval"))

import e2e_llm as E  # noqa: E402


def build_prompt(task: dict, blob: str) -> str:
    return (f"Here is a tool result from an AI agent:\n\n```\n{blob[:20000]}\n```\n\n"
            f"Task: {task['query']}")


def run_model(model: str, tasks: list[dict], max_tokens: int, pause: float) -> dict:
    rows = []
    for t in tasks:
        item = t.get("payload")
        if item is None:
            rows.append({"id": t["id"], "error": "payload missing"})
            continue
        content = item["content"]
        comp, gate = E.compress(item)
        view = E.narrow(comp, content, t)
        cells = {}
        for arm, blob in (("raw", content), ("comp", view)):
            ans, p_tok, c_tok, secs = E.llm(model, t["system_note"], build_prompt(t, blob), max_tokens)
            cells[arm] = {
                "correct": any(x in ans for x in t["truth"]),
                "prompt_tokens": p_tok,
                "completion_tokens": c_tok,
                "seconds": round(secs, 2),
                "answer": ans.strip()[:80],
            }
            if pause:
                time.sleep(pause)
        rows.append({
            "id": t["id"], "gate": gate,
            "raw": cells["raw"], "comp": cells["comp"],
            "regression": cells["raw"]["correct"] and not cells["comp"]["correct"],
        })
    ok = [r for r in rows if "error" not in r]
    return {
        "model": model,
        "tasks": len(ok),
        "raw_correct": sum(1 for r in ok if r["raw"]["correct"]),
        "comp_correct": sum(1 for r in ok if r["comp"]["correct"]),
        "regressions": sum(1 for r in ok if r["regression"]),
        "gains": sum(1 for r in ok if r["comp"]["correct"] and not r["raw"]["correct"]),
        "tokens_raw": sum(r["raw"]["prompt_tokens"] for r in ok),
        "tokens_comp": sum(r["comp"]["prompt_tokens"] for r in ok),
        "seconds": round(sum(r["raw"]["seconds"] + r["comp"]["seconds"] for r in ok), 1),
        "rows": rows,
    }


def render(results: list[dict]) -> str:
    out = [
        "model x compression -- same corpus, same prompts, temp 0",
        "",
        f"{'model':34} {'ok/raw':>8} {'ok/comp':>8} {'regr':>5} {'gain':>5} {'tok raw':>9} {'tok comp':>9} {'saved':>7}",
    ]
    for r in results:
        saved = (1 - r["tokens_comp"] / r["tokens_raw"]) * 100 if r["tokens_raw"] else 0.0
        out.append(
            f"{r['model'][:34]:34} {r['raw_correct']:>4}/{r['tasks']:<3} "
            f"{r['comp_correct']:>4}/{r['tasks']:<3} {r['regressions']:>5} {r['gains']:>5} "
            f"{r['tokens_raw']:>9,} {r['tokens_comp']:>9,} {saved:>6.1f}%"
        )
    bad = [r for r in results if r["regressions"]]
    out.append("")
    if bad:
        out.append("REGRESSION: " + ", ".join(f"{r['model']} lost {r['regressions']}" for r in bad))
    else:
        out.append("PASS: every model answered every task it answered on raw input")
    return "\n".join(out)


def _hermes_key(name: str = "HERMES_CUSTOM_LOCALHOST_20128_API_KEY") -> str:
    """Read the proxy key from Hermes' .env so it never lands in argv or logs."""
    for p in (Path.home() / ".hermes" / ".env", Path.home() / "AppData" / "Local" / "hermes" / ".env"):
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip().startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", required=True, help="comma-separated model ids")
    ap.add_argument("--base-url", default="", help="OpenAI-compatible base, e.g. http://localhost:11434/v1")
    ap.add_argument("--api-key", default="", help="bearer token (usually empty for local servers)")
    ap.add_argument("--tasks", default=None, help="comma-separated task ids; default = all")
    ap.add_argument("--max", type=int, default=400)
    ap.add_argument("--pause", type=float, default=0.0, help="seconds between calls (rate limits)")
    ap.add_argument("--json", default="")
    a = ap.parse_args()

    if a.base_url:
        E.API = a.base_url.rstrip("/") + "/chat/completions"
    if a.api_key:
        E.KEY = a.api_key
    elif not E.KEY:
        E.KEY = _hermes_key()
    print(f"endpoint {E.API}  key {'set' if E.KEY else 'none'}")

    corpus = {}
    for p in sorted((ROOT / "eval" / "corpus").glob("*.json")):
        d = json.loads(p.read_text(encoding="utf-8"))
        corpus[d["id"]] = d
    tasks = E._mk_tasks()
    if a.tasks:
        chosen = set(a.tasks.split(","))
        tasks = [t for t in tasks if t["id"] in chosen]
    for t in tasks:
        t["payload"] = corpus.get(t["corpus"]) or corpus.get(t["corpus"] + ".py")

    results = []
    for model in [m.strip() for m in a.models.split(",") if m.strip()]:
        print(f"\n== {model}")
        try:
            results.append(run_model(model, tasks, a.max, a.pause))
        except Exception as exc:  # one bad model must not kill the matrix
            results.append({"model": model, "error": f"{type(exc).__name__}: {exc}",
                            "tasks": 0, "raw_correct": 0, "comp_correct": 0,
                            "regressions": 0, "gains": 0, "tokens_raw": 0, "tokens_comp": 0,
                            "seconds": 0, "rows": []})
            print(f"  ERROR {exc}")

    print("\n" + render(results))
    if a.json:
        Path(a.json).write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\n-> {a.json}")
    return 1 if any(r.get("regressions") for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
