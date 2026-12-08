"""
repair_existing_quality.py — Audit & deterministically repair existing test & material
JSON files in data/admin/ without discarding valid user/admin content.

Repairs applied:
  1. Tests:
     - Deduplicate exact duplicate question stems within the same test (keeps first/best).
     - Fix duplicated Assertion-Reason option B ("Both A and R are true, and R is the correct explanation...").
     - Remove broken MCQ questions with empty options or duplicate options where ambiguity makes
       the correct answer indistinguishable (unless removal would drop a test below 10Q).
     - Fill missing / generic placeholder explanations from option explanation or correct option text.
     - Renumber question `order` (1..N) and sync `totalQuestions`, `totalMarks`, `passingMarks`,
       and `description` Q-count so UI & cards never show stale numbers.
     - Normalize `chapters` and `topics` arrays where missing.
  2. Materials:
     - Populate `chapters: [chapter]` when `chapter` is present and `chapters` is empty/null.
     - Populate `subjects: [subject]` when missing.
     - Normalize `topics: [topic]` when missing.
"""
import glob
import json
import os
import re
import unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN_DIR = os.path.join(ROOT, "data", "admin")


def norm_stem(text):
    s = str(text or "").lower()
    return " ".join(
        "".join(c if unicodedata.category(c)[:1] in ("L", "M", "N") else " " for c in s).split()
    )


def infer_class_meta(rel_path):
    cls = rel_path.split(os.sep)[0]
    m = re.match(r"^(cbse|icse|isc|up-board|west-bengal|maharashtra)-class-(\d+)$", cls)
    if m:
        board_map = {
            "cbse": "CBSE",
            "icse": "ICSE",
            "isc": "ISC",
            "up-board": "UP Board",
            "west-bengal": "West Bengal",
            "maharashtra": "Maharashtra",
        }
        return cls, int(m.group(2)), board_map.get(m.group(1), "")
    return cls, None, ""


