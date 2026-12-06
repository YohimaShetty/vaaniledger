import agent, ledger

def sale(shop, who="suresh", changes=(("sugar", 2),)):
    assert shop.start_draft("credit_sale", who)["ok"]
    return shop.set_items([{"item": i, "quantity": q} for i, q in changes])

def test_multi_item_corrections():
    s = ledger.Shop()
    sale(s, "ಲಕ್ಷ್ಮಿ", [("akki", 2), ("tel", 3), ("sakkare", 1)])
    s.set_items([{"item": "rice", "quantity": 1}, {"item": "cheeni", "quantity": 0}, {"item": "bele", "quantity": 2}])
    assert s.draft["lines"] == {"rice": 1, "oil": 3, "dal": 2}
    assert s.view()["total"] == 1200 + 420 + 320

def test_unmatched_item_is_reported_not_silently_dropped():
    s = ledger.Shop(); sale(s)
    r = s.set_items([{"item": "oil", "quantity": 1}, {"item": "soap", "quantity": 1}])
    assert r["ok"] and r["unresolved"][0]["error"] == "not_found" and s.draft["lines"] == {"sugar": 2, "oil": 1}
    assert not s.set_items([{"item": "soap", "quantity": 1}])["ok"]
    assert not s.set_items([{"item": "oil", "quantity": -1}])["ok"] and s.draft["lines"] == {"sugar": 2, "oil": 1}

def test_failed_change_voids_readback():
    s = ledger.Shop(); g = agent.Gate(s); sale(s)
    g.agent_audio(); g.turn_ended(); g.user_spoke()
    assert not g.call("set_items", {"changes": [{"item": "soap", "quantity": 1}]})["ok"]
    assert g.call("confirm_save", {"version": s.version})["error"] == "not_confirmed"

def test_gate_needs_reply_after_latest_readback():
    s = ledger.Shop(); g = agent.Gate(s); sale(s)
    save = lambda: g.call("confirm_save", {"version": s.version})
    assert save()["error"] == "not_confirmed"
    g.agent_audio(); g.turn_ended()
    assert save()["error"] == "not_confirmed"
    g.user_spoke()
    g.call("set_items", {"changes": [{"item": "sugar", "quantity": 3}]})  # correction voids the yes
    assert save()["error"] == "not_confirmed"
    g.agent_audio(); g.turn_ended(); g.user_spoke()
    assert save()["ok"]
    assert s.get_customer("suresh")["due"] == 135 and s.get_item("sugar")["stock"] == 97

def test_over_limit_needs_owner_and_edit_voids_approval():
    s = ledger.Shop(); sale(s, "ramesh", [("rice", 3)])
    assert s.commit(s.version)["error"] == "owner_approval_required"
    s.approve(s.version); s.set_items([{"item": "rice", "quantity": 4}])
    assert s.commit(s.version)["error"] == "owner_approval_required"
    s.approve(s.version); assert s.commit(s.version)["ok"]

def test_duplicate_low_stock_and_undo():
    s = ledger.Shop(); sale(s); s.commit(s.version)
    assert "possible_duplicate" in sale(s)["draft"]["warnings"]
    assert sale(s, changes=[("rice", 41)])["draft"]["blocks"]
    s.prepare_undo()
    assert s.commit(s.version)["error"] == "owner_approval_required"
    s.approve(s.version); assert s.commit(s.version)["ok"]
    assert s.get_item("sugar")["stock"] == 100 and s.get_customer("suresh")["due"] == 0
    assert s.prepare_undo()["error"] == "nothing_to_undo"

def test_payment_and_unknown_name():
    s = ledger.Shop()
    assert s.start_draft("payment", "mahesh kumar")["error"] == "not_found"
    s.start_draft("payment", "ramesh"); s.set_payment(500); assert s.commit(s.version)["ok"]
    assert s.get_customer("ramesh")["due"] == 2000

def test_config_builds():
    assert agent.live_config().tools[0].function_declarations

def test_server_relay(monkeypatch, tmp_path):
    """Fake Gemini session: checks the websocket plumbing and tool round trip."""
    import asyncio
    from google.genai import types
    from fastapi.testclient import TestClient
    monkeypatch.setenv("LEDGER_DB", str(tmp_path / "t.db"))
    import server
    server.shop = ledger.Shop()
    got = []
    class Live:
        n = 0
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def receive(self):
            self.n += 1
            if self.n > 1:
                await asyncio.sleep(60)
            yield types.LiveServerMessage(tool_call=types.LiveServerToolCall(function_calls=[
                types.FunctionCall(id="1", name="start_draft", args={"kind": "credit_sale", "customer": "suresh"})]))
        async def send_tool_response(self, function_responses): got.extend(function_responses)
        async def send_realtime_input(self, **k): pass
    class Client:
        class aio:
            class live:
                connect = staticmethod(lambda **k: Live())
    monkeypatch.setattr(agent, "make_client", lambda: Client())
    from concurrent.futures import CancelledError
    seen = []
    try:  # the test client sometimes cancels the server task while closing; that is harness cleanup, not the app
        with TestClient(server.app).websocket_connect("/ws") as w:
            w.send_json({"code": ""})
            seen.extend(w.receive_json() for _ in range(4))
    except CancelledError:
        pass
    assert got[0].response["ok"]
    assert any(m["type"] == "state" and m["draft"] for m in seen)

