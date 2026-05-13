# Call Analyzer

Upload an Onextel CDR CSV, and for each row the app runs BOTH pipelines:
1. **Gemini 2.5 Flash** combined mode (OpenRouter) — audio-in, transcribe + analyze in one call
2. **AssemblyAI Universal-2 + Claude Sonnet 4.5** — transcribe then analyze

Returns two comparable CSVs to download.

## Key split (per-model cost attribution)

Two OpenRouter keys so you can see spend per model on the dashboard:

| Env var | Used for |
|---|---|
| `OPENROUTER_API_KEY_GEMINI` | All calls to the audio model (combined mode) |
| `OPENROUTER_API_KEY_SONNET` | All calls to the analysis model (assemblyai mode) |
| `OPENROUTER_API_KEY` | Fallback if either of the above is blank |

AssemblyAI is billed separately on the AssemblyAI dashboard.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env       # fill in keys
.venv/bin/python verify_env.py
```

## Run

```bash
.venv/bin/python app.py
# open http://127.0.0.1:5000
```

### UI flow
1. Pick your CSV → **Preview CSV** shows counts + first 5 rows
2. Optionally set **max rows** (blank = process all rows with a recording URL)
3. Click **Start processing** — the app runs both pipelines per row, live progress streams
4. When done, two green **Download** buttons appear:
   - `combined-<jobid>.csv` — Gemini output
   - `assemblyai-<jobid>.csv` — AssemblyAI + Sonnet output

Both CSVs share the same column order so you can diff them directly in Excel / Jupyter / `diff`.

## Output columns

- **CSV meta** (9): `call_uuid`, `date_time`, `customer_name`, `customer_number`, `agent_name_csv`, `call_type`, `duration_csv`, `disposition`, `recording_url`
- **AI meta** (13): `transcription_mode`, `model_used`, `agent_name_ai`, `brand_mentioned`, `key_customer_quote`, `key_agent_quote`, `business_observation`, `summary`, `word_count`, `duration_seconds_ai`, `story_json` (flexible nested JSON), `processing_error`, `transcript`
- **Attributes**: union of 28 inbound + 30 outbound attribute keys. Each row fills the set for its call_type; the other set is blank.

## Single-call debugging

`analyze_one.py` takes a local file **or** a URL. No CSV needed.

```bash
.venv/bin/python analyze_one.py my.mp3 inbound combined
.venv/bin/python analyze_one.py "https://…/recording.mp3" inbound assemblyai
```

## File map

| File | Purpose |
|---|---|
| `app.py` | Flask server, SSE progress, `/download` |
| `pipeline.py` | Per-row: download → combined + assemblyai → 2 CSVs |
| `csv_ingest.py` | CDR CSV parser + filters |
| `transcribers.py` | `combined` / `assemblyai` dispatcher |
| `analyzer.py` | OpenRouter client with per-purpose key routing |
| `prompts.py` | Prompts + CSV column map + attribute schemas |
| `analyze_one.py` | One-off debugger (local file or URL) |
| `verify_env.py` | Key + model smoke test |
| `templates/`, `static/` | UI |
| `jobs/<id>/` | Per-job output CSVs (gitignored) |

## Concurrency

`MAX_WORKERS` (default **5**) controls how many CSV rows run in parallel. Each worker downloads its audio, runs combined mode, then runs assemblyai mode — both modes sequential within a row, rows parallel across workers.

### Current ceiling at 5

| Component | Limit at MAX_WORKERS=5 | Notes |
|---|---|---|
| OpenRouter (Gemini key) | 5 in-flight | well under account limit |
| OpenRouter (Sonnet key) | 5 in-flight | well under account limit |
| AssemblyAI | 5 in-flight | **hits their default cap** — further parallelism here is throttled |
| Onextel downloads | 5 in-flight | fine, small files |

Expected wall clock for 100 rows ≈ **~5 minutes** at 5 concurrent (assuming ~15s avg per row).

### Scaling to ~100 concurrent (future)

To go meaningfully beyond 5 you need to spread load across multiple API keys — AssemblyAI is the main blocker. Sketch:

1. **OpenRouter** — create N keys (e.g. 5 each for Gemini + Sonnet) and round-robin them in [analyzer.py](analyzer.py) `_pick_key`. Each key has its own RPM quota, so N keys ≈ N× throughput.
2. **AssemblyAI** — requires N separate accounts (AssemblyAI rate-limits per-account). Round-robin the `ASSEMBLYAI_API_KEY` the same way. Alternatively, request a limit bump from AssemblyAI support.
3. **Onextel** — probably fine at 20–30 concurrent HTTP downloads; confirm with them first.
4. Bump `MAX_WORKERS` to the new effective ceiling.

This turns [analyzer.py](analyzer.py) and [transcribers.py](transcribers.py) into key-rotating modules. Roughly 30–40 lines of change. Not wired up today — flagged here when you're ready.

## Known notes

- **Long calls** sometimes truncate Gemini output at `max_tokens=16384`. If that happens, the analyzer's fallback JSON parser salvages transcript + summary so the row still lands.
- **Cost**: roughly $0.01 combined + $0.10 AssemblyAI+Sonnet per call. 100 calls ≈ $11 total.
- **Row ordering in output CSVs**: rows land in **completion order**, not source-CSV order. Sort by `call_uuid` / `date_time` if source order matters.
