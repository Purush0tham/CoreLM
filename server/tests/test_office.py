import asyncio

import pytest
from test_logic import HW  # noqa: F401  (sets the throwaway database first)

from corelm import office as office_mod
from corelm import presence, routing, sealed
from corelm.dispatch import dispatcher
from corelm.office import Office, parse_addr


def node(id, params=2, tps=15, **kw):
    return {"id": id, "name": id, "ready": True, "params_b": params, "tps": tps, "slots": 4, "busy": 0, "waiting": 0,
            "presence": "away", "paused": False, "guests": 0, "mine": False, **kw}


# ---------------------------------------------------------------- sealed messages
def test_only_the_same_code_can_read():
    code = sealed.new_code()
    a, b, other = sealed.Box(code), sealed.Box(code.lower().replace("-", " ")), sealed.Box(sealed.new_code())
    t = a.seal("run", {"q": "salary list"})
    assert "salary" not in t and b.open("run", t) == {"q": "salary list"}
    for box, purpose in ((other, "run"), (b, "hello")):
        with pytest.raises(sealed.Rejected):
            box.open(purpose, t)


def test_repeats_and_old_messages_are_refused(monkeypatch):
    box = sealed.Box(sealed.new_code())
    t = box.seal("run", {})
    box.open("run", t, once=True)
    with pytest.raises(sealed.Rejected):
        box.open("run", t, once=True)
    now = sealed.time.time()
    monkeypatch.setattr(sealed.time, "time", lambda: now + 1000)
    with pytest.raises(sealed.Rejected):
        box.open("run", t)


def test_bad_codes_and_addresses():
    with pytest.raises(ValueError):
        sealed.tidy("hello")
    assert parse_addr("192.168.1.20") == ("192.168.1.20", 7860)
    with pytest.raises(ValueError):
        parse_addr("192.168.1.20:abc")


# ---------------------------------------------------------------- presence
def test_presence_steps_back_without_flapping():
    assert presence.judge("using", 70, 0, 4) == "busy"
    assert presence.judge("busy", 45, 0, 4) == "busy" and presence.judge("using", 45, 0, 4) == "using"
    assert presence.judge("using", 5, 600, 4) == "away"
    assert presence.judge("away", 5, 600, 0.3) == "busy"


# ---------------------------------------------------------------- routing
def test_hard_goes_to_big_model_easy_to_fast_one():
    small, big = node("small", 0.8, 28), node("big", 4, 6)
    assert routing.choose([small, big], hard=False)["id"] == "small"
    assert routing.choose([small, big], hard=True)["id"] == "big"


def test_load_spreads_and_owner_is_respected():
    a, b = node("a", busy=3), node("b")
    assert routing.choose([a, b], False)["id"] == "b"
    assert routing.choose([node("a", presence="busy")], False) is None
    assert routing.choose([node("a", presence="using", guests=1)], False) is None
    assert routing.choose([node("me", mine=True, presence="busy"), b], False)["id"] == "b"
    assert routing.choose([node("me", mine=True, presence="busy")], False)["id"] == "me"


def test_looks_hard():
    ask = lambda q: routing.looks_hard([{"role": "user", "content": q}])  # noqa: E731
    assert ask("Compare these two contracts and list the risks") and ask("write a python function to merge lists")
    assert not ask("what is the capital of France?") and not ask("translate good morning to Hindi")


# ---------------------------------------------------------------- takeover
def test_answer_continues_on_another_pc(monkeypatch):
    o = Office()
    o.box = sealed.Box(sealed.new_code())
    seen = []

    async def remote(n, messages, max_tokens, temperature):
        seen.append((n["id"], messages[-1]))
        yield {"kind": "start"}
        if n["id"] == "a":
            yield {"kind": "delta", "text": "The sky "}
            yield {"kind": "lost"}
        else:
            yield {"kind": "delta", "text": "is blue."}
            yield {"kind": "end", "tps": 10}

    monkeypatch.setattr(o, "nodes", lambda: [node("a", tps=30), node("b")])
    monkeypatch.setattr(o, "_remote", remote)

    async def go():
        return [ev async for ev in o.generate([{"role": "user", "content": "why?"}], "t1", 100, 0.5, asyncio.Event())]
    evs = asyncio.run(go())
    assert "".join(e["text"] for e in evs if e["kind"] == "delta") == "The sky is blue."
    assert seen[1] == ("b", {"role": "assistant", "content": "The sky "})
    assert evs[-1]["path"] == ["a", "b"] and any(e["kind"] == "moved" for e in evs)
    assert dispatcher.client_busy["t1"] == 0


def test_gives_up_cleanly_when_everyone_is_gone(monkeypatch):
    o = Office()
    o.box = sealed.Box(sealed.new_code())
    monkeypatch.setattr(o, "nodes", lambda: [])

    async def go():
        return [ev async for ev in o.generate([{"role": "user", "content": "hi"}], "t2", 100, 0.5, asyncio.Event())]
    assert asyncio.run(go())[-1]["code"] == "no_pc"


def test_network_visitors_cannot_change_this_pc():
    import httpx
    from corelm.app import app

    async def ask(ip, method, path, **kw):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app, client=(ip, 5)), base_url="http://pc") as c:
            return await c.request(method, path, **kw)

    async def go():
        guest, owner = "192.168.1.9", "127.0.0.1"
        assert (await ask(guest, "PUT", "/api/settings", json={"cpu_mode": "full"})).status_code == 403
        assert (await ask(guest, "POST", "/api/office/create", json={"name": "x"})).status_code == 403
        assert (await ask(guest, "GET", "/api/office")).json()["owner"] is False
        assert (await ask(owner, "GET", "/api/settings")).status_code == 200
        assert (await ask(guest, "POST", "/api/office/run", content="rubbish")).status_code == 403
    asyncio.run(go())
    assert office_mod.office.joined is False
