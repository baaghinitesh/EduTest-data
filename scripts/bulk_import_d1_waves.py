"""
Destructure & Bulk Lean D1 Wave Importer (`EduTest-data` -> R2 Vault + Cloudflare D1 Shards).

Design (100% Free-Tier Safe & Zero Data Loss):
  1. Reads canonical test JSONs under `data/admin/*/tests/*.json`.
  2. Deduplicates every question using `stem_template_hash + numeric_signature + diagram_sha256`
     (matching `EduTest/server/services/questionSplitterService.js`).
  3. Builds TWO payloads per canonical question:
     - **Lean D1 row (2-4 KB, plain text, NO gzip, NO options_json, NO detailed_steps_json):**
       full `stem`, `short_answer`, compact few-line `solution_summary`, `key_concept`,
       SEO taxonomy, dedup hashes, `r2_key`, `diagram_url`, 5-tier visibility.
     - **Full R2 object (plain minified JSON, separators=(",", ":"), ZERO content loss!):**
       full `stem`, `options[]`, `correctAnswer`, `detailedSteps[]`, `formulasUsed[]`,
       `keyConcept`, `commonMistake`, `rubric[]`, `alternateSolutions[]`, sanitized `diagramSvg`.
  4. Inserts into D1 in `50`-row SQL batches (`--batch-size`, max 100) with:
     - automatic single-row fallback when a batch fails,
     - `dead_letter_queue` logging for poison rows (never silently dropped!),
     - resumable checksum state (`data/reports/d1_import_state.json`),
     - daily safety cap (`--max-questions 18000` stays safely under `100,000` D1 writes/day incl. FTS5!).
  5. Emits lightweight `test_question_map` reference rows (~8-12 KB per 100-Q test).

Usage:
  python scripts/bulk_import_d1_waves.py --dry-run --limit-tests 20
  python scripts/bulk_import_d1_waves.py --apply --max-questions 18000 --batch-size 50
  python scripts/bulk_import_d1_waves.py --apply --upload-r2 --max-questions 18000
"""
import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from d1_rest import is_d1_configured, query_d1

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN_DIR = os.path.join(ROOT, "data", "admin")
STATE_PATH = os.path.join(ROOT, "data", "reports", "d1_import_state.json")
DLQ_LOCAL_PATH = os.path.join(ROOT, "artifacts", "d1_wave_dlq.jsonl")

SCHOOL_1_BOARDS = {"cbse", "icse", "isc", "ncert"}
STEM_PREFIXES = (
    "jee", "neet", "norcet", "noecet", "aiims", "gate", "kvpy", "nda",
    "olympiad", "cuet-science", "cuet_science", "bitsat", "wbjee", "mht-cet",
)
GOVT_PREFIXES = (
    "upsc", "ssc", "ibps", "sbi", "rrb", "cat", "clat", "ctet", "dsssb", "cuet", "cds",
)


def _slugify(raw: Any, max_len: int = 56) -> str:
    s = str(raw or "").lower()
    s = re.sub(r"\$+", " ", s)
    s = re.sub(r"\\[a-z]+", " ", s)
    s = re.sub(r"[^a-z0-9\s-]", " ", s).strip()
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s[:max_len].rstrip("-")


def _strip_markup(raw: Any) -> str:
    s = str(raw or "")
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\$+", "", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s


def _template_and_sig(raw_stem: str) -> Tuple[str, str]:
    clean = _strip_markup(raw_stem)
    nums: List[str] = []

    def _repl(m: re.Match) -> str:
        nums.append(m.group(0).lower())
        return "#num#"

    templated = re.sub(r"-?\d+(?:\.\d+)?(?:e[+-]?\d+)?", _repl, clean, flags=re.IGNORECASE)
    templated = re.sub(r"\s+", " ", templated).strip()
    h = hashlib.sha256(templated.encode("utf-8")).hexdigest()
    return h, "|".join(nums)


