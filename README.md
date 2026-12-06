# VaaniLedger: a voice ledger that checks before it writes

Built for the Build with Google Gemini hackathon. Sample shop data only.

A kirana shop owner speaks in Kannada, Hindi, English or a mix. Gemini Live understands the request,
checks stock and the customer's credit limit through tools, reads the entry back, and the server saves it
only after the owner confirms. Over-limit credit needs an owner PIN. Mistakes can be corrected by voice or undone.

## The problem
Shopkeepers record credit (udhaar) by hand while serving customers. Entries get missed or mistyped, limits are not
checked at the moment of sale, and disputes follow. Typed apps need hands, reading and English. Plain speech-to-text
records words, not a validated transaction.

## How it works
```mermaid
flowchart LR
  A[Browser: mic + speaker] <-- audio, WebSocket --> B[FastAPI server]
  B <-- Live API audio --> C[Gemini Live]
  C -- function calls --> B
  B --> D[Rules engine: stock, credit limit, duplicates, confirmation]
  D --> E[(SQLite ledger and stock)]
  D -. optional copy .-> F[(Firestore)]
  B --> G[Owner approval: PIN on screen]
```
**Safety design: the model proposes, the server decides.** Gemini only drafts. Every total, balance and stock check is
computed by server code from the database, never by the model. A save is refused unless (1) the draft was read
back and the user spoke after the latest change, (2) no hard block exists (for example not enough stock), and
(3) over-limit entries have an owner approval. Any edit to a draft voids an earlier approval or "yes".

## Where Gemini is used
- Gemini Live API (`gemini-3.8-live`): native audio in and out, interruptions, mixed-language speech.
- Function calling: `draft_entry`, `set_items`, `set_payment`, `confirm_save`, `prepare_undo`, `get_summary`,
  `get_customer`, `get_item`, `cancel_draft`. Spoken corrections ("nahi, teen bag", "sakkare hatao") become one
  atomic `set_items` update.
- Tool results ground every number the agent speaks.

## Features
Credit sale, cash sale and payments; stock check and update; multi-item spoken corrections; read-back confirmation;
credit-limit and duplicate warnings; low-stock alerts; owner approval; undo with an audit log; spoken daily summary;
typed entry fallback for very noisy counters; owner-only management of customers and stock (add, update, delete, protected by the PIN, and balances change only through entries); response latency shown on screen; measured Impact card
(`/report` returns the same numbers as JSON).

## Measured results
Fill this in from the app's Impact card after your test run:

| Measure | Result |
|---|---|
| Spoken test turns | |
| Median reply latency / p95 | |
| Replies under 1 second | |
| Entries saved with confirmation | |
| Correct draft before "yes" on multi-item corrections | |
| Test conditions | quiet / shop noise |

## Run locally (Windows PowerShell shown)
    pip install -r requirements.txt
    $env:GEMINI_API_KEY="your_key"
    $env:OWNER_PIN="1234"
    python -m uvicorn server:app --port 8000
Open http://localhost:8000, press Start, allow the microphone. Use headphones to avoid echo.

## Deploy on Google Cloud (Cloud Run + Gemini on Google Cloud)
    gcloud services enable aiplatform.googleapis.com run.googleapis.com cloudbuild.googleapis.com firestore.googleapis.com
    gcloud run deploy vaaniledger --source . --region us-central1 --allow-unauthenticated \
      --max-instances 1 --timeout 3600 \
      --set-env-vars GOOGLE_CLOUD_PROJECT=$(gcloud config get-value project),GOOGLE_CLOUD_LOCATION=us-central1,ACCESS_CODE=CHOOSE_A_CODE,OWNER_PIN=CHOOSE_A_PIN
Give the Cloud Run service account the Vertex AI User role. For the optional Firestore copy, create a Firestore
database (Native mode) and add `FIRESTORE_MIRROR=1` to the variables, plus the Cloud Datastore User role.
The ACCESS_CODE protects your credits: anyone with it can start sessions.

## Settings
`GEMINI_MODEL` (default gemini-3.8-live), `VAD_SILENCE_MS` (default 300), `END_SENSITIVITY` (default HIGH: replies sooner,
may cut off a slow speaker; measured median about 1.3 s versus 1.5-1.8 s without it). `THINKING_LEVEL` exists as an option but the
model we used rejects it, so it is left unset.

## Tests
    pip install pytest httpx && python -m pytest -q
`bench.py` streams recorded WAV files with added noise and reports latency and correctness (see recordings/SCRIPT.md).

## Limitations (honest)
- Whether the user's speech means "yes" is judged by the model; the on-screen Save button is the stricter option.
- Speech accuracy and latency depend on accent, noise, network distance and the Gemini tier. Timings above are from
  the tests listed, not guarantees. A sub-second reply is not consistently achieved yet.
- One shop, one active user, a single owner PIN, mock data. No CSV import yet. No real payments, no real customer data.
- SQLite is the store of record; the Firestore copy is write-only and optional.

## Roadmap
CSV import of a shop's existing khata and stock, per-shop accounts and roles, WhatsApp and phone-call channels, GST-ready bills, reminders for overdue credit,
customer insight reports, deployment closer to users to cut latency.
