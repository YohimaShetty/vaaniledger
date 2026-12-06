"""Measure latency and accuracy by streaming your own recordings, with noise added.

python bench.py                       uses recordings/cases.json
python bench.py --noise shop.wav      mixes your real counter noise (else synthetic noise)
Audio must be 16-bit PCM WAV. Each case starts from a fresh in-memory shop.
"""
import argparse, asyncio, json, statistics, time, wave
from pathlib import Path
import numpy as np
from google.genai import types
import agent, ledger

RATE, CHUNK = 16000, 640  # 40 ms

def load(path):
    with wave.open(str(path)) as w:
        assert w.getsampwidth() == 2, f"{path}: need 16-bit PCM WAV"
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(float)
        x = x.reshape(-1, w.getnchannels()).mean(axis=1)
        n = int(len(x) * RATE / w.getframerate())
    return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)

def trim(x):
    """Cut trailing silence so 'end of speech' is accurate."""
    loud = np.where(np.abs(x) > max(300, np.abs(x).max() * 0.05))[0]
    return x[: loud[-1] + 1] if len(loud) else x

def mix(speech, noise, snr_db):
    if snr_db is None:
        return speech, np.zeros(RATE * 20)
    bed = np.resize(noise, len(speech) + RATE * 20)
    rms = lambda a: np.sqrt(np.mean(a ** 2)) + 1e-9
    bed = bed * (rms(speech) / rms(bed) / 10 ** (snr_db / 20))
    return speech + bed[: len(speech)], bed[len(speech):]

async def say(live, gate, audio, tail):
    """Stream one utterance in real time; return ms from end of speech to first reply audio."""
    marks = {"end": None, "first": None, "early": False}
    done = asyncio.Event()

    async def send():
        async def push(a):
            pcm = np.clip(a, -32768, 32767).astype(np.int16).tobytes()
            await live.send_realtime_input(audio=types.Blob(data=pcm, mime_type="audio/pcm;rate=16000"))
            await asyncio.sleep(len(a) / RATE)
        for i in range(0, len(audio), CHUNK):
            await push(audio[i:i + CHUNK])
        marks["end"] = time.perf_counter()
        for i in range(0, len(tail), CHUNK):
            if done.is_set():
                return
            await push(tail[i:i + CHUNK])

    async def receive():
        while not done.is_set():
            async for r in live.receive():
                if r.tool_call:
                    replies = [types.FunctionResponse(id=f.id, name=f.name, response=gate.call(f.name, dict(f.args or {})))
                               for f in r.tool_call.function_calls]
                    await live.send_tool_response(function_responses=replies)
                c = r.server_content
                if not c:
                    continue
                if c.input_transcription and c.input_transcription.text:
                    gate.user_spoke()
                if c.model_turn:
                    gate.agent_audio()
                    if not marks["end"]:
                        marks["early"] = True  # replied before you finished: not a valid timing
                    elif not marks["first"]:
                        marks["first"] = time.perf_counter()
                if c.interrupted:
                    gate.turn_ended()
                if c.turn_complete:
                    gate.turn_ended()
                    if marks["first"]:
                        done.set()

    s = asyncio.create_task(send())
    try:
        await asyncio.wait_for(receive(), 40)
    except asyncio.TimeoutError:
        done.set()
    await s
    if marks["early"] or not marks["first"]:
        return None
    return round((marks["first"] - marks["end"]) * 1000)

def saved(shop):
    return [{"kind": e["kind"], "customer": e["customer"], "lines": json.loads(e["lines"])}
            for e in shop._rows("select * from entries order by id")]

async def main():
    p = argparse.ArgumentParser()
    p.add_argument("--cases", default="recordings/cases.json")
    p.add_argument("--noise")
    p.add_argument("--repeat", type=int, default=3)
    a = p.parse_args()
    folder = Path(a.cases).parent
    cases = json.loads(Path(a.cases).read_text())
    noise = load(a.noise) if a.noise else np.convolve(np.random.default_rng(1).normal(0, 1000, RATE * 30), np.ones(8) / 8, "same")
    client, rows = agent.make_client(), []
    for snr in (None, 15, 5):
        for case in cases:
            for n in range(a.repeat):
                shop = ledger.Shop()
                gate = agent.Gate(shop)
                lat, error = [], ""
                try:
                    async with client.aio.live.connect(model=agent.MODEL, config=agent.live_config()) as live:
                        for f in case["turns"]:
                            speech, tail = mix(trim(load(folder / f)), noise, snr)
                            lat.append(await say(live, gate, speech, tail))
                            await asyncio.sleep(1)
                except Exception as e:
                    error = repr(e)[:200]
                ok = not error and saved(shop) == case["expect"]
                rows.append({"case": case["name"], "snr_db": snr, "run": n + 1, "correct": ok,
                             "latency_ms": lat, "saved": saved(shop), "error": error})
                print(rows[-1])
        sub = [r for r in rows if r["snr_db"] == snr]
        ms = sorted(x for r in sub for x in r["latency_ms"] if x is not None)
        missing = sum(x is None for r in sub for x in r["latency_ms"])
        summary = f"== SNR {'clean' if snr is None else snr}: correct {sum(r['correct'] for r in sub)}/{len(sub)}"
        if ms:
            summary += (f", median {statistics.median(ms):.0f} ms, p95 {ms[max(0, int(np.ceil(.95 * len(ms))) - 1)]} ms,"
                        f" under 1 s {sum(x < 1000 for x in ms)}/{len(ms) + missing}, no valid timing {missing}")
        print(summary)
    Path("bench_results.json").write_text(json.dumps(rows, indent=1))

if __name__ == "__main__":
    asyncio.run(main())
