# CoreLM

**Turn the ordinary PCs in an office into one private AI.** No GPU, no cloud, no main server.

Most office PCs sit idle for much of the day. CoreLM runs a language model on each one's CPU, joins them over the
local network, and shares the questions between them. If a PC is switched off in the middle of an answer, another one
finishes it. If someone needs their PC back, CoreLM steps aside.

It also works on a single PC.

## Quick start (Windows)

You need Python 3.10+, Node.js, and about 17 GB of disk for the full set of models.

```powershell
git clone https://github.com/Purush0tham/CoreLM.git
cd CoreLM
python -m venv .venv
.venv\Scripts\pip install -r server\requirements.txt
.venv\Scripts\python tools\fetch_assets.py
```

Then double-click `start.bat`. The first start builds the web app and opens http://localhost:7860.

1. **Tune**: press *Start tuning*, then *Serve*. Or press *Quick start* to skip measuring.
2. **Office**: press *Create office* on one PC and enter its join code on the others.
3. **Chat**: ask from any PC. Each answer shows which PC wrote it.

This GitHub repository uses SHA-256 object names, so cloning needs Git 2.29 or newer.

## Office mode: many PCs, one AI

Install CoreLM on each PC, press **Create office** on one and enter its join code on the others. There is no main PC:
each one finds the rest on the local network, and any of them can take a question.

- **Routing** (`routing.py`): easy questions go to whichever PC should finish first; hard ones favour bigger models.
- **Stepping back** (`presence.py`): a PC in use takes one outside question at a time. When its owner's programs
  need the CPU or RAM it takes none, and hands over what it was writing.
- **Takeover** (`office.py`): if a PC is switched off or steps back mid-answer, another continues from the last word.
- **Privacy** (`sealed.py`): traffic between PCs is encrypted (AES-GCM) with a key made from the join code. Only
  someone at a PC can change its settings. A browser opening CoreLM on *another* PC uses plain HTTP, so
  staff should open it on their own PC.

Measured with three instances on one laptop (0.8B model, 2 threads each):

| Event during an answer | Longest pause the reader saw |
|---|---|
| Owner takes the PC back | 0.5 s |
| CoreLM on that PC is killed | 0.6 s |
| PC freezes without closing the connection | 4.4 s |

Windows may ask to allow Python through the firewall: allow it on private networks. Discovery uses UDP port 7869; if
the network blocks it, enter another PC's address when joining.

## How each PC sets itself up

1. **Probe**: reads cores, SIMD extensions (AVX2/AVX-512), RAM and disk.
2. **Tune** (`server/corelm/tuner.py`):
   - Builds a grid of candidates (`planner.build_grid`): every quantisation of every model that fits in RAM, plus
     thread-count and micro-batch sweeps on the mid-size 4-bit model.
   - For each candidate, starts a `llama-server` on loopback, warms it up, and runs a mixed workload (short answer,
     explanation, code, long-text summary) to record decode tok/s, prefill tok/s, first-token time, peak RAM and CPU.
   - Scores accuracy on ARC-Easy and ARC-Challenge multiple-choice questions. Any quantisation that loses more than
     the allowed margin against its 8-bit sibling, or falls under the floor, is rejected (`planner.gate`).
   - Keeps only configurations on the speed/accuracy/RAM **Pareto frontier**, then ranks them by a weighted utility
     for the chosen objective (speed, balanced or accuracy). A lighter "lite" configuration is also chosen when one
     is at least 30% faster and both fit in RAM together (`planner.choose`).
   - Sweeps simulated concurrent users against the winner to find the largest number that still meets the latency
     targets (`planner.capacity`).
   - Compares the tuned setup with llama.cpp's own defaults on the same model.
3. **Serve** (`dispatch.py`, `governor.py`):
   - A FIFO slot gate per engine (continuous batching through llama.cpp parallel slots), with queue positions
     and wait estimates sent to the client.
   - A **load governor** combines p90 first-token time, median stream speed, queue depth and free RAM into one
     smoothed *pressure* value. Sustained pressure moves the service level `full → lite → shed` (lighter model,
     then shorter answers). Sustained calm moves it back. Every change is logged with its cause.
   - A supervisor restarts any engine that dies. The last plan is restored on boot.
4. **Chat UI** with streaming answers and **offline voice input** (faster-whisper small.en, int8 on CPU).
5. **Basic safety**: a system instruction plus a keyword screen for clearly harmful requests (`guard.py`).

### Example result

Full tuning on a laptop with a Ryzen 7 7735HS and 13 GB RAM, in `gentle` mode (51 minutes):

| Model | tok/s | Accuracy (100 ARC questions) | Outcome |
|---|---|---|---|
| Qwen3.5-0.8B Q4_K_M | 29.0 | 72% | lighter model for busy periods |
| **Qwen3.5-2B Q4_K_M** | **15.8** | **89%** | **chosen** |
| Qwen3.5-2B Q5_K_M | 12.9 | 91% | |
| Qwen3.5-2B Q8_0 | 10.0 | 87% | |
| Qwen3.5-4B Q5_K_M | 5.9 | 95% | |

The chosen setup kept 4 simulated users above 5 tok/s each. Against llama.cpp's defaults on the same model it was 6%
slower while using half the CPU (28% instead of 57%). The 4B Q4 and Q8 files were skipped for lack of free RAM. With
100 questions, differences of a few points are within the noise.

## Staying out of the way

CoreLM shares the computer with whatever else you are doing. **CPU use** in Settings picks how much it may take:

