"""
update_catalog_and_validate.py — Quality, deduplication & SEO catalog sync for EduTest-data.

What this script does:
1. Scans all JSON files in data/admin/{classSlug}/{tests,notes,formulas,resources}/*.json.
2. Deduplicates items sharing the same `id` (preferring the canonical 50-char slug filename,
   then newest `publishedAt`/`updatedAt`, then largest question count).
3. Validates metadata hygiene (detects malformed slugs with commas/spaces/uppercase,
   missing titles, empty test question arrays, duplicate `id` files on disk).
4. Regenerates CATALOG.md with accurate live counts and direct PrepGuide Lite URLs
   (/class/{num}/{Board} for school classes, /exam/{slug} for competitive exams).
5. Updates live counts in README.md so badges and summary numbers stay accurate.

Run:
  python scripts/update_catalog_and_validate.py
  python scripts/update_catalog_and_validate.py --strict   # fail on malformed slugs or empty tests
"""
import argparse
import collections
import glob
import json
import os
import re
import sys
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN_DIR = os.path.join(ROOT, "data", "admin")
CATALOG_PATH = os.path.join(ROOT, "CATALOG.md")
README_PATH = os.path.join(ROOT, "README.md")

SITE_URL = "https://prepguide.launchyourconcept.com"
CDN_BASE = "https://prepguidedata.launchyourconcept.com"
PAGES_URL = "https://baaghinitesh.github.io/EduTest-data"

BOARD_PREFIXES = [
    ("west-bengal-class-", "West Bengal"),
    ("maharashtra-class-", "Maharashtra"),
    ("up-board-class-", "UP Board"),
    ("rajasthan-class-", "Rajasthan"),
    ("cbse-class-", "CBSE"),
    ("icse-class-", "ICSE"),
    ("isc-class-", "ISC"),
]

LEGACY_SLUG_MAP = {
    "noecet": ("norcet", None, None),
    "cbse-class-11-mathematics": ("cbse-class-11", 11, "CBSE"),
    "class-10-icse-math": ("icse-class-10", 10, "ICSE"),
    "class-8-icse": ("icse-class-8", 8, "ICSE"),
    "class-8,-icse": ("icse-class-8", 8, "ICSE"),
}


def resolve_app_hub_url(class_slug: str, board: str = "", class_number=None) -> str:
    slug = (class_slug or "").strip().lower()
    if slug in LEGACY_SLUG_MAP:
        mapped_slug, mapped_num, mapped_board = LEGACY_SLUG_MAP[slug]
        slug = mapped_slug
        if mapped_num is not None:
            class_number = mapped_num
        if mapped_board:
            board = mapped_board

    for prefix, bname in BOARD_PREFIXES:
        if slug.startswith(prefix):
            try:
                num = int(class_number or slug[len(prefix):])
            except ValueError:
                num = None
            if num and 1 <= num <= 12:
                use_board = board if (board and board.lower() not in ("competitive", "other")) else bname
                return f"{SITE_URL}/class/{num}/{quote(use_board)}"

    try:
        num = int(class_number) if class_number is not None else None
    except (ValueError, TypeError):
        num = None
    if num and 1 <= num <= 12 and board and board.lower() not in ("competitive", "other"):
        return f"{SITE_URL}/class/{num}/{quote(board)}"

    return f"{SITE_URL}/exam/{quote(slug)}" if slug else f"{SITE_URL}/classes"


def expected_canonical_slug(title: str, uid: str) -> str:
    s = re.sub(r"[^a-z0-9\s-]", "", (title or "untitled").lower())
    s = re.sub(r"\s+", "-", s.strip())
    s = re.sub(r"-+", "-", s).strip("-")[:50]
    short_id = (uid or "").split("-")[0] or (uid or "")[:8] or "x"
    return f"{s}-{short_id}"


