"""
Resumable Free-Tier AI Detailed Solution & Concept-Diagram Backfill Worker (`pg_core_hub.ai_jobs_queue`).

Rotates round-robin across ALL free AI keys configured in GitHub Secrets:
  - Gemini (`GEMINI_API_KEY`, `GEMINI_API_KEY_1`, `GEMINI_API_KEY2`)
  - Groq   (`GROQ_API_KEY`, `GROQ_API_KEY2`)
  - Mistral (`MISTRAL_API_KEY`)
  - OpenRouter (`OPENROUTER_API_KEY`, optional)

Produces:
  - `short_answer`: Direct crisp final answer
  - `key_concept`: Core law / theorem / rule
  - `formulas_used`: KaTeX strings (no outer `$`)
  - `detailed_steps`: Multi-step derivation / reasoning (3–6 clear steps)
  - `common_mistake`: Typical exam trap
  - `diagram_svg`: Optional compact safe SVG diagram code (<svg viewBox="0 0 420 220">...</svg>)
    ONLY when a visual (triangle, circuit, ray diagram, graph, cycle, structure) clarifies the concept.

Per-key circuit breaker skips exhausted/429/401 keys automatically and safely defers
remaining jobs if every provider hits quota so zero work is lost.
"""
import datetime
import json
import os
import re
import sys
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


SYSTEM_PROMPT = """You are a senior Indian board (CBSE/ICSE/ISC/State) and competitive exam (JEE/NEET/NORCET/UPSC/SSC) educator.
Return STRICT JSON ONLY (no markdown fences) with:
{
  "short_answer": "Concise direct final answer",
  "key_concept": "Core law, theorem, or concept name + 1-line definition",
  "formulas_used": ["KaTeX formula strings without outer $"],
  "detailed_steps": ["Step 1: Given / Setup ...", "Step 2: Apply concept ...", "Step 3: Calculation / Reasoning ...", "Step 4: Final verification"],
  "common_mistake": "Common exam trap students fall into and how to avoid it",
  "diagram_svg": "Optional clean inline <svg viewBox='0 0 420 220' xmlns='http://www.w3.org/2000/svg'>...</svg> ONLY if a visual diagram (circuit, ray optics, geometry, graph, reaction flow, anatomy schematic) clearly aids understanding; otherwise empty string"
}
Rules for diagram_svg: NO <script>, NO <foreignObject>, NO event handlers (on*), NO external hrefs. Use simple shapes (<line>, <rect>, <circle>, <path>, <polygon>, <text>) with readable dark/slate/blue/emerald colors."""

_DEAD_KEYS = set()
_RR_INDEX = 0


def _sanitize_svg(raw_svg: Any) -> str:
    txt = str(raw_svg or "").strip()
    if not txt or "<svg" not in txt.lower() or "</svg>" not in txt.lower():
        return ""
    if len(txt) > 8000:
        return ""
    # Strip any unsafe tags/attributes defensively
    if re.search(r"<(script|iframe|object|embed|foreignobject)", txt, flags=re.IGNORECASE):
        return ""
    if re.search(r"\bon[a-z]+\s*=", txt, flags=re.IGNORECASE):
        return ""
    if re.search(r"(javascript:|data:|https?://)", txt, flags=re.IGNORECASE):
        return ""
    return txt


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
        val = (os.environ.get(env_name) or "").strip()
        if val and genai:
            pool.append(("gemini", env_name))
    for env_name in ["GROQ_API_KEY", "GROQ_API_KEY2"]:
        val = (os.environ.get(env_name) or "").strip()
        if val and Groq:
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
                "model": "meta-llama/llama-3.3-70b-instruct:free",
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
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
    for offset in range(len(pool)):
        idx = (_RR_INDEX + offset) % len(pool)
        provider, env_name = pool[idx]
        slot = f"{provider}:{env_name}"
        if slot in _DEAD_KEYS:
            continue
        try:
            parsed = _call_provider(provider, env_name, prompt)
            _RR_INDEX = (idx + 1) % len(pool)
            return parsed, slot
        except Exception as exc:
            msg = str(exc).lower()
            last_err = exc
            if any(tok in msg for tok in ["401", "402", "403", "429", "quota", "rate limit", "billing", "insufficient"]):
                _DEAD_KEYS.add(slot)
                print(f"  [circuit-break] {slot} skipped for rest of run: {str(exc)[:120]}", file=sys.stderr)

    raise RuntimeError(f"All free AI keys exhausted or failed: {last_err}")


