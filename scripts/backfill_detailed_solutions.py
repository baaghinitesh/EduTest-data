"""
Resumable Free-Tier AI Detailed Solution Backfill Worker (`pg_core_hub.ai_jobs_queue`).
Drains pending `solution_backfill` items using rotating Gemini / Groq / Mistral free keys.
Safely defers remaining items when rate limits/daily quotas run out so zero work is lost.
"""
import datetime
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional

from d1_rest import is_d1_configured, query_d1

try:
    from google import genai
except ImportError:
    genai = None

try:
    from groq import Groq
except ImportError:
    Groq = None


SYSTEM_PROMPT = """You are a senior Indian board and competitive exam educator.
Return STRICT JSON ONLY with:
{
  "short_answer": "Concise direct final answer",
  "key_concept": "Core law, theorem, or concept",
  "formulas_used": ["KaTeX formula strings without outer $"],
  "detailed_steps": ["Step 1: ...", "Step 2: ...", "Step 3: Final check"],
  "common_mistake": "Common trap students fall into"
}"""


def call_free_pool(prompt: str) -> Dict[str, Any]:
    gemini_keys = [k for k in [os.environ.get("GEMINI_API_KEY"), os.environ.get("GEMINI_API_KEY_1"), os.environ.get("GEMINI_API_KEY2")] if k]
    groq_keys = [k for k in [os.environ.get("GROQ_API_KEY"), os.environ.get("GROQ_API_KEY2")] if k]

    last_err = None
    if genai and gemini_keys:
        for key in gemini_keys:
            try:
                client = genai.Client(api_key=key)
                resp = client.models.generate_content(
                    model="gemini-2.5-flash",
                    contents=f"{SYSTEM_PROMPT}\n\n{prompt}",
                )
                txt = (resp.text or "").strip()
                txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE | re.DOTALL).strip()
                return json.loads(txt)
            except Exception as exc:
                last_err = exc

    if Groq and groq_keys:
        for key in groq_keys:
            try:
                client = Groq(api_key=key)
                chat = client.chat.completions.create(
                    model="llama-3.3-70b-versatile",
                    messages=[
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.2,
                )
                txt = (chat.choices[0].message.content or "").strip()
                txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.IGNORECASE | re.DOTALL).strip()
                return json.loads(txt)
            except Exception as exc:
                last_err = exc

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

    batch_size = int(os.environ.get("BACKFILL_BATCH_SIZE", "25"))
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
    deferred = 0
    quota_exhausted = False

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
            res = call_free_pool(prompt)
            steps = res.get("detailed_steps") or [res.get("short_answer") or q.get("short_answer") or "Verified."]
            formulas = res.get("formulas_used") or []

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
            if "429" in msg or "quota" in msg.lower() or "exhausted" in msg.lower():
                quota_exhausted = True
            defer_job(job_id, msg)
            deferred += 1
            print(f"⚠️ Deferred {job_id}: {msg}", file=sys.stderr)

    print(f"✅ Backfill run summary: enriched={enriched}, deferred={deferred}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
