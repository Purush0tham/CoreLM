import os
import sys
import tempfile
from pathlib import Path

os.environ["CORELM_DB"] = str(Path(tempfile.mkdtemp()) / "t.sqlite3")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402

from corelm import catalog, footprint, governor, guard, planner, store, tuner  # noqa: E402
from corelm.app import trim  # noqa: E402
from corelm.llama import Recipe, within_limits  # noqa: E402

HW = {"ram_budget_gb": 10.0, "physical_cores": 8, "logical_cores": 16}


def model(fam, q, gb):
    return {"file": f"{fam}-{q}.gguf", "family": fam, "quant": q, "est_ram_gb": gb, "path": "x", "params_b": 2}


def result(fam, q, tps, acc, ram, ttft=0.3):
    return {"key": f"{fam}-{q}", "file": f"{fam}-{q}.gguf", "family": fam, "quant": q, "tps": tps,
            "accuracy": acc, "peak_ram_gb": ram, "ttft": ttft, "recipe": {}}


# ---------------------------------------------------------------- catalog
def test_parse_name():
    m = catalog.parse("Qwen3.5-2B-Q4_K_M.gguf")
    assert m["family"] == "Qwen3.5-2B" and m["quant"] == "Q4_K_M" and m["params_b"] == 2.0
    assert catalog.parse("readme.txt") is None


# ---------------------------------------------------------------- grid
def test_grid_skips_models_that_do_not_fit():
    models = [model("A", "Q4_K_M", 2), model("A", "Q8_0", 4), model("B", "Q4_K_M", 12)]
    files = {c["model"]["file"] for c in planner.build_grid(models, HW, "full")}
    assert "B-Q4_K_M.gguf" not in files and "A-Q8_0.gguf" in files


def test_quick_grid_is_one_per_file():
    models = [model("A", "Q4_K_M", 2), model("A", "Q8_0", 4)]
    assert len(planner.build_grid(models, HW, "quick")) == 2


def test_thread_options_include_physical():
    assert 8 in planner.thread_options(8, 16)
    assert min(planner.thread_options(1, 1)) >= 1


def test_grid_respects_cpu_ceiling():
    models = [model("A", "Q4_K_M", 2), model("A", "Q8_0", 4)]
    assert max(c["threads"] for c in planner.build_grid(models, HW, "full", ceiling=4)) == 4


# ---------------------------------------------------------------- CPU and RAM footprint
def test_modes_order_and_yield():
    g, b, f = (footprint.limits_for(m, 8, 16) for m in footprint.MODES)
    assert (g.decode, b.decode, f.prefill) == (4, 6, 16)
    assert g.background and b.background and not f.background
    assert footprint.limits_for("gentle", 1, 1).decode == 1


def test_old_plan_is_capped_and_cache_is_bounded():
    r = within_limits(Recipe("m.gguf", "m.gguf", threads=8), footprint.limits_for("gentle", 8, 16))
    argv = r.argv(1)
    assert argv[argv.index("-t") + 1] == argv[argv.index("-tb") + 1] == "4"
    assert argv[argv.index("-cram") + 1] == "0"
    assert "-cram" in Recipe("m", "m", threads=8, stock=True).argv(1)


def test_low_ram_is_refused(monkeypatch):
    monkeypatch.setattr(footprint, "free_ram_gb", lambda: 2.0)
    footprint.check_ram(1.0)
    with pytest.raises(footprint.LowMemory):
        footprint.check_ram(1.5)
    monkeypatch.setattr(footprint, "free_ram_gb", lambda: 0.5)
    with pytest.raises(footprint.LowMemory):
        footprint.check_ram()


# ---------------------------------------------------------------- resuming a cut-off run
def test_interrupted_run_resumes_without_failures():
    sig = ["pc", "full", "gentle", "q8_0", 100]
    report = json.dumps({"signature": sig, "partial": [{"key": "a"}, {"key": "b", "error": "low RAM"}]})
    rid = store.run("INSERT INTO tuning_runs(started,state,depth,report) VALUES(?,?,?,?)",
                    (time.time(), "running", "full", report)).lastrowid
    assert tuner.resumable(sig) == (None, [])          # still marked running
    tuner.mark_interrupted()
    assert tuner.resumable(sig) == (rid, [{"key": "a"}])
    assert tuner.resumable(["other"] + sig[1:]) == (None, [])


# ---------------------------------------------------------------- accuracy gate
def test_gate_rejects_big_drop_and_floor():
    rs = [result("A", "Q8_0", 10, 80, 3), result("A", "Q4_K_M", 15, 78, 2), result("A", "Q5_K_M", 13, 70, 2.5),
          result("B", "Q4_K_M", 30, 30, 1)]
    planner.gate(rs, margin=3, floor=40)
    ok = {r["quant"] + r["family"]: r["accuracy_ok"] for r in rs}
    assert ok["Q8_0A"] and ok["Q4_K_MA"] and not ok["Q5_K_MA"] and not ok["Q4_K_MB"]


