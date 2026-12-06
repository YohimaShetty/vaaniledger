"""Web server: relays microphone audio to Gemini Live and runs the tools."""
import asyncio, hmac, os
from pathlib import Path
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from google.genai import types
import agent, ledger

app = FastAPI()
shop = ledger.open_shop()
OWNER_PIN = os.getenv("OWNER_PIN", "")
ACCESS_CODE = os.getenv("ACCESS_CODE", "")

def same(a, b):
    return hmac.compare_digest(str(a).encode(), str(b).encode())

@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")

@app.get("/report")
def report():
    return shop.metrics()

@app.websocket("/ws")
async def ws(sock: WebSocket):
    await sock.accept()
    try:
        hello = await sock.receive_json()
        if ACCESS_CODE and not same(hello.get("code", ""), ACCESS_CODE):
            await sock.send_json({"type": "error", "message": "Wrong access code"})
            return await sock.close()
        async with agent.make_client().aio.live.connect(model=agent.MODEL, config=agent.live_config()) as live:
            await relay(sock, live)
    except WebSocketDisconnect:
        pass
    except Exception as e:  # show setup problems (key, model, quota) in the browser
        print("session error:", repr(e))
        try:
            await sock.send_json({"type": "error", "message": f"{type(e).__name__}: {e}"[:300]})
            await sock.close()
        except Exception:
            pass

async def relay(sock, live):
    gate = agent.Gate(shop)
    stats = {"in": 0}

    async def state():
        await sock.send_json({"type": "state", **shop.snapshot()})

    async def from_browser():
        while True:
            msg = await sock.receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("bytes"):
                stats["in"] += len(msg["bytes"])
                if stats["in"] < 2000:
                    print("mic audio is arriving at the server")
                await live.send_realtime_input(audio=types.Blob(data=msg["bytes"], mime_type="audio/pcm;rate=16000"))
                continue
            import json
            m = json.loads(msg["text"])
            if m["type"] == "text":
                await live.send_realtime_input(text=str(m.get("text", ""))[:300])
                continue
            if m["type"] in ("approve", "reject"):
                if not OWNER_PIN or not same(m.get("pin", ""), OWNER_PIN):
                    await sock.send_json({"type": "error", "message": "Wrong owner PIN (or OWNER_PIN not set)"})
                    continue
                if m["type"] == "approve":
                    r = shop.approve(m.get("version"))
                    note = "Owner approved the draft. Read it briefly and ask to save." if r["ok"] else "Approval failed: draft changed."
                else:
                    shop.cancel()
                    note = "Owner rejected the draft. Tell the user it was not saved."
                await live.send_realtime_input(text=f"[system] {note}")
                await state()
            elif m["type"] == "save":  # on-screen confirmation, useful when it is too noisy
                r = shop.commit(m.get("version"), via="screen")
                note = "Saved from the screen." if r["ok"] else f"Not saved: {r['error']}."
                await live.send_realtime_input(text=f"[system] {note} Say so in one sentence.")
                await state()
            elif m["type"] == "manage":  # owner-only changes to customers and stock
                if not OWNER_PIN or not same(m.get("pin", ""), OWNER_PIN):
                    await sock.send_json({"type": "manage_result", "ok": False, "message": "Wrong owner PIN"})
                    continue
                r = shop.manage(m.get("op"), m.get("data"))
                await sock.send_json({"type": "manage_result", "ok": bool(r.get("ok")),
                                      "message": r.get("message") or r.get("error")})
                await state()
            elif m["type"] == "lat":  # reply time measured in the browser
                try:
                    ms = int(m.get("ms", 0))
                except (ValueError, TypeError):
                    continue
                if 0 < ms < 120000:
                    shop.lat = (shop.lat + [ms])[-1000:]
                    await state()
            elif m["type"] == "manual":  # typed entry, for when it is too noisy to speak
                try:
                    r = shop.start_draft(m.get("kind"), m.get("customer", ""))
                    if r.get("ok"):
                        n = float(m.get("quantity") or 0)
                        r = shop.set_payment(n) if m.get("kind") == "payment" else shop.set_items(
                            [{"item": m.get("item", ""), "quantity": n}])
                except (ValueError, TypeError):
                    r = {"ok": False, "error": "bad_number"}
                note = ("A draft was typed on the screen. Read it back briefly and ask to save." if r.get("ok")
                        else f"Typed entry failed: {r.get('error')}.")
                await live.send_realtime_input(text=f"[system] {note}")
                await state()
            elif m["type"] == "cancel":
                shop.cancel()
                await live.send_realtime_input(text="[system] Draft cancelled from the screen.")
                await state()

    async def from_gemini():
        while True:  # receive() ends after each model turn
            got = False
            async for r in live.receive():
                got = True
                print("gemini:", [k for k, v in r.model_dump(exclude_none=True).items() if k != "usage_metadata"],
                      "| audio bytes sent so far:", stats["in"])
                if r.tool_call:
                    replies = []
                    for fc in r.tool_call.function_calls:
                        result = gate.call(fc.name, dict(fc.args or {}))
                        await sock.send_json({"type": "tool", "name": fc.name, "ok": result.get("ok"), "error": result.get("error")})
                        replies.append(types.FunctionResponse(id=fc.id, name=fc.name, response=result))
                    await live.send_tool_response(function_responses=replies)
                    await state()
                c = r.server_content
                if not c:
                    continue
                if c.input_transcription and c.input_transcription.text:
                    gate.user_spoke()
                    await sock.send_json({"type": "heard", "text": c.input_transcription.text})
                if c.output_transcription and c.output_transcription.text:
                    await sock.send_json({"type": "said", "text": c.output_transcription.text})
                if c.model_turn:
                    for p in c.model_turn.parts or []:
                        if p.inline_data and p.inline_data.data:
                            gate.agent_audio()
                            await sock.send_bytes(p.inline_data.data)
                if c.interrupted:
                    gate.turn_ended()
                    await sock.send_json({"type": "interrupted"})
                if c.turn_complete:
                    gate.turn_ended()
                    await sock.send_json({"type": "turn_complete"})
            if not got:
                raise ConnectionError("Gemini session ended. Press Start again; the draft is kept.")

    await state()
    await sock.send_json({"type": "ready"})
    tasks = [asyncio.create_task(from_browser()), asyncio.create_task(from_gemini())]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        t.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    for t in done:
        t.result()
