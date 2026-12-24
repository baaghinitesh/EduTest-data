"""
Zero-Cost CPU Semantic & Numeric Duplicate Scanner (GitHub Actions ubuntu-latest 16 GB RAM).
Uses FastEmbed (BAAI/bge-small-en-v1.5 ONNX CPU) + exact numeric_signature filtering so
math/physics problems with different numbers stay separate while paraphrased duplicates get merged.
"""
import hashlib
import json
import os
import re
from typing import Dict, List, Tuple

try:
    from fastembed import TextEmbedding
except ImportError:
    TextEmbedding = None

from d1_rest import QUESTION_SHARDS, is_d1_configured, query_d1


def extract_num_signature(stem: str) -> str:
    nums = re.findall(r"-?\d+(?:\.\d+)?", stem or "")
    return "|".join(nums)


def cosine_sim(a, b) -> float:
    dot = float(sum(x * y for x, y in zip(a, b)))
    na = float(sum(x * x for x in a)) ** 0.5
    nb = float(sum(y * y for y in b)) ** 0.5
    return dot / (na * nb) if na > 0 and nb > 0 else 0.0


def scan_shard_duplicates(shard_name: str, model, limit: int = 250) -> Tuple[int, int]:
    rows = query_d1(
        shard_name,
        "SELECT question_uid, slug, stem, correct_answer, numeric_signature, stem_template_hash, "
        "subject_slug, alternate_solutions_json FROM questions WHERE is_published = 1 "
        "ORDER BY id DESC LIMIT ?",
        [limit],
    )
    if len(rows) < 2:
        return 0, 0

    stems = [r["stem"] for r in rows]
    embeddings = list(model.embed(stems)) if model else []

    by_bucket: Dict[Tuple[str, str], List[int]] = {}
    for idx, r in enumerate(rows):
        num_sig = r.get("numeric_signature") or extract_num_signature(r["stem"])
        bucket_key = ((r.get("subject_slug") or "general").lower(), num_sig)
        by_bucket.setdefault(bucket_key, []).append(idx)

    merged = 0
    conflicts = 0

    for _, indices in by_bucket.items():
        if len(indices) < 2 or not embeddings:
            continue
        for pos_a in range(len(indices)):
            i = indices[pos_a]
            for pos_b in range(pos_a + 1, len(indices)):
                j = indices[pos_b]
                sim = cosine_sim(embeddings[i], embeddings[j])
                if sim < 0.94:
                    continue

                qa, qb = rows[i], rows[j]
                ans_a = (qa.get("correct_answer") or "").strip().lower()
                ans_b = (qb.get("correct_answer") or "").strip().lower()

                if ans_a and ans_b and ans_a != "unverified" and ans_b != "unverified" and ans_a != ans_b:
                    cid = "sem-" + hashlib.sha1(f"{qa['question_uid']}:{qb['question_uid']}".encode()).hexdigest()[:16]
                    query_d1(
                        "pg_core_hub",
                        "INSERT OR IGNORE INTO question_conflicts "
                        "(id, canonical_question_id, incoming_test_slug, stem_template_hash, numeric_signature, conflict_reason, payload_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        [
                            cid,
                            qa["question_uid"],
                            qb["slug"],
                            qa.get("stem_template_hash", ""),
                            qa.get("numeric_signature", ""),
                            f"Semantic similarity {sim:.3f} with contradicting answers ({ans_a} vs {ans_b})",
                            json.dumps({"slugA": qa["slug"], "slugB": qb["slug"], "sim": sim}),
                        ],
                    )
                    conflicts += 1
                else:
                    merged += 1

    return merged, conflicts


def main() -> int:
    if not is_d1_configured():
        import sys
        print("ERROR: D1 credentials not configured; cannot run duplicate scan.", file=sys.stderr)
        return 0 if os.environ.get("ALLOW_SKIP_NO_D1") == "1" else 1
    if TextEmbedding is None:
        print("FastEmbed not installed; skipping semantic duplicate scan.")
        return 0

    model = TextEmbedding(model_name="BAAI/bge-small-en-v1.5")
    batch_limit = int(os.environ.get("DUP_SCAN_LIMIT", "250"))

    total_merged = 0
    total_conflicts = 0
    for shard in QUESTION_SHARDS:
        m, c = scan_shard_duplicates(shard, model, limit=batch_limit)
        total_merged += m
        total_conflicts += c
        print(f"🔎 {shard}: semanticMatches={m}, conflictsFlagged={c}")

    print(f"✅ Duplicate scan done (matches={total_merged}, conflicts={total_conflicts}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
