"""Multi-model compression A/B on a Colab GPU VM.

Runs the same corpus through several open-weight models, once on the raw tool
output and once on the compressed view, and prints a per-model matrix.

    colab run --gpu T4 --timeout 7200 eval/colab_multimodel.py

ASCII only: colab run on a Windows Thai host decodes the script with the system
codepage, so any non-ASCII byte aborts the session before it starts.
No apt-get: it hangs on Colab (dpkg lock / mirror timeout).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = "https://github.com/Stxyu-p/trimtok.git"
WORK = Path("/content/trimtok")
PORT = 8000
MAX_LEN = 32768          # the largest corpus payload is ~26k tokens
HEALTH_TIMEOUT = 1200    # 19GB download + vllm install can exceed 10 min

# (hf id, quantization, why this one)
MODELS = [
    ("Qwen/Qwen3.5-9B", "bitsandbytes", "AA-LCR 63.0 / LongBench-v2 55.2, beats 120B on long context"),
    ("Qwen/Qwen3.5-4B", "bitsandbytes", "AA-LCR 57.0, different size class = different sensitivity"),
]


def sh(cmd: list[str], check: bool = True) -> int:
    print("$", " ".join(cmd), flush=True)
    return subprocess.call(cmd) if check else subprocess.call(cmd)


def on_colab() -> bool:
    return Path("/content").is_dir()


def bootstrap() -> None:
    if not on_colab():
        print("not on Colab: run eval/multimodel_ab.py against your own endpoint")
        return
    if not WORK.is_dir():
        sh(["git", "clone", "--depth", "1", REPO, str(WORK)])
    sh([sys.executable, "-m", "pip", "install", "-q", "-e", f"{WORK}[multilang]"])
    sh([sys.executable, "-m", "pip", "install", "-q", "vllm"])


def wait_health(timeout: int = HEALTH_TIMEOUT) -> bool:
    url = f"http://127.0.0.1:{PORT}/v1/models"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(5)
    return False


def serve(model: str, quant: str) -> subprocess.Popen | None:
    cmd = [
        sys.executable, "-m", "vllm.entrypoints.openai.api_server",
        "--model", model,
        "--port", str(PORT),
        "--max-model-len", str(MAX_LEN),
        "--gpu-memory-utilization", "0.90",
        "--disable-log-requests",
    ]
    if quant:
        cmd += ["--quantization", quant]
    print("$", " ".join(cmd), flush=True)
    proc = subprocess.Popen(cmd)  # stream, never capture: captured output looks hung
    if not wait_health():
        proc.terminate()
        return None
    return proc


def run_matrix(models: list[str], out_json: Path) -> int:
    return sh([
        sys.executable, str(WORK / "eval" / "multimodel_ab.py"),
        "--models", ",".join(models),
        "--base-url", f"http://127.0.0.1:{PORT}/v1",
        "--json", str(out_json),
    ], check=False)


def main() -> int:
    bootstrap()
    if not on_colab():
        return 2
    os.chdir(WORK)

    results: list[str] = []
    for model, quant, why in MODELS:
        print(f"\n=== {model}  ({why})", flush=True)
        proc = serve(model, quant)
        if proc is None:
            results.append(f"{model}: FAILED TO START")
            continue
        try:
            rc = run_matrix([model], Path("/content") / "mm_result.json")
            results.append(f"{model}: {'PASS' if rc == 0 else 'REGRESSION'}")
            if Path("/content/mm_result.json").is_file():
                shutil.copy("/content/mm_result.json", f"/content/mm_{model.split('/')[-1]}.json")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=60)
            except Exception:
                proc.kill()
            time.sleep(10)  # let VRAM free before the next model

    print("\n=== SUMMARY ===", flush=True)
    for line in results:
        print(line, flush=True)
    print("\nartifacts: /content/mm_*.json", flush=True)
    return 0 if all("PASS" in r for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
