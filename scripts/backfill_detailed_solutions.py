"""
Resumable Free-Tier AI Detailed Solution & Concept-Diagram Backfill Worker (`pg_core_hub.ai_jobs_queue`).

Durability & Sync Guarantees:
  1. Replays any pending entries in `data/drafts/enrichment_pending.jsonl` BEFORE calling AI APIs.
  2. Writes every AI-generated enrichment to `artifacts/enrichment_generated.jsonl` BEFORE D1/file sync.
  3. On D1 failure, keeps the enrichment in `data/drafts/enrichment_pending.jsonl` (zero lost AI work!).
  4. Writes enriched solutions (`shortAnswer`, `keyConcept`, `formulasUsed`, `detailedSteps`,
     `commonMistake`, sanitized `diagramSvg`, `solutionQuality`) back into the matching
     `data/admin/*/tests/*.json` source file so BOTH Cloudflare D1 and GitHub CDN stay in sync.
  5. Uses SQLite-compatible UTC timestamps (`YYYY-MM-DD HH:MM:SS`) for `lock_expires_at` & `next_retry_at`.

Quality Tiers (`solution_quality`):
  1 = Basic explanation
  2 = Rich multi-step solution (`>=2` steps + `key_concept` or `formulas_used` or `common_mistake`)
  3 = Rich multi-step + formulas/diagram (`>=3` steps + (`formulas_used` or sanitized `diagram_svg`))
"""
import argparse
import datetime
import glob
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from d1_rest import is_d1_configured, query_d1

try:
    from google import genai
except ImportError:
    genai = None

try:
    from groq import Groq
except ImportError:
    Groq = None

try:
    from mistralai.client import Mistral
except ImportError:
    try:
        from mistralai import Mistral
    except ImportError:
        Mistral = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN_DIR = os.path.join(ROOT, "data", "admin")
ARTIFACTS_DIR = os.path.join(ROOT, "artifacts")
DRAFTS_DIR = os.path.join(ROOT, "data", "drafts")
GENERATED_LOG_PATH = os.path.join(ARTIFACTS_DIR, "enrichment_generated.jsonl")
PENDING_BUFFER_PATH = os.path.join(DRAFTS_DIR, "enrichment_pending.jsonl")

SYSTEM_PROMPT = """You are a senior Indian board (CBSE/ICSE/ISC/State) and competitive exam (JEE/NEET/NORCET/UPSC/SSC) educator.
Return STRICT JSON ONLY (no markdown fences) with:
{
  "short_answer": "Concise direct final answer",
  "key_concept": "Core law, theorem, or concept name + 1-line definition",
  "formulas_used": ["KaTeX formula strings without outer $"],
  "detailed_steps": ["Step 1: Given / Setup ...", "Step 2: Apply concept ...", "Step 3: Detailed derivation / calculation (be as thorough as needed for Maths, Physics & Chemistry — NO artificial brevity!) ...", "Step 4: Final verification"],
  "common_mistake": "Common exam trap students fall into and how to avoid it",
  "diagram_svg": "Optional clean inline <svg viewBox='0 0 420 220' xmlns='http://www.w3.org/2000/svg'>...</svg> ONLY if a visual diagram (circuit, ray optics, geometry, graph, reaction flow, anatomy schematic) clearly aids understanding; otherwise empty string"
}
Rules for diagram_svg: NO <script>, NO <foreignObject>, NO event handlers (on*), NO external hrefs. Use simple shapes (<line>, <rect>, <circle>, <path>, <polygon>, <text>) with readable dark/slate/blue/emerald colors."""

_DEAD_KEYS = set()
_KEY_COOLDOWN_UNTIL: Dict[str, float] = {}
_RR_INDEX = 0