def _resolve_shard(board_code: str, class_slug: str, exam_slug: str, subject_slug: str) -> str:
    b = board_code.lower().strip()
    c = class_slug.lower().strip()
    e = exam_slug.lower().strip()
    sub = subject_slug.lower().strip()
    target = e or c

    is_comp = bool(e) or any(p in c for p in STEM_PREFIXES + GOVT_PREFIXES)
    if is_comp:
        if any(p in target for p in STEM_PREFIXES) or sub in {"physics", "chemistry", "biology", "botany", "zoology"}:
            return "pg_questions_comp_stem"
        return "pg_questions_comp_govt"

    if b in SCHOOL_1_BOARDS or c.startswith(("cbse", "icse", "isc")):
        return "pg_questions_school_1"
    return "pg_questions_school_2"


def _infer_taxonomy(test_doc: Dict[str, Any], rel_path: str) -> Dict[str, str]:
    parts = rel_path.replace("\\", "/").split("/")
    folder = (parts[2] if len(parts) > 2 else "").lower()
    class_slug = str(test_doc.get("classSlug") or folder or "").lower().strip()
    if class_slug == "noecet":
        class_slug = "norcet"
    board = _slugify(test_doc.get("board") or "", 24)
    exam_slug = ""
    if any(p in class_slug for p in STEM_PREFIXES + GOVT_PREFIXES):
        exam_slug = class_slug
    elif not board:
        for b in ("cbse", "icse", "isc", "west-bengal", "maharashtra", "up-board", "rajasthan"):
            if class_slug.startswith(b):
                board = b
                break
    subject_slug = _slugify(test_doc.get("subject") or (test_doc.get("subjects") or [""])[0] if isinstance(test_doc.get("subjects"), list) else test_doc.get("subject") or "", 36)
    chapter_slug = _slugify(test_doc.get("chapter") or (test_doc.get("chapters") or [""])[0] if isinstance(test_doc.get("chapters"), list) else test_doc.get("chapter") or "", 48)
    return {
        "board_code": board,
        "class_slug": class_slug,
        "exam_slug": exam_slug,
        "subject_slug": subject_slug,
        "chapter_slug": chapter_slug,
    }


def _short_answer(q: Dict[str, Any]) -> str:
    explicit = str(q.get("shortAnswer") or "").strip()
    if explicit:
        return explicit[:360]
    opts = q.get("options") if isinstance(q.get("options"), list) else []
    correct = [o for o in opts if isinstance(o, dict) and o.get("isCorrect")]
    if correct:
        return "; ".join(f"{o.get('letter', '')}) {o.get('text', '')}".strip() for o in correct)[:320]
    ans = q.get("answer") or q.get("correctAnswer")
    if ans:
        return str(ans).strip()[:320]
    return ""


def _solution_summary(q: Dict[str, Any]) -> str:
    steps = q.get("detailedSteps") if isinstance(q.get("detailedSteps"), list) else []
    if steps:
        joined = " | ".join(str(s).strip() for s in steps[:2] if str(s).strip())
        if joined:
            return joined[:480]
    expl = re.sub(r"\s+", " ", str(q.get("explanation") or "")).strip()
    return expl[:480]


def _solution_quality(q: Dict[str, Any]) -> int:
    steps = [str(s).strip() for s in (q.get("detailedSteps") or []) if str(s).strip()]
    formulas = [str(f).strip() for f in (q.get("formulasUsed") or []) if str(f).strip()]
    concept = str(q.get("keyConcept") or "").strip()
    mistake = str(q.get("commonMistake") or "").strip()
    svg = str(q.get("diagramSvg") or "").strip()
    if len(steps) >= 3 and (formulas or svg):
        return 3
    if len(steps) >= 2 and (concept or formulas or mistake):
        return 2
    if len(str(q.get("explanation") or "").strip()) >= 110:
        return 2
    return 1


def _load_state() -> Dict[str, Any]:
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"completed_files": {}, "seen_hashes": {}, "total_q_imported": 0, "total_tests_mapped": 0}


def _save_state(state: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, separators=(",", ":"))
    os.replace(tmp, STATE_PATH)


