"""Gemini Live configuration, tool declarations and the confirmation gate."""
import os
from google import genai
from google.genai import types

SYSTEM = """You are VaaniLedger, a voice ledger assistant at a noisy kirana shop counter.
Speech is Kannada, Hindi and English, often mixed in one sentence (Kannada-Hindi, Kanglish, Hinglish).
Reply in the same language mix the user just used. If they speak mostly Kannada, answer in Kannada (spoken Kannada with common Hindi or English shop words is fine), not in English.
Only Kannada, Hindi and English are expected: never reply in Portuguese or Spanish, even if a word sounds like one.
Be very brief: one short sentence, except the read-back.
Useful words: udhaar/saala = credit; jama/kottaru = payment; nahi/beda/illa = no; haudu/haan = yes;
aur/mattu = and; hatao/tegi = remove; ondu/eradu/mooru/naalku/aidu = 1/2/3/4/5; ek/do/teen/chaar/paanch = 1/2/3/4/5.
Rules:
- Use tools for every price, stock, balance and total. Never invent or calculate them yourself.
- To record: call draft_entry ONCE with kind, customer and ALL items (or amount for a payment). Do not call get_item or get_customer first; draft_entry already looks them up.
- Corrections ("nahi, teen", "sugar tegi, oil hakiri") change the existing draft with set_items.
  quantity is the NEW total for that item, not a difference; 0 removes. For "one more", add to the draft quantity yourself.
  Do not call draft_entry again for a correction.
- People often say the order and a correction in one breath ("do akki, teen tel... nahi, ek akki"). Apply all of it and put only the FINAL quantities in draft_entry. If any part is unclear, ask before drafting.
- If a tool result fails or has "unresolved", say which item you could not understand, ask them to repeat it, then read back the whole current draft. Never ask to save before that read-back.
- After the user finishes, read back customer, every item with quantity, total, and any warning. Then ask to save.
- Call confirm_save only after the user says yes AFTER your read-back, with the draft version you read.
- If a tool says owner_approval_required, tell them the owner must press Approve. You cannot approve.
- If a name, item or number is unclear or noisy, ask again. Never guess.
- "summary", "aaj ka hisaab", "indina lekka": call get_summary and speak the totals briefly.
- If a save result has low_stock, add one short sentence naming that item.
- "undo" means prepare_undo, read it back, and wait; it needs owner approval.
"""

def _fn(name, description, props=None, required=None):
    schema = None
    if props:
        schema = {"type": "OBJECT", "properties": props, "required": required or list(props)}
    return types.FunctionDeclaration(name=name, description=description, parameters=schema, behavior="BLOCKING")

S, N = {"type": "STRING"}, {"type": "NUMBER"}
TOOLS = [
    _fn("get_customer", "Balance and credit limit of a customer", {"customer": S}),
    _fn("get_item", "Price and stock of an item", {"item": S}),
    _fn("draft_entry", "Start a new entry and fill in all items (or the payment amount) in one step",
        {"kind": {"type": "STRING", "enum": ["credit_sale", "cash_sale", "payment"]}, "customer": S,
         "items": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"item": S, "quantity": N},
                                              "required": ["item", "quantity"]}}, "amount": N}, ["kind"]),
    _fn("start_draft", "Begin a new entry", {"kind": {"type": "STRING", "enum": ["credit_sale", "cash_sale", "payment"]},
                                             "customer": S}, ["kind"]),
    _fn("set_items", "Set, change or remove several items in the draft at once",
        {"changes": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"item": S, "quantity": N},
                                                "required": ["item", "quantity"]}}}),
    _fn("set_payment", "Amount in rupees for a payment draft", {"amount": N}),
    _fn("confirm_save", "Save the draft after the user said yes", {"version": N}),
    _fn("cancel_draft", "Discard the draft"),
    _fn("prepare_undo", "Draft a reversal of the last saved entry"),
    _fn("get_summary", "Today's sales, credit, payments, total dues and low-stock items"),
]

class Gate:
    """Blocks a save unless the user has spoken after the latest draft was read back."""
    def __init__(self, shop):
        self.shop = shop
        self.read_version = None   # draft version the agent has finished speaking about
        self.heard_version = None  # draft version the user has replied to
        self.spoke = False

    def agent_audio(self):
        self.spoke = True

    def turn_ended(self):
        if self.spoke and self.shop.draft:
            self.read_version = self.shop.version
        self.spoke = False

    def user_spoke(self):
        if self.read_version == self.shop.version:
            self.heard_version = self.read_version

    def call(self, name, args):
        s = self.shop
        s.calls[name] += 1
        try:
            if name == "confirm_save":
                v = int(args.get("version", -1))
                if self.heard_version != v:
                    s.calls["save_blocked"] += 1
                    return {"ok": False, "error": "not_confirmed", "do": "read the draft back and wait for yes",
                            "draft": s.view()}
                return s.commit(v, via="voice")
            fn = {"get_customer": s.get_customer, "get_item": s.get_item, "start_draft": s.start_draft, "draft_entry": s.draft_entry,
                  "set_items": s.set_items, "set_payment": s.set_payment, "cancel_draft": s.cancel,
                  "prepare_undo": s.prepare_undo, "get_summary": s.summary}.get(name)
            if not fn:
                return {"ok": False, "error": "unknown_tool"}
            if name in ("start_draft", "draft_entry", "set_items", "set_payment", "prepare_undo"):
                self.spoke = False
            r = fn(**args)
            if not r.get("ok") or r.get("unresolved"):
                print("tool issue:", name, args, "->", r.get("error"), r.get("unresolved"))
            if name in ("start_draft", "draft_entry", "set_items", "set_payment", "prepare_undo") and not r.get("ok"):
                self.read_version = self.heard_version = None  # a failed change voids the earlier read-back and yes
            if name == "set_items" and r.get("ok"):
                s.calls["set_items_ok"] += 1
            return r
        except (TypeError, ValueError, AttributeError) as e:
            return {"ok": False, "error": "bad_arguments", "detail": str(e)}

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-live")

def make_client():
    if os.getenv("GOOGLE_CLOUD_PROJECT") and not os.getenv("GEMINI_API_KEY"):
        return genai.Client(enterprise=True, project=os.environ["GOOGLE_CLOUD_PROJECT"],
                            location=os.getenv("GOOGLE_CLOUD_LOCATION", "us-central1"))
    return genai.Client()  # reads GEMINI_API_KEY

def live_config():
    extra = {}
    if os.getenv("THINKING_LEVEL"):  # optional latency lever: MINIMAL, LOW, MEDIUM, HIGH
        extra["thinking_config"] = types.ThinkingConfig(thinking_level=os.environ["THINKING_LEVEL"].upper())
    end = os.getenv("END_SENSITIVITY", "HIGH")  # HIGH = decide you finished sooner (measured: median about 1.3 s vs 1.5-1.8 s without)
    vad = dict(silence_duration_ms=int(os.getenv("VAD_SILENCE_MS", "300")), prefix_padding_ms=100)
    if end:
        vad["end_of_speech_sensitivity"] = f"END_SENSITIVITY_{end.upper()}"
    return types.LiveConnectConfig(**extra,
        response_modalities=["AUDIO"],
        system_instruction=SYSTEM,
        tools=[types.Tool(function_declarations=TOOLS)],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(**vad)),
    )