def _sqlite_utc(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _norm_stem(text: Any) -> str:
    s = str(text or "").lower()
    return " ".join(
        "".join(c if unicodedata.category(c)[:1] in ("L", "M", "N") else " " for c in s).split()
    )[:180]


def _sanitize_svg(raw_svg: Any) -> str:
    txt = str(raw_svg or "").strip()
    if not txt or "<svg" not in txt.lower() or "</svg>" not in txt.lower():
        return ""
    if len(txt) > 8000:
        return ""
    if re.search(r"<(script|iframe|object|embed|foreignobject|style|link|meta|image|feimage|use)\b", txt, flags=re.IGNORECASE):
        return ""
    if re.search(r"\bon[a-z]+\s*=", txt, flags=re.IGNORECASE):
        return ""
    if re.search(r"\b(?:xlink:)?href\s*=", txt, flags=re.IGNORECASE):
        return ""
    # Allow ONLY the standard W3C SVG namespace URI; reject all other URLs/protocols
    url_check = re.sub(r"""xmlns\s*=\s*["']http://www\.w3\.org/2000/svg["']""", "", txt, flags=re.IGNORECASE)
    if re.search(r"(javascript:|data:|vbscript:|https?://)", url_check, flags=re.IGNORECASE):
        return ""
    return txt


def compute_solution_quality(enriched: Dict[str, Any]) -> int:
    steps = [str(s).strip() for s in (enriched.get("detailed_steps") or []) if str(s).strip()]
    formulas = [str(f).strip() for f in (enriched.get("formulas_used") or []) if str(f).strip()]
    concept = str(enriched.get("key_concept") or "").strip()
    mistake = str(enriched.get("common_mistake") or "").strip()
    svg_code = _sanitize_svg(enriched.get("diagram_svg"))

    if len(steps) >= 3 and (formulas or svg_code):
        return 3
    if len(steps) >= 2 and (concept or formulas or mistake):
        return 2
    return 1


def _validate_enrichment(raw: Dict[str, Any], fallback_short: str = "") -> Dict[str, Any]:
    short_ans = str(raw.get("short_answer") or fallback_short or "").strip()[:600]
    key_concept = str(raw.get("key_concept") or "").strip()[:600]
    formulas = [str(f).strip().strip("$").strip() for f in (raw.get("formulas_used") or []) if str(f).strip()][:16]
    steps = [str(s).strip() for s in (raw.get("detailed_steps") or []) if str(s).strip()][:25]
    mistake = str(raw.get("common_mistake") or "").strip()[:600]
    svg_code = _sanitize_svg(raw.get("diagram_svg"))

    if not steps and short_ans:
        steps = [short_ans]
    if not short_ans and not steps:
        raise ValueError("AI returned empty short_answer and empty detailed_steps.")

    out = {
        "short_answer": short_ans,
        "key_concept": key_concept,
        "formulas_used": formulas,
        "detailed_steps": steps,
        "common_mistake": mistake,
        "diagram_svg": svg_code,
    }
    out["solution_quality"] = compute_solution_quality(out)
    return out


def _append_jsonl(path: str, record: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def _load_jsonl(path: str) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            ln = line.strip()
            if not ln:
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    rows.append(obj)
            except json.JSONDecodeError:
                continue
    return rows


def _write_jsonl_atomic(path: str, records: List[Dict[str, Any]]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not records:
        if os.path.exists(path):
            os.remove(path)
        return
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def _build_test_slug_index() -> Dict[str, Any]:
    """Map full test slug AND trailing 8-char UUID prefix to source test JSON paths."""
    idx: Dict[str, List[str]] = {}
    for bucket in ("admin", "teacher", "student"):
        base_dir = os.path.join(ROOT, "data", bucket)
        if not os.path.isdir(base_dir):
            continue
        for fp in glob.glob(os.path.join(base_dir, "*", "tests", "*.json")):
            slug = os.path.splitext(os.path.basename(fp))[0].lower()
            idx.setdefault(slug, []).append(fp)
            # D1 stores source_test_slug as a full UUID while filenames end with -<8hex>
            m = re.search(r"-([0-9a-f]{8})$", slug)
            if m:
                idx.setdefault(f"id8:{m.group(1)}", []).append(fp)
    return idx


def _resolve_test_json_path(slug_index: Dict[str, Any], source_test_slug: str) -> Optional[str]:
    slug_key = str(source_test_slug or "").strip().lower()
    if not slug_key:
        return None
    candidates = list(slug_index.get(slug_key) or [])
    if not candidates and re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", slug_key):
        candidates = list(slug_index.get(f"id8:{slug_key[:8]}") or [])
    elif not candidates:
        m = re.search(r"-([0-9a-f]{8})$", slug_key)
        if m:
            candidates = list(slug_index.get(f"id8:{m.group(1)}") or [])
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0] if os.path.exists(candidates[0]) else None
    for fp in candidates:
        try:
            with open(fp, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if str(data.get("id") or "").strip().lower() == slug_key:
                return fp
        except Exception:
            continue
    return candidates[0] if os.path.exists(candidates[0]) else None


def _write_back_to_source_json(
    slug_index: Dict[str, Any],
    source_test_slug: str,
    stem: str,
    enriched: Dict[str, Any],
    used_slot: str,
) -> bool:
    fp = _resolve_test_json_path(slug_index, source_test_slug)
    if not fp or not os.path.exists(fp):
        return False

    try:
        with open(fp, "r", encoding="utf-8") as fh:
            test_data = json.load(fh)
    except Exception:
        return False

    questions = test_data.get("questions")
    if not isinstance(questions, list):
        return False

    target_norm = _norm_stem(stem)
    if not target_norm:
        return False

    matched = False
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    for q in questions:
        if not isinstance(q, dict):
            continue
        q_norm = _norm_stem(q.get("question") or q.get("questionText") or "")
        if not q_norm:
            continue
        if q_norm == target_norm or (len(target_norm) >= 40 and q_norm.startswith(target_norm[:80])):
            if enriched.get("short_answer"):
                q["shortAnswer"] = enriched["short_answer"]
            if enriched.get("key_concept"):
                q["keyConcept"] = enriched["key_concept"]
            if enriched.get("formulas_used"):
                q["formulasUsed"] = enriched["formulas_used"]
            if enriched.get("detailed_steps"):
                q["detailedSteps"] = enriched["detailed_steps"]
                combined_exp = "\n".join(enriched["detailed_steps"])
                existing_exp = str(q.get("explanation") or "").strip()
                if len(combined_exp) > len(existing_exp):
                    q["explanation"] = combined_exp
            if enriched.get("common_mistake"):
                q["commonMistake"] = enriched["common_mistake"]
            if enriched.get("diagram_svg"):
                q["diagramSvg"] = enriched["diagram_svg"]
            q["solutionQuality"] = max(int(q.get("solutionQuality") or 1), int(enriched.get("solution_quality") or 2))
            q["solutionEnrichedBy"] = used_slot
            q["solutionUpdatedAt"] = now_iso
            matched = True
            break

    if not matched:
        return False

    tmp = fp + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(test_data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, fp)
    return True


def _push_enrichment_to_d1(record: Dict[str, Any]) -> None:
    shard = record["shard"]
    q_uid = record["question_uid"]
    job_id = record.get("job_id")
    enriched = record["enriched"]
    used_slot = record.get("used_slot", "unknown")
    svg_code = _sanitize_svg(enriched.get("diagram_svg"))

    alt_extra = {"diagramSvg": svg_code, "enrichedBy": used_slot} if svg_code else None
    quality = int(enriched.get("solution_quality") or 2)

    if alt_extra:
        query_d1(
            shard,
            "UPDATE questions SET short_answer = COALESCE(NULLIF(?, ''), short_answer), "
            "key_concept = ?, formulas_used_json = ?, detailed_steps_json = ?, common_mistake = ?, "
            "alternate_solutions_json = ?, solution_quality = MAX(solution_quality, ?), "
            "updated_at = CURRENT_TIMESTAMP WHERE question_uid = ?",
            [
                str(enriched.get("short_answer", ""))[:600],
                str(enriched.get("key_concept", ""))[:600],
                json.dumps(enriched.get("formulas_used") or []),
                json.dumps(enriched.get("detailed_steps") or []),
                str(enriched.get("common_mistake", ""))[:600],
                json.dumps([alt_extra]),
                quality,
                q_uid,
            ],
        )
    else:
        query_d1(
            shard,
            "UPDATE questions SET short_answer = COALESCE(NULLIF(?, ''), short_answer), "
            "key_concept = ?, formulas_used_json = ?, detailed_steps_json = ?, common_mistake = ?, "
            "solution_quality = MAX(solution_quality, ?), updated_at = CURRENT_TIMESTAMP WHERE question_uid = ?",
            [
                str(enriched.get("short_answer", ""))[:600],
                str(enriched.get("key_concept", ""))[:600],
                json.dumps(enriched.get("formulas_used") or []),
                json.dumps(enriched.get("detailed_steps") or []),
                str(enriched.get("common_mistake", ""))[:600],
                quality,
                q_uid,
            ],
        )

    if job_id:
        query_d1(
            "pg_core_hub",
            "UPDATE ai_jobs_queue SET status = 'completed', locked_by = NULL, lock_expires_at = NULL, "
            "last_error = NULL, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            [job_id],
        )


def _parse_json_payload(raw_text: str) -> Dict[str, Any]:
    txt = str(raw_text or "").strip()
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE | re.DOTALL).strip()
    m = re.search(r"\{.*\}", txt, flags=re.DOTALL)
    if m:
        txt = m.group(0)
    return json.loads(txt)


def _build_provider_pool() -> List[Tuple[str, str]]:
    pool: List[Tuple[str, str]] = []
    for env_name in ["GEMINI_API_KEY2", "GEMINI_API_KEY_1", "GEMINI_API_KEY"]:
        if (os.environ.get(env_name) or "").strip() and genai:
            pool.append(("gemini", env_name))
    for env_name in ["GROQ_API_KEY", "GROQ_API_KEY2"]:
        if (os.environ.get(env_name) or "").strip() and Groq:
            pool.append(("groq", env_name))
    if (os.environ.get("MISTRAL_API_KEY") or "").strip() and Mistral:
        pool.append(("mistral", "MISTRAL_API_KEY"))
    if (os.environ.get("OPENROUTER_API_KEY") or "").strip():
        pool.append(("openrouter", "OPENROUTER_API_KEY"))
    return pool


def _call_provider(provider: str, env_name: str, prompt: str) -> Dict[str, Any]:
    api_key = (os.environ.get(env_name) or "").strip()
    if provider == "gemini":
        client = genai.Client(api_key=api_key)
        resp = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=f"{SYSTEM_PROMPT}\n\n{prompt}",
        )
        return _parse_json_payload(resp.text or "")

    if provider == "groq":
        client = Groq(api_key=api_key)
        chat = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            response_format={"type": "json_object"},
        )
        return _parse_json_payload(chat.choices[0].message.content or "")

    if provider == "mistral":
        client = Mistral(api_key=api_key)
        resp = client.chat.complete(
            model="mistral-small-latest",
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            response_format={"type": "json_object"},
        )
        return _parse_json_payload(resp.choices[0].message.content or "")

    if provider == "openrouter":
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/chat/completions",
            data=json.dumps({
                "model": "openrouter/free",
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
                "max_tokens": 4096,
            }).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=45) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        return _parse_json_payload(body["choices"][0]["message"]["content"])

    raise RuntimeError(f"Unsupported provider: {provider}")