def _log_dlq(entity_uid: str, error_reason: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(DLQ_LOCAL_PATH), exist_ok=True)
    rec = {"id": f"dlq-{uuid.uuid4().hex[:12]}", "entity_uid": entity_uid, "error": error_reason[:400], "payload": payload}
    with open(DLQ_LOCAL_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")


def _build_r2_client():
    endpoint = os.environ.get("CLOUDFLARE_R2_ENDPOINT", "").strip()
    key = os.environ.get("CLOUDFLARE_R2_ACCESS_KEY_ID", "").strip()
    secret = os.environ.get("CLOUDFLARE_R2_SECRET_ACCESS_KEY", "").strip()
    bucket = os.environ.get("CLOUDFLARE_R2_BUCKET_NAME", "prepguide-edutest-vault").strip()
    if not (endpoint and key and secret and bucket):
        return None, bucket
    try:
        import boto3  # type: ignore
        client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=key,
            aws_secret_access_key=secret,
            region_name="auto",
        )
        return client, bucket
    except Exception as exc:
        print(f"  [R2] boto3 unavailable or init failed ({exc}) — continuing D1-only (r2_synced=0)")
        return None, bucket


def _sql_lit(val: Any) -> str:
    if val is None:
        return "NULL"
    if isinstance(val, bool):
        return "1" if val else "0"
    if isinstance(val, (int, float)):
        return str(val)
    s = str(val).replace("\x00", "").replace("'", "''")
    return f"'{s}'"


def _insert_question_batch(shard: str, rows: List[Tuple[Any, ...]]) -> Tuple[int, int]:
    """Multi-statement Lean INSERT...ON CONFLICT batch (avoids D1's 100-param cap!) with single-row fallback."""
    if not rows:
        return 0, 0
    cols = (
        "question_uid, slug, canonical_id, title, stem, short_answer, solution_summary, "
        "question_type, test_format, options_json, correct_answer, key_concept, "
        "board_code, class_slug, exam_slug, subject_slug, chapter_slug, topic_slug, "
        "difficulty, is_pyq, pyq_exam, pyq_year, stem_template_hash, numeric_signature, "
        "diagram_sha256, diagram_url, r2_key, source_test_slug, source_system, "
        "solution_quality, visibility, target_apps_json, content_version, r2_synced, is_published"
    )
    update_clause = (
        "ON CONFLICT(question_uid) DO UPDATE SET "
        "title = excluded.title, stem = excluded.stem, short_answer = excluded.short_answer, "
        "solution_summary = CASE WHEN excluded.solution_quality >= questions.solution_quality THEN excluded.solution_summary ELSE questions.solution_summary END, "
        "solution_quality = MAX(questions.solution_quality, excluded.solution_quality), "
        "r2_key = excluded.r2_key, r2_synced = MAX(questions.r2_synced, excluded.r2_synced), "
        "updated_at = CURRENT_TIMESTAMP"
    )

    stmts = [
        f"INSERT INTO questions ({cols}) VALUES ({', '.join(_sql_lit(v) for v in row)}) {update_clause};"
        for row in rows
    ]
    # Send up to 25 statements per HTTP call (fast, well within D1 100KB SQL & timeout limits)
    ok = fail = 0
    chunk_size = 25
    for i in range(0, len(stmts), chunk_size):
        chunk_stmts = stmts[i : i + chunk_size]
        chunk_rows = rows[i : i + chunk_size]
        try:
            query_d1(shard, "\n".join(chunk_stmts), [])
            ok += len(chunk_rows)
        except Exception as batch_err:
            print(f"  [Wave] Batch of {len(chunk_rows)} failed on {shard} ({str(batch_err)[:100]}) -> falling back to single rows")
            placeholders = "(" + ", ".join(["?"] * 35) + ")"
            single_sql = f"INSERT INTO questions ({cols}) VALUES {placeholders} {update_clause}"
            for row in chunk_rows:
                try:
                    query_d1(shard, single_sql, list(row))
                    ok += 1
                except Exception as row_err:
                    fail += 1
                    _log_dlq(str(row[0]), str(row_err), {"shard": shard, "slug": row[1]})
    return ok, fail


