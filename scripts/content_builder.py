# start

"""
content_builder.py — TEST-ONLY generation pipeline.

════════════════════════════════════════════════════════════════════
  BEHAVIOUR RULES
════════════════════════════════════════════════════════════════════

  SCHOOL CLASSES  (type = "school")
  ─────────────────────────────────
  full-length  → ONE subject picked at random, 100Q spanning ALL its
                 chapters (broad coverage, not a single topic).
                 Title: "CBSE CLASS 10 — Mathematics | Full Length Test"
                 Prompt style: school exam, board-pattern questions,
                 NCERT-aligned, age-appropriate difficulty.

  subject-wise → ONE subject, subjectWiseQuestions (e.g. 20Q) on a
                 specific chapter/topic.
                 Title: "CBSE CLASS 10 — Mathematics | Algebra"
                 Prompt style: chapter-focused, NCERT-based.

  combined     → 2-3 subjects, subjectWiseQuestions each.
                 Title: "CBSE CLASS 10 — Combined: Maths + Physics"
                 Prompt style: multi-subject school paper.

  COMPETITIVE EXAMS  (type = "competitive")
  ──────────────────────────────────────────
  full-length  → ALL subjects combined, exact per-subject question
                 counts from full-length.json / weightage.
                 Title: "NEET UG — Full Length Mock Test"
                 Prompt style: competitive exam standard, high
                 difficulty, negative marking awareness.

  subject-wise → ONE subject, subjectWiseQuestions (e.g. 40-45Q) on
                 a specific chapter/topic.
                 Title: "NEET UG — Physics | Thermodynamics"
                 Prompt style: competitive, exam-pattern questions.

  combined     → 2-3 subjects, subjectWiseQuestions each.
                 Title: "NEET UG — Combined: Physics + Chemistry"
                 Prompt style: competitive multi-subject.

Pipeline per chunk:
  Step 1 — Research   : Flash K1 → Flash K2 → cached (once per subject)
  Step 2 — Generate   : K3 → K1 → K2 (rotates per chunk, round-robin)
  Step 3 — Structure  : Groq K1 → Groq K2 → Flash K1 → Flash K2
"""
import os, json, uuid, re, random, unicodedata, glob, html as _html
from datetime import datetime, timezone

import gemini_client
import groq_client
import json_utils
import research_cache
import publish_to_server
import draft_store
from gemini_client import GeminiError, GeminiQuotaError
from groq_client   import GroqError
from run_budget    import RunTimeoutError, check_budget, is_expired, safe_sleep
import topic_picker

ROOT     = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CDN_BASE = "https://prepguidedata.launchyourconcept.com"

CHUNK = 20   # high-yield batch (20Q/call): fits 8192 tokens cleanly and slashes API round-trips
MAX_PACK_SECTIONS      = 6       # max topic sections before spilling a chapter study pack to Part 2
MAX_PACK_CONTENT_CHARS = 32000   # max HTML chars per chapter study pack file before Part N+1

# ── Custom instructions (set by generate.py from GENERATION_INSTRUCTIONS env) ─
_CUSTOM_INSTRUCTIONS = ""

def set_custom_instructions(instructions: str):
    """Called by generate.py when GENERATION_INSTRUCTIONS env var is set."""
    global _CUSTOM_INSTRUCTIONS
    _CUSTOM_INSTRUCTIONS = instructions.strip()
    if _CUSTOM_INSTRUCTIONS:
        print(f"  [ContentBuilder] Custom instructions active: {_CUSTOM_INSTRUCTIONS[:100]}")

# ── Compact JSON schema sent to structurer ────────────────────────────────────
_SCHEMA = (
    '[{"question":"...","difficulty":"medium","explanation":"...",'
    '"shortAnswer":"Concise direct final answer",'
    '"keyConcept":"Core law/theorem/concept + 1-line definition",'
    '"formulasUsed":["KaTeX formula without outer $"],'
    '"detailedSteps":["Step 1: Given/Setup ...","Step 2: Apply concept ...","Step 3: Full calculation/derivation ...","Step 4: Final answer verification"],'
    '"commonMistake":"Common exam trap and how to avoid it",'
    '"hint":"","options":['
    '{"letter":"A","text":"...","isCorrect":true,"explanation":"..."},'
    '{"letter":"B","text":"...","isCorrect":false,"explanation":"..."},'
    '{"letter":"C","text":"...","isCorrect":false,"explanation":"..."},'
    '{"letter":"D","text":"...","isCorrect":false,"explanation":"..."}]}]'
)


# ── Utility helpers ───────────────────────────────────────────────────────────

def _make_id():
    return str(uuid.uuid4())

def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def _cdn(path):
    return f"{CDN_BASE}/{path.lstrip('/')}"

def _slug(title, uid):
    s = re.sub(r"[^a-z0-9\s-]", "", title.lower())
    s = re.sub(r"\s+", "-", s.strip())
    s = re.sub(r"-+", "-", s).strip("-")[:50].rstrip("-")
    return f"{s}-{uid.split('-')[0]}"

def _admin_path(folder, uid, title, class_slug):
    canon = topic_picker.normalize_exam_slug(class_slug or "general") or (class_slug or "general")
    safe = re.sub(r"[^a-z0-9-]", "-", canon.lower())
    safe = re.sub(r"-+", "-", safe).strip("-") or "general"
    return f"data/admin/{safe}/{folder}/{_slug(title, uid)}.json"