def call_free_pool(prompt: str) -> Tuple[Dict[str, Any], str]:
    global _RR_INDEX
    pool = _build_provider_pool()
    if not pool:
        raise RuntimeError("No free AI API keys/SDKs available in environment.")

    last_err: Optional[Exception] = None
    max_rounds = 4  # If all keys hit temporary 429 RPM caps, wait & retry instead of stopping!

    for round_idx in range(max_rounds):
        now = time.time()
        attempted_any = False
        earliest_wake = float("inf")

        for offset in range(len(pool)):
            idx = (_RR_INDEX + offset) % len(pool)
            provider, env_name = pool[idx]
            slot = f"{provider}:{env_name}"
            if slot in _DEAD_KEYS:
                continue
            cool_until = _KEY_COOLDOWN_UNTIL.get(slot, 0.0)
            if cool_until > now:
                earliest_wake = min(earliest_wake, cool_until)
                continue

            attempted_any = True
            try:
                parsed = _call_provider(provider, env_name, prompt)
                _RR_INDEX = (idx + 1) % len(pool)
                return parsed, slot
            except Exception as exc:
                msg = str(exc).lower()
                last_err = exc
                if any(tok in msg for tok in ["401", "402", "403", "billing", "invalid api key", "insufficient"]):
                    _DEAD_KEYS.add(slot)
                    print(f"  [circuit-break] {slot} disabled (permanent auth/billing): {str(exc)[:120]}", file=sys.stderr)
                elif any(tok in msg for tok in ["429", "rate limit", "too many requests", "resource exhausted", "quota"]):
                    wake = time.time() + 65
                    _KEY_COOLDOWN_UNTIL[slot] = wake
                    earliest_wake = min(earliest_wake, wake)
                    print(f"  [cooldown 65s] {slot} hit rate limit — rotating & will retry: {str(exc)[:100]}", file=sys.stderr)

        live_slots = [f"{p}:{k}" for p, k in pool if f"{p}:{k}" not in _DEAD_KEYS]
        if not live_slots:
            break
        if round_idx < max_rounds - 1 and earliest_wake < float("inf"):
            wait_s = min(max(int(earliest_wake - time.time()) + 1, 5), 75)
            print(f"  [wait {wait_s}s] All {len(live_slots)} live key(s) cooling down; waiting to continue...", file=sys.stderr)
            time.sleep(wait_s)
        elif not attempted_any:
            break

    raise RuntimeError(f"All free AI keys exhausted or failed: {last_err}")