def _insert_map_batch(rows: List[Tuple[Any, ...]]) -> None:
    if not rows:
        return
    stmts = [
        "INSERT INTO test_question_map "
        "(test_slug, question_shard, question_uid, question_slug, section_name, question_type, question_order, marks, negative_marks) "
        f"VALUES ({', '.join(_sql_lit(v) for v in row)}) "
        "ON CONFLICT(test_slug, question_order) DO UPDATE SET "
        "question_uid = excluded.question_uid, question_slug = excluded.question_slug, "
        "question_shard = excluded.question_shard, section_name = excluded.section_name, "
        "marks = excluded.marks, negative_marks = excluded.negative_marks;"
        for row in rows
    ]
    for i in range(0, len(stmts), 40):
        query_d1("pg_tests_and_materials", "\n".join(stmts[i : i + 40]), [])


def _collect_test_files() -> List[str]:
    files: List[str] = []
    for dp, _, fns in os.walk(ADMIN_DIR):
        if os.path.basename(dp) != "tests":
            continue
        for fn in sorted(fns):
            if fn.endswith(".json"):
                files.append(os.path.join(dp, fn))
    return sorted(files)


def main() -> int:
    parser = argparse.ArgumentParser(description="Destructure canonical tests into Lean D1 + plain minified R2 JSON")
    parser.add_argument("--apply", action="store_true", help="Write to live D1 (default is dry-run)")
    parser.add_argument("--upload-r2", action="store_true", help="Upload plain minified question JSONs to R2")
    parser.add_argument("--batch-size", type=int, default=50, help="SQL rows per batch (max 100)")
    parser.add_argument("--max-questions", type=int, default=18000, help="Daily D1 safety cap (~100k row writes/day)")
    parser.add_argument("--limit-tests", type=int, default=0, help="Limit number of test files (0 = all)")
    args = parser.parse_args()

    batch_size = max(1, min(args.batch_size, 100))
    if args.apply and not is_d1_configured():
        print("ERROR: D1 env vars not configured (CLOUDFLARE_D1_ACCOUNT_ID / TOKEN / DB IDs).", file=sys.stderr)
        return 1

    r2_client, r2_bucket = _build_r2_client() if (args.apply and args.upload_r2) else (None, "prepguide-edutest-vault")
    state = _load_state()
    seen_hashes: Dict[str, Dict[str, str]] = state.get("seen_hashes", {})
    completed_files: Dict[str, str] = state.get("completed_files", {})

    files = _collect_test_files()
    if args.limit_tests > 0:
        files = files[: args.limit_tests]

    pending_by_shard: Dict[str, List[Tuple[Any, ...]]] = defaultdict(list)
    pending_maps: List[Tuple[Any, ...]] = []
    pending_r2: List[Tuple[str, bytes, str]] = []

    def _flush_r2() -> int:
        if not pending_r2 or r2_client is None:
            pending_r2.clear()
            return 0
        items = list(pending_r2)
        pending_r2.clear()
        uploaded = 0

        def _put_one(it: Tuple[str, bytes, str]) -> bool:
            rk, body, quid = it
            try:
                r2_client.put_object(
                    Bucket=r2_bucket,
                    Key=rk,
                    Body=body,
                    ContentType="application/json; charset=utf-8",
                    CacheControl="public, max-age=86400, s-maxage=604800",
                )
                return True
            except Exception as exc:
                _log_dlq(quid, f"r2_put: {exc}", {"r2_key": rk})
                return False

        with ThreadPoolExecutor(max_workers=12) as pool:
            for ok_flag in pool.map(_put_one, items):
                if ok_flag:
                    uploaded += 1
        return uploaded
    stats = {
        "files_scanned": 0,
        "files_skipped_done": 0,
        "q_new": 0,
        "q_reused_dup": 0,
        "q_inserted": 0,
        "q_failed": 0,
        "r2_uploaded": 0,
        "d1_est_bytes": 0,
        "r2_bytes": 0,
    }

    for fpath in files:
        if stats["q_new"] >= args.max_questions:
            print(f"[Cap] Reached --max-questions={args.max_questions}; stopping cleanly for next wave.")
            break

        raw_bytes = open(fpath, "rb").read()
        file_sha = hashlib.sha1(raw_bytes).hexdigest()
        rel_path = os.path.relpath(fpath, ROOT).replace("\\", "/")
        if args.apply and completed_files.get(rel_path) == file_sha:
            stats["files_skipped_done"] += 1
            continue

        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            _log_dlq(rel_path, f"json_decode: {exc}", {"path": rel_path})
            continue

        questions = doc.get("questions") if isinstance(doc.get("questions"), list) else []
        if not questions:
            continue

        stats["files_scanned"] += 1
        tax = _infer_taxonomy(doc, rel_path)
        test_slug = os.path.splitext(os.path.basename(fpath))[0]
        test_format = str(doc.get("testFormat") or "objective").lower()

        for idx, q in enumerate(questions, start=1):
            if not isinstance(q, dict):
                continue
            stem = str(q.get("question") or q.get("stem") or "").strip()
            if not stem:
                continue

            tpl_hash, num_sig = _template_and_sig(stem)
            diag_sha = str(q.get("diagramSha256") or "")
            dedup_key = f"{tpl_hash}:{num_sig}:{diag_sha}"
            sub_slug = _slugify(q.get("subject") or tax["subject_slug"], 36)
            shard = _resolve_shard(tax["board_code"], tax["class_slug"], tax["exam_slug"], sub_slug)

            if dedup_key in seen_hashes:
                canon = seen_hashes[dedup_key]
                stats["q_reused_dup"] += 1
                pending_maps.append((
                    test_slug, canon["shard"], canon["uid"], canon["slug"],
                    str(q.get("section") or "Section A")[:80],
                    str(q.get("type") or "mcq").lower()[:24],
                    idx, float(q.get("marks") or 4), float(q.get("negativeMark") or 0),
                ))
                continue

            q_uid = str(q.get("id") or "").strip() or f"pgq-{hashlib.sha1(dedup_key.encode('utf-8')).hexdigest()[:12]}"
            q_slug = f"{_slugify(sub_slug or 'q', 18)}-{_slugify(stem, 48)}-{re.sub(r'[^a-z0-9]', '', q_uid)[-8:].lower()}"
            q_title = (re.sub(r"\$+", "", stem).strip()[:92])
            short_ans = _short_answer(q)
            sol_sum = _solution_summary(q)
            key_concept = str(q.get("keyConcept") or "").strip()[:300]
            qual = _solution_quality(q)
            r2_key = f"questions/{shard.replace('pg_questions_', '')}/{sub_slug or 'general'}/{q_slug}.json"

            # Plain minified full JSON for R2 (ZERO content loss, NO pre-gzip!)
            full_r2_obj = {
                "questionUid": q_uid,
                "slug": q_slug,
                "title": q_title,
                "stem": stem,
                "questionType": str(q.get("type") or "mcq").lower(),
                "options": q.get("options") or [],
                "correctAnswer": q.get("answer") or q.get("correctAnswer") or "",
                "correctAnswers": q.get("correctAnswers") or [],
                "shortAnswer": short_ans,
                "keyConcept": key_concept,
                "formulasUsed": q.get("formulasUsed") or [],
                "detailedSteps": q.get("detailedSteps") or [],
                "explanation": q.get("explanation") or "",
                "commonMistake": q.get("commonMistake") or "",
                "rubric": q.get("rubric") or [],
                "alternateSolutions": q.get("alternateSolutions") or [],
                "diagramSvg": q.get("diagramSvg") or "",
                "diagramUrl": q.get("imageUrl") or "",
                "sourceTestSlug": test_slug,
                "taxonomy": {**tax, "subject_slug": sub_slug, "topic_slug": _slugify(q.get("topic") or "", 48)},
                "difficulty": str(q.get("difficulty") or "medium").lower(),
                "solutionQuality": qual,
                "contentVersion": 1,
            }
            r2_bytes = json.dumps(full_r2_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            stats["r2_bytes"] += len(r2_bytes)

            r2_synced = 0
            if r2_client is not None:
                pending_r2.append((r2_key, r2_bytes, q_uid))
                r2_synced = 1
                if len(pending_r2) >= 60:
                    stats["r2_uploaded"] += _flush_r2()

            # Strict Lean D1 row (plain text, NO gzip, NO options_json, NO detailed_steps_json!)
            d1_row = (
                q_uid, q_slug, q_uid, q_title, stem, short_ans, sol_sum,
                str(q.get("type") or "mcq").lower(), test_format, "[]",
                str(q.get("answer") or q.get("correctAnswer") or "")[:120], key_concept,
                tax["board_code"], tax["class_slug"], tax["exam_slug"], sub_slug, tax["chapter_slug"],
                _slugify(q.get("topic") or "", 48),
                str(q.get("difficulty") or "medium").lower(),
                1 if (doc.get("isPyq") or q.get("isPyq")) else 0,
                str(doc.get("pyqExam") or "")[:40],
                int(doc.get("examYear") or 0) or None,
                tpl_hash, num_sig, diag_sha or None,
                str(q.get("imageUrl") or "")[:300],
                r2_key, test_slug, "prepguide", qual, "public_both",
                '["prepguide","gmp"]', 1, r2_synced, 1,
            )
            stats["d1_est_bytes"] += sum(len(str(x).encode("utf-8")) for x in d1_row if x is not None)
            stats["q_new"] += 1
            seen_hashes[dedup_key] = {"uid": q_uid, "slug": q_slug, "shard": shard}
            pending_by_shard[shard].append(d1_row)
            pending_maps.append((
                test_slug, shard, q_uid, q_slug,
                str(q.get("section") or "Section A")[:80],
                str(q.get("type") or "mcq").lower()[:24],
                idx, float(q.get("marks") or 4), float(q.get("negativeMark") or 0),
            ))

            if args.apply and len(pending_by_shard[shard]) >= batch_size:
                ok, fail = _insert_question_batch(shard, pending_by_shard[shard])
                stats["q_inserted"] += ok
                stats["q_failed"] += fail
                pending_by_shard[shard].clear()

        if args.apply and len(pending_maps) >= batch_size:
            try:
                _insert_map_batch(pending_maps)
                pending_maps.clear()
            except Exception as exc:
                print(f"  [Map] Flush failed: {exc}")
                _log_dlq(test_slug, f"map_flush: {exc}", {"test_slug": test_slug, "count": len(pending_maps)})

        if args.apply:
            completed_files[rel_path] = file_sha

    # Flush remaining buffers
    if args.apply:
        if pending_r2:
            stats["r2_uploaded"] += _flush_r2()
        for shard, rows in pending_by_shard.items():
            if rows:
                ok, fail = _insert_question_batch(shard, rows)
                stats["q_inserted"] += ok
                stats["q_failed"] += fail
        if pending_maps:
            try:
                _insert_map_batch(pending_maps)
            except Exception as exc:
                _log_dlq("final_map_flush", str(exc), {"count": len(pending_maps)})
        state["completed_files"] = completed_files
        state["seen_hashes"] = seen_hashes
        state["total_q_imported"] = state.get("total_q_imported", 0) + stats["q_inserted"]
        _save_state(state)

    avg_d1 = round(stats["d1_est_bytes"] / max(stats["q_new"], 1))
    avg_r2 = round(stats["r2_bytes"] / max(stats["q_new"], 1))
    print("\n=== BULK LEAN D1 WAVE REPORT ===")
    print(f"Mode:             {'APPLY (LIVE)' if args.apply else 'DRY-RUN'}")
    print(f"Files scanned:    {stats['files_scanned']} (skipped done: {stats['files_skipped_done']})")
    print(f"New unique Qs:    {stats['q_new']} (reused exact dups: {stats['q_reused_dup']})")
    print(f"Avg Lean D1 row:  {avg_d1} bytes raw (~{round(avg_d1 * 1.8)} bytes w/ SQLite+FTS overhead)")
    print(f"Avg Minified R2:  {avg_r2} bytes (plain JSON, zero loss!)")
    if args.apply:
        print(f"Inserted / Fail:  {stats['q_inserted']} / {stats['q_failed']}")
        print(f"R2 uploaded:      {stats['r2_uploaded']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