def load_deduped_inventory():
    """Load all tests & materials from data/admin/, deduplicated by `id`."""
    raw_items = []
    warnings = []
    errors = []

    folders = ("tests", "notes", "formulas", "resources")
    for folder in folders:
        pattern = os.path.join(ADMIN_DIR, "*", folder, "*.json")
        for fp in sorted(glob.glob(pattern)):
            rel = os.path.relpath(fp, ROOT).replace("\\", "/")
            parts = rel.split("/")
            folder_slug = parts[2] if len(parts) >= 4 else "general"

            if "," in folder_slug or " " in folder_slug or folder_slug != folder_slug.lower():
                warnings.append(f"Malformed folder slug '{folder_slug}' in {rel}")

            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                errors.append(f"Invalid JSON in {rel}: {e}")
                continue

            if not isinstance(data, dict):
                errors.append(f"Non-object JSON in {rel}")
                continue

            title = str(data.get("title") or "").strip()
            if not title:
                errors.append(f"Missing title in {rel}")
                continue

            uid = str(data.get("id") or "").strip()
            file_slug = os.path.splitext(os.path.basename(fp))[0]
            canonical_slug = expected_canonical_slug(title, uid) if uid else file_slug
            is_canonical_name = (file_slug == canonical_slug)

            if folder == "tests":
                qs = data.get("questions") or []
                q_count = len(qs) if isinstance(qs, list) else 0
                if q_count == 0:
                    errors.append(f"Empty questions[] in test {rel}")
                item_type = "test"
            else:
                q_count = 0
                item_type = str(data.get("type") or folder[:-1]).lower()

            raw_items.append({
                "id": uid or file_slug,
                "folder": folder,
                "type": item_type,
                "classSlug": str(data.get("classSlug") or folder_slug).strip().lower(),
                "folderSlug": folder_slug,
                "board": str(data.get("board") or "").strip(),
                "classNumber": data.get("classNumber"),
                "subject": str(data.get("subject") or (data.get("subjects") or [""])[0] or "").strip(),
                "chapter": str(data.get("chapter") or "").strip(),
                "topic": str(data.get("topic") or "").strip(),
                "title": title,
                "description": str(data.get("description") or "").strip(),
                "totalQuestions": q_count,
                "duration": data.get("duration") or 0,
                "totalMarks": data.get("totalMarks") or 0,
                "testType": str(data.get("testType") or "chapter"),
                "publishedAt": str(data.get("publishedAt") or data.get("updatedAt") or ""),
                "fileSlug": file_slug,
                "relPath": rel,
                "absPath": fp,
                "isCanonicalName": is_canonical_name,
            })

    # Deduplicate by (folder, id)
    grouped = collections.defaultdict(list)
    for item in raw_items:
        grouped[(item["folder"], item["id"])].append(item)

    deduped = []
    duplicate_files = []
    for key, group in grouped.items():
        if len(group) > 1:
            # Prefer canonical 50-char filename, then most questions, then newest timestamp
            group.sort(
                key=lambda x: (
                    1 if x["isCanonicalName"] else 0,
                    x["totalQuestions"],
                    x["publishedAt"],
                    -len(x["fileSlug"]),
                ),
                reverse=True,
            )
            for extra in group[1:]:
                duplicate_files.append((group[0]["relPath"], extra["relPath"]))
        deduped.append(group[0])

    return deduped, duplicate_files, warnings, errors