def test_aliases_summary_and_low_stock():
    s = ledger.Shop()
    assert s.get_item("shakar")["name"] == "Sugar kg" and s.get_item("tel")["name"] == "Oil litre"
    sale(s, "lakshmi", [("oil", 3)])
    r = s.commit(s.version)
    assert r["ok"] and r["low_stock"] == ["Oil litre (9 left)"]
    sale(s, "suresh", [("sugar", 2)]); s.commit(s.version)
    sm = s.summary()
    assert sm["entries_today"] == 2 and sm["credit_sales"] == 420 + 90 and sm["total_dues"] == 2500 + 900 + 1800 + 420 + 90
    s.prepare_undo(); s.approve(s.version); s.commit(s.version)
    sm = s.summary()
    assert sm["entries_today"] == 1 and sm["credit_sales"] == 420
    assert any(i["low"] for i in s.snapshot()["items"])

def test_agent_has_summary_tool():
    assert any(t.name == "get_summary" for t in agent.TOOLS)
    assert agent.Gate(ledger.Shop()).call("get_summary", {})["ok"]

def test_draft_entry_one_step_and_atomic():
    s = ledger.Shop(); g = agent.Gate(s)
    r = g.call("draft_entry", {"kind": "credit_sale", "customer": "ಲಕ್ಷ್ಮಿ",
               "items": [{"item": "akki", "quantity": 2}, {"item": "tel", "quantity": 3}, {"item": "shakar", "quantity": 1}]})
    assert r["ok"] and s.draft["lines"] == {"rice": 2, "oil": 3, "sugar": 1}
    before = s.draft
    bad = g.call("draft_entry", {"kind": "credit_sale", "customer": "suresh", "items": [{"item": "soap", "quantity": 1}]})
    assert not bad["ok"] and s.draft is before
    g.call("draft_entry", {"kind": "payment", "customer": "ramesh", "amount": 500})
    assert s.view()["total"] == 500

def test_metrics_evidence():
    s = ledger.Shop(); g = agent.Gate(s)
    g.call("draft_entry", {"kind": "credit_sale", "customer": "suresh", "items": [{"item": "sugar", "quantity": 2}]})
    assert g.call("confirm_save", {"version": s.version})["error"] == "not_confirmed"
    g.agent_audio(); g.turn_ended(); g.user_spoke()
    assert g.call("confirm_save", {"version": s.version})["ok"]
    s.lat = [800, 1200, 2000]
    m = s.metrics()
    assert m["entries_saved"] == 1 and m["saves_with_confirmation"] == m["saves_total"] == 1
    assert m["unsafe_saves_blocked"] == 1 and m["under_1s"] == 1 and m["median_latency_ms"] == 1200
    assert m["avg_seconds_per_entry"] is not None and m["p95_latency_ms"] == 2000

def test_latency_options(monkeypatch):
    monkeypatch.setenv("THINKING_LEVEL", "minimal"); monkeypatch.setenv("END_SENSITIVITY", "high")
    c = agent.live_config()
    assert c.thinking_config.thinking_level == "MINIMAL"
    assert c.realtime_input_config.automatic_activity_detection.end_of_speech_sensitivity == "END_SENSITIVITY_HIGH"

def test_manage_customers_and_items():
    s = ledger.Shop()
    assert s.manage("add_customer", {"name": "Mahesh Rao", "limit": "2500", "due": "300"})["ok"]
    assert s.get_customer("mahesh")["due"] == 300 and s.get_customer("mahesh")["credit_limit"] == 2500
    assert s.manage("add_customer", {"name": "mahesh rao", "limit": 100})["error"] == "already exists"
    assert not s.manage("add_customer", {"name": "X", "limit": "-5"})["ok"]
    assert s.manage("update_customer", {"name": "Mahesh Rao", "limit": 4000, "aliases": "maheshanna"})["ok"]
    assert s.get_customer("maheshanna")["credit_limit"] == 4000
    assert s.manage("delete_customer", {"name": "Mahesh Rao"})["error"].startswith("Mahesh Rao still owes")
    assert s.manage("add_item", {"name": "Salt kg", "price": 20, "stock": 50, "aliases": "uppu,namak"})["ok"]
    assert s.get_item("uppu")["price"] == 20
    assert s.manage("update_item", {"name": "Salt kg", "stock": 8})["ok"] and s.get_item("namak")["stock"] == 8
    assert s.manage("delete_item", {"name": "Salt kg"})["ok"] and s.get_item("namak")["error"] == "not_found"
    assert s.manage("add_customer", {"name": "Temp Person", "limit": 100})["ok"]
    assert s.manage("delete_customer", {"name": "Temp Person"})["ok"]

def test_manage_guards():
    s = ledger.Shop(); sale(s)
    assert "draft" in s.manage("update_item", {"name": "Sugar kg", "price": 50})["error"]
    s.commit(s.version)
    assert "past entries" in s.manage("delete_item", {"name": "Sugar kg"})["error"]
    assert "ledger history" in s.manage("delete_customer", {"name": "Suresh Kumar"})["error"] or "owes" in s.manage("delete_customer", {"name": "Suresh Kumar"})["error"]
    assert s.manage("nonsense", {})["error"] == "unknown_operation"
    sale(s, "suresh", [("sugar", 1)])
    assert s.view()["total"] == 45

def test_item_matching_ignores_units_and_numbers():
    s = ledger.Shop()
    for spoken in ("2 kilo dal", "dal kg", "Dal", "दाल", "toor dal"):
        assert s.get_item(spoken)["name"] == "Toor dal kg", spoken
    assert s.get_item("rice bag")["name"] == "Rice bag" and s.get_item("tel litre")["name"] == "Oil litre"
    assert s.get_item("ilaychi")["error"] == "not_found"
    assert s.get_customer("ramesh ko")["name"] == "Ramesh Gowda"