def defer_job(job_id: str, reason: str, retry_hours: int = 6) -> None:
    next_retry = _sqlite_utc(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=retry_hours))
    query_d1(
        "pg_core_hub",
        "UPDATE ai_jobs_queue SET status = 'deferred', locked_by = NULL, lock_expires_at = NULL, "
        "next_retry_at = ?, last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        [next_retry, reason[:380], job_id],
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill detailed solutions into D1 and source test JSONs.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect config and pending buffer without D1/AI calls.")
    parser.add_argument("--limit", type=int, default=0, help="Override BACKFILL_BATCH_SIZE.")
    args = parser.parse_args()

    pool = _build_provider_pool()
    slug_index = _build_test_slug_index()
    pending_records = _load_jsonl(PENDING_BUFFER_PATH)

    if args.dry_run:
        print(f"[DRY RUN] Active AI slots: {len(pool)} | Indexed source tests: {len(slug_index)} | Pending buffer: {len(pending_records)}")
        print(f"[DRY RUN] D1 configured: {is_d1_configured()}")
        return 0

    if not is_d1_configured():
        print("ERROR: D1 credentials not configured (CLOUDFLARE_D1_ACCOUNT_ID / CLOUDFLARE_D1_API_TOKEN / CLOUDFLARE_D1_CORE_HUB_DB_ID).", file=sys.stderr)
        return 0 if os.environ.get("ALLOW_SKIP_NO_D1") == "1" else 1

    # Phase 1: Replay previously buffered enrichments so ZERO AI output is ever lost
    still_pending: List[Dict[str, Any]] = []
    replayed_ok = 0
    json_synced = 0
    if pending_records:
        print(f"♻️  Replaying {len(pending_records)} buffered enrichment(s) from {PENDING_BUFFER_PATH}...")
        for rec in pending_records:
            try:
                _push_enrichment_to_d1(rec)
                if _write_back_to_source_json(
                    slug_index,
                    rec.get("source_test_slug", ""),
                    rec.get("stem", ""),
                    rec.get("enriched", {}),
                    rec.get("used_slot", "replay"),
                ):
                    json_synced += 1
                replayed_ok += 1
            except Exception as exc:
                rec["last_error"] = str(exc)[:300]
                still_pending.append(rec)
                print(f"  ⚠️ Replay deferred for {rec.get('question_uid')}: {exc}", file=sys.stderr)
        _write_jsonl_atomic(PENDING_BUFFER_PATH, still_pending)

    batch_size = args.limit or int(os.environ.get("BACKFILL_BATCH_SIZE", "180"))
    print(f"🔑 Active free AI pool ({len(pool)} slots): {[f'{p}:{k}' for p, k in pool]}")

    jobs = query_d1(
        "pg_core_hub",
        "SELECT id, target_ref, shard_hint, attempts, max_attempts FROM ai_jobs_queue "
        "WHERE job_type = 'solution_backfill' AND status IN ('queued', 'deferred') "
        "AND attempts < max_attempts AND next_retry_at <= CURRENT_TIMESTAMP "
        "ORDER BY priority ASC, created_at ASC LIMIT ?",
        [batch_size],
    )
    print(f"📋 Claiming up to {len(jobs)} solution backfill jobs...")

    enriched_count = 0
    diagrams_added = 0
    deferred = 0
    buffered_for_retry = len(still_pending)
    quota_exhausted = False
    provider_usage: Dict[str, int] = {}
    new_pending: List[Dict[str, Any]] = list(still_pending)

    for job in jobs:
        job_id = job["id"]
        if quota_exhausted:
            defer_job(job_id, "Deferred due to exhausted free AI quota")
            deferred += 1
            continue

        lock_exp = _sqlite_utc(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=15))
        query_d1(
            "pg_core_hub",
            "UPDATE ai_jobs_queue SET status = 'processing', locked_by = 'gh-actions-backfill', "
            "lock_expires_at = ?, attempts = attempts + 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            [lock_exp, job_id],
        )

        record: Optional[Dict[str, Any]] = None
        try:
            shard = job["shard_hint"]
            q_uid = job["target_ref"]
            q_rows = query_d1(
                shard,
                "SELECT stem, options_json, correct_answer, short_answer, exam_slug, subject_slug, source_test_slug "
                "FROM questions WHERE question_uid = ? LIMIT 1",
                [q_uid],
            )
            if not q_rows:
                query_d1(
                    "pg_core_hub",
                    "UPDATE ai_jobs_queue SET status = 'completed', locked_by = NULL, lock_expires_at = NULL WHERE id = ?",
                    [job_id],
                )
                continue

            q = q_rows[0]
            prompt = (
                f"Exam: {q.get('exam_slug', '')} | Subject: {q.get('subject_slug', '')}\n"
                f"Question: {q.get('stem', '')}\n"
                f"Options: {q.get('options_json', '[]')}\n"
                f"Known Answer: {q.get('correct_answer') or q.get('short_answer') or ''}"
            )
            raw_res, used_slot = call_free_pool(prompt)
            enriched = _validate_enrichment(raw_res, fallback_short=str(q.get("short_answer") or q.get("correct_answer") or ""))
            provider_usage[used_slot] = provider_usage.get(used_slot, 0) + 1
            if enriched.get("diagram_svg"):
                diagrams_added += 1

            record = {
                "job_id": job_id,
                "question_uid": q_uid,
                "shard": shard,
                "source_test_slug": q.get("source_test_slug") or "",
                "stem": q.get("stem") or "",
                "used_slot": used_slot,
                "created_at": _sqlite_utc(datetime.datetime.now(datetime.timezone.utc)),
                "enriched": enriched,
            }

            # Durable write BEFORE remote push — guarantees AI output is NEVER lost
            _append_jsonl(GENERATED_LOG_PATH, record)

            # Sync to Cloudflare D1
            _push_enrichment_to_d1(record)

            # Sync back into source test JSON inside EduTest-data (keeps GitHub CDN aligned with D1)
            if _write_back_to_source_json(
                slug_index,
                record["source_test_slug"],
                record["stem"],
                enriched,
                used_slot,
            ):
                json_synced += 1

            enriched_count += 1
        except Exception as exc:
            msg = str(exc)
            if record is not None:
                # AI succeeded, D1/push failed — keep record in pending buffer for zero data loss!
                record["last_error"] = msg[:300]
                new_pending.append(record)
                buffered_for_retry += 1
                print(f"💾 Preserved AI output in pending buffer for {record['question_uid']}: {msg}", file=sys.stderr)
            else:
                if "exhausted" in msg.lower() or "no free ai" in msg.lower():
                    quota_exhausted = True
                defer_job(job_id, msg)
                deferred += 1
                print(f"⚠️ Deferred {job_id}: {msg}", file=sys.stderr)

    _write_jsonl_atomic(PENDING_BUFFER_PATH, new_pending)
    print(
        f"✅ Backfill run summary: replayed={replayed_ok}, enriched={enriched_count}, "
        f"json_synced={json_synced}, diagrams_svg={diagrams_added}, "
        f"buffered_pending={buffered_for_retry}, deferred={deferred}, usage={provider_usage}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
