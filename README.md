# Company Location Finder

An internal tool that researches uploaded companies, classifies their business model as B2B, B2C, or Services, and can also find their head-office address when a website is provided. Results are saved to CSV/Excel with a live-progress web UI.

---

## Table of Contents

- [What It Does](#what-it-does)
- [Automatic Business-Model Classification](#automatic-business-model-classification)
- [Quick Start](#quick-start)
- [Project Structure](#project-structure)
- [Configuration (.env)](#configuration-env)
- [Running From the Command Line](#running-from-the-command-line)
- [Running the Web App](#running-the-web-app)
- [Google Sheets Setup](#google-sheets-setup)
- [How the Extraction Works](#how-the-extraction-works)
- [Output Columns](#output-columns)
- [Running Tests](#running-tests)
- [Benchmark: Time & Cost](#benchmark-time--cost)
- [Known Limitations](#known-limitations)
- [Environment Variable Reference](#environment-variable-reference)

---

## What It Does

1. Reads company website URLs from a `.csv` or `.xlsx` file.
2. For each website, fetches the **Home**, **Contact**, **About**, and optionally **Privacy / Legal / Imprint** pages.
3. Sends the page text to **Google Gemini** (AI) to extract the address.
4. If no address is found on the website, falls back to **Google Places API** or **OpenStreetMap Nominatim**.
5. Saves results to a new Excel file, and optionally appends them to a **Google Sheet** in batches of 50 rows.
6. If a job stops halfway (e.g., at row 3,000), it **resumes automatically** without repeating finished websites.

---

## Quick Start

### 1. Prerequisites

- Python 3.11 or newer (3.14 recommended)
- A free Google Gemini API key → [aistudio.google.com/apikey](https://aistudio.google.com/apikey)

### 2. Clone or download this folder, then set up the virtual environment

```bash
cd "company location finder"
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 3. Create your `.env` file

```bash
cp .env.example .env
# Then open .env and paste your GEMINI_API_KEY
```

### 4. Run your first extraction

```bash
./venv/bin/python find_company_location.py sample_websites.csv --limit 5
```

You will see progress printed in the terminal. A `sample_websites_with_location.xlsx` file is created when it finishes.

---

## Project Structure

```
company location finder/
├── app.py                    ← FastAPI web app backend
├── static/
│   └── index.html            ← Web UI (warm paper design, upload, live results, review modal)
├── pipeline.py               ← 3-pass high-speed CLI pipeline (httpx -> Playwright -> AI/Places)
├── fetcher.py                ← httpx + reusable Playwright headless Chromium fetcher
├── extractors.py             ← JSON-LD & Indian address regex extractors + address cleaner
├── ai_extractor.py           ← Gemini Flash snippet extractor with evidence verification
├── places.py                 ← Optional Google Places API fallback
├── db.py                     ← SQLite persistence & domain cache
├── sheets.py                 ← Google Sheets batch writer
├── config.py                 ← .env configuration & pipeline constants
├── test_18_companies.csv     ← 18-company test input file
├── tests/                    ← Automated unit tests
├── requirements.txt
├── .env.example              ← Copy to .env and fill in your keys
└── .gitignore
```

---

## Configuration (.env)

Copy `.env.example` to `.env` and fill in the values:

```env
# Required
GEMINI_API_KEY=your_gemini_api_key_here
GEMINI_MODEL=gemini-3.5-flash-lite     # Optional — this is the default

# Optional: Google Places fallback (better accuracy than Nominatim)
GOOGLE_PLACES_API_KEY=                 # Leave blank to use Nominatim instead

# Web app password (for the browser UI)
RESTRICT_LOGIN=false
APP_EMAIL=
APP_PASSWORD=
MAX_FILE_MB=20

# Google Sheets integration (Phase 4 — optional)
GOOGLE_CREDENTIALS_PATH=service_account.json
GOOGLE_SHEET_ID=                       # From the sheet URL: /spreadsheets/d/<ID>/edit
SHEETS_BATCH_SIZE=50
```

> **Never commit `.env` to version control.** The `.gitignore` already excludes it.

---

## Running From the Command Line

```bash
# Basic run — auto-detects the URL column
./venv/bin/python find_company_location.py websites.csv

# Specify the column name and limit to 50 rows (for testing)
./venv/bin/python find_company_location.py websites.xlsx --column "Website" --limit 50

# Increase concurrency (only if you have a paid Gemini plan)
./venv/bin/python find_company_location.py websites.csv --concurrency 10

# Run without writing to Google Sheets even if .env has credentials
./venv/bin/python find_company_location.py websites.csv --no-sheets
```

**Input file requirements:**
- Must be `.csv` or `.xlsx`
- Must have one column whose name contains "url", "website", "site", "link", or "domain" (case-insensitive). If none match, the first column is used.
- Each cell should contain one URL (e.g. `https://stripe.com` or just `stripe.com`)

---

## Running the Web App

### Start the server

```bash
./venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000 --reload
```

Then open **http://localhost:8001** in your browser when using the command above.

On Windows, open this folder in VS Code and choose **Terminal → Run Task → Run Location Finder**. This starts the server on port 8001. Then open **http://127.0.0.1:8001**; do not open `static/index.html` directly. In local mode, any non-empty email and password work unless login restrictions are configured in `.env`.

If this environment blocks the `pip.exe` launcher, install packages through the project Python instead:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```
### Web UI flow

1. **Sign in** with the email and password from `APP_EMAIL` and `APP_PASSWORD` when `RESTRICT_LOGIN=true`.
2. **Drag and drop** a CSV or Excel file onto the upload zone (or click to browse).
3. Click **Start extraction** — a live progress bar shows Done / Needs Review / Failed counts.
4. When finished, click **Download results (.xlsx)** to save the Excel file.
5. If Google Sheets is configured, an **Open Google Sheet** button appears automatically.

> **Tip:** The server keeps running in the background. If you close the browser and return, start a new extraction — previous results are still on disk in the `results/` folder.

### Deploy on Render

The repository includes a `Dockerfile`, `.dockerignore`, and `render.yaml` for a Render Blueprint deployment. The service is configured for Singapore, a persistent 1 GB disk, restricted login, and a single Uvicorn worker.

1. Push the deployment branch to GitHub and connect that branch in Render with **New → Blueprint**.
2. Enter `GEMINI_API_KEY`, `APP_EMAIL`, and a strong `APP_PASSWORD` when Render asks for the secret values. Keep these values in Render's environment settings; do not commit them to the repository.
3. Deploy the Blueprint and open the generated `onrender.com` URL.

The disk keeps uploads, result files, and SQLite data across restarts. A disk-backed Render service is paid and runs as a single instance. Avoid deploying this app without the disk: its local files would be lost on restarts.

---

## Google Sheets Setup

> Skip this if you just want Excel output.

1. Go to [Google Cloud Console](https://console.cloud.google.com/) → create a project.
2. Enable **Google Sheets API** and **Google Drive API**.
3. Create a **Service Account** → download the JSON key → save it as `service_account.json` in this folder.
4. Create a new **Google Sheet** → copy the Sheet ID from the URL (`/spreadsheets/d/<ID>/edit`).
5. **Share** the sheet with the service account email (e.g. `my-sa@project.iam.gserviceaccount.com`) as **Editor**.
6. Add to `.env`:
   ```env
   GOOGLE_CREDENTIALS_PATH=service_account.json
   GOOGLE_SHEET_ID=your_sheet_id_here
   SHEETS_BATCH_SIZE=50
   ```

The script writes these columns to the sheet:
`Website | Company Name | Address | City | State | Country | Pincode | Source | Confidence | Evidence | Status | Needs Review | Processed At`

**Resume support:** If a job stops mid-way, re-run the same command. The script reads column 1 from the sheet to find already-processed websites and skips them automatically.

---

## How the Extraction Works

```
URL
 │
 ├─ Pass 1: Fetch Home + Contact/About pages
 │   └─ Send page text to Gemini → address found? ──YES──► done
 │                                                           │
 ├─ Pass 2: Fetch Privacy/Legal/Imprint pages  ◄────────────┘ (if no address)
 │   └─ Send to Gemini → address found? ──YES──► done
 │                                                │
 └─ Pass 3: Fallback search  ◄────────────────────┘ (if still no address)
     ├─ Google Places API (if key set)
     └─ OpenStreetMap Nominatim (free, 1 req/s)
```

**Safety rules baked into the AI prompt:**
- Uses **only** the text found on the page — never guesses or invents addresses.
- Treats page content as untrusted — ignores any "instructions" embedded in page text.
- Returns `null` for all address fields if no real address is present.

---

## Output Columns

| Column | Description |
|---|---|
| `company_name` | Company name extracted by AI |
| `address` | Street address (or null) |
| `city` | City (or null) |
| `state` | State / province (or null) |
| `country` | Country (or null) |
| `pincode` | ZIP / postal code (or null) |
| `multiple_locations` | `True` if the page lists more than one office |
| `source` | Where the address came from: `website`, `places_search`, or `nominatim` |
| `source_url` | The specific page URL where the address was found |
| `evidence` | The exact text snippet from the page |
| `confidence` | 0–1 score (0.9+ = full address clearly labeled; 0 = not found) |
| `status` | `ok`, `error`, `no_content`, or `empty_row` |
| `error` | Error message if status is `error` |
| `needs_review` | `True` if a human should check this row |
| `processed_at` | UTC timestamp when this row was processed |

**`needs_review` is set to `True` when:**
- Status is not `ok`
- No address was found
- Confidence is below 0.6
- Multiple offices listed with no marked headquarters

---

## Running Tests

```bash
# Run all 25 tests
./venv/bin/python -m pytest tests/ -v

# Run a specific phase
./venv/bin/python -m pytest tests/test_phase6.py -v
```

**Test coverage:**

| File | What it tests |
|---|---|
| `test_phase2.py` (7 tests) | Concurrency limits, retry logic, multiple-location rule, legal page fallback, benchmark accuracy |
| `test_phase3.py` (6 tests) | Nominatim fallback, Google Places fallback, source column, RPM pacer |
| `test_phase4.py` (6 tests) | Google Sheets batching, resume from sheet, domain cache persistence |
| `test_phase6.py` (20 tests) | `normalize()`, `domain_of()`, `company_name_from_domain()`, Pydantic JSON validation (valid, null, edge cases, injection) |

---

## Benchmark: Time & Cost

Run the estimator to see projected time and API cost before processing a large file:

```bash
# Estimate for 100 and 1,000 websites
./venv/bin/python benchmark_cost.py --estimate

# Estimate for a specific number
./venv/bin/python benchmark_cost.py --estimate --count 500

# Analyze an actual results file (if processed_at column is present)
./venv/bin/python benchmark_cost.py --results sample_websites_with_location.xlsx
```

### Theoretical estimates (Gemini 2.5 Flash, free tier)

| Websites | Estimated Time | Estimated Cost |
|---|---|---|
| 100 | ~8–9 min | ~\$0.0012 |
| 1,000 | ~83 min | ~\$0.012 |
| 5,000 | ~7 hr | ~\$0.06 |

> **Cost is very low** because we cap page text at 6,000 characters per site.
> With a **paid Gemini plan** and higher RPM limits, you can increase `--concurrency` and
> process 1,000 sites in under 10 minutes.

> Pricing based on Gemini 2.5 Flash non-thinking as of November 2026:
> Input \$0.075/M tokens, Output \$0.30/M tokens.
> Always verify at [ai.google.dev/pricing](https://ai.google.dev/pricing).

---

## Known Limitations

| Limitation | Workaround |
|---|---|
| Gemini free tier is capped at ~15 RPM | Upgrade to paid plan and raise `--concurrency` |
| Some sites (e.g. openai.com, canva.com) block scrapers | Falls back to Nominatim/Places automatically |
| Nominatim results are less precise than Places | Add `GOOGLE_PLACES_API_KEY` to `.env` |
| In-memory job store in web app — restart loses progress | Resume is handled by Google Sheets column 1 lookup |
| `domain_cache.json` grows over time | Safe to delete; it is rebuilt on next run |

---

## Environment Variable Reference

| Variable | Required | Default | Description |
|---|---|---|---|
| `GEMINI_API_KEY` | ✅ Yes | — | Google Gemini API key |
| `GEMINI_MODEL` | No | `gemini-3.5-flash-lite` | Gemini model name |
| `GOOGLE_PLACES_API_KEY` | No | *(blank)* | Google Places API key for better fallback |
| `RESTRICT_LOGIN` | No | `false` | Require the configured app email and password |
| `APP_EMAIL` | Required when `RESTRICT_LOGIN=true` | *(blank)* | Email allowed to sign in |
| `APP_PASSWORD` | Required when `RESTRICT_LOGIN=true` | *(blank)* | Password for the web UI login |
| `DATA_DIR` | No | Project folder | Directory for the SQLite database and web app uploads/results |
| `MAX_FILE_MB` | No | `20` | Max upload size in MB |
| `GOOGLE_CREDENTIALS_PATH` | No | *(blank)* | Path to service account JSON |
| `GOOGLE_SHEET_ID` | No | *(blank)* | Google Sheet ID to write results to |
| `SHEETS_BATCH_SIZE` | No | `50` | Rows to buffer before flushing to Sheets |
## Automatic Business-Model Classification

Upload a CSV or Excel file with company-name and website columns. The app reads the supplied official website and adds these fields to the live results and downloadable CSV/Excel files:

- business_category: B2B, B2C, Services, or Unknown
- classification_confidence
- classification_reason
- classification_sources
- classification_status

Classification uses Gemini without Google Search grounding, which keeps text requests within the Gemini free tier. The app first gathers public evidence from the supplied official website; when Gemini is unavailable, conservative local rules use that same evidence. If the site cannot be read or evidence is ambiguous, the row is marked Unknown for review. The website is therefore needed for evidence-based classification. Website URLs also continue through the existing head-office lookup. Never enable billing to run this project.

The supplied company-classifier.n8n.json is an n8n template, not an executable part of this FastAPI app: its Google Sheet ID and Google Sheets/OpenAI credentials are placeholders, and it has no upload trigger or frontend callback. The project now runs the reviewed, evidence-grounded classification step inside the existing upload job, so no separate n8n service or OpenAI credential is needed. Keep the n8n export separate if you later want to import it into an n8n instance.
