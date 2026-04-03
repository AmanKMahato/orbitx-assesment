"""
AI Document Processing Pipeline
Processes PDFs and text files, extracts structured fields via Gemini LLM, and writes JSON output.
"""

import os
import json
import logging
import asyncio
import aiohttp
import time
from pathlib import Path
from datetime import datetime
from typing import Optional
from dotenv import load_dotenv

import fitz  # PyMuPDF

load_dotenv()

# ─────────────────────────────────────────────
# Logging Setup
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("logs/pipeline.log"),
    ],
)
log = logging.getLogger(__name__)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
MODEL = "gemini-1.5-flash"
GEMINI_URL = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
MAX_RETRIES = 2
SUPPORTED_EXTENSIONS = {".pdf", ".txt"}

# ─────────────────────────────────────────────
# Step 1: Text Extraction
# ─────────────────────────────────────────────

def extract_text(file_path: Path) -> Optional[str]:
    """Extract raw text from a PDF or TXT file."""
    suffix = file_path.suffix.lower()
    try:
        if suffix == ".txt":
            text = file_path.read_text(encoding="utf-8", errors="replace").strip()
            return text if text else None

        elif suffix == ".pdf":
            doc = fitz.open(str(file_path))
            pages_text = []
            for page in doc:
                pages_text.append(page.get_text())
            doc.close()
            text = "\n".join(pages_text).strip()
            return text if text else None

        else:
            return None

    except Exception as e:
        log.error(f"Text extraction failed for {file_path.name}: {e}")
        return None


# ─────────────────────────────────────────────
# Step 2: LLM Calls (Async)
# ─────────────────────────────────────────────

SYSTEM_PROMPT = """You are a document analysis engine. Your job is to:
1. Detect the document type (invoice, contract, report, receipt, or other).
2. Extract relevant structured fields (return null for any missing values — never use "N/A").
3. Write a concise 2–4 sentence summary.
4. Assign a confidence level: high, medium, or low.

ALWAYS respond with valid JSON only. No markdown. No explanation outside the JSON object.

Return this exact schema:
{
  "doc_type": "<string>",
  "extracted_fields": {
    <type-specific key-value pairs, values are string | number | null | array>
  },
  "summary": "<2-4 sentence string>",
  "confidence": "high" | "medium" | "low"
}

Field guidelines by document type:

invoice / receipt:
  vendor_name, invoice_number, invoice_date, due_date, total_amount (number), currency, line_items (array of {description, quantity, unit_price, total})

contract:
  parties (array of strings), effective_date, expiration_date, contract_type, governing_law, key_obligations (array of strings), total_value (number or null)

report:
  title, author, date, report_type, key_findings (array of strings), recommendations (array of strings)

other:
  Use best-effort field names relevant to the document.

CRITICAL: amounts must be numbers, dates must be ISO strings (YYYY-MM-DD), missing values must be null."""


async def call_llm(session: aiohttp.ClientSession, text: str, attempt: int = 0) -> dict:
    """Call Gemini API and parse JSON response."""
    strictness = "" if attempt == 0 else " Be extra strict: every field must be present or explicitly null. Return ONLY valid JSON."

    prompt = f"{SYSTEM_PROMPT}\n\nAnalyze this document and return structured JSON.{strictness}\n\n---\n{text[:12000]}\n---"

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 1500,
            "responseMimeType": "application/json",  # Force JSON output mode
        },
    }

    headers = {"content-type": "application/json"}
    url = f"{GEMINI_URL}?key={GEMINI_API_KEY}"

    async with session.post(url, json=payload, headers=headers) as resp:
        if resp.status != 200:
            body = await resp.text()
            raise ValueError(f"API error {resp.status}: {body[:200]}")
        data = await resp.json()

    raw = data["candidates"][0]["content"]["parts"][0]["text"].strip()
    # Strip any accidental markdown fences
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    raw = raw.strip()
    return json.loads(raw)


# ─────────────────────────────────────────────
# Step 3: Validation
# ─────────────────────────────────────────────

def validate_fields(doc_type: str, fields: dict) -> list[str]:
    """Validate extracted field types and formats. Returns list of warning strings."""
    issues = []

    # Amount fields should be numeric
    for amount_key in ["total_amount", "total_value", "unit_price", "total"]:
        val = fields.get(amount_key)
        if val is not None and not isinstance(val, (int, float)):
            issues.append(f"'{amount_key}' should be numeric, got: {type(val).__name__}")

    # Date fields should look like ISO strings
    for date_key in ["invoice_date", "due_date", "effective_date", "expiration_date", "date"]:
        val = fields.get(date_key)
        if val is not None and isinstance(val, str):
            try:
                datetime.fromisoformat(val)
            except ValueError:
                issues.append(f"'{date_key}' is not a valid ISO date: {val!r}")

    return issues