def write_catalog_md(items):
    tests = [i for i in items if i["folder"] == "tests"]
    materials = [i for i in items if i["folder"] != "tests"]
    total_questions = sum(i["totalQuestions"] for i in tests)

    by_class = collections.defaultdict(list)
    for t in tests:
        by_class[t["folderSlug"]].append(t)

    mat_by_class = collections.defaultdict(list)
    for m in materials:
        mat_by_class[m["folderSlug"]].append(m)

    all_slugs = sorted(set(by_class.keys()) | set(mat_by_class.keys()))

    lines = [
        "# PrepGuide Lite — Master SEO Test & Curriculum Catalog",
        "",
        f"> **{len(tests):,} Open Mock Tests**, **{total_questions:,}+ MCQ/MSQ Questions**, and **{len(materials):,} Study Notes, Formulas & Guides** indexed across **{len(all_slugs)} school classes & competitive exam categories**.",
        f"> Live App: [prepguide.launchyourconcept.com]({SITE_URL}) · Open Archive: [baaghinitesh.github.io/EduTest-data]({PAGES_URL}/) · Coaching Center: [guidemyprep.com](https://guidemyprep.com) · Built by [Launch Your Concept](https://www.launchyourconcept.com)",
        "",
        "## Quick Category Index",
        "",
        "| Class / Exam Slug | Tests | Notes & Formulas | Direct App Hub |",
        "|---|---:|---:|---|",
    ]

    for slug in all_slugs:
        t_list = by_class.get(slug, [])
        m_list = mat_by_class.get(slug, [])
        sample = (t_list or m_list)[0]
        hub_url = resolve_app_hub_url(sample["classSlug"], sample["board"], sample["classNumber"])
        anchor = re.sub(r"[^a-z0-9-]", "-", slug.lower())
        lines.append(f"| [`{slug}`](#{anchor}) | {len(t_list)} | {len(m_list)} | [{hub_url}]({hub_url}) |")

    lines.append("")
    for slug in all_slugs:
        t_list = sorted(by_class.get(slug, []), key=lambda x: x["title"])
        m_list = sorted(mat_by_class.get(slug, []), key=lambda x: x["title"])
        sample = (t_list or m_list)[0]
        hub_url = resolve_app_hub_url(sample["classSlug"], sample["board"], sample["classNumber"])
        q_sum = sum(t["totalQuestions"] for t in t_list)

        lines.extend([
            f"## {slug}",
            "",
            f"- **App Hub:** [{hub_url}]({hub_url})",
            f"- **Totals:** {len(t_list)} tests ({q_sum:,} questions), {len(m_list)} notes/formulas/resources",
            "",
        ])

        if t_list:
            lines.extend([
                "| Test Title | Questions | Duration | Practice on App | Archive | Raw CDN JSON |",
                "|---|---:|---:|---|---|---|",
            ])
            for t in t_list:
                esc_title = t["title"].replace("|", "\\|")
                fslug = quote(t["fileSlug"])
                app_link = f"{SITE_URL}/material/{fslug}"
                gh_link = f"{PAGES_URL}/test/{fslug}/"
                cdn_link = f"{CDN_BASE}/{t['relPath']}"
                lines.append(
                    f"| {esc_title} | {t['totalQuestions']}Q | {t['duration']}m | [Attempt Test]({app_link}) | [Static Preview]({gh_link}) | [JSON]({cdn_link}) |"
                )
            lines.append("")

        if m_list:
            lines.extend([
                "| Study Material / Formula | Type | View on App | Archive | Raw CDN JSON |",
                "|---|---|---|---|---|",
            ])
            for m in m_list:
                esc_title = m["title"].replace("|", "\\|")
                fslug = quote(m["fileSlug"])
                app_link = f"{SITE_URL}/material/{fslug}"
                gh_link = f"{PAGES_URL}/material/{fslug}/"
                cdn_link = f"{CDN_BASE}/{m['relPath']}"
                lines.append(
                    f"| {esc_title} | {m['type']} | [Open Material]({app_link}) | [Static View]({gh_link}) | [JSON]({cdn_link}) |"
                )
            lines.append("")

    with open(CATALOG_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))

    return len(tests), total_questions, len(materials), len(all_slugs)


def update_readme_counts(test_count: int, q_count: int, mat_count: int, cat_count: int):
    if not os.path.exists(README_PATH):
        return
    with open(README_PATH, "r", encoding="utf-8") as f:
        txt = f.read()

    updated = re.sub(
        r"<strong>[\d,]+\+? Mock Tests</strong> &amp; <strong>[\d,]+\+? MCQ/MSQ Questions</strong> across <strong>\d+ School Classes &amp; Competitive Exams</strong>",
        f"<strong>{test_count:,}+ Mock Tests</strong> &amp; <strong>{q_count:,}+ MCQ/MSQ Questions</strong> across <strong>{cat_count} School Classes &amp; Competitive Exams</strong>",
        txt,
    )
    updated = re.sub(
        r"Browse-[\d,]+_Tests-Catalog",
        f"Browse-{test_count}_Tests-Catalog",
        updated,
    )
    updated = re.sub(
        r"\*\*[\d,]+\+? Tests\*\* &amp; \*\*[\d,]+\+? Questions\*\*",
        f"**{test_count:,}+ Tests** &amp; **{q_count:,}+ Questions**",
        updated,
    )
    if updated != txt:
        with open(README_PATH, "w", encoding="utf-8") as f:
            f.write(updated)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--strict", action="store_true", help="Exit non-zero on warnings or errors")
    args = parser.parse_args()

    items, dup_files, warnings, errors = load_deduped_inventory()
    test_count, q_count, mat_count, cat_count = write_catalog_md(items)
    update_readme_counts(test_count, q_count, mat_count, cat_count)

    print(
        f"[Catalog & Validate] Deduplicated inventory: {test_count} tests ({q_count:,} Qs), "
        f"{mat_count} materials across {cat_count} categories."
    )
    if dup_files:
        print(f"[Catalog & Validate] {len(dup_files)} duplicate-ID file pair(s) collapsed in catalog/Pages:")
        for keep_p, skip_p in dup_files[:10]:
            print(f"  - kept {keep_p} | skipped duplicate {skip_p}")
    if warnings:
        print(f"[Catalog & Validate] Warnings ({len(warnings)}):")
        for w in warnings[:15]:
            print(f"  ! {w}")
    if errors:
        print(f"[Catalog & Validate] Errors ({len(errors)}):")
        for e in errors[:15]:
            print(f"  x {e}")

    if args.strict and (errors or warnings):
        sys.exit(1)
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