def defer_job(job_id: str, reason: str, retry_hours: int = 6) -> None:
    next_retry = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=retry_hours)).isoformat()
    query_d1(
        "pg_core_hub",
        "UPDATE ai_jobs_queue SET status = 'deferred', locked_by = NULL, lock_expires_at = NULL, "
        "next_retry_at = ?, last_error = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        [next_retry, reason[:380], job_id],
    )


def main() -> int:
    if not is_d1_configured():
        print("D1 credentials not configured; skipping backfill.")
        return 0

    batch_size = int(os.environ.get("BACKFILL_BATCH_SIZE", "40"))
    pool = _build_provider_pool()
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

    enriched = 0
    diagrams_added = 0
    deferred = 0
    quota_exhausted = False
    provider_usage: Dict[str, int] = {}

    for job in jobs:
        job_id = job["id"]
        if quota_exhausted:
            defer_job(job_id, "Deferred due to exhausted free AI quota")
            deferred += 1
            continue

        lock_exp = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=15)).isoformat()
        query_d1(
            "pg_core_hub",
            "UPDATE ai_jobs_queue SET status = 'processing', locked_by = 'gh-actions-backfill', "
            "lock_expires_at = ?, attempts = attempts + 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            [lock_exp, job_id],
        )

        try:
            shard = job["shard_hint"]
            q_uid = job["target_ref"]
            q_rows = query_d1(
                shard,
                "SELECT stem, options_json, correct_answer, short_answer, exam_slug, subject_slug "
                "FROM questions WHERE question_uid = ? LIMIT 1",
                [q_uid],
            )
            if not q_rows:
                query_d1("pg_core_hub", "UPDATE ai_jobs_queue SET status = 'completed', locked_by = NULL WHERE id = ?", [job_id])
                continue

            q = q_rows[0]
            prompt = (
                f"Exam: {q.get('exam_slug', '')} | Subject: {q.get('subject_slug', '')}\n"
                f"Question: {q.get('stem', '')}\n"
                f"Options: {q.get('options_json', '[]')}\n"
                f"Known Answer: {q.get('correct_answer') or q.get('short_answer') or ''}"
            )
            res, used_slot = call_free_pool(prompt)
            provider_usage[used_slot] = provider_usage.get(used_slot, 0) + 1

            steps = res.get("detailed_steps") or [res.get("short_answer") or q.get("short_answer") or "Verified."]
            formulas = res.get("formulas_used") or []
            svg_code = _sanitize_svg(res.get("diagram_svg"))
            if svg_code:
                diagrams_added += 1

            # Store diagram safely in alternate_solutions_json note only if generated (preserves D1 schema cleanly)
            alt_extra = {"diagramSvg": svg_code, "enrichedBy": used_slot} if svg_code else None
            if alt_extra:
                query_d1(
                    shard,
                    "UPDATE questions SET short_answer = COALESCE(NULLIF(?, ''), short_answer), "
                    "key_concept = ?, formulas_used_json = ?, detailed_steps_json = ?, common_mistake = ?, "
                    "alternate_solutions_json = ?, solution_quality = 2, updated_at = CURRENT_TIMESTAMP WHERE question_uid = ?",
                    [
                        str(res.get("short_answer", ""))[:320],
                        str(res.get("key_concept", ""))[:220],
                        json.dumps(formulas[:8]),
                        json.dumps(steps[:10]),
                        str(res.get("common_mistake", ""))[:320],
                        json.dumps([alt_extra]),
                        q_uid,
                    ],
                )
            else:
                query_d1(
                    shard,
                    "UPDATE questions SET short_answer = COALESCE(NULLIF(?, ''), short_answer), "
                    "key_concept = ?, formulas_used_json = ?, detailed_steps_json = ?, common_mistake = ?, "
                    "solution_quality = 2, updated_at = CURRENT_TIMESTAMP WHERE question_uid = ?",
                    [
                        str(res.get("short_answer", ""))[:320],
                        str(res.get("key_concept", ""))[:220],
                        json.dumps(formulas[:8]),
                        json.dumps(steps[:10]),
                        str(res.get("common_mistake", ""))[:320],
                        q_uid,
                    ],
                )

            query_d1("pg_core_hub", "UPDATE ai_jobs_queue SET status = 'completed', locked_by = NULL WHERE id = ?", [job_id])
            enriched += 1
        except Exception as exc:
            msg = str(exc)
            if "exhausted" in msg.lower() or "no free ai" in msg.lower():
                quota_exhausted = True
            defer_job(job_id, msg)
            deferred += 1
            print(f"⚠️ Deferred {job_id}: {msg}", file=sys.stderr)

    print(f"✅ Backfill run summary: enriched={enriched}, diagrams_svg={diagrams_added}, deferred={deferred}, usage={provider_usage}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