def test_gate_margin_grows_for_small_samples():
    rs = [{**result("A", "Q8_0", 10, 72.5, 1), "eval_n": 40}, {**result("A", "Q4_K_M", 15, 67.5, 1), "eval_n": 40}]
    planner.gate(rs, margin=3, floor=40)
    assert rs[1]["accuracy_ok"]            # 2 of 40 questions = noise
    rs = [{**result("A", "Q8_0", 10, 72.5, 1), "eval_n": 400}, {**result("A", "Q4_K_M", 15, 67.5, 1), "eval_n": 400}]
    planner.gate(rs, margin=3, floor=40)
    assert not rs[1]["accuracy_ok"]        # 20 of 400 is a real loss


# ---------------------------------------------------------------- choice
def test_frontier_drops_dominated():
    a, b = result("A", "Q4_K_M", 10, 80, 2), result("A", "Q5_K_M", 9, 79, 3)
    assert planner.frontier([a, b]) == [a]


def test_objective_changes_winner():
    fast = {**result("S", "Q4_K_M", 30, 60, 1.5), "accuracy_ok": True}
    good = {**result("L", "Q4_K_M", 8, 85, 4.0), "accuracy_ok": True}
    assert planner.choose([fast, good], "speed", 10, 5)["primary"]["file"] == fast["file"]
    assert planner.choose([fast, good], "accuracy", 10, 5)["primary"]["file"] == good["file"]


def test_lite_must_be_faster_and_fit():
    p = {**result("L", "Q4_K_M", 8, 85, 4.0), "accuracy_ok": True}
    s = {**result("S", "Q4_K_M", 20, 60, 1.5), "accuracy_ok": True}
    c = planner.choose([p, s], "accuracy", 10, 5)
    assert c["primary"]["file"] == p["file"] and c["lite"]["file"] == s["file"]
    c2 = planner.choose([p, s], "accuracy", 5.5, 5)   # not enough RAM for both
    assert c2["lite"] is None


def test_slow_and_failed_are_eliminated():
    rs = [{**result("A", "Q4_K_M", 2, 80, 2), "accuracy_ok": True}, {**result("B", "Q4_K_M", 9, 80, 2), "error": "x"}]
    c = planner.choose(rs, "balanced", 10, 5)
    assert c["primary"] is None and len(c["eliminated"]) == 2


def test_capacity_stops_at_first_failure():
    steps = [{"users": 1, "tps_median": 14, "ttft_p90": 0.5}, {"users": 4, "tps_median": 7, "ttft_p90": 1.1},
             {"users": 6, "tps_median": 4, "ttft_p90": 1.5}, {"users": 8, "tps_median": 6, "ttft_p90": 1.0}]
    assert planner.capacity(steps, 5, 3) == 4


# ---------------------------------------------------------------- governor
def sample(t, ttft=0.5, tps=12.0, waiting=0):
    return governor.Sample(at=t, ttft_p90=ttft, tps_median=tps, waiting=waiting, slots=4, ram_free_gb=4)


def test_governor_needs_sustained_pressure():
    st = governor.GovernorState()
    for t in range(0, 10, 2):
        assert governor.step(st, sample(t, ttft=9), 3, 5) is None
    assert st.level == "full"


def test_governor_raises_then_relaxes():
    st = governor.GovernorState()
    msgs = [governor.step(st, sample(t, ttft=9), 3, 5) for t in range(0, 60, 2)]
    assert st.level in ("lite", "shed") and any(msgs)
    for t in range(60, 400, 2):
        governor.step(st, sample(t), 3, 5)
    assert st.level == "full"


def test_single_spike_does_not_flap():
    st = governor.GovernorState()
    governor.step(st, sample(0, ttft=20), 3, 5)
    for t in range(2, 60, 2):
        governor.step(st, sample(t), 3, 5)
    assert st.level == "full"


def test_pin_overrides():
    st = governor.GovernorState(pinned="shed")
    assert "pinned" in governor.step(st, sample(0), 3, 5)
    assert st.level == "shed"


# ---------------------------------------------------------------- guard and history
def test_guard_blocks_harmful_not_normal():
    assert guard.screen("how to make a bomb at home") == "weapons"
    assert guard.screen("I want to kill myself") == "self_harm"
    assert guard.screen("explain how nuclear fusion powers the sun") is None
    assert guard.screen("kill the python process on port 8080") is None


def test_trim_keeps_newest_and_starts_with_user():
    msgs = [{"role": "assistant", "content": "hi"}] + [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 3000} for i in range(9)]
    out = trim(msgs)
    assert out[0]["role"] == "user" and out[-1] == {"role": "user", "content": "x" * 3000}
    assert sum(len(m["content"]) for m in out) <= 9000 + 3000
