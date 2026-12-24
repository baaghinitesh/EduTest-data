"""
Zero-LLM PDF & Book Page-Level SEO Indexer (Runs free on GitHub Actions 4-vCPU runners).
Uses PyMuPDF (fitz) to extract page numbers, headings, detected math formulas, and snippets
for all `index_status = 'pending'` PDFs in `pg_core_hub.pdf_documents`.
"""
import os
import re
import sys
import tempfile
import urllib.request
from typing import List, Dict

try:
    import pymupdf as fitz  # PyMuPDF
except ImportError:
    try:
        import fitz  # Fallback for older PyMuPDF releases
    except ImportError:
        fitz = None

from d1_rest import is_d1_configured, query_d1


FORMULA_RE = re.compile(r"(?:[a-zA-Z]\s*=\s*[^,.;\n]{2,35}|\\(?:frac|sqrt|int|sum|Delta)\{[^}]+\}|[A-Za-z0-9]+\^[0-9+-]+)")


def extract_pages_from_pdf(pdf_bytes: bytes, max_pages: int = 250) -> List[Dict[str, str]]:
    if fitz is None:
        raise RuntimeError("PyMuPDF (fitz) is not installed")
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    pages: List[Dict[str, str]] = []
    try:
        total = min(len(doc), max_pages)
        for i in range(total):
            text = (doc[i].get_text("text") or "").strip()
            if not text:
                continue
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            heading = lines[0][:140] if lines else f"Page {i + 1}"
            collapsed = re.sub(r"\s+", " ", text)
            snippet = collapsed[:650]
            formulas = "; ".join(dict.fromkeys(FORMULA_RE.findall(collapsed)[:8]))
            words = re.findall(r"[A-Za-z]{4,}", collapsed.lower())
            keywords = " ".join(dict.fromkeys(words[:25]))
            pages.append({
                "page_number": i + 1,
                "heading": heading,
                "snippet": snippet,
                "keywords": keywords,
                "formulas_detected": formulas[:300],
            })
    finally:
        doc.close()
    return pages


def download_public_pdf(url: str) -> bytes:
    if not url.startswith("https://"):
        raise ValueError(f"Refusing non-HTTPS PDF URL: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "PrepGuide-PDFIndexer/1.0"})
    with urllib.request.urlopen(req, timeout=45) as resp:
        return resp.read()


def main() -> int:
    if not is_d1_configured():
        print("ERROR: D1 credentials not configured; cannot index PDFs.", file=sys.stderr)
        return 0 if os.environ.get("ALLOW_SKIP_NO_D1") == "1" else 1
    if fitz is None:
        print("PyMuPDF not installed; skipping PDF page indexing.")
        return 0

    limit = int(os.environ.get("PDF_INDEX_BATCH_LIMIT", "15"))
    pending = query_d1(
        "pg_core_hub",
        "SELECT id, title, public_url, exam_slug, subject_slug FROM pdf_documents "
        "WHERE index_status = 'pending' AND visibility = 'public' ORDER BY id ASC LIMIT ?",
        [limit],
    )
    print(f"Found {len(pending)} pending PDFs to index.")

    for doc_row in pending:
        pdf_id = doc_row["id"]
        try:
            pdf_bytes = download_public_pdf(doc_row["public_url"])
            pages = extract_pages_from_pdf(pdf_bytes)
            for p in pages:
                query_d1(
                    "pg_core_hub",
                    """INSERT INTO pdf_page_index (
                        pdf_id, page_number, doc_title, exam_slug, subject_slug,
                        heading, snippet, keywords, formulas_detected
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(pdf_id, page_number) DO UPDATE SET
                        heading = excluded.heading,
                        snippet = excluded.snippet,
                        keywords = excluded.keywords,
                        formulas_detected = excluded.formulas_detected""",
                    [
                        pdf_id,
                        p["page_number"],
                        doc_row.get("title", ""),
                        doc_row.get("exam_slug", ""),
                        doc_row.get("subject_slug", ""),
                        p["heading"],
                        p["snippet"],
                        p["keywords"],
                        p["formulas_detected"],
                    ],
                )
            query_d1(
                "pg_core_hub",
                "UPDATE pdf_documents SET page_count = ?, index_status = 'indexed', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                [len(pages), pdf_id],
            )
            print(f"✅ Indexed PDF #{pdf_id} ({len(pages)} pages): {doc_row.get('title')}")
        except Exception as exc:
            query_d1(
                "pg_core_hub",
                "UPDATE pdf_documents SET index_status = 'error', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                [pdf_id],
            )
            print(f"⚠️ Failed PDF #{pdf_id}: {exc}", file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