def _save(path, data):
    full = os.path.join(ROOT, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    # Prevent duplicate files for the same UUID in the same folder
    uid = str(data.get("id") or "").strip()
    short_id = uid.split("-")[0] if uid else ""
    if short_id and len(short_id) >= 6:
        folder_dir = os.path.dirname(full)
        for existing in glob.glob(os.path.join(folder_dir, f"*-{short_id}.json")):
            if os.path.abspath(existing) != os.path.abspath(full):
                try:
                    with open(existing, "r", encoding="utf-8") as ef:
                        ed = json.load(ef)
                    if ed.get("id") == uid:
                        os.remove(existing)
                except Exception:
                    pass
    with open(full, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"  [Saved] {path}")

def _compute_official_rating(data):
    """Deterministic PrepGuide Official content-quality rating (4.0..9.7 / 10)."""
    qs = data.get("questions") or []
    total_q = len(qs) or int(data.get("totalQuestions") or 0)
    score = 5.5
    if len(str(data.get("title") or "").strip()) >= 12:
        score += 0.5
    if len(str(data.get("description") or "").strip()) >= 20:
        score += 0.4
    if data.get("classSlug") or data.get("board"):
        score += 0.35
    if total_q >= 40:
        score += 0.95
    elif total_q >= 20:
        score += 0.75
    elif total_q >= 10:
        score += 0.5
    if qs:
        exp_ok = sum(1 for q in qs if len(str(q.get("explanation") or "").strip()) >= 15)
        hint_ok = sum(1 for q in qs if len(str(q.get("hint") or "").strip()) >= 5)
        opt_exp_ok = sum(
            1 for q in qs
            if any(len(str(o.get("explanation") or "").strip()) >= 12 for o in (q.get("options") or []) if isinstance(o, dict))
        )
        n = max(len(qs), 1)
        score += (exp_ok / n) * 1.15 + (hint_ok / n) * 0.35 + (opt_exp_ok / n) * 0.4
    return round(min(9.7, max(4.0, score)), 1)


def _save_and_publish(path, data):
    """Save to CDN path (with deterministic official rating) AND publish to MongoDB."""
    if isinstance(data, dict) and data.get("isAdmin", True):
        r = _compute_official_rating(data)
        data.setdefault("officialRating", r)
        data.setdefault("ratingAverage", r)
        data.setdefault("ratingCount", 1)
        data.setdefault("ratingSource", "prepguide-official")
    _save(path, data)
    publish_to_server.publish_test(data, path)


def _save_and_publish_material(path, data):
    """Save a Note / Formula / Study Resource to CDN path AND publish to MongoDB."""
    _save(path, data)
    publish_to_server.publish_material(data, path)

def _save_draft(draft_path, data):
    """
    Save a PARTIAL test to data/drafts/ — committed to git but NOT published
    to MongoDB. The app never sees drafts. Next run will resume from here.
    """
    full = os.path.join(ROOT, draft_path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"  [Draft] Saved partial test: {draft_path}")

def _tags(class_slug, subj_slug, *extra):
    tags = {class_slug, subj_slug}
    for phrase in extra:
        for w in str(phrase).lower().split():
            if len(w) > 3:
                tags.add(re.sub(r"[^a-z0-9]", "", w))
    return list(tags)[:10]

def _exam_name(class_slug):
    return class_slug.upper().replace("-", " ")

def _is_school(topics_data):
    return (topics_data or {}).get("type", "competitive") == "school"


# ── Question validation ───────────────────────────────────────────────────────

def _clean_opt_text(raw_text):
    t = str(raw_text or "").strip()
    t = re.sub(r"^\*?\s*\(?[A-Da-d]\)\s*", "", t).strip()
    t = re.sub(r"^\*?\s*[A-Da-d]\.\s+", "", t).strip()
    return t


def _extract_raw_options(raw):
    """Normalise raw options + optional answer/correctOption into 4 option dicts."""
    opts_raw = raw.get("options", [])
    if not isinstance(opts_raw, list):
        opts_raw = []

    ans_hint = str(
        raw.get("correctOption") or raw.get("answer") or raw.get("correctAnswer") or ""
    ).strip().upper()
    ans_idx_hint = None
    if ans_hint in ("A", "B", "C", "D"):
        ans_idx_hint = ord(ans_hint) - 65
    elif ans_hint in ("0", "1", "2", "3"):
        ans_idx_hint = int(ans_hint)

    normed = []
    for i, opt in enumerate(opts_raw[:4]):
        if isinstance(opt, dict):
            raw_txt = opt.get("text", "")
            is_corr = bool(opt.get("isCorrect", False))
            if not is_corr and str(raw_txt).lstrip().startswith("*"):
                is_corr = True
            exp = str(opt.get("explanation", "")).strip()
            letter = str(opt.get("letter") or chr(65 + i)).strip().upper()[:1] or chr(65 + i)
        else:
            raw_txt = str(opt or "")
            is_corr = raw_txt.lstrip().startswith("*")
            exp = ""
            letter = chr(65 + i)
        if not is_corr and ans_idx_hint is not None and i == ans_idx_hint:
            is_corr = True
        normed.append({
            "letter":      letter,
            "text":        _clean_opt_text(raw_txt),
            "isCorrect":   is_corr,
            "index":       i,
            "imageUrl":    "",
            "explanation": exp,
        })
    return normed


def _is_valid_raw_question(raw):
    """Quality gate: ensure non-empty stem, 4 distinct options, 1 answer, and real explanation."""
    if not isinstance(raw, dict):
        return False
    stem = str(raw.get("question", "")).strip()
    if len(stem) < 12 or re.match(r"^question\s*\d+$", stem, re.I):
        return False
    opts = _extract_raw_options(raw)
    if len(opts) < 4:
        return False
    texts = [o["text"] for o in opts]
    if any(not t or re.match(r"^option\s*[a-d1-4]$", t, re.I) for t in texts):
        return False
    # Reject degenerate duplicate option lists like ["25%", "25%", "20%", "30%"]
    if len(set(texts)) < 4:
        return False
    corr = [o for o in opts if o["isCorrect"]]
    if len(corr) != 1:
        # Allow exactly one if clear answer hint matched inside _extract_raw_options
        if len(corr) == 0:
            return False
    exp = str(raw.get("explanation", "")).strip()
    if len(exp) < 12:
        # Check if correct option carries its own explanation
        alt = corr[0].get("explanation", "").strip() if corr else ""
        if len(alt) < 12:
            return False
    elif re.match(r"^(correct (answer|option) is|option\s*[a-d]\s*is correct)\b", exp, re.I) and len(exp) < 40:
        return False
    return True


def _validate_q(raw, idx, marks, neg_val, neg_marking, subj_slug):
    qid = f"q-{int(datetime.now().timestamp()*1000)}-{uuid.uuid4().hex[:5]}"
    validated = _extract_raw_options(raw)
    while len(validated) < 4:
        i = len(validated)
        validated.append({
            "letter": chr(65+i), "text": f"Option {chr(65+i)}",
            "isCorrect": False, "index": i, "imageUrl": "", "explanation": "",
        })
    correct = [i for i, o in enumerate(validated) if o["isCorrect"]]
    if not correct:
        validated[0]["isCorrect"] = True
    elif len(correct) > 1:
        for i, o in enumerate(validated):
            o["isCorrect"] = (i == correct[0])
    diff = str(raw.get("difficulty", "medium") or "medium").lower().strip()
    if diff not in ("easy", "medium", "hard"):
        diff = "medium"
    explanation = str(raw.get("explanation", "")).strip()
    if not explanation:
        correct_opt = next((o for o in validated if o["isCorrect"]), None)
        if correct_opt and correct_opt.get("explanation"):
            explanation = correct_opt["explanation"]
        elif correct_opt:
            explanation = f"The correct answer is {correct_opt['letter']} ({correct_opt['text']})."
    return {
        "id": qid, "order": idx + 1,
        "question":    str(raw.get("question", f"Question {idx+1}")).strip(),
        "type":        "mcq", "options": validated,
        "answer":      "", "alternateAnswers": [],
        "explanation": explanation,
        "hint":        str(raw.get("hint", "")).strip(),
        "marks":       marks,
        "negativeMark":    neg_val if neg_marking else 0,
        "negativeMarking": neg_marking,
        "imageUrl":    "", "subject": subj_slug,
        "difficulty":  diff, "hasError": False,
    }


# ── Research prompts ──────────────────────────────────────────────────────────

def _research_prompt_school(exam_name, subject_name, chapters_str, class_number=None):
    """Comprehensive chapter blueprint reused by Notes, Formulas, Resources & MCQs."""
    grade_ctx = f"Class {class_number}" if class_number else exam_name
    return (
        f"You are a senior {exam_name} curriculum architect and paper setter.\n"
        f"Subject: {subject_name} | Grade: {grade_ctx}\n"
        f"Chapter / Scope: {chapters_str}\n\n"
        "Create a crisp 300-word STRUCTURED STUDY & EXAM BLUEPRINT that will power BOTH "
        "revision materials (notes, formulas, study guide) AND high-yield board exam MCQs:\n"
        "1. CORE SYLLABUS & WEIGHTAGE: Essential subtopics and exact NCERT/board scope\n"
        "2. KEY CONCEPTS, LAWS & DEFINITIONS: Precise rules, classifications, and IUPAC/standard terms\n"
        "3. KEY FORMULAS, CONSTANTS & VALUES: Exact equations, units, conditions, and numerical traps\n"
        "4. EXAM QUESTION PATTERNS & TRAPS: Direct, assertion-reason, case-based, and frequent student mistakes\n"
        "5. DIFFICULTY TARGET: 40% Easy / 40% Medium / 20% Hard\n"
        "Be factual, dense, and exam-specific. No generic filler."
    )

def _research_prompt_exam(exam_name, subject_name, chapters_str):
    """Comprehensive competitive-exam blueprint reused across materials & MCQs."""
    custom_note = (
        f"\n\nOperator focus for this run: {_CUSTOM_INSTRUCTIONS}"
        if _CUSTOM_INSTRUCTIONS else ""
    )
    return (
        f"You are a senior {exam_name} competitive exam architect.\n"
        f"Subject: {subject_name}\n"
        f"Chapter / Scope: {chapters_str}\n\n"
        "Create a crisp 320-word STRUCTURED EXAM BLUEPRINT to power Notes, Formula Sheets & MCQs:\n"
        "1. EXAM WEIGHTAGE & PATTERNS: Exact question styles and difficulty mix (25% Easy / 45% Medium / 30% Hard)\n"
        "2. HIGH-YIELD SUBTOPICS & CORE PRINCIPLES: Key concepts, exceptions, and mechanisms\n"
        "3. FORMULAS, SHORTCUTS & NUMERICAL DATA: Core equations, units, and multi-step tricks\n"
        "4. DISTRACTOR TRAPS & MISCONCEPTIONS: Subtle edge cases students confuse\n"
        f"Be dense and exam-accurate.{custom_note}"
    )

def _full_exam_research_prompt(exam_name, subjects_summary):
    """Research prompt for full competitive exam overview."""
    return (
        f"You are a senior {exam_name} competitive exam expert.\n"
        f"Subjects: {subjects_summary}\n\n"
        "Provide a detailed 300-word full-exam analysis:\n"
        "1. Overall difficulty profile and marking scheme\n"
        "2. Subject-wise weightage and question distribution\n"
        "3. Top 4 high-yield topics per subject\n"
        "4. Time management strategy for the full paper\n"
        "5. Most common traps across all subjects\n"
        "6. Which subjects to attempt first for maximum score\n"
        "Be specific to this exam. No generic advice."
    )

def _full_school_research_prompt(exam_name, subject_name, chapters_str, class_number=None):
    """Research prompt for school full-length single-subject test (100Q)."""
    grade_ctx = f"Class {class_number}" if class_number else exam_name
    return (
        f"You are a senior {exam_name} board exam expert.\n"
        f"Subject: {subject_name} | Grade: {grade_ctx}\n"
        f"All chapters: {chapters_str}\n\n"
        "Provide a 250-word analysis for a comprehensive full-length test:\n"
        "1. Chapter-wise weightage for board exams\n"
        "2. Most important topics across ALL chapters\n"
        "3. Difficulty distribution for a full-length paper\n"
        "4. Question types: MCQ, assertion-reason, case-based\n"
        "5. Common errors students make across chapters\n"
        "6. NCERT exemplar-level questions to include\n"
        "Be specific to the board exam pattern."
    )


# ── Research fetchers (with cache) ────────────────────────────────────────────

def _get_research(class_slug, subject_slug, subject_name, chapters_str,
                  exam_name, is_school_exam=False, class_number=None):
    """Fetch or return cached subject research."""
    cached = research_cache.get_subject_research(class_slug, subject_slug, chapters_str)
    if cached:
        print(f"  [Research] ✅ Cache hit: {subject_slug}")
        return cached

    if is_school_exam:
        prompt = _research_prompt_school(exam_name, subject_name, chapters_str, class_number)
    else:
        prompt = _research_prompt_exam(exam_name, subject_name, chapters_str)

    print(f"  [Research] Fetching: {subject_slug}...")
    result = gemini_client.research(prompt, max_tokens=1500)
    if result:
        research_cache.store_subject_research(class_slug, subject_slug, result, chapters_str)
        print(f"  [Research] Cached {len(result)} chars for {subject_slug}")
    return result or "Standard exam difficulty. Focus on core concepts."


def _get_full_exam_research(class_slug, exam_name, subjects_summary):
    """Fetch or return cached full-exam research (competitive only)."""
    cached = research_cache.get_full_exam_research(class_slug)
    if cached:
        print(f"  [Research] ✅ Full-exam cache hit: {class_slug}")
        return cached

    prompt = _full_exam_research_prompt(exam_name, subjects_summary)
    print(f"  [Research] Fetching full-exam: {class_slug}...")
    result = gemini_client.research(prompt, max_tokens=2000)
    if result:
        research_cache.store_full_exam_research(class_slug, result)
        print(f"  [Research] Cached {len(result)} chars for {class_slug}")
    return result or "Standard exam. Cover all subjects equally."


def _get_school_full_research(class_slug, subject_slug, subject_name,
                               chapters_str, exam_name, class_number=None):
    """Fetch or return cached school full-length subject research."""
    cache_key = f"{subject_slug}-full"
    cached = research_cache.get_subject_research(class_slug, cache_key, chapters_str)
    if cached:
        print(f"  [Research] ✅ School full-length cache hit: {subject_slug}")
        return cached

    prompt = _full_school_research_prompt(exam_name, subject_name, chapters_str, class_number)
    print(f"  [Research] Fetching school full-length: {subject_slug}...")
    result = gemini_client.research(prompt, max_tokens=2000)
    if result:
        research_cache.store_subject_research(class_slug, cache_key, result, chapters_str)
        print(f"  [Research] Cached {len(result)} chars for {subject_slug}-full")
    return result or "Standard school exam. Cover all chapters equally."


# ── Generation prompts ────────────────────────────────────────────────────────

def _gen_prompt_school_subject(count, exam_name, subject_name, research_ctx,
                                topic_str, class_number=None, cycle=1):
    """High-yield direct-JSON prompt for school class subject-wise test chunk."""
    grade_ctx = f"Class {class_number}" if class_number else exam_name
    cycle_note = (
        f"\nIMPORTANT: Generation cycle {cycle}. "
        f"Write COMPLETELY DIFFERENT questions, angles, and numbers from prior tests."
        if cycle > 1 else ""
    )
    return (
        f"You are an expert question setter for {exam_name} board exams.\n\n"
        f"EXAM RESEARCH BLUEPRINT:\n{research_ctx}\n\n"
        f"TASK: Generate exactly {count} high-quality MCQ questions.\n"
        f"Grade: {grade_ctx} | Subject: {subject_name} | Chapter/Topic: {topic_str}{cycle_note}\n\n"
        f"Quality Rules:\n"
        f"- Strictly align with NCERT / board syllabus and include recall, application, assertion-reason & case-based MCQs.\n"
        f"- Difficulty mix: ~40% easy, ~40% medium, ~20% hard.\n"
        f"- Every question MUST have 4 UNIQUE, plausible non-empty options (A/B/C/D) — NEVER duplicate option texts.\n"
        f"- EXACTLY ONE option has \"isCorrect\": true.\n"
        f"- Each \"explanation\" must be 1-2 crisp sentences explaining the concept/calculation step-by-step (never \"Correct option is X\").\n"
        f"- Escape LaTeX backslashes properly in JSON (e.g. \\\\frac, \\\\theta).\n\n"
        f'OUTPUT FORMAT: Return ONLY a single valid JSON object: {{"questions": [...]}} where each item matches:\n'
        f'{{"question":"...","difficulty":"easy|medium|hard","hint":"short clue","explanation":"...","options":['
        f'{{"letter":"A","text":"...","isCorrect":false}},'
        f'{{"letter":"B","text":"...","isCorrect":true}},'
        f'{{"letter":"C","text":"...","isCorrect":false}},'
        f'{{"letter":"D","text":"...","isCorrect":false}}]}}'
    )

def _gen_prompt_school_full(count, exam_name, subject_name, research_ctx,
                             chapters_str, class_number=None, cycle=1):
    """High-yield direct-JSON prompt for school class full-length test chunk."""
    grade_ctx = f"Class {class_number}" if class_number else exam_name
    return (
        f"You are an expert question setter for {exam_name} board exams.\n\n"
        f"EXAM RESEARCH BLUEPRINT:\n{research_ctx}\n\n"
        f"TASK: Generate exactly {count} high-quality MCQ questions for a FULL-LENGTH paper.\n"
        f"Grade: {grade_ctx} | Subject: {subject_name}\n"
        f"Chapters to cover proportionally: {chapters_str}\n\n"
        f"Quality Rules:\n"
        f"- Spread questions evenly across ALL listed chapters (recall, application, assertion-reason, numericals).\n"
        f"- Difficulty mix: 35% easy, 45% medium, 20% hard.\n"
        f"- 4 UNIQUE non-empty options (A/B/C/D) per question; EXACTLY ONE \"isCorrect\": true.\n"
        f"- Step-by-step factual \"explanation\" on every question; escape LaTeX backslashes in JSON.\n\n"
        f'OUTPUT FORMAT: Return ONLY a valid JSON object {{"questions": [...]}} with each item matching:\n{_SCHEMA}'
    )

def _gen_prompt_exam_subject(count, exam_name, subject_name, research_ctx,
                             topic_str, cycle=1):
    """High-yield direct-JSON prompt for competitive exam subject/combined chunk."""
    cycle_note = (
        f"\nIMPORTANT: Generation cycle {cycle}. "
        f"Use completely different scenarios, values, and concepts."
        if cycle > 1 else ""
    )
    custom_note = (
        f"\n\nSPECIAL INSTRUCTIONS FROM OPERATOR:\n{_CUSTOM_INSTRUCTIONS}"
        if _CUSTOM_INSTRUCTIONS else ""
    )
    return (
        f"You are an expert question setter for the {exam_name} competitive exam.\n\n"
        f"EXAM RESEARCH BLUEPRINT:\n{research_ctx}\n\n"
        f"TASK: Generate exactly {count} high-quality MCQ questions.\n"
        f"Subject: {subject_name} | Topic/Chapter: {topic_str}{cycle_note}{custom_note}\n\n"
        f"Quality Rules:\n"
        f"- Match official {exam_name} rigor (25% easy, 45% medium, 30% hard) with tricky distractors.\n"
        f"- 4 UNIQUE non-empty options (A/B/C/D) per question; EXACTLY ONE \"isCorrect\": true.\n"
        f"- Crisp step-by-step \"explanation\" on every question; escape LaTeX backslashes in JSON.\n\n"
        f'OUTPUT FORMAT: Return ONLY a valid JSON object {{"questions": [...]}} with each item matching:\n{_SCHEMA}'
    )

def _gen_prompt_exam_full(count, exam_name, subject_name, research_ctx,
                          chapters_str, cycle=1):
    """High-yield direct-JSON prompt for competitive exam full-length section."""
    custom_note = (
        f"\n\nSPECIAL INSTRUCTIONS FROM OPERATOR:\n{_CUSTOM_INSTRUCTIONS}"
        if _CUSTOM_INSTRUCTIONS else ""
    )
    return (
        f"You are an expert question setter for the {exam_name} competitive exam.\n\n"
        f"EXAM RESEARCH BLUEPRINT:\n{research_ctx}\n\n"
        f"TASK: Generate exactly {count} high-quality MCQ questions for the {subject_name} section.\n"
        f"Chapters to cover proportionally: {chapters_str}{custom_note}\n\n"
        f"Quality Rules:\n"
        f"- Match official {exam_name} rigor (25% easy, 45% medium, 30% hard) across all chapters.\n"
        f"- 4 UNIQUE non-empty options (A/B/C/D) per question; EXACTLY ONE \"isCorrect\": true.\n"
        f"- Crisp step-by-step \"explanation\" on every question; escape LaTeX backslashes in JSON.\n\n"
        f'OUTPUT FORMAT: Return ONLY a valid JSON object {{"questions": [...]}} with each item matching:\n{_SCHEMA}'
    )


# ── Step 2: Generate + parse zero-waste chunk ─────────────────────────────────

def _generate_one_chunk(prompt, chunk_index):
    """
    Generate one high-yield chunk directly in JSON (falling back gracefully to raw text).
    Returns list[dict], dict, or str (or "" on failure).
    """
    try:
        raw = gemini_client.generate_questions_for_chunk(
            prompt, chunk_index=chunk_index, max_tokens=8192, expect_json=True
        )
        if isinstance(raw, dict):
            raw = raw.get("questions") or [raw]
        if isinstance(raw, list) and len(raw) >= 1:
            return raw
        if isinstance(raw, str) and len(raw) > 80:
            return raw
        print(f"    [Generate] Response too short — skipping chunk")
    except GeminiQuotaError:
        raise   # propagate — all keys exhausted, stop the run
    except GeminiError as e:
        s = str(e)
        if any(x in s.lower() for x in ["exhausted", "all flash keys", "all keys"]):
            raise GeminiQuotaError(f"All generation keys exhausted: {s}")
        print(f"    [Generate] All keys failed: {e}")
    return ""


def _parse_plain_text_mcqs(raw_text):
    """
    Deterministic zero-cost parser for numbered plain-text MCQs (handles *B) or ANSWER: B).
    Avoids burning 4-8 Groq structuring calls whenever text already follows clean format.
    """
    if not isinstance(raw_text, str) or len(raw_text) < 40:
        return []
    blocks = re.split(r"(?:^|\n)\s*(?:\*\*|#{1,3}\s*)?(?:Q(?:uestion)?\s*)?\d{1,3}[.):]\s+", raw_text)
    parsed = []
    for blk in blocks[1:]:
        blk = blk.strip()
        opt_m = list(re.finditer(r"(?:^|\n)\s*(\*?)\s*\(?([A-Da-d])\)?[.):]\s*(.+)", blk))
        if len(opt_m) < 4:
            continue
        stem = blk[:opt_m[0].start()].strip()
        tail = blk[opt_m[3].end():].strip()

        ans_letter = None
        ans_m = re.search(r"(?:answer|correct(?:\s*option)?)\s*[:=-]\s*\*?\(?([A-Da-d])\)?", tail, re.I)
        if ans_m:
            ans_letter = ans_m.group(1).upper()

        exp_m = re.search(r"explanation\s*[:=-]\s*(.+)", tail, re.I | re.S)
        exp_text = exp_m.group(1).strip() if exp_m else ""
        exp_text = re.split(r"\n\s*(?:hint|difficulty|tags)\s*:", exp_text, 1, flags=re.I)[0].strip()

        hint_m = re.search(r"hint\s*[:=-]\s*([^\n]+)", tail, re.I)
        hint_text = hint_m.group(1).strip() if hint_m else ""

        opts = []
        for i in range(4):
            star, letter, otext = opt_m[i].group(1), opt_m[i].group(2).upper(), opt_m[i].group(3).strip()
            otext = re.sub(r"\s*\*$", "", otext).strip()
            is_corr = bool(star) or (ans_letter == letter)
            opts.append({"letter": chr(65 + i), "text": otext, "isCorrect": is_corr, "explanation": ""})
        parsed.append({
            "question": stem,
            "difficulty": "medium",
            "explanation": exp_text,
            "hint": hint_text,
            "options": opts,
        })
    return parsed


# ── Step 3: Structure one chunk into JSON ─────────────────────────────────────

def _filter_question_dicts(qs):
    if isinstance(qs, dict):
        qs = [qs]
    if not isinstance(qs, list):
        return []
    return [q for q in qs if isinstance(q, dict) and str(q.get("question", "")).strip()]


def _structure_one_chunk(raw_text, exam_name, subject_name):
    """
    Structure raw text into JSON list using the full fallback chain:

      Step A — groq_client.format_questions():
        Groq K1 → Groq K2 → Mistral
        (all 3 tried per chunk before moving to Step B)

      Step B — gemini_client.structure_with_flash():
        Flash 2.0 K1 → Flash 2.0 K2 → Flash 2.0 K3
        → Flash 2.5 K1 → Flash 2.5 K2 → Flash 2.5 K3
        (only reached if Groq K1 + K2 + Mistral all fail)

    Returns list of question dicts, or [] if everything fails.
    """
    try:
        qs = _filter_question_dicts(
            groq_client.format_questions(raw_text, _SCHEMA, exam_name, subject_name)
        )
        if qs:
            return qs
    except GroqError as e:
        print(f"    [Structure] Groq+Mistral all failed ({e}) — trying Flash fallback...")

    # Flash fallback — only reached when Groq K1 + K2 + Mistral all failed
    flash_prompt = (
        f"Extract ALL questions from the text below.\n"
        f"Output ONLY a JSON array. Schema: {_SCHEMA}\n"
        f"Rules: ONE isCorrect:true per question, "
        f"difficulty must be 'easy', 'medium', or 'hard'.\n\n"
        f"TEXT:\n{raw_text}"
    )
    try:
        qs = _filter_question_dicts(
            gemini_client.structure_with_flash(flash_prompt, max_tokens=8192)
        )
        if qs:
            print(f"    [Structure] ✅ Flash fallback succeeded")
            return qs
    except GeminiError as e:
        print(f"    [Structure] Flash fallback also failed: {e}")

    return []


# ── Core iterator ─────────────────────────────────────────────────────────────

def _norm_stem(q_text):
    """Normalise a question stem (Unicode-safe for Hindi/Bengali/English) for dedup."""
    text = str(q_text or "").lower()
    # Keep Unicode letters ('L'), combining marks/matras ('M'), and digits ('N');
    # replace punctuation/symbols with spaces so Devanagari/Bengali/Latin all survive.
    cleaned = "".join(
        ch if unicodedata.category(ch)[:1] in ("L", "M", "N") else " "
        for ch in text
    )
    return " ".join(cleaned.split())


def _is_duplicate_q(cand_q, seen_stems):
    """Return True if cand_q substantially duplicates an already-collected question."""
    if not isinstance(cand_q, dict):
        return True
    stem = _norm_stem(cand_q.get("question", ""))
    if not stem or len(stem) < 10:
        return True
    if stem in seen_stems:
        return True
    # Also check prefix / high token overlap to catch minor rewordings
    cand_words = set(stem.split())
    for prev in seen_stems:
        if stem[:60] == prev[:60]:
            return True
        prev_words = set(prev.split())
        if cand_words and prev_words:
            overlap = len(cand_words & prev_words) / max(len(cand_words), len(prev_words))
            if overlap >= 0.85:
                return True
    return False


def _iterate_to_target(target_count, exam_name, subject_name,
                        research_ctx, topic_str, prompt_fn, prompt_kwargs=None,
                        initial_seen_stems=None):
    """
    Iterate 10Q chunks until target_count questions are collected.
    Includes anti-repetition prompt guidance and stem deduplication across chunks.
    """
    import time as _time

    all_qs             = []
    seen_stems         = [s for s in (initial_seen_stems or []) if s]
    collected          = 0
    chunk_idx          = 0
    quota_exhausted    = False
    consecutive_fails  = 0   # consecutive chunk failures (non-quota)
    MAX_CONSECUTIVE    = 3   # stop after 3 consecutive non-quota failures
    INTER_CHUNK_SLEEP  = 1   # seconds between successful chunks (light pacing)
    total_needed = (target_count + CHUNK - 1) // CHUNK
    max_chunks   = total_needed + 5  # +5 buffer for retries/partial yields
    print(f"    Target: {target_count}Q in {CHUNK}Q chunks (~{total_needed} chunks needed)")

    while collected < target_count and chunk_idx < max_chunks:
        if is_expired():
            print(f"    [TimeBudget] Hard time limit reached after {collected}Q — stopping iteration")
            break

        remaining = target_count - collected
        cnt       = min(remaining, CHUNK)
        chunk_num = chunk_idx + 1
        est_total = max(total_needed, chunk_num - 1 + (remaining + CHUNK - 1) // CHUNK)

        print(f"    ── Chunk {chunk_num}/{est_total} ({cnt}Q, key slot {chunk_idx % 4}) ──")

        kwargs = prompt_kwargs or {}
        prompt = prompt_fn(cnt, exam_name, subject_name, research_ctx, topic_str, **kwargs)
        if seen_stems:
            recent = "\n".join(f"- {s[:110]}" for s in seen_stems[-25:])
            prompt += (
                f"\n\nANTI-REPETITION REQUIREMENT (Chunk {chunk_num}):\n"
                f"Do NOT repeat, reword, or test the exact same scenario/answer as any of these already-generated questions:\n"
                f"{recent}\n"
                f"Cover distinct subtopics, numerical values, and reasoning angles."
            )

        # ── Generation step ───────────────────────────────────────────────────
        raw = None
        try:
            raw = _generate_one_chunk(prompt, chunk_idx)
        except RunTimeoutError as e:
            print(f"    [TimeBudget] ⏱️  {e} after {collected}Q — saving progress")
            break
        except GeminiQuotaError:
            # ALL keys exhausted — save what we have and signal the run loop to stop
            print(f"    [Generate] ⚠️  ALL keys quota-exhausted after {collected}Q — stopping")
            quota_exhausted = True
            break

        if not raw:
            consecutive_fails += 1
            print(f"    Chunk {chunk_num} generation failed (fail #{consecutive_fails})")
            if consecutive_fails >= MAX_CONSECUTIVE:
                print(f"    {MAX_CONSECUTIVE} consecutive failures — stopping iteration")
                break
            try:
                safe_sleep(3, "between failed chunks")
            except RunTimeoutError as e:
                print(f"    [TimeBudget] ⏱️  {e} — stopping iteration")
                break
            chunk_idx += 1
            continue

        # ── Parse / Structure step (zero extra API calls when JSON or clean text succeeds) ──
        qs = []
        if isinstance(raw, list):
            qs = _filter_question_dicts(raw)
        elif isinstance(raw, dict):
            qs = _filter_question_dicts([raw])
        elif isinstance(raw, str):
            # 1) Try JSON extraction / partial-array salvage first
            try:
                recovered = json_utils.extract_json(raw)
                qs = _filter_question_dicts(recovered)
            except Exception:
                qs = []
            # 2) Try zero-cost deterministic plain-text MCQ parser
            if not qs:
                qs = _filter_question_dicts(_parse_plain_text_mcqs(raw))
            # 3) Fall back to Groq/Flash LLM structurer only if text was unformatted
            if not qs:
                try:
                    qs = _structure_one_chunk(raw, exam_name, subject_name)
                    if not qs:
                        print(f"    Chunk {chunk_num} structuring failed — retrying once...")
                        safe_sleep(2, "before structuring retry")
                        qs = _structure_one_chunk(raw, exam_name, subject_name)
                except RunTimeoutError as e:
                    print(f"    [TimeBudget] ⏱️  {e} after {collected}Q — saving progress")
                    break

        if qs:
            unique_qs = []
            dups_or_bad = 0
            for q_item in qs:
                if not _is_valid_raw_question(q_item):
                    dups_or_bad += 1
                    continue
                if _is_duplicate_q(q_item, seen_stems):
                    dups_or_bad += 1
                    continue
                seen_stems.append(_norm_stem(q_item.get("question", "")))
                unique_qs.append(q_item)
            if dups_or_bad:
                print(f"    [Quality/Dedup] Skipped {dups_or_bad} duplicate or low-quality question(s)")
            if unique_qs:
                all_qs.extend(unique_qs)
                collected += len(unique_qs)
                consecutive_fails = 0  # reset on success
                print(f"    Chunk {chunk_num} → {len(unique_qs)}Q extracted "
                      f"(total so far: {collected}/{target_count})")
            else:
                consecutive_fails += 1
                print(f"    Chunk {chunk_num} yielded only duplicates (fail #{consecutive_fails})")
                if consecutive_fails >= MAX_CONSECUTIVE:
                    print(f"    {MAX_CONSECUTIVE} consecutive failures — stopping iteration")
                    break
            if collected < target_count and INTER_CHUNK_SLEEP > 0:
                try:
                    safe_sleep(INTER_CHUNK_SLEEP, "between chunks")
                except RunTimeoutError as e:
                    print(f"    [TimeBudget] ⏱️  {e} — stopping iteration")
                    break
        else:
            consecutive_fails += 1
            print(f"    Chunk {chunk_num} structuring failed after retry (fail #{consecutive_fails})")
            if consecutive_fails >= MAX_CONSECUTIVE:
                print(f"    {MAX_CONSECUTIVE} consecutive failures — stopping iteration")
                break
            try:
                safe_sleep(3, "between failed chunks")
            except RunTimeoutError as e:
                print(f"    [TimeBudget] ⏱️  {e} — stopping iteration")
                break

        chunk_idx += 1

    print(f"    Iteration complete: {len(all_qs)}/{target_count}Q collected"
          + (" [QUOTA EXHAUSTED]" if quota_exhausted else ""))
    return all_qs, quota_exhausted


# ════════════════════════════════════════════════════════════════════
#  EXAM-ACCURATE INSTRUCTIONS BUILDER
# ════════════════════════════════════════════════════════════════════

# Per-exam instruction templates — reflects real 2025/2026 exam patterns.
_EXAM_INSTRUCTIONS = {
    "neet-ug": {
        "full": [
            "Total Questions: 200 | Attempt any 180",
            "Each subject: Section A — 35 questions (all compulsory)",
            "Each subject: Section B — 15 questions (attempt any 10)",
            "Correct answer: +4 marks | Wrong answer: -1 mark",
            "Unattempted questions: 0 marks (no penalty)",
            "Total Marks: 720 | Duration: 200 minutes",
            "Subjects: Physics (45), Chemistry (45), Botany (45), Zoology (45)",
            "Exam mode: Offline (OMR-based pen & paper)",
        ],
        "subject": [
            "Section A: All questions compulsory",
            "Section B: Attempt any 10 out of 15 questions",
            "Correct answer: +4 marks | Wrong answer: -1 mark",
            "Unattempted questions carry no penalty",
            "NCERT-based — focus on conceptual clarity",
        ],
    },
    "jee-mains": {
        "full": [
            "Total Questions: 90 (30 per subject) | Attempt 75",
            "Section A: 20 MCQs per subject — all compulsory (+4/-1)",
            "Section B: 10 Numerical questions per subject — attempt any 5",
            "Section B numerical: +4 correct | 0 wrong (no negative marking)",
            "Total Marks: 300 | Duration: 180 minutes",
            "Subjects: Physics (100), Chemistry (100), Mathematics (100)",
            "Exam mode: Computer-Based Test (CBT)",
        ],
        "subject": [
            "Section A: MCQ questions — all compulsory (+4/-1)",
            "Section B: Numerical value questions — no negative marking",
            "Correct MCQ: +4 marks | Wrong MCQ: -1 mark",
            "Numerical: +4 marks correct | 0 marks wrong (no penalty)",
            "Enter numerical answers as integers rounded to nearest value",
        ],
    },
    "jee-advanced": {
        "full": [
            "Simulates JEE Advanced Paper 1 (180 marks, 51 questions)",
            "Real exam: 2 papers × 180 marks = 360 total marks",
            "Single-correct MCQ: +3 correct / -1 wrong",
            "Multi-correct MCQ: +4 full / partial marks / -2 wrong",
            "Numerical answer type: +3 correct / 0 wrong (no negative)",
            "Duration: 180 minutes | Subjects: Physics, Chemistry, Mathematics",
            "Highest difficulty — requires deep conceptual understanding",
        ],
        "subject": [
            "JEE Advanced difficulty — conceptual and multi-step problems",
            "Single-correct MCQ: +3 correct / -1 wrong",
            "Numerical questions: +3 correct / no negative marking",
            "Focus on derivations, applications, and problem-solving",
            "Multi-step problems — show working for numerical answers",
        ],
    },
    "upsc-cse": {
        "full": [
            "Simulates UPSC Prelims GS Paper 1 (100 questions, 200 marks)",
            "Correct answer: +2 marks | Wrong answer: -0.67 marks (1/3 deduction)",
            "Unattempted questions: 0 marks",
            "Duration: 120 minutes | Total Marks: 200",
            "Real exam also has CSAT Paper 2 (qualifying — need 33%)",
            "GS Paper 1 covers: History, Geography, Polity, Economy, Environment, Science",
        ],
        "subject": [
            "UPSC Prelims GS Paper 1 style questions",
            "Correct answer: +2 marks | Wrong answer: -0.67 marks",
            "Unattempted questions carry no penalty",
            "Focus on factual accuracy and current affairs linkage",
        ],
    },
}


def _build_exam_instructions(
    class_slug, cfg, total_q, total_m, duration,
    mark_val, neg_val, neg,
    subject_name=None, topic_name=None, is_subject_wise=False
):
    """
    Return an accurate instructions list for a generated test.
    Uses per-exam templates where available; falls back to generic.
    """
    template = _EXAM_INSTRUCTIONS.get(class_slug.lower())

    if template:
        key = "subject" if is_subject_wise else "full"
        instrs = list(template.get(key, template.get("full", [])))
        if is_subject_wise and subject_name:
            instrs = [f"Subject: {subject_name}"] + instrs
        if is_subject_wise and topic_name:
            instrs.append(f"Topic: {topic_name}")
        instrs.append(f"Duration: {duration} minutes")
        return instrs

    # Generic fallback for all other exams
    neg_instr = f"Wrong answer: -{neg_val} mark" if neg else "No negative marking"
    instrs = [
        f"Total Questions: {total_q}",
        f"Total Marks: {total_m}",
        f"Duration: {duration} minutes",
        f"Correct answer: +{mark_val} mark",
        neg_instr,
    ]
    if is_subject_wise and subject_name:
        instrs = [f"Subject: {subject_name}"] + instrs
    if is_subject_wise and topic_name:
        instrs.append(f"Topic: {topic_name}")
    return instrs


# ════════════════════════════════════════════════════════════════════
#  SCHOOL CLASS BUILDERS
# ════════════════════════════════════════════════════════════════════

def build_school_full_length_test(class_slug, allowed_subjects=None):
    """
    School full-length test:
      - Pick ONE subject at random from the class (respecting allowed_subjects if provided)
      - Generate 100Q spanning ALL chapters of that subject
      - Title: "CBSE CLASS 10 — Mathematics | Full Length Test"
    """
    topics_data = topic_picker.load_topics(class_slug)
    if not topics_data:
        raise ValueError(f"No topic data for {class_slug}")

    cfg          = topics_data.get("examConfig", {})
    board        = topics_data.get("board", "School")
    class_number = topics_data.get("classNumber")
    exam_name    = _exam_name(class_slug)

    # School full-length = 100Q from one subject
    total_q  = 100
    mark_val = cfg.get("correctMarkValue", 1)
    neg      = cfg.get("negativeMarking", False)
    neg_val  = cfg.get("negativeMarkValue", 0)
    # Duration: 100Q at ~1.5 min each = 150 min
    duration = 150

    # Pick one subject at random (filtered by allowed_subjects if given)
    subjects = topics_data.get("subjects", [])
    if allowed_subjects:
        filtered = [s for s in subjects if topic_picker.subject_matches_filter(s, allowed_subjects)]
        if filtered:
            subjects = filtered
    if not subjects:
        raise ValueError(f"No matching subjects for {class_slug}")

    subj = random.choice(subjects)
    subj_slug = subj["slug"]
    subj_name = subj["name"]
    chapters  = subj.get("chapters", [])
    ch_str    = ", ".join(c["name"] for c in chapters) if chapters else "All Topics"

    uid   = _make_id()
    title = f"{exam_name} — {subj_name} | Full Length Test"

    print(f"\n  [School Full-Length] {title}")
    print(f"  Subject: {subj_name} | Chapters: {ch_str[:80]}")
    print(f"  Target: {total_q}Q spanning all chapters\n")

    # Research: full-subject coverage
    research = _get_school_full_research(
        class_slug, subj_slug, subj_name, ch_str, exam_name, class_number
    )

    # Generate 100Q — prompt instructs to spread across all chapters
    raw_qs, quota_hit = _iterate_to_target(
        total_q, exam_name, subj_name, research, ch_str,
        prompt_fn=_gen_prompt_school_full,
        prompt_kwargs={"class_number": class_number}
    )

    # Accept any result with at least 1 question — partial is better than nothing
    if len(raw_qs) < 1:
        if quota_hit:
            raise GeminiQuotaError(f"All keys exhausted — zero questions for {class_slug} full-length")
        if is_expired():
            raise RunTimeoutError(f"Time budget reached before collecting questions for {class_slug} full-length")
        raise Exception(f"Zero questions generated for {class_slug} full-length")

    questions = [
        _validate_q(q, i, mark_val, neg_val, neg, subj_slug)
        for i, q in enumerate(raw_qs[:total_q])
    ]

    actual_q    = len(questions)
    total_marks = actual_q * mark_val
    neg_instr   = f"Wrong answer: -{neg_val} mark" if neg else "No negative marking"
    is_partial  = actual_q < total_q
    if is_partial:
        status = " [QUOTA EXHAUSTED]" if quota_hit else ""
        print(f"  [Partial] {actual_q}/{total_q}Q — saving draft, will resume next run{status}")

    payload = {
        "id": uid, "title": title,
        "description": (
            f"Full-length {subj_name} test for {exam_name}. "
            f"{actual_q} questions covering all chapters."
        ),
        "board": board, "classSlug": class_slug,
        "classNumber": class_number or 0,
        "subjects": [subj_slug], "subject": subj_slug,
        "chapter": "All Chapters", "topic": "Full Length",
        "testType": "full-length",
        "duration": duration,
        "totalMarks": total_marks,
        "passingMarks": round(total_marks * 0.35),
        "totalQuestions": actual_q,
        "targetQuestions": total_q,
        "isPublic": True, "isPublished": True, "isAdmin": True,
        "showCorrectAnswers": True, "randomizeQuestions": True,
        "unlimitedAttempts": True, "allowedAttempts": 0,
        "tags": _tags(class_slug, subj_slug, "full-length", subj_name),
        "instructions": _build_exam_instructions(
            class_slug, cfg, actual_q, total_marks, duration,
            mark_val, neg_val, neg,
            subject_name=subj_name, is_subject_wise=False
        ) + ["Covers all chapters of the subject"],
        "createdBy": "admin", "createdByName": "PrepGuide Lite Admin",
        "publishedAt": _now(), "questions": questions,
    }
    path = _admin_path("tests", uid, title, class_slug)

    if is_partial:
        # Save draft — NOT published to MongoDB, app won't see it
        draft_store.save_draft(
            uid=uid, title=title, class_slug=class_slug,
            test_type="school-full-length", target_q=total_q,
            payload=payload, final_path=path,
            resume_context={
                "subj_slug": subj_slug, "subj_name": subj_name,
                "ch_str": ch_str, "class_number": class_number,
                "remaining_q": total_q - actual_q,
            }
        )
        if quota_hit:
            # Signal to generate.py that all keys are exhausted — stop the run
            raise GeminiQuotaError(
                f"All keys exhausted after {actual_q}/{total_q}Q for {title}. "
                "Draft saved — will resume next run."
            )
        if is_expired():
            raise RunTimeoutError(
                f"Time budget reached after {actual_q}/{total_q}Q for {title}. "
                "Draft saved — will resume next run."
            )
    else:
        # Complete — save to CDN and publish to MongoDB
        _save_and_publish(path, payload)

    entry = {
        "id": uid, "type": "test", "title": title,
        "description": payload["description"],
        "subjects": [subj_slug], "subject": subj_slug,
        "board": board, "classSlug": class_slug,
        "classNumber": class_number or 0,
        "chapter": "All Chapters", "testType": "full-length",
        "totalQuestions": actual_q,
        "targetQuestions": total_q,
        "duration": duration, "totalMarks": total_marks,
        "author": "PrepGuide Lite Admin", "authorId": "admin", "isAdmin": True,
        "tags": payload["tags"], "cdnUrl": _cdn(path), "path": path,
        "publishedAt": payload["publishedAt"],
    }
    return uid, path, entry


# ════════════════════════════════════════════════════════════════════
#  COMPETITIVE EXAM BUILDERS
# ════════════════════════════════════════════════════════════════════

def build_exam_full_length_test(class_slug):
    """
    Competitive exam full-length test:
      - ALL subjects combined
      - Exact per-subject question counts from full-length.json / weightage
      - Title: "NEET UG — Full Length Mock Test"
    """
    topics_data = topic_picker.load_topics(class_slug)
    if not topics_data:
        raise ValueError(f"No topic data for {class_slug}")

    cfg       = topics_data.get("examConfig", {})
    board     = topics_data.get("board", "Competitive")
    exam_name = _exam_name(class_slug)
    total_q   = cfg.get("fullLengthQuestions", 100)
    total_m   = cfg.get("fullLengthMarks", total_q)
    duration  = cfg.get("fullLengthDuration", 120)
    mark_val  = cfg.get("correctMarkValue", 1)
    neg       = cfg.get("negativeMarking", False)
    neg_val   = cfg.get("negativeMarkValue", 0)

    subjects_data = topic_picker.pick_subjects_for_full_length(class_slug)
    if not subjects_data:
        raise ValueError(f"No subjects for {class_slug}")

    uid   = _make_id()
    title = f"{exam_name} — Full Length Mock Test"

    subjects_summary = ", ".join(s["subjectName"] for s in subjects_data)
    exam_research    = _get_full_exam_research(class_slug, exam_name, subjects_summary)

    print(f"\n  [Exam Full-Length] {title}")
    print(f"  Subjects: {subjects_summary}")
    print(f"  Target: {total_q}Q | Duration: {duration}min\n")

    all_questions = []

    for subj in subjects_data:
        subj_slug = subj["subjectSlug"]
        subj_name = subj["subjectName"]
        q_count   = subj["questionCount"]
        chapters  = subj.get("chapters", [])
        ch_str    = ", ".join(c["name"] for c in chapters[:6]) if chapters else "General Topics"

        print(f"\n  [{subj_name}] Target: {q_count}Q")

        subj_research = _get_research(
            class_slug, subj_slug, subj_name, ch_str, exam_name,
            is_school_exam=False
        )
        combined_ctx = (
            f"EXAM OVERVIEW:\n{exam_research}\n\n"
            f"SUBJECT DETAIL:\n{subj_research}"
        ).strip()

        raw_qs, quota_hit = _iterate_to_target(
            q_count, exam_name, subj_name, combined_ctx, ch_str,
            prompt_fn=_gen_prompt_exam_full
        )
        for raw_q in raw_qs[:q_count]:
            idx = len(all_questions)
            all_questions.append(_validate_q(raw_q, idx, mark_val, neg_val, neg, subj_slug))
        if quota_hit:
            print(f"  [ExamFull] Quota exhausted after {subj_name} — stopping subject loop")
            break
        if is_expired():
            print(f"  [ExamFull] Time budget reached after {subj_name} — stopping subject loop")
            break

    if len(all_questions) < 1:
        if quota_hit:
            raise GeminiQuotaError(
                f"All keys exhausted — zero questions for {class_slug} full-length. "
                "Check API keys and quotas."
            )
        if is_expired():
            raise RunTimeoutError(f"Time budget reached — zero questions for {class_slug} full-length.")
        raise Exception(
            f"Zero questions generated for {class_slug} full-length. "
            "Check API keys and quotas."
        )

    actual_q  = len(all_questions)
    is_partial = actual_q < total_q
    if is_partial:
        status = " [QUOTA EXHAUSTED]" if quota_hit else ""
        print(f"  [Partial] {actual_q}/{total_q}Q — saving draft, will resume next run{status}")
        total_m = round(total_m * actual_q / total_q)

    neg_instr = f"Wrong answer: -{neg_val} mark" if neg else "No negative marking"

    # ── Build exam-accurate instructions ──────────────────────────────────────
    exam_instructions = _build_exam_instructions(class_slug, cfg, actual_q, total_m, duration, mark_val, neg_val, neg)

    payload = {
        "id": uid, "title": title,
        "description": (
            f"Full-length mock test for {exam_name}. "
            f"{actual_q} questions across all subjects."
        ),
        "board": board, "classSlug": class_slug, "classNumber": 0,
        "subjects": [s["subjectSlug"] for s in subjects_data],
        "subject": "all", "chapter": "Full Syllabus", "topic": "Full Length",
        "testType": "full-length",
        "duration": duration, "totalMarks": total_m,
        "passingMarks": round(total_m * 0.35),
        "totalQuestions": actual_q,
        "targetQuestions": total_q,
        "isPublic": True, "isPublished": True, "isAdmin": True,
        "showCorrectAnswers": True, "randomizeQuestions": True,
        "unlimitedAttempts": True, "allowedAttempts": 0,
        "tags": [class_slug, "full-length", "mock-test", "all-subjects"],
        "instructions": exam_instructions,
        "createdBy": "admin", "createdByName": "PrepGuide Lite Admin",
        "publishedAt": _now(), "questions": all_questions,
    }
    path = _admin_path("tests", uid, title, class_slug)

    # Work out which subjects still need questions (for resume)
    collected_per_subj = {}
    for q in all_questions:
        s = q.get("subject", "")
        collected_per_subj[s] = collected_per_subj.get(s, 0) + 1
    remaining_subjects = []
    for subj in subjects_data:
        needed = subj["questionCount"] - collected_per_subj.get(subj["subjectSlug"], 0)
        if needed > 0:
            remaining_subjects.append({**subj, "questionCount": needed})

    if is_partial:
        draft_store.save_draft(
            uid=uid, title=title, class_slug=class_slug,
            test_type="exam-full-length", target_q=total_q,
            payload=payload, final_path=path,
            resume_context={
                "remaining_subjects": remaining_subjects,
                "mark_val": mark_val, "neg": neg, "neg_val": neg_val,
                "exam_research": exam_research,
            }
        )
        if quota_hit:
            raise GeminiQuotaError(
                f"All keys exhausted after {actual_q}/{total_q}Q for {title}. "
                "Draft saved — will resume next run."
            )
        if is_expired():
            raise RunTimeoutError(
                f"Time budget reached after {actual_q}/{total_q}Q for {title}. "
                "Draft saved — will resume next run."
            )
    else:
        _save_and_publish(path, payload)

    entry = {
        "id": uid, "type": "test", "title": title,
        "description": payload["description"],
        "subjects": payload["subjects"], "subject": "all",
        "board": board, "classSlug": class_slug, "classNumber": 0,
        "chapter": "Full Syllabus", "testType": "full-length",
        "totalQuestions": actual_q,
        "targetQuestions": total_q,
        "duration": duration, "totalMarks": total_m,
        "author": "PrepGuide Lite Admin", "authorId": "admin", "isAdmin": True,
        "tags": payload["tags"], "cdnUrl": _cdn(path), "path": path,
        "publishedAt": payload["publishedAt"],
    }
    return uid, path, entry


# ════════════════════════════════════════════════════════════════════
#  SHARED BUILDERS (subject-wise + combined — work for both types)
# ════════════════════════════════════════════════════════════════════

def build_subject_test(topic_info, q_count_override=None):
    """
    Subject-wise test for both school classes and competitive exams.

    q_count_override: for both school and competitive, the caller (generate.py)
                      passes the randomly chosen size. If None, falls back to
                      examConfig.subjectWiseQuestions.

    Uses the correct prompt style based on exam type.
    Duration scales with question count.
    """
    class_slug   = topic_info["classSlug"]
    board        = topic_info["board"]
    subj_slug    = topic_info["subjectSlug"]
    subj_name    = topic_info["subjectName"]
    chapter      = topic_info["chapter"]
    topic        = topic_info["topic"]
    exam_name    = _exam_name(class_slug)
    cfg          = topic_info.get("examConfig", {})
    exam_type    = topic_info.get("type", "competitive")
    is_school    = (exam_type == "school")
    class_number = None

    if is_school:
        topics_data  = topic_picker.load_topics(class_slug)
        class_number = (topics_data or {}).get("classNumber")

    # Cycle number — passed in topic_info by topic_picker
    cycle = topic_info.get("cycle", 1)

    # Question count: caller override > config default
    if q_count_override:
        q_count = q_count_override
        if is_school:
            # School: ~1.5 min/Q
            duration = max(30, round(q_count * 1.5))
        else:
            # Competitive: use configured duration (it's per-session, not per-Q)
            duration = cfg.get("subjectWiseDuration", 60)
    else:
        q_count  = cfg.get("subjectWiseQuestions", 20 if is_school else 30)
        duration = cfg.get("subjectWiseDuration", 60)

    mark_val = cfg.get("correctMarkValue", 1)
    neg      = cfg.get("negativeMarking", False)
    neg_val  = cfg.get("negativeMarkValue", 0)

    uid   = _make_id()
    title = f"{exam_name} — {subj_name} | {topic}"

    print(f"\n  [Subject Test] {title}")
    print(f"  Type: {'School' if is_school else 'Competitive'} | Target: {q_count}Q")

    research = _get_research(
        class_slug, subj_slug, subj_name, chapter, exam_name,
        is_school_exam=is_school, class_number=class_number
    )

    if is_school:
        prompt_fn     = _gen_prompt_school_subject
        prompt_kwargs = {"class_number": class_number, "cycle": cycle}
    else:
        prompt_fn     = _gen_prompt_exam_subject
        prompt_kwargs = {"cycle": cycle}

    raw_qs, quota_hit = _iterate_to_target(
        q_count, exam_name, subj_name, research,
        f"{chapter} — {topic}",
        prompt_fn=prompt_fn, prompt_kwargs=prompt_kwargs
    )

    # Accept any result with at least 1 question — partial is better than nothing
    if len(raw_qs) < 1:
        if quota_hit:
            raise GeminiQuotaError(f"All keys exhausted — zero questions for {title}")
        if is_expired():
            raise RunTimeoutError(f"Time budget reached — zero questions for {title}")
        raise Exception(f"Zero questions generated for {title}")

    questions   = [_validate_q(q, i, mark_val, neg_val, neg, subj_slug) for i, q in enumerate(raw_qs[:q_count])]
    actual_q    = len(questions)
    is_partial  = actual_q < q_count
    total_marks = actual_q * mark_val
    neg_instr   = f"Wrong answer: -{neg_val} mark" if neg else "No negative marking"
    if is_partial:
        status = " [QUOTA EXHAUSTED]" if quota_hit else ""
        print(f"  [Partial] {actual_q}/{q_count}Q — saving draft, will resume next run{status}")

    # ── Build exam-accurate instructions ──────────────────────────────────────
    cfg_for_instr = topic_info.get("examConfig", {})
    sw_instructions = _build_exam_instructions(
        class_slug, cfg_for_instr, actual_q, total_marks, duration,
        mark_val, neg_val, neg,
        subject_name=subj_name, topic_name=topic, is_subject_wise=True
    )

    payload = {
        "id": uid, "title": title,
        "description": (
            f"Subject-wise test on {topic} ({subj_name}) for {exam_name}. "
            f"{actual_q}Q."
        ),
        "board": board, "classSlug": class_slug,
        "classNumber": class_number or 0,
        "subjects": [subj_slug], "subject": subj_slug,
        "chapter": chapter, "topic": topic,
        "testType": "subject-wise",
        "duration": duration,
        "totalMarks": total_marks,
        "passingMarks": round(total_marks * 0.4),
        "totalQuestions": actual_q,
        "targetQuestions": q_count,
        "isPublic": True, "isPublished": True, "isAdmin": True,
        "showCorrectAnswers": True, "randomizeQuestions": False,
        "unlimitedAttempts": True, "allowedAttempts": 0,
        "tags": _tags(class_slug, subj_slug, chapter, topic),
        "instructions": sw_instructions,
        "createdBy": "admin", "createdByName": "PrepGuide Lite Admin",
        "publishedAt": _now(), "questions": questions,
    }
    path = _admin_path("tests", uid, title, class_slug)

    if is_partial:
        draft_store.save_draft(
            uid=uid, title=title, class_slug=class_slug,
            test_type="subject-wise", target_q=q_count,
            payload=payload, final_path=path,
            resume_context={
                "remaining_q": q_count - actual_q,
                "subj_slug": subj_slug, "subj_name": subj_name,
                "chapter": chapter, "topic": topic,
                "is_school": is_school, "class_number": class_number,
                "cycle": cycle,
            }
        )
        if quota_hit:
            raise GeminiQuotaError(
                f"All keys exhausted after {actual_q}/{q_count}Q for {title}. "
                "Draft saved — will resume next run."
            )
        if is_expired():
            raise RunTimeoutError(
                f"Time budget reached after {actual_q}/{q_count}Q for {title}. "
                "Draft saved — will resume next run."
            )
    else:
        _save_and_publish(path, payload)

    entry = {
        "id": uid, "type": "test", "title": title,
        "description": payload["description"],
        "subjects": [subj_slug], "subject": subj_slug,
        "board": board, "classSlug": class_slug,
        "classNumber": class_number or 0,
        "chapter": chapter, "topic": topic, "testType": "subject-wise",
        "totalQuestions": actual_q,
        "targetQuestions": q_count,
        "duration": duration, "totalMarks": total_marks,
        "author": "PrepGuide Lite Admin", "authorId": "admin", "isAdmin": True,
        "tags": payload["tags"], "cdnUrl": _cdn(path), "path": path,
        "publishedAt": payload["publishedAt"],
    }
    return uid, path, entry


def build_combined_test(class_slug, subject_topics, q_per_subj_override=None):
    """
    Combined test (2-3 subjects) for competitive exams only.

    q_per_subj_override: caller passes combinedTestQPerSubject from examConfig.
                         Falls back to combinedTestQPerSubject in config, then
                         subjectWiseQMin, then subjectWiseQuestions.
    """
    if not subject_topics:
        raise ValueError("No subjects provided for combined test")

    topics_data  = topic_picker.load_topics(class_slug)
    cfg          = (topics_data or {}).get("examConfig", {})
    board        = (topics_data or {}).get("board", "Competitive")
    exam_name    = _exam_name(class_slug)
    is_school    = _is_school(topics_data)
    class_number = (topics_data or {}).get("classNumber") if is_school else None

    # Q per subject: caller override > config combinedTestQPerSubject > subjectWiseQMin > subjectWiseQuestions
    if q_per_subj_override:
        q_per_subj = q_per_subj_override
    else:
        q_per_subj = cfg.get(
            "combinedTestQPerSubject",
            cfg.get("subjectWiseQMin",
                    cfg.get("subjectWiseQuestions", 25))
        )

    mark_val   = cfg.get("correctMarkValue", 1)
    neg        = cfg.get("negativeMarking", False)
    neg_val    = cfg.get("negativeMarkValue", 0)

    # Duration: configured subject-wise duration (it's per-session, not scaled)
    subj_dur   = cfg.get("subjectWiseDuration", 60)
    duration   = min(subj_dur * len(subject_topics), 120)

    uid        = _make_id()
    subj_names = " + ".join(t["subjectName"] for t in subject_topics)
    title      = f"{exam_name} — Combined: {subj_names}"
    total_q    = q_per_subj * len(subject_topics)

    # Use the highest cycle number across all picked topics
    cycle = max((ti.get("cycle", 1) for ti in subject_topics), default=1)

    print(f"\n  [Combined Test] {title}")
    print(f"  Type: {'School' if is_school else 'Competitive'} | Cycle: {cycle}")
    print(f"  Target: {total_q}Q ({q_per_subj}Q × {len(subject_topics)} subjects)")

    if is_school:
        prompt_fn     = _gen_prompt_school_subject
        prompt_kwargs = {"class_number": class_number, "cycle": cycle}
    else:
        prompt_fn     = _gen_prompt_exam_subject
        prompt_kwargs = {"cycle": cycle}

    all_questions  = []
    all_subj_slugs = []

    for ti in subject_topics:
        subj_slug = ti["subjectSlug"]
        subj_name = ti["subjectName"]
        chapter   = ti["chapter"]
        topic     = ti["topic"]
        all_subj_slugs.append(subj_slug)

        print(f"\n  [{subj_name}] Target: {q_per_subj}Q on {topic}")
        research = _get_research(
            class_slug, subj_slug, subj_name, chapter, exam_name,
            is_school_exam=is_school, class_number=class_number
        )

        raw_qs, quota_hit = _iterate_to_target(
            q_per_subj, exam_name, subj_name, research,
            f"{chapter} — {topic}",
            prompt_fn=prompt_fn, prompt_kwargs=prompt_kwargs
        )
        for raw_q in raw_qs[:q_per_subj]:
            idx = len(all_questions)
            all_questions.append(_validate_q(raw_q, idx, mark_val, neg_val, neg, subj_slug))
        if quota_hit:
            print(f"  [Combined] Quota exhausted after {subj_name} — stopping subject loop")
            break
        if is_expired():
            print(f"  [Combined] Time budget reached after {subj_name} — stopping subject loop")
            break

    # Accept any result with at least 1 question — partial is better than nothing
    if len(all_questions) < 1:
        if quota_hit:
            raise GeminiQuotaError(f"All keys exhausted — zero questions for combined test: {title}")
        if is_expired():
            raise RunTimeoutError(f"Time budget reached — zero questions for combined test: {title}")
        raise Exception(f"Zero questions generated for combined test: {title}")

    actual_q    = len(all_questions)
    is_partial  = actual_q < total_q
    total_marks = actual_q * mark_val
    neg_instr   = f"Wrong answer: -{neg_val} mark" if neg else "No negative marking"
    if is_partial:
        status = " [QUOTA EXHAUSTED]" if quota_hit else ""
        print(f"  [Partial] {actual_q}/{total_q}Q — saving draft, will resume next run{status}")

    payload = {
        "id": uid, "title": title,
        "description": (
            f"Combined test: {subj_names} for {exam_name}. "
            f"{actual_q}Q."
        ),
        "board": board, "classSlug": class_slug,
        "classNumber": class_number or 0,
        "subjects": all_subj_slugs, "subject": all_subj_slugs[0],
        "chapter": "Multiple Chapters", "topic": "Combined",
        "testType": "subject-wise",
        "duration": duration,
        "totalMarks": total_marks,
        "passingMarks": round(total_marks * 0.4),
        "totalQuestions": actual_q,
        "targetQuestions": total_q,
        "isPublic": True, "isPublished": True, "isAdmin": True,
        "showCorrectAnswers": True, "randomizeQuestions": False,
        "unlimitedAttempts": True, "allowedAttempts": 0,
        "tags": _tags(class_slug, "+".join(all_subj_slugs), subj_names),
        "instructions": _build_exam_instructions(
            class_slug, cfg, actual_q, total_marks, duration,
            mark_val, neg_val, neg,
            subject_name=subj_names, is_subject_wise=True
        ),
        "createdBy": "admin", "createdByName": "PrepGuide Lite Admin",
        "publishedAt": _now(), "questions": all_questions,
    }
    path = _admin_path("tests", uid, title, class_slug)

    # Work out which subjects still need questions (for resume)
    collected_per_subj = {}
    for q in all_questions:
        s = q.get("subject", "")
        collected_per_subj[s] = collected_per_subj.get(s, 0) + 1
    remaining_topics = [
        ti for ti in subject_topics
        if collected_per_subj.get(ti["subjectSlug"], 0) < q_per_subj
    ]

    if is_partial:
        draft_store.save_draft(
            uid=uid, title=title, class_slug=class_slug,
            test_type="combined", target_q=total_q,
            payload=payload, final_path=path,
            resume_context={
                "remaining_topics": remaining_topics,
                "q_per_subj": q_per_subj,
                "collected_per_subj": collected_per_subj,
                "is_school": is_school, "class_number": class_number,
                "cycle": cycle,
            }
        )
        if quota_hit:
            raise GeminiQuotaError(
                f"All keys exhausted after {actual_q}/{total_q}Q for {title}. "
                "Draft saved — will resume next run."
            )
        if is_expired():
            raise RunTimeoutError(
                f"Time budget reached after {actual_q}/{total_q}Q for {title}. "
                "Draft saved — will resume next run."
            )
    else:
        _save_and_publish(path, payload)

    entry = {
        "id": uid, "type": "test", "title": title,
        "description": payload["description"],
        "subjects": all_subj_slugs, "subject": all_subj_slugs[0],
        "board": board, "classSlug": class_slug,
        "classNumber": class_number or 0,
        "chapter": "Multiple Chapters", "testType": "subject-wise",
        "totalQuestions": actual_q,
        "targetQuestions": total_q,
        "duration": duration, "totalMarks": total_marks,
        "author": "PrepGuide Lite Admin", "authorId": "admin", "isAdmin": True,
        "tags": payload["tags"], "cdnUrl": _cdn(path), "path": path,
        "publishedAt": payload["publishedAt"],
    }
    return uid, path, entry


# ── Legacy alias — kept so any external callers still work ───────────────────
def build_full_length_test(class_slug):
    """
    Backwards-compatible wrapper. Routes to the correct builder based on type.
    """
    topics_data = topic_picker.load_topics(class_slug)
    if _is_school(topics_data):
        return build_school_full_length_test(class_slug)
    return build_exam_full_length_test(class_slug)


# ════════════════════════════════════════════════════════════════════
#  DRAFT RESUME
# ════════════════════════════════════════════════════════════════════

def resume_draft(draft):
    """
    Resume a partial test from a saved draft.

    Generates the remaining questions, appends them to the existing
    questions in the draft payload, then:
      - If now complete → saves to CDN + publishes to MongoDB + deletes draft
      - If still partial → updates the draft file for the next run

    Returns (uid, path, entry) on completion, or (None, None, None) if
    still incomplete after this run.
    Raises GeminiQuotaError if all keys are exhausted mid-resume.
    """
    uid          = draft["uid"]
    title        = draft["title"]
    class_slug   = draft["class_slug"]
    test_type    = draft["test_type"]
    target_q     = draft["target_q"]
    payload      = draft["payload"]
    final_path   = draft["final_path"]
    resume_ctx   = draft["resume_context"]
    exam_name    = _exam_name(class_slug)

    existing_qs  = [q for q in payload.get("questions", []) if isinstance(q, dict)]
    collected    = len(existing_qs)
    still_needed = target_q - collected
    existing_stems = [_norm_stem(q.get("question", "")) for q in existing_qs]

    print(f"\n  [Resume] {title}")
    print(f"  Progress: {collected}/{target_q}Q — need {still_needed} more")

    topics_data  = topic_picker.load_topics(class_slug)
    cfg          = (topics_data or {}).get("examConfig", {})
    mark_val     = cfg.get("correctMarkValue", 1)
    neg          = cfg.get("negativeMarking", False)
    neg_val      = cfg.get("negativeMarkValue", 0)

    new_qs    = []
    quota_hit = False   # tracks whether any _iterate_to_target call hit quota

    if test_type in ("subject-wise",):
        # ── Resume subject-wise / combined subject ────────────────────────────
        subj_slug    = resume_ctx["subj_slug"]
        subj_name    = resume_ctx["subj_name"]
        chapter      = resume_ctx["chapter"]
        topic        = resume_ctx["topic"]
        is_school    = resume_ctx.get("is_school", False)
        class_number = resume_ctx.get("class_number")
        cycle        = resume_ctx.get("cycle", 1)

        research = _get_research(
            class_slug, subj_slug, subj_name, chapter, exam_name,
            is_school_exam=is_school, class_number=class_number
        )
        if is_school:
            prompt_fn     = _gen_prompt_school_subject
            prompt_kwargs = {"class_number": class_number, "cycle": cycle}
        else:
            prompt_fn     = _gen_prompt_exam_subject
            prompt_kwargs = {"cycle": cycle}

        raw_qs, quota_hit = _iterate_to_target(
            still_needed, exam_name, subj_name, research,
            f"{chapter} — {topic}",
            prompt_fn=prompt_fn, prompt_kwargs=prompt_kwargs,
            initial_seen_stems=existing_stems
        )
        for raw_q in raw_qs[:still_needed]:
            idx = len(existing_qs) + len(new_qs)
            new_qs.append(_validate_q(raw_q, idx, mark_val, neg_val, neg, subj_slug))

    elif test_type in ("school-full-length",):
        # ── Resume school full-length ─────────────────────────────────────────
        subj_slug    = resume_ctx["subj_slug"]
        subj_name    = resume_ctx["subj_name"]
        ch_str       = resume_ctx["ch_str"]
        class_number = resume_ctx.get("class_number")

        research = _get_school_full_research(
            class_slug, subj_slug, subj_name, ch_str, exam_name, class_number
        )
        raw_qs, quota_hit = _iterate_to_target(
            still_needed, exam_name, subj_name, research, ch_str,
            prompt_fn=_gen_prompt_school_full,
            prompt_kwargs={"class_number": class_number},
            initial_seen_stems=existing_stems
        )
        for raw_q in raw_qs[:still_needed]:
            idx = len(existing_qs) + len(new_qs)
            new_qs.append(_validate_q(raw_q, idx, mark_val, neg_val, neg, subj_slug))

    elif test_type in ("exam-full-length",):
        # ── Resume exam full-length — continue from remaining subjects ────────
        remaining_subjects = resume_ctx.get("remaining_subjects", [])
        exam_research      = resume_ctx.get("exam_research", "")
        quota_hit          = False

        for subj in remaining_subjects:
            subj_slug = subj["subjectSlug"]
            subj_name = subj["subjectName"]
            q_count   = subj["questionCount"]
            chapters  = subj.get("chapters", [])
            ch_str    = ", ".join(c["name"] for c in chapters[:6]) if chapters else "General Topics"

            print(f"\n  [{subj_name}] Resume: {q_count}Q remaining")
            subj_research = _get_research(
                class_slug, subj_slug, subj_name, ch_str, exam_name,
                is_school_exam=False
            )
            combined_ctx = (
                f"EXAM OVERVIEW:\n{exam_research}\n\n"
                f"SUBJECT DETAIL:\n{subj_research}"
            ).strip()

            raw_qs, quota_hit = _iterate_to_target(
                q_count, exam_name, subj_name, combined_ctx, ch_str,
                prompt_fn=_gen_prompt_exam_full
            )
            for raw_q in raw_qs[:q_count]:
                idx = len(existing_qs) + len(new_qs)
                new_qs.append(_validate_q(raw_q, idx, mark_val, neg_val, neg, subj_slug))
            if quota_hit:
                print(f"  [Resume] Quota exhausted after {subj_name} — stopping subject loop")
                break
            if is_expired():
                print(f"  [Resume] Time budget reached after {subj_name} — stopping subject loop")
                break

    elif test_type in ("combined",):
        # ── Resume combined — continue from remaining subjects ────────────────
        remaining_topics   = resume_ctx.get("remaining_topics", [])
        q_per_subj         = resume_ctx.get("q_per_subj", 25)
        collected_per_subj = resume_ctx.get("collected_per_subj", {})
        is_school          = resume_ctx.get("is_school", False)
        class_number       = resume_ctx.get("class_number")
        cycle              = resume_ctx.get("cycle", 1)
        quota_hit          = False

        if is_school:
            prompt_fn     = _gen_prompt_school_subject
            prompt_kwargs = {"class_number": class_number, "cycle": cycle}
        else:
            prompt_fn     = _gen_prompt_exam_subject
            prompt_kwargs = {"cycle": cycle}

        for ti in remaining_topics:
            subj_slug = ti["subjectSlug"]
            subj_name = ti["subjectName"]
            chapter   = ti["chapter"]
            topic     = ti["topic"]
            already   = collected_per_subj.get(subj_slug, 0)
            need      = q_per_subj - already

            print(f"\n  [{subj_name}] Resume: {need}Q remaining on {topic}")
            research = _get_research(
                class_slug, subj_slug, subj_name, chapter, exam_name,
                is_school_exam=is_school, class_number=class_number
            )
            raw_qs, quota_hit = _iterate_to_target(
                need, exam_name, subj_name, research,
                f"{chapter} — {topic}",
                prompt_fn=prompt_fn, prompt_kwargs=prompt_kwargs
            )
            for raw_q in raw_qs[:need]:
                idx = len(existing_qs) + len(new_qs)
                new_qs.append(_validate_q(raw_q, idx, mark_val, neg_val, neg, subj_slug))
            if quota_hit:
                print(f"  [Resume] Quota exhausted after {subj_name} — stopping subject loop")
                break
            if is_expired():
                print(f"  [Resume] Time budget reached after {subj_name} — stopping subject loop")
                break

    # ── Merge new questions into payload ──────────────────────────────────────
    all_questions = existing_qs + new_qs
    for i, q_obj in enumerate(all_questions):
        if isinstance(q_obj, dict):
            q_obj["order"] = i + 1
    actual_q      = len(all_questions)
    is_partial    = actual_q < target_q

    # Update payload with merged questions and correct counts
    total_marks = actual_q * mark_val
    payload["questions"]      = all_questions
    payload["totalQuestions"] = actual_q
    payload["totalMarks"]     = total_marks
    payload["passingMarks"]   = round(total_marks * 0.35)
    if payload.get("description"):
        payload["description"] = re.sub(
            r"\(\d+\s+Questions\)", f"({actual_q} Questions)", payload["description"]
        )

    print(f"\n  [Resume] Now have {actual_q}/{target_q}Q"
          + (" [QUOTA EXHAUSTED]" if quota_hit else ""))

    if is_partial:
        # Still not done — update draft for next run
        print(f"  [Resume] Still partial — updating draft for next run")
        # Rebuild resume_context with updated remaining info
        if test_type == "exam-full-length":
            collected_per_subj = {}
            for q in all_questions:
                s = q.get("subject", "")
                collected_per_subj[s] = collected_per_subj.get(s, 0) + 1
            orig_subjects = topic_picker.pick_subjects_for_full_length(class_slug)
            remaining_subjects = []
            for subj in orig_subjects:
                needed = subj["questionCount"] - collected_per_subj.get(subj["subjectSlug"], 0)
                if needed > 0:
                    remaining_subjects.append({**subj, "questionCount": needed})
            resume_ctx["remaining_subjects"] = remaining_subjects
        elif test_type == "combined":
            collected_per_subj = {}
            for q in all_questions:
                s = q.get("subject", "")
                collected_per_subj[s] = collected_per_subj.get(s, 0) + 1
            resume_ctx["collected_per_subj"] = collected_per_subj
            resume_ctx["remaining_topics"] = [
                ti for ti in resume_ctx.get("remaining_topics", [])
                if collected_per_subj.get(ti["subjectSlug"], 0) < resume_ctx.get("q_per_subj", 25)
            ]
        else:
            resume_ctx["remaining_q"] = target_q - actual_q

        draft_store.save_draft(
            uid=uid, title=title, class_slug=class_slug,
            test_type=test_type, target_q=target_q,
            payload=payload, final_path=final_path,
            resume_context=resume_ctx
        )
        # If quota was exhausted or time budget expired, signal the run loop to stop
        if quota_hit:
            raise GeminiQuotaError(
                f"All keys exhausted during resume of {title} "
                f"({actual_q}/{target_q}Q). Draft updated — will resume next run."
            )
        if is_expired():
            raise RunTimeoutError(
                f"Time budget reached during resume of {title} "
                f"({actual_q}/{target_q}Q). Draft updated — will resume next run."
            )
        return None, None, None

    # ── Complete! Save to CDN, publish to MongoDB, delete draft ──────────────
    print(f"  [Resume] ✅ Complete! Publishing to CDN + MongoDB")
    _save_and_publish(final_path, payload)
    draft_store.delete_draft(uid, class_slug)

    entry = {
        "id": uid, "type": "test", "title": title,
        "description": payload.get("description", ""),
        "subjects": payload.get("subjects", []),
        "subject":  payload.get("subject", ""),
        "board":    payload.get("board", ""),
        "classSlug": class_slug,
        "classNumber": payload.get("classNumber", 0),
        "chapter":  payload.get("chapter", ""),
        "topic":    payload.get("topic", ""),
        "testType": payload.get("testType", "subject-wise"),
        "totalQuestions": actual_q,
        "targetQuestions": target_q,
        "duration":   payload.get("duration", 60),
        "totalMarks": total_marks,
        "author": "PrepGuide Lite Admin", "authorId": "admin", "isAdmin": True,
        "tags": payload.get("tags", []),
        "cdnUrl": _cdn(final_path), "path": final_path,
        "publishedAt": payload.get("publishedAt", _now()),
    }
    return uid, final_path, entry


# ════════════════════════════════════════════════════════════════════
#  HIGH-QUALITY STUDY RESOURCES (NOTES, FORMULAS, STUDY LINKS)
#  Always generated AFTER research and BEFORE tests, with no-repeat tracking.
# ════════════════════════════════════════════════════════════════════

def _extract_class_number(topic_info):
    if topic_info.get("type") != "school":
        return 0
    topics_data = topic_picker.load_topics(topic_info["classSlug"])
    return (topics_data or {}).get("classNumber") or 0


# ── Consolidated Same-Chapter Study Pack Helpers ──────────────────────────────

def _chapter_pack_uid(class_slug, subj_slug, chapter, part_num=1):
    key = f"edutest-chapter-pack:{class_slug}:{subj_slug}:{_norm_stem(chapter)}:part-{part_num}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def _chapter_pack_title(subj_name, chapter, part_num=1, total_parts=1):
    base = f"{subj_name} — {chapter} | Chapter Notes, Formulas & Study Pack"
    if part_num > 1 or total_parts > 1:
        return f"{base} (Part {part_num})"
    return base


def _find_existing_chapter_packs(class_slug, subj_slug, chapter):
    """Return sorted list of (part_num, rel_path, payload) for existing chapter packs."""
    safe_cls = re.sub(r"[^a-z0-9-]", "-", (class_slug or "general").lower()).strip("-") or "general"
    notes_dir = os.path.join(ROOT, "data", "admin", safe_cls, "notes")
    if not os.path.isdir(notes_dir):
        return []
    target_ch = _norm_stem(chapter)
    packs = []
    for abs_path in glob.glob(os.path.join(notes_dir, "*.json")):
        try:
            with open(abs_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict) or not data.get("isChapterPack"):
            continue
        doc_subjs = set(data.get("subjects") or [])
        if data.get("subject"):
            doc_subjs.add(data.get("subject"))
        if subj_slug not in doc_subjs:
            continue
        if _norm_stem(data.get("chapter", "")) != target_ch:
            continue
        rel_path = os.path.relpath(abs_path, ROOT).replace("\\", "/")
        packs.append((int(data.get("partNumber") or 1), rel_path, data))
    packs.sort(key=lambda item: item[0])
    return packs


def _render_chapter_pack_html(subj_name, chapter, part_num, total_parts, sections):
    """Render consolidated HTML containing all notes, formulas & links in one chapter file."""
    kind_labels = {"note": "Revision Notes", "formula": "Formula Sheet", "link": "Study Guide & Links"}
    part_label = f" — Part {part_num} of {total_parts}" if total_parts > 1 else ""
    parts = [
        f"<h2>{_html.escape(subj_name)}: {_html.escape(chapter)}{part_label}</h2>",
        '<div class="chapter-pack-toc"><p><strong>Included Topics:</strong> '
        + " | ".join(
            f"{_html.escape(s.get('topic', ''))} ({kind_labels.get(s.get('kind'), 'Material')})"
            for s in sections
        )
        + "</p></div>",
    ]
    for s in sections:
        kind = s.get("kind", "note")
        topic = s.get("topic", chapter)
        sec_id = re.sub(r"[^a-z0-9-]+", "-", f"{kind}-{topic}".lower()).strip("-")
        parts.append(f'<section id="{sec_id}" data-kind="{_html.escape(kind)}" data-topic="{_html.escape(topic)}">')
        parts.append(f'<p class="section-kicker"><strong>[{_html.escape(kind_labels.get(kind, "Material"))}] {_html.escape(topic)}</strong></p>')
        if kind == "formula" and s.get("latex"):
            parts.append(f'<div class="formula-katex-block">$$ {s["latex"]} $$</div>')
        vars_list = s.get("variables") or []
        if vars_list:
            parts.append("<table><thead><tr><th>Symbol</th><th>Meaning</th><th>Unit</th></tr></thead><tbody>")
            for v in vars_list:
                if not isinstance(v, dict):
                    continue
                parts.append(
                    f"<tr><td><code>{_html.escape(str(v.get('symbol', '')))}</code></td>"
                    f"<td>{_html.escape(str(v.get('meaning', '')))}</td>"
                    f"<td>{_html.escape(str(v.get('unit', '')))}</td></tr>"
                )
            parts.append("</tbody></table>")
        if s.get("html"):
            parts.append(s["html"])
        links = s.get("links") or []
        if links:
            parts.append("<h4>Recommended Study Links</h4><ul>")
            for lnk in links:
                if not isinstance(lnk, dict) or not lnk.get("url"):
                    continue
                url = _html.escape(str(lnk["url"]))
                ltitle = _html.escape(str(lnk.get("title") or url))
                parts.append(f'<li><a href="{url}" target="_blank" rel="noopener noreferrer">{ltitle}</a></li>')
            parts.append("</ul>")
        parts.append("</section><hr/>")
    return "\n".join(parts)


def _upsert_chapter_pack_section(topic_info, kind, section_entry):
    """
    Merge a Note, Formula Sheet, or Study Resource into its consolidated same-chapter
    Study Pack JSON file, spilling automatically into Part 2/Part 3 when exceeding
    MAX_PACK_SECTIONS (6) or MAX_PACK_CONTENT_CHARS (32,000).
    Returns (uid, path, entry).
    """
    class_slug   = topic_info["classSlug"]
    board        = topic_info.get("board", "Competitive")
    subj_slug    = topic_info["subjectSlug"]
    subj_name    = topic_info["subjectName"]
    chapter      = topic_info["chapter"]
    topic        = topic_info["topic"]
    class_number = _extract_class_number(topic_info)

    existing_packs = _find_existing_chapter_packs(class_slug, subj_slug, chapter)
    target_topic_norm = _norm_stem(topic)

    chosen_idx = None
    updated_sections = None

    # 1) Check if an existing part already holds this (kind, topic) — update in place
    for idx, (_pnum, _rpath, pdata) in enumerate(existing_packs):
        secs = list(pdata.get("chapterSections") or [])
        for s_i, sec in enumerate(secs):
            if sec.get("kind") == kind and _norm_stem(sec.get("topic", "")) == target_topic_norm:
                secs[s_i] = section_entry
                chosen_idx = idx
                updated_sections = secs
                break
        if chosen_idx is not None:
            break

    # 2) Otherwise try appending to the latest existing part, or spill to next part
    spilled_new_part = False
    if chosen_idx is None:
        if existing_packs:
            last_pnum, _lpath, last_data = existing_packs[-1]
            candidate_secs = list(last_data.get("chapterSections") or []) + [section_entry]
            test_html = _render_chapter_pack_html(
                subj_name, chapter, last_pnum, len(existing_packs), candidate_secs
            )
            if len(candidate_secs) <= MAX_PACK_SECTIONS and len(test_html) <= MAX_PACK_CONTENT_CHARS:
                chosen_idx = len(existing_packs) - 1
                updated_sections = candidate_secs
            else:
                spilled_new_part = True
        else:
            spilled_new_part = True

    if spilled_new_part:
        new_pnum = (existing_packs[-1][0] + 1) if existing_packs else 1
        uid = _chapter_pack_uid(class_slug, subj_slug, chapter, new_pnum)
        title = _chapter_pack_title(subj_name, chapter, new_pnum, max(new_pnum, len(existing_packs) + 1))
        rel_path = _admin_path("notes", uid, title, class_slug)
        new_payload = {
            "id": uid,
            "title": title,
            "type": "note",
            "isChapterPack": True,
            "partNumber": new_pnum,
            "totalParts": new_pnum,
            "board": board,
            "classSlug": class_slug,
            "classNumber": class_number,
            "subject": subj_slug,
            "subjects": [subj_slug],
            "chapter": chapter,
            "chapters": [chapter],
            "topic": topic,
            "topics": [topic],
            "chapterSections": [section_entry],
            "tags": _tags(class_slug, subj_slug, chapter, topic, "chapter-pack", "notes"),
            "createdBy": "admin",
            "createdByName": "PrepGuide Lite Admin",
            "isPublic": True,
            "isPublished": True,
            "isAdmin": True,
            "imageUrls": [],
        }
        existing_packs.append((new_pnum, rel_path, new_payload))
        chosen_idx = len(existing_packs) - 1
        updated_sections = [section_entry]

    total_parts = len(existing_packs)
    # Write updated section list into the chosen pack
    target_pnum, target_path, target_payload = existing_packs[chosen_idx]
    target_payload["chapterSections"] = updated_sections

    # Ensure part links & aggregated metadata across affected parts
    # If spilled into Part N+1, also update Part N so it links forward to Part N+1 cleanly.
    indices_to_save = set([chosen_idx])
    if spilled_new_part and chosen_idx > 0:
        indices_to_save.add(chosen_idx - 1)
    if total_parts > 1:
        for i in range(total_parts):
            p_data = existing_packs[i][2]
            if p_data.get("totalParts") != total_parts:
                indices_to_save.add(i)

    final_entry = None
    final_uid = None
    final_path = None

    for idx in sorted(indices_to_save):
        pnum, rpath, pdata = existing_packs[idx]
        secs = list(pdata.get("chapterSections") or [])
        topics_list = []
        for s in secs:
            tp = s.get("topic")
            if tp and tp not in topics_list:
                topics_list.append(tp)

        kinds = sorted({s.get("kind", "note") for s in secs})
        first_formula = next((s for s in secs if s.get("kind") == "formula" and s.get("latex")), None)
        merged_links = []
        seen_urls = set()
        for s in secs:
            for lnk in (s.get("links") or []):
                u = lnk.get("url") if isinstance(lnk, dict) else None
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    merged_links.append(lnk)

        prev_info = existing_packs[idx - 1] if idx > 0 else None
        next_info = existing_packs[idx + 1] if idx + 1 < total_parts else None

        n_cnt = sum(1 for s in secs if s.get("kind") == "note")
        f_cnt = sum(1 for s in secs if s.get("kind") == "formula")
        l_cnt = sum(1 for s in secs if s.get("kind") == "link")
        summary_bits = []
        if n_cnt: summary_bits.append(f"{n_cnt} Note(s)")
        if f_cnt: summary_bits.append(f"{f_cnt} Formula Sheet(s)")
        if l_cnt: summary_bits.append(f"{l_cnt} Study Guide(s)")
        part_suffix = f" (Part {pnum} of {total_parts})" if total_parts > 1 else ""

        new_title = _chapter_pack_title(subj_name, chapter, pnum, total_parts)
        # Keep existing path for already-created Part 1 unless title only changed cleanly
        if pdata.get("title") != new_title and idx == 0 and total_parts > 1 and os.path.exists(os.path.join(ROOT, rpath)):
            # Keep Part 1's existing title/githubPath stable so Part 1 URL never shifts on overflow!
            new_title = pdata.get("title") or new_title

        pdata.update({
            "title": new_title,
            "description": f"Consolidated chapter pack for {chapter} ({subj_name}): {', '.join(summary_bits)}{part_suffix}.",
            "chapter": chapter,
            "chapters": [chapter],
            "topic": topics_list[0] if topics_list else topic,
            "topics": topics_list,
            "includedKinds": kinds,
            "totalParts": total_parts,
            "partNumber": pnum,
            "prevPartId": prev_info[2]["id"] if prev_info else None,
            "prevPartTitle": prev_info[2]["title"] if prev_info else None,
            "prevPartPath": prev_info[1] if prev_info else None,
            "nextPartId": next_info[2]["id"] if next_info else None,
            "nextPartTitle": next_info[2]["title"] if next_info else None,
            "nextPartPath": next_info[1] if next_info else None,
            "latex": first_formula["latex"] if first_formula else pdata.get("latex", ""),
            "variables": (first_formula.get("variables") or []) if first_formula else pdata.get("variables", []),
            "links": merged_links[:20],
            "formulas": [
                {
                    "topic": s.get("topic", ""),
                    "latex": s.get("latex", ""),
                    "variables": s.get("variables") or [],
                    "difficulty": s.get("difficulty", "Intermediate"),
                    "category": s.get("category", subj_name),
                }
                for s in secs if s.get("kind") == "formula" or s.get("latex")
            ],
            "tags": _tags(class_slug, subj_slug, chapter, *topics_list, "chapter-pack", *kinds),
            "publishedAt": _now(),
            "content": _render_chapter_pack_html(subj_name, chapter, pnum, total_parts, secs),
        })

        _save_and_publish_material(rpath, pdata)

        if idx == chosen_idx:
            final_uid = pdata["id"]
            final_path = rpath
            final_entry = {
                "id": final_uid,
                "type": "note",
                "isChapterPack": True,
                "partNumber": pnum,
                "totalParts": total_parts,
                "includedKinds": kinds,
                "title": pdata["title"],
                "description": pdata["description"],
                "subject": subj_slug,
                "subjects": [subj_slug],
                "board": board,
                "classSlug": class_slug,
                "classNumber": class_number,
                "chapter": chapter,
                "chapters": [chapter],
                "topic": topic,
                "author": "PrepGuide Lite Admin",
                "authorId": "admin",
                "isAdmin": True,
                "tags": pdata["tags"],
                "cdnUrl": _cdn(rpath),
                "path": rpath,
                "publishedAt": pdata["publishedAt"],
            }

    return final_uid, final_path, final_entry


def build_note(topic_info):
    """
    Generate comprehensive, exam-focused study notes (HTML + LaTeX) and store
    them inside the consolidated same-chapter Study Pack (spilling cleanly to Part 2+ if full).
    """
    class_slug   = topic_info["classSlug"]
    board        = topic_info.get("board", "Competitive")
    subj_slug    = topic_info["subjectSlug"]
    subj_name    = topic_info["subjectName"]
    chapter      = topic_info["chapter"]
    topic        = topic_info["topic"]
    exam_name    = _exam_name(class_slug)
    is_school    = topic_info.get("type", "competitive") == "school"
    class_number = _extract_class_number(topic_info)

    title = f"{subj_name} — {topic} | Complete Notes"

    print(f"\n  [Note] Researching & building: {title}")
    research_ctx = _get_research(
        class_slug, subj_slug, subj_name, chapter, exam_name,
        is_school_exam=is_school, class_number=class_number or None
    )

    system_prompt = (
        f"You are a senior {exam_name} subject author specialising in {subj_name}. "
        "Write crystal-clear, high-yield, exam-accurate HTML study notes. "
        "Output ONLY clean HTML (no ```html fences, no <html>/<body> wrapper)."
    )
    user_prompt = (
        f"EXAM RESEARCH CONTEXT:\n{research_ctx}\n\n"
        f"TASK: Write comprehensive, high-yield study notes for {exam_name}.\n"
        f"Subject: {subj_name} | Chapter: {chapter} | Topic: {topic}\n"
        f"Target length: 1200-1800 words.\n"
        "Required HTML sections:\n"
        f"<h2>{topic} — Complete Revision Notes</h2>\n"
        "<h3>1. Core Concept &amp; Definition</h3> (clear conceptual foundation)\n"
        "<h3>2. High-Yield Mechanisms, Laws &amp; Classifications</h3> (use <ul><li>, <strong>, and <table> where comparisons apply)\n"
        "<h3>3. Key Formulas, Normal Values &amp; Worked Examples</h3> (use <code> or $...$ LaTeX cleanly)\n"
        "<h3>4. Common Exam Traps &amp; Misconceptions</h3> (specific distractors students miss)\n"
        "<h3>5. Quick Revision Summary &amp; Memory Aids</h3>\n"
        "Ensure factual precision and zero generic filler."
    )

    content = gemini_client.generate_material_content(
        system_prompt, user_prompt, expect_json=False, max_tokens=4096
    )
    content = re.sub(r"^```(?:html)?\s*|\s*```$", "", str(content or "").strip(), flags=re.IGNORECASE).strip()
    if len(content) < 500:
        raise GeminiError(f"Generated note too short ({len(content)} chars)")

    section_entry = {
        "id": f"note-{_slug(topic, _make_id())}",
        "kind": "note",
        "topic": topic,
        "title": title,
        "html": content,
        "latex": "",
        "variables": [],
        "links": [],
        "difficulty": "Intermediate",
        "category": subj_name,
        "updatedAt": _now(),
    }
    return _upsert_chapter_pack_section(topic_info, "note", section_entry)


def build_formula(topic_info):
    """
    Generate a high-yield Formula / Quick Reference Sheet (latex, variables, HTML)
    and store it in the consolidated same-chapter Study Pack (spilling to Part 2+ if full).
    """
    class_slug   = topic_info["classSlug"]
    board        = topic_info.get("board", "Competitive")
    subj_slug    = topic_info["subjectSlug"]
    subj_name    = topic_info["subjectName"]
    chapter      = topic_info["chapter"]
    topic        = topic_info["topic"]
    exam_name    = _exam_name(class_slug)
    is_school    = topic_info.get("type", "competitive") == "school"
    class_number = _extract_class_number(topic_info)

    title = f"{subj_name} — {topic} | Formula & Quick Reference"

    print(f"\n  [Formula] Researching & building: {title}")
    research_ctx = _get_research(
        class_slug, subj_slug, subj_name, chapter, exam_name,
        is_school_exam=is_school, class_number=class_number or None
    )

    system_prompt = (
        f"You are an expert {exam_name} educator in {subj_name}. "
        "Output ONLY a valid JSON object matching the exact schema — no markdown fences."
    )
    user_prompt = (
        f"EXAM RESEARCH CONTEXT:\n{research_ctx}\n\n"
        f"TASK: Create a high-yield Formula & Quick-Reference sheet for {topic} ({subj_name}, {exam_name}).\n"
        "Return ONLY this JSON object:\n"
        "{\n"
        '  "latex": "Primary KaTeX expression or key rule/relation (no surrounding $$, valid KaTeX)",\n'
        '  "difficulty": "Basic | Intermediate | Advanced",\n'
        '  "category": "Short subject/domain category",\n'
        '  "variables": [\n'
        '    {"symbol": "sym", "meaning": "what it represents", "unit": "unit or range"}\n'
        '  ],\n'
        '  "content": "<h2>...</h2><h3>Key Formulas &amp; Reference Values</h3>...<ul><li>...</li></ul><h3>Mnemonics &amp; Shortcuts</h3>...<h3>Worked Example &amp; Traps</h3>..."\n'
        "}\n"
        "Include 3-6 entries in variables and rich, exam-accurate HTML in content (400-800 words)."
    )

    res = gemini_client.generate_material_content(
        system_prompt, user_prompt, expect_json=True, max_tokens=3072
    )
    if not isinstance(res, dict):
        raise GeminiError("Formula generator returned non-dict JSON")

    content = str(res.get("content", "")).strip()
    latex   = str(res.get("latex", "")).strip()
    variables = res.get("variables", [])
    if not isinstance(variables, list):
        variables = []
    if len(content) < 200 and not latex:
        raise GeminiError("Formula sheet content too short")

    diff = str(res.get("difficulty", "Intermediate")).strip()
    if diff not in ("Basic", "Intermediate", "Advanced"):
        diff = "Intermediate"

    section_entry = {
        "id": f"formula-{_slug(topic, _make_id())}",
        "kind": "formula",
        "topic": topic,
        "title": title,
        "html": content,
        "latex": latex,
        "variables": variables[:10],
        "links": [],
        "difficulty": diff,
        "category": str(res.get("category", subj_name)).strip() or subj_name,
        "updatedAt": _now(),
    }
    return _upsert_chapter_pack_section(topic_info, "formula", section_entry)


def build_resource(topic_info):
    """
    Generate a curated Study Resource Guide (structured HTML + real reference links)
    and store it in the consolidated same-chapter Study Pack (spilling to Part 2+ if full).
    """
    class_slug   = topic_info["classSlug"]
    board        = topic_info.get("board", "Competitive")
    subj_slug    = topic_info["subjectSlug"]
    subj_name    = topic_info["subjectName"]
    chapter      = topic_info["chapter"]
    topic        = topic_info["topic"]
    exam_name    = _exam_name(class_slug)
    is_school    = topic_info.get("type", "competitive") == "school"
    class_number = _extract_class_number(topic_info)

    title = f"{subj_name} — {topic} | Study Resources"

    print(f"\n  [Resource] Researching & building: {title}")
    research_ctx = _get_research(
        class_slug, subj_slug, subj_name, chapter, exam_name,
        is_school_exam=is_school, class_number=class_number or None
    )

    system_prompt = (
        f"You are an expert {exam_name} academic mentor in {subj_name}. "
        "Output ONLY a valid JSON object matching the exact schema — no markdown fences."
    )
    user_prompt = (
        f"EXAM RESEARCH CONTEXT:\n{research_ctx}\n\n"
        f"TASK: Create a curated Study Resource Guide for {topic} ({subj_name}, {exam_name}).\n"
        "Return ONLY this JSON object:\n"
        "{\n"
        '  "content": "<h2>Study Guide: ...</h2><h3>Recommended Study Strategy</h3>...<h3>Textbook &amp; Syllabus Checklist</h3>...<h3>Practice Focus</h3>...",\n'
        '  "links": [\n'
        '    {"title": "Descriptive title", "url": "https://...", "type": "article"}\n'
        "  ]\n"
        "}\n"
        "Requirements:\n"
        "- content must be rich, actionable HTML (300-600 words)\n"
        "- links must contain 3-5 REAL, reputable, publicly accessible educational URLs "
        "(e.g. ncert.nic.in, en.wikipedia.org, ncbi.nlm.nih.gov/books, khanacademy.org, libretexts.org, openstax.org — NEVER invent fake URLs)."
    )

    res = gemini_client.generate_material_content(
        system_prompt, user_prompt, expect_json=True, max_tokens=2500
    )
    if not isinstance(res, dict):
        raise GeminiError("Resource generator returned non-dict JSON")

    content = str(res.get("content", "")).strip()
    raw_links = res.get("links", [])
    links = []
    if isinstance(raw_links, list):
        for item in raw_links[:6]:
            if isinstance(item, dict) and str(item.get("url", "")).startswith("http"):
                links.append({
                    "title": str(item.get("title", "Reference")).strip(),
                    "url":   str(item["url"]).strip(),
                    "type":  str(item.get("type", "article")).strip(),
                })

    if len(content) < 150:
        raise GeminiError("Resource guide content too short")

    section_entry = {
        "id": f"link-{_slug(topic, _make_id())}",
        "kind": "link",
        "topic": topic,
        "title": title,
        "html": content,
        "latex": "",
        "variables": [],
        "links": links,
        "difficulty": "Intermediate",
        "category": subj_name,
        "updatedAt": _now(),
    }
    return _upsert_chapter_pack_section(topic_info, "link", section_entry)