| Mode | Threads (8-core CPU) | Yields to other apps |
|---|---|---|
| `gentle` (default) | 4 for prompts and writing | yes |
| `balanced` | 6 for prompts and writing | yes |
| `full` | as tuned, up to all 16 | no |

Writing speed is limited by memory bandwidth rather than cores, so fewer threads cost little. Measured on a Ryzen 7
7735HS with Qwen3.5-2B Q4_K_M, one user:

| Threads (write / prompt) | tok/s | Prompt tok/s | Total CPU | CPU-seconds per token |
|---|---|---|---|---|
| 8 / 16 | 16.7 | 103 | 51% | 0.52 |
| 6 / 6 | 17.1 | 82 | 36% | 0.37 |
| **4 / 4** | **15.4** | **62** | **24%** | **0.28** |
| 2 / 2 | 9.6 | 36 | 12% | 0.22 |

Speculative decoding (`ngram-simple`, `ngram-mod`) was also measured and left out: it gave no overall gain here.

Tuning checks free RAM before and during every measurement, skips what does not fit at the moment, and saves after
each configuration. If it is cut off, starting it again within a week continues from the saved results.

## CPU inference techniques used

| Technique | Where |
|---|---|
| Weight quantisation (Q4_K_M / Q5_K_M / Q8_0) with an accuracy gate | `tuner.py`, `planner.gate` |
| Thread tuning under a CPU ceiling | `planner.thread_options`, `footprint.limits_for` |
| Below-normal priority, no busy-waiting (`--poll 0`) | `llama.Instance.launch`, `llama.Recipe.argv` |
| Model unloaded when idle, reloaded on the next question | `idle_sleep_s` setting |
| Bounded prompt cache (llama.cpp allows 8 GB by default) | `prompt_cache_mb` setting |
| Micro-batch size sweep for prompt processing | `planner.build_grid` |
| 8-bit KV cache + flash attention | `llama.Recipe.argv` (`kv_quant`) |
| Prompt-prefix caching (`cache_prompt`) | `llama.stream` |
| Continuous batching via parallel slots | `Recipe.slots`, `dispatch.Gate` |
| Admission control, fair queue, per-client limits | `dispatch.Dispatcher` |
| Adaptive degradation under load | `governor.py` |

## Status and limits

- Office mode has been tested with three instances on one laptop, not yet on separate PCs over a real network.
- "Easy" and "hard" questions are told apart by simple rules. A small fine-tuned model is planned to replace them.
- Company documents and meeting notes are planned, not built.
- Anyone with the join code can join. To shut out a PC that has it, create a new office with a new code.
- The safety filter is basic, and small models make mistakes. Check important answers.

## Layout

```
CoreLM/
  server/corelm/
    office.py, routing.py, presence.py, sealed.py     many PCs as one
    tuner.py, planner.py, probe.py, catalog.py        measuring and choosing a setup
    llama.py, dispatch.py, governor.py, footprint.py  running engines, queueing, staying light
    app.py, guard.py, voice.py, store.py, hub.py, config.py
  server/tests/    unit tests
  web/             React + Vite + Tailwind (Chat, Office, Tune, Monitor, Settings)
  tools/           fetch_assets.py (engine, models, eval sets, voice model)
  assets/, state/  downloads, database and logs (git-ignored)
```

Run the tests with `.venv\Scripts\python -m pytest server\tests`.

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/status` | engines, service level, active plan, tuning progress |
| GET | `/api/hardware`, `/api/models` | probe results and the model catalogue |
| POST | `/api/tune` `{depth: quick\|full}` | start auto-tuning; `/api/tune/stop`, `/api/tune/report` |
| POST | `/api/plan/apply` `{objective}` | serve the tuned choice (objective can change without re-measuring) |
| POST | `/api/plan/quickstart` | serve a sensible untuned default immediately |
| POST | `/api/chat` | streaming chat (SSE): `queued`, `start`, `delta`, `end`, `refused`, `error` |
| POST | `/api/voice` | multipart audio → text |
| GET | `/api/live` | SSE stream of telemetry ticks, level changes, journal entries |
| POST/DELETE | `/api/load` | synthetic users to watch the governor react |
| GET/PUT | `/api/settings`, PUT `/api/level` | targets, objective, CPU mode, idle unload, KV precision, blocklist; pin a level |
| GET | `/api/office` | PCs in the office and what each is doing (the join code only on the PC itself) |
| POST | `/api/office/create` `{name}`, `/join` `{code, address?}`, `/leave` | set up or leave an office |
| PUT | `/api/office/paused` `{paused}` | stop or resume lending this PC |
| POST | `/api/office/hello`, `/api/office/run` | encrypted PC-to-PC traffic |

Other devices on the network can only read status, chat and use voice; everything else answers only on the PC itself.

## Licence and credit

Copyright (C) 2026 M J Purushotham Gowda

CoreLM is free software under the [GNU Affero General Public License v3.0](LICENSE), without any warranty. In short
(the licence text is what counts):

- You may use, study, change and share it, including at work.
- Keep the copyright and licence notices.
- If you share a changed version, or let others use one over a network, offer them its source code under the same
  licence. The *Source code* link in the app is there for this: point it at your version.

**Credit:** "Based on CoreLM by M J Purushotham Gowda, https://github.com/Purush0tham/CoreLM".

**Contributing:** open an issue to discuss an idea first, then send a pull request. Contributions are accepted under
the same licence.

## Licences of downloaded assets

llama.cpp (MIT), Qwen3.5 GGUFs from unsloth (Apache-2.0), ARC (CC-BY-SA-4.0), faster-whisper small.en (MIT).
