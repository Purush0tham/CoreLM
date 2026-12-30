"""Download everything CoreLM needs to run offline.

    python tools/fetch_assets.py            # engine + all models + eval sets
    python tools/fetch_assets.py --only engine,evals

Files land in assets/ (git-ignored). Each download resumes if interrupted,
and a manifest with SHA-256 hashes is written to assets/manifest.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

HOME = Path(__file__).resolve().parents[1]
ASSETS = HOME / "assets"

LLAMA_BUILD = "b12521"
LLAMA_ZIP = f"llama-{LLAMA_BUILD}-bin-win-cpu-x64.zip"
LLAMA_URL = f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_BUILD}/{LLAMA_ZIP}"

# family -> quantisations to fetch. Q8_0 is the accuracy yardstick for each family.
MODEL_GRID = {
    "Qwen3.5-0.8B": ["Q4_K_M", "Q5_K_M", "Q8_0"],
    "Qwen3.5-2B": ["Q4_K_M", "Q5_K_M", "Q8_0"],
    "Qwen3.5-4B": ["Q4_K_M", "Q5_K_M", "Q8_0"],
}
HF = "https://huggingface.co"

EVAL_SOURCES = {
    "arc_easy": ("allenai/ai2_arc", "ARC-Easy", "test"),
    "arc_challenge": ("allenai/ai2_arc", "ARC-Challenge", "test"),
}
EVAL_ROWS = 100

VOICE_REPO = "Systran/faster-whisper-small.en"
VOICE_FILES = ["config.json", "model.bin", "tokenizer.json", "vocabulary.txt"]


def say(msg: str) -> None:
    print(msg, flush=True)


def pull(url: str, dest: Path, attempts: int = 60) -> Path:
    """Resumable download; network hiccups are retried and continue where they stopped."""
    for n in range(1, attempts + 1):
        try:
            return _pull_once(url, dest)
        except (OSError, TimeoutError) as ex:
            if n == attempts:
                raise
            wait = min(60, 5 * n)
            say(f"  {dest.name}: {type(ex).__name__}, retrying in {wait}s ({n}/{attempts})")
            time.sleep(wait)
    return dest


def _pull_once(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    if dest.exists():
        say(f"  have {dest.name}")
        return dest
    have = part.stat().st_size if part.exists() else 0
    req = urllib.request.Request(url, headers={"User-Agent": "corelm-fetch/1.0"})
    if have:
        req.add_header("Range", f"bytes={have}-")
    with urllib.request.urlopen(req, timeout=60) as resp:
        if have and resp.status != 206:
            have = 0  # server ignored the range; start over
        total = int(resp.headers.get("Content-Length", 0)) + have
        mode = "ab" if have else "wb"
        done, last = have, 0.0
        with open(part, mode) as fh:
            while chunk := resp.read(1 << 20):
                fh.write(chunk)
                done += len(chunk)
                if time.time() - last > 2:
                    pct = f"{100 * done / total:5.1f}%" if total else ""
                    say(f"  {dest.name}: {done / 2**30:.2f} GB {pct}")
                    last = time.time()
    if total and done < total:
        # the server closed the stream early; keep the .part and let pull() resume it
        raise ConnectionError(f"stream ended at {done} of {total} bytes")
    part.replace(dest)
    say(f"  got  {dest.name} ({dest.stat().st_size / 2**20:.0f} MB)")
    return dest


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(1 << 22):
            h.update(block)
    return h.hexdigest()


def get_engine(manifest: dict) -> None:
    say(f"engine: llama.cpp {LLAMA_BUILD} (CPU, x64)")
    target = ASSETS / "engine"
    exe = target / "llama-server.exe"
    if not exe.exists():
        z = pull(LLAMA_URL, ASSETS / "downloads" / LLAMA_ZIP)
        with zipfile.ZipFile(z) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                out = target / Path(member.filename).name  # flatten any sub-folder
                out.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(out, "wb") as dst:
                    shutil.copyfileobj(src, dst)
    manifest["engine"] = {"build": LLAMA_BUILD, "source": LLAMA_URL, "exe": str(exe.relative_to(HOME))}


def get_models(manifest: dict) -> None:
    for family, quants in MODEL_GRID.items():
        for q in quants:
            name = f"{family}-{q}.gguf"
            url = f"{HF}/unsloth/{family}-GGUF/resolve/main/{name}"
            say(f"model: {name}")
            path = pull(url, ASSETS / "models" / name)
            entry = manifest.setdefault("models", {}).get(name, {})
            if entry.get("bytes") != path.stat().st_size:
                entry = {"family": family, "quant": q, "bytes": path.stat().st_size,
                         "sha256": sha256(path), "source": url, "licence": "Apache-2.0"}
            manifest["models"][name] = entry


def get_evals(manifest: dict) -> None:
    out_dir = ASSETS / "evals"
    out_dir.mkdir(parents=True, exist_ok=True)
    for key, (ds, cfg, split) in EVAL_SOURCES.items():
        dest = out_dir / f"{key}.json"
        say(f"eval set: {key}")
        if not dest.exists():
            url = (f"https://datasets-server.huggingface.co/rows?dataset={ds}&config={cfg}"
                   f"&split={split}&offset=0&length={EVAL_ROWS}")
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "corelm-fetch/1.0"}), timeout=60) as r:
                rows = json.load(r)["rows"]
            items = []
            for row in rows:
                rec = row["row"]
                labels = rec["choices"]["label"]
                if rec["answerKey"] not in labels:
                    continue
                items.append({"q": rec["question"], "options": rec["choices"]["text"],
                              "answer": labels.index(rec["answerKey"])})
            dest.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        manifest.setdefault("evals", {})[key] = {"source": f"{ds}/{cfg}/{split}", "file": str(dest.relative_to(HOME))}


def get_voice(manifest: dict) -> None:
    say(f"voice: {VOICE_REPO}")
    for f in VOICE_FILES:
        pull(f"{HF}/{VOICE_REPO}/resolve/main/{f}", ASSETS / "voice" / "small.en" / f)
    manifest["voice"] = {"source": f"{HF}/{VOICE_REPO}", "dir": "assets/voice/small.en", "licence": "MIT"}


STEPS = {"engine": get_engine, "evals": get_evals, "voice": get_voice, "models": get_models}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default=",".join(STEPS), help="comma list of: " + ", ".join(STEPS))
    args = ap.parse_args()
    ASSETS.mkdir(exist_ok=True)
    mpath = ASSETS / "manifest.json"
    manifest = json.loads(mpath.read_text()) if mpath.exists() else {}
    for step in args.only.split(","):
        STEPS[step.strip()](manifest)
        mpath.write_text(json.dumps(manifest, indent=2))
    say("all done")


if __name__ == "__main__":
    sys.exit(main())