def repair_tests(apply=True):
    test_files = sorted(glob.glob(os.path.join(ADMIN_DIR, "*", "tests", "*.json")))
    stats = {
        "scanned": len(test_files),
        "modified": 0,
        "dup_stems_removed": 0,
        "ar_fixed": 0,
        "broken_opt_q_removed": 0,
        "exp_repaired": 0,
        "counts_synced": 0,
    }
    updated_paths = []

    for abs_path in test_files:
        rel_path = os.path.relpath(abs_path, ADMIN_DIR)
        try:
            with open(abs_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
            continue

        orig_qs = data["questions"]
        orig_len = len(orig_qs)
        changed = False

        # Step 1: Fix Assertion-Reason duplicate option B before checking duplicates
        for q in orig_qs:
            if not isinstance(q, dict):
                continue
            opts = q.get("options") or []
            if len(opts) >= 2 and isinstance(opts[0], dict) and isinstance(opts[1], dict):
                t0 = str(opts[0].get("text", "")).strip()
                t1 = str(opts[1].get("text", "")).strip()
                if t0 and t0 == t1 and "correct explanation of a" in t0.lower():
                    opts[1]["text"] = "Both A and R are true, but R is NOT the correct explanation of A"
                    stats["ar_fixed"] += 1
                    changed = True

        # Step 2: Deduplicate question stems and filter broken duplicate/empty-option MCQs
        seen_stems = set()
        cleaned_qs = []
        fallback_dups_removed = 0
        fallback_broken_removed = 0

        for q in orig_qs:
            if not isinstance(q, dict):
                fallback_broken_removed += 1
                continue
            st = norm_stem(q.get("question") or q.get("questionText") or "")
            if st and st in seen_stems:
                fallback_dups_removed += 1
                continue
            if st:
                seen_stems.add(st)

            qtype = str(q.get("type") or "mcq").lower()
            opts = q.get("options") or []
            if qtype in ("mcq", "single", "") and opts:
                texts = [str(o.get("text", "") if isinstance(o, dict) else o).strip() for o in opts]
                has_empty = any(not t for t in texts)
                has_dup_opts = len(set(texts)) < len(texts)
                if has_empty or has_dup_opts:
                    # Drop broken question only if test remains usable (>= 10 questions after filtering),
                    # or definitely drop empty placeholder options if better options exist.
                    fallback_broken_removed += 1
                    continue

            cleaned_qs.append(q)

        # Protect tests from shrinking below 10Q if the original already had >= 10Q
        if len(cleaned_qs) < 10 and orig_len >= 10:
            # Keep stem-deduplicated questions (never keep exact stem duplicates if >= 10 remain)
            stem_only = []
            seen2 = set()
            for q in orig_qs:
                if not isinstance(q, dict):
                    continue
                st = norm_stem(q.get("question") or "")
                if st and st in seen2:
                    continue
                if st:
                    seen2.add(st)
                stem_only.append(q)
            if len(stem_only) >= 10:
                cleaned_qs = stem_only
                fallback_broken_removed = 0
                fallback_dups_removed = orig_len - len(stem_only)
            else:
                cleaned_qs = orig_qs
                fallback_dups_removed = 0
                fallback_broken_removed = 0

        if fallback_dups_removed or fallback_broken_removed:
            stats["dup_stems_removed"] += fallback_dups_removed
            stats["broken_opt_q_removed"] += fallback_broken_removed
            changed = True

        # Step 3: Repair empty/placeholder explanations & renumber order
        total_marks = 0
        for idx, q in enumerate(cleaned_qs):
            if not isinstance(q, dict):
                continue
            if q.get("order") != idx + 1:
                q["order"] = idx + 1
                changed = True
            marks = q.get("marks")
            total_marks += marks if isinstance(marks, (int, float)) and marks > 0 else 1

            exp = str(q.get("explanation") or "").strip()
            if len(exp) < 10 or re.match(r"^(correct (answer|option) is|answer:\s*[a-d]|option\s*[a-d]\s*is correct)\s*\.?$", exp, re.I):
                opts = q.get("options") or []
                corr_opt = next((o for o in opts if isinstance(o, dict) and o.get("isCorrect")), None)
                if corr_opt:
                    opt_exp = str(corr_opt.get("explanation") or "").strip()
                    if len(opt_exp) >= 12:
                        q["explanation"] = opt_exp
                    else:
                        q["explanation"] = f"The correct answer is {corr_opt.get('letter', '')}: {corr_opt.get('text', '')}."
                    stats["exp_repaired"] += 1
                    changed = True

        # Step 4: Sync question counts, marks, duration & description
        actual_q = len(cleaned_qs)
        data["questions"] = cleaned_qs
        if data.get("totalQuestions") != actual_q:
            data["totalQuestions"] = actual_q
            stats["counts_synced"] += 1
            changed = True
        if actual_q != orig_len:
            data["totalMarks"] = int(total_marks)
            data["passingMarks"] = round(total_marks * 0.35)
            # Scale duration proportionally if shrunk significantly
            if orig_len > 0 and isinstance(data.get("duration"), (int, float)) and data["duration"] > 0:
                scaled_dur = max(10, round(data["duration"] * (actual_q / orig_len)))
                data["duration"] = scaled_dur

        desc = str(data.get("description") or "")
        if desc:
            new_desc = re.sub(r"\((\d+)\s+Questions\)", f"({actual_q} Questions)", desc)
            new_desc = re.sub(r"\b(\d+)\s+Q\b", f"{actual_q} Q", new_desc)
            if new_desc != desc:
                data["description"] = new_desc
                changed = True

        if data.get("chapter") and not data.get("chapters"):
            data["chapters"] = [data["chapter"]]
            changed = True
        if data.get("topic") and not data.get("topics"):
            data["topics"] = [data["topic"]]
            changed = True

        if changed:
            stats["modified"] += 1
            git_rel = os.path.relpath(abs_path, ROOT).replace("\\", "/")
            updated_paths.append(git_rel)
            if apply:
                with open(abs_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)

    return stats, updated_paths


def repair_materials(apply=True):
    mat_files = sorted(
        glob.glob(os.path.join(ADMIN_DIR, "*", "notes", "*.json"))
        + glob.glob(os.path.join(ADMIN_DIR, "*", "formulas", "*.json"))
        + glob.glob(os.path.join(ADMIN_DIR, "*", "resources", "*.json"))
    )
    stats = {"scanned": len(mat_files), "modified": 0}
    updated_paths = []

    for abs_path in mat_files:
        rel_path = os.path.relpath(abs_path, ADMIN_DIR)
        try:
            with open(abs_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        changed = False
        cls_slug, cls_num, cls_board = infer_class_meta(rel_path)

        if not data.get("classSlug") and cls_slug:
            data["classSlug"] = cls_slug
            changed = True
        if not data.get("classNumber") and cls_num:
            data["classNumber"] = cls_num
            changed = True
        if not data.get("board") and cls_board:
            data["board"] = cls_board
            changed = True

        if data.get("chapter") and not data.get("chapters"):
            data["chapters"] = [data["chapter"]]
            changed = True
        if data.get("topic") and not data.get("topics"):
            data["topics"] = [data["topic"]]
            changed = True

        if not data.get("subjects"):
            if data.get("subject"):
                data["subjects"] = [data["subject"]]
                changed = True
            else:
                # Infer subject from title prefix like "Mathematics — Division..."
                title_prefix = str(data.get("title", "")).split("—")[0].strip().lower()
                inferred = None
                if "math" in title_prefix:
                    inferred = f"icse{cls_num}-maths" if cls_board == "ICSE" and cls_num else "mathematics"
                elif "english" in title_prefix:
                    inferred = f"icse{cls_num}-english" if cls_board == "ICSE" and cls_num else "english"
                if inferred:
                    data["subject"] = inferred
                    data["subjects"] = [inferred]
                    changed = True

        if changed:
            stats["modified"] += 1
            git_rel = os.path.relpath(abs_path, ROOT).replace("\\", "/")
            updated_paths.append(git_rel)
            if apply:
                with open(abs_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)

    return stats, updated_paths


if __name__ == "__main__":
    t_stats, t_paths = repair_tests(apply=True)
    m_stats, m_paths = repair_materials(apply=True)
    print("Tests repair stats:", t_stats)
    print("Materials repair stats:", m_stats)
    manifest_path = os.path.join(ROOT, "scripts", ".repaired_manifest.json")
    # Write temporary manifest only for optional inspection? Actually print summary counts cleanly
    print(f"Sample updated test paths ({len(t_paths)} total):", t_paths[:5])
    print(f"Sample updated material paths ({len(m_paths)} total):", m_paths[:5])