# ─────────────────────────────────────────────
# Step 4: Process One File
# ─────────────────────────────────────────────

async def process_file(session: aiohttp.ClientSession, file_path: Path) -> dict:
    """Full pipeline for a single file: extract → LLM → validate → package."""
    result = {
        "file": file_path.name,
        "doc_type": None,
        "extracted_fields": {},
        "summary": None,
        "confidence": None,
        "validation_warnings": [],
        "errors": [],
        "status": "ok",
    }

    # ── Text extraction ──
    suffix = file_path.suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        log.warning(f"Skipping unsupported file type: {file_path.name}")
        result["status"] = "skipped"
        result["errors"].append(f"Unsupported file type: {suffix}")
        return result

    text = extract_text(file_path)
    if text is None:
        log.warning(f"Empty or unreadable file: {file_path.name}")
        result["status"] = "skipped"
        result["errors"].append("File is empty or could not be read")
        return result

    # ── LLM extraction with retry ──
    llm_data = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            llm_data = await call_llm(session, text, attempt=attempt)
            break
        except (json.JSONDecodeError, KeyError) as e:
            log.warning(f"LLM parse failure on {file_path.name} (attempt {attempt+1}): {e}")
            if attempt == MAX_RETRIES:
                result["confidence"] = "low_confidence"
                result["errors"].append(f"LLM returned malformed JSON after {MAX_RETRIES+1} attempts")
                result["status"] = "partial"
        except Exception as e:
            log.error(f"LLM call error on {file_path.name}: {e}")
            result["errors"].append(str(e))
            result["status"] = "failed"
            return result

    if llm_data:
        result["doc_type"] = llm_data.get("doc_type")
        result["extracted_fields"] = llm_data.get("extracted_fields", {})
        result["summary"] = llm_data.get("summary")
        result["confidence"] = llm_data.get("confidence", "low")

        # ── Validation ──
        warnings = validate_fields(result["doc_type"], result["extracted_fields"])
        result["validation_warnings"] = warnings
        if warnings:
            log.warning(f"Validation issues in {file_path.name}: {warnings}")
            if result["confidence"] == "high":
                result["confidence"] = "medium"

    log.info(f"✓ Processed: {file_path.name} [{result['doc_type']} | {result['confidence']}]")
    return result


# ─────────────────────────────────────────────
# Step 5: Batch Runner
# ─────────────────────────────────────────────

async def run_pipeline(input_dir: str, output_path: str):
    """Discover all files, process concurrently, write JSON output."""
    input_path = Path(input_dir)
    if not input_path.exists():
        log.error(f"Input directory does not exist: {input_dir}")
        return

    all_files = sorted(input_path.iterdir())
    total = len(all_files)
    log.info(f"Found {total} file(s) in {input_dir}")

    t_start = time.perf_counter()

    connector = aiohttp.TCPConnector(limit=5)
    async with aiohttp.ClientSession(connector=connector) as session:
        tasks = [process_file(session, f) for f in all_files]
        results = await asyncio.gather(*tasks)

    elapsed = time.perf_counter() - t_start

    # ── Stats ──
    ok = sum(1 for r in results if r["status"] == "ok")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    failed = sum(1 for r in results if r["status"] in ("failed", "partial"))

    log.info(f"\n{'='*50}")
    log.info(f"Pipeline complete in {elapsed:.2f}s")
    log.info(f"  Processed : {ok}")
    log.info(f"  Skipped   : {skipped}")
    log.info(f"  Failed    : {failed}")
    log.info(f"  Total     : {total}")
    log.info(f"{'='*50}\n")

    # ── Write output ──
    out = {
        "run_at": datetime.utcnow().isoformat() + "Z",
        "stats": {"total": total, "processed": ok, "skipped": skipped, "failed": failed},
        "documents": results,
    }
    Path(output_path).write_text(json.dumps(out, indent=2, ensure_ascii=False))
    log.info(f"Output written to: {output_path}")


# ─────────────────────────────────────────────
# CLI Entry Point
# ─────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="AI Document Processing Pipeline")
    parser.add_argument("--input", default="./sample_docs", help="Folder of documents to process")
    parser.add_argument("--output", default="./output/results.json", help="Output JSON file path")
    args = parser.parse_args()

    asyncio.run(run_pipeline(args.input, args.output))
