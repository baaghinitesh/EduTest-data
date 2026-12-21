"""
build_pages_site.py — Generates the PrepGuide Lite Open Archive static site for GitHub Pages.

Outputs a self-contained static HTML site in `_site/` (deployable via GitHub Actions
`actions/deploy-pages` on https://baaghinitesh.github.io/EduTest-data/ without any custom domain):
  - Visual design, color tokens, dark/light theme toggle, tactical LITE badge, KaTeX math,
    cards, and footer matching https://prepguide.launchyourconcept.com
  - Proper <link rel="canonical" href="https://prepguide.launchyourconcept.com/..."> on every page
  - Rich Schema.org JSON-LD (EducationalOrganization, Course, Quiz, FAQPage, LearningResource, BreadcrumbList)
  - Direct deep links on every page to attempt timed tests, open notes, or clone tests on the main app
  - Client-side instant search across all 2,000+ tests, notes, formulas, and resources
  - `.nojekyll`, `404.html`, `robots.txt`, and `sitemap.xml`

Run:
  python scripts/build_pages_site.py
  python scripts/build_pages_site.py --out _site
"""
import argparse
import collections
import glob
import html
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import update_catalog_and_validate as ucv

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE_URL = "https://prepguide.launchyourconcept.com"
CDN_BASE = "https://prepguidedata.launchyourconcept.com"
PAGES_BASE = os.environ.get("PAGES_BASE_URL", "https://baaghinitesh.github.io/EduTest-data").rstrip("/")

KNOWN_EXAM_OG = {
    "norcet", "neet-ug", "neet-pg", "jee-mains", "jee-advanced",
    "upsc-cse", "upsc-capf", "ssc-cgl", "ssc-chsl", "ssc-mts",
    "ibps-po", "ibps-clerk", "sbi-po", "cat", "gate", "clat",
    "nda", "cds", "ctet", "dsssb", "cuet-ug", "cuet-pg",
    "rrb-ntpc", "rrb-group-d", "kvpy", "olympiad-math", "olympiad-science", "noecet",
}
KNOWN_BOARD_OG = {"cbse", "icse", "isc", "west-bengal", "maharashtra", "up-board", "rajasthan"}

CLASS_COLORS = {
    1: "linear-gradient(135deg,#38bdf8,#0ea5e9)",
    2: "linear-gradient(135deg,#0ea5e9,#06b6d4)",
    3: "linear-gradient(135deg,#60a5fa,#3b82f6)",
    4: "linear-gradient(135deg,#3b82f6,#6366f1)",
    5: "linear-gradient(135deg,#6366f1,#8b5cf6)",
    6: "linear-gradient(135deg,#8b5cf6,#a855f7)",
    7: "linear-gradient(135deg,#a855f7,#d946ef)",
    8: "linear-gradient(135deg,#10b981,#14b8a6)",
    9: "linear-gradient(135deg,#14b8a6,#0891b2)",
    10: "linear-gradient(135deg,#f59e0b,#f97316)",
    11: "linear-gradient(135deg,#f97316,#ef4444)",
    12: "linear-gradient(135deg,#f43f5e,#ec4899)",
}


def e(val) -> str:
    return html.escape(str(val or ""), quote=True)


def sanitize_fragment(raw_html: str) -> str:
    """Strip script/style/on* event handlers from embedded note HTML while keeping math & formatting."""
    if not raw_html:
        return ""
    s = re.sub(r"<script\b[^<]*(?:(?!<\/script>)<[^<]*)*<\/script>", "", raw_html, flags=re.I)
    s = re.sub(r"\son[a-z]+\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s>]+)", "", s, flags=re.I)
    s = re.sub(r"(href|src)\s*=\s*(?:\"\s*javascript:[^\"]*\"|'\s*javascript:[^']*')", r'\1="#"', s, flags=re.I)
    return s


def strip_html(raw_html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", str(raw_html or ""))).strip()


def slug_to_label(slug: str) -> str:
    return " ".join(w.upper() if w in ("cbse", "icse", "isc", "jee", "neet", "upsc", "ssc", "ibps", "sbi", "rrb", "cat", "gate", "clat", "nda", "cds", "ctet", "dsssb", "cuet", "kvpy", "norcet", "noecet", "ug", "pg") else w.capitalize() for w in (slug or "").split("-") if w)


def resolve_og_image(class_slug="", board="", class_number=None, route="") -> str:
    slug = (class_slug or "").strip().lower()
    b_low = (board or "").strip().lower().replace(" ", "-")
    if slug in KNOWN_EXAM_OG:
        return f"{SITE_URL}/og/exam-{slug}.png"
    m = re.search(r"class-(\d+)$", slug)
    cnum = int(class_number) if class_number else (int(m.group(1)) if m else 0)
    if 1 <= cnum <= 12:
        return f"{SITE_URL}/og/class-{cnum}.png"
    if b_low in KNOWN_BOARD_OG:
        return f"{SITE_URL}/og/board-{b_low}.png"
    if "west-bengal" in b_low or "wbbse" in b_low:
        return f"{SITE_URL}/og/board-west-bengal.png"
    if route == "classes":
        return f"{SITE_URL}/og/classes-1-12.png"
    if route == "search":
        return f"{SITE_URL}/og/search.png"
    return f"{SITE_URL}/og-image.png"


def parse_school_meta(class_slug: str, board: str = "", class_number=None):
    slug = (class_slug or "").strip().lower()
    if slug in ucv.LEGACY_SLUG_MAP:
        ms, mn, mb = ucv.LEGACY_SLUG_MAP[slug]
        slug = ms
        if mn is not None:
            class_number = mn
        if mb:
            board = mb
    for prefix, bname in ucv.BOARD_PREFIXES:
        if slug.startswith(prefix):
            try:
                num = int(class_number or slug[len(prefix):])
            except ValueError:
                num = 0
            if 1 <= num <= 12:
                b = board if (board and board.lower() not in ("competitive", "other")) else bname
                return True, num, b, f"/class/{num}/{quote(b)}", f"Class {num} — {b}"
    return False, 0, board or "Competitive", f"/exam/{quote(slug)}", slug_to_label(slug)


def rel_prefix(depth: int) -> str:
    return "../" * depth if depth > 0 else "./"


CSS_TEXT = r"""
:root {
  --bg: 210 40% 98%;
  --fg: 222 47% 11%;
  --card: 0 0% 100%;
  --muted: 210 40% 93%;
  --muted-fg: 215 16% 47%;
  --primary: 191 82% 59%;
  --primary-fg: 0 0% 98%;
  --border: 214 32% 88%;
  --radius: 0.75rem;
}
html.dark {
  --bg: 222 47% 7%;
  --fg: 210 40% 96%;
  --card: 222 47% 10%;
  --muted: 217 33% 17%;
  --muted-fg: 215 20% 65%;
  --primary: 191 82% 59%;
  --primary-fg: 222 47% 7%;
  --border: 217 33% 20%;
}
* { box-sizing: border-box; border-color: hsl(var(--border)); }
html { scroll-behavior: smooth; }
body {
  margin: 0;
  font-family: 'Inter', 'Segoe UI', system-ui, -apple-system, sans-serif;
  background: hsl(var(--bg));
  color: hsl(var(--fg));
  line-height: 1.6;
  -webkit-font-smoothing: antialiased;
  transition: background-color 200ms ease, color 200ms ease;
}
a { color: inherit; text-decoration: none; }
a:focus-visible, button:focus-visible, input:focus-visible {
  outline: 2px solid hsl(var(--primary));
  outline-offset: 2px;
}
.container { max-width: 1180px; margin: 0 auto; padding: 0 1rem; }
.narrow { max-width: 860px; margin: 0 auto; padding: 0 1rem; }

/* Navbar */
.navbar {
  position: sticky; top: 0; z-index: 40;
  background: hsl(var(--bg) / 0.92);
  backdrop-filter: blur(14px);
  border-bottom: 1px solid hsl(var(--border));
}
.nav-inner {
  display: flex; align-items: center; justify-content: space-between;
  gap: 0.75rem; height: 64px;
}
.brand { display: inline-flex; align-items: center; gap: 0.5rem; flex-shrink: 0; }
.brand img { height: 34px; width: auto; object-fit: contain; display: block; }
.lite-badge {
  position: relative; display: inline-flex; align-items: center; justify-content: center;
  padding: 3px 9px; border-radius: 5px; font-weight: 900; font-size: 10px;
  letter-spacing: 0.2em; text-transform: uppercase;
  background: rgba(2, 6, 23, 0.92); color: #fff;
  border: 1px solid rgba(34, 211, 238, 0.6);
  box-shadow: 0 0 12px rgba(71, 191, 255, 0.28);
}
.lite-badge::before {
  content: ""; position: absolute; top: -1px; left: 6px; right: 6px; height: 1.5px;
  background: linear-gradient(90deg, #22d3ee, #bae6fd, #a78bfa);
}
.lite-badge::after {
  content: ""; position: absolute; bottom: -1px; left: 6px; right: 6px; height: 1.5px;
  background: linear-gradient(90deg, #a78bfa, #bae6fd, #34d399);
}
.nav-links { display: flex; align-items: center; gap: 0.25rem; flex-wrap: wrap; }
.nav-link {
  padding: 0.45rem 0.75rem; border-radius: 0.6rem; font-size: 0.875rem; font-weight: 500;
  color: hsl(var(--muted-fg)); transition: all 150ms ease;
}
.nav-link:hover, .nav-link.active { color: hsl(var(--fg)); background: hsl(var(--muted)); }
.nav-actions { display: flex; align-items: center; gap: 0.5rem; }

/* Buttons */
.btn {
  display: inline-flex; align-items: center; justify-content: center; gap: 0.45rem;
  padding: 0.6rem 1.05rem; border-radius: 0.75rem; font-size: 0.875rem; font-weight: 600;
  border: 1px solid hsl(var(--border)); background: hsl(var(--card)); color: hsl(var(--fg));
  cursor: pointer; transition: all 160ms ease;
}
.btn:hover { transform: translateY(-1px); border-color: hsl(var(--primary)); }
.btn-primary {
  background: linear-gradient(135deg, #06b6d4, #2563eb);
  color: #fff; border-color: transparent;
  box-shadow: 0 6px 18px rgba(14, 165, 233, 0.25);
}
.btn-primary:hover { filter: brightness(1.06); border-color: transparent; }
.btn-sm { padding: 0.42rem 0.78rem; font-size: 0.8rem; border-radius: 0.6rem; }
.icon-btn {
  width: 36px; height: 36px; padding: 0; border-radius: 0.65rem;
  display: inline-flex; align-items: center; justify-content: center;
  border: 1px solid hsl(var(--border)); background: hsl(var(--card)); color: hsl(var(--fg));
  cursor: pointer;
}

/* Hero & Sections */
.hero {
  position: relative; overflow: hidden;
  border-bottom: 1px solid hsl(var(--border));
  background:
    radial-gradient(circle at 12% 18%, hsl(var(--primary) / 0.14), transparent 45%),
    radial-gradient(circle at 88% 22%, rgba(139, 92, 246, 0.12), transparent 42%),
    hsl(var(--bg));
  padding: 3rem 0 2.75rem;
}
.pill {
  display: inline-flex; align-items: center; gap: 0.4rem;
  padding: 0.3rem 0.78rem; border-radius: 999px; font-size: 0.75rem; font-weight: 700;
  background: hsl(var(--primary) / 0.12); color: #0284c7; border: 1px solid hsl(var(--primary) / 0.28);
}
html.dark .pill { color: #38bdf8; }
.hero h1 { font-size: clamp(1.75rem, 3.6vw, 2.85rem); line-height: 1.15; font-weight: 900; margin: 0.85rem 0 0.75rem; letter-spacing: -0.025em; }
.grad-text { background: linear-gradient(135deg, #06b6d4, #3b82f6, #8b5cf6); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
.subtitle { color: hsl(var(--muted-fg)); font-size: 1.02rem; max-width: 68ch; margin: 0 0 1.4rem; }

/* Grids & Cards */
.section { padding: 2.5rem 0; }
.section-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 1rem; margin-bottom: 1.25rem; flex-wrap: wrap; }
.section-head h2 { margin: 0; font-size: 1.45rem; font-weight: 800; letter-spacing: -0.015em; }
.section-head p { margin: 0.25rem 0 0; font-size: 0.88rem; color: hsl(var(--muted-fg)); }
.grid { display: grid; gap: 1rem; }
.grid-2 { grid-template-columns: repeat(auto-fill, minmax(290px, 1fr)); }
.grid-3 { grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); }
.grid-4 { grid-template-columns: repeat(auto-fill, minmax(200px, 1fr)); }
.grid-6 { grid-template-columns: repeat(auto-fill, minmax(150px, 1fr)); }
.card {
  background: hsl(var(--card)); border: 1px solid hsl(var(--border));
  border-radius: 1rem; padding: 1.1rem;
  transition: transform 170ms ease, box-shadow 170ms ease, border-color 170ms ease;
}
.card-hover:hover {
  transform: translateY(-2px);
  border-color: hsl(var(--primary) / 0.55);
  box-shadow: 0 12px 28px rgba(15, 23, 42, 0.08);
}
html.dark .card-hover:hover { box-shadow: 0 12px 28px rgba(0, 0, 0, 0.35); }

/* Badges & Stat chips */
.badges { display: flex; flex-wrap: wrap; gap: 0.4rem; margin-bottom: 0.65rem; }
.badge {
  display: inline-flex; align-items: center; gap: 0.3rem;
  padding: 0.18rem 0.6rem; border-radius: 999px; font-size: 0.72rem; font-weight: 700;
  background: hsl(var(--muted)); color: hsl(var(--fg)); border: 1px solid hsl(var(--border));
}
.badge-blue { background: rgba(59,130,246,0.12); color: #2563eb; border-color: rgba(59,130,246,0.25); }
.badge-green { background: rgba(16,185,129,0.12); color: #059669; border-color: rgba(16,185,129,0.25); }
.badge-amber { background: rgba(245,158,11,0.14); color: #d97706; border-color: rgba(245,158,11,0.28); }
.badge-violet { background: rgba(139,92,246,0.12); color: #7c3aed; border-color: rgba(139,92,246,0.25); }
html.dark .badge-blue { color: #60a5fa; }
html.dark .badge-green { color: #34d399; }
html.dark .badge-amber { color: #fbbf24; }
html.dark .badge-violet { color: #a78bfa; }

.stats-row { display: flex; flex-wrap: wrap; gap: 0.75rem; margin: 1.25rem 0; }
.stat-chip {
  min-width: 105px; padding: 0.75rem 1rem; border-radius: 0.9rem;
  background: hsl(var(--card)); border: 1px solid hsl(var(--border));
}
.stat-chip .val { font-size: 1.35rem; font-weight: 900; line-height: 1.1; }
.stat-chip .lbl { font-size: 0.72rem; color: hsl(var(--muted-fg)); margin-top: 0.15rem; }

.class-num {
  width: 44px; height: 44px; border-radius: 0.85rem; color: #fff; font-weight: 900; font-size: 1.15rem;
  display: flex; align-items: center; justify-content: center; flex-shrink: 0;
  box-shadow: 0 6px 14px rgba(15, 23, 42, 0.16);
}

/* Search Input */
.search-box {
  display: flex; align-items: center; gap: 0.5rem; flex-wrap: wrap;
  background: hsl(var(--card)); border: 1px solid hsl(var(--border));
  border-radius: 0.9rem; padding: 0.45rem 0.65rem; max-width: 640px;
}
.search-box input {
  flex: 1; min-width: 180px; border: 0; background: transparent; color: hsl(var(--fg));
  font-size: 0.95rem; padding: 0.35rem 0.25rem;
}
.search-box input:focus { outline: none; }

/* Breadcrumb */
.breadcrumbs {
  display: flex; align-items: center; flex-wrap: wrap; gap: 0.4rem;
  font-size: 0.8rem; color: hsl(var(--muted-fg)); margin-bottom: 0.85rem;
}
.breadcrumbs a:hover { color: hsl(var(--fg)); text-decoration: underline; }

/* Question Cards & Answers */
.q-card { margin-bottom: 1rem; }
.q-stem { font-weight: 700; font-size: 0.98rem; margin: 0 0 0.75rem; }
.opts { list-style: none; padding: 0; margin: 0; display: grid; gap: 0.45rem; }
.opt {
  display: flex; gap: 0.6rem; align-items: flex-start;
  padding: 0.55rem 0.8rem; border-radius: 0.65rem;
  border: 1px solid hsl(var(--border)); background: hsl(var(--bg) / 0.5); font-size: 0.9rem;
}
.opt-letter { font-weight: 800; min-width: 1.35rem; color: hsl(var(--muted-fg)); }
.q-card.revealed .opt.is-correct {
  background: rgba(16, 185, 129, 0.12); border-color: rgba(16, 185, 129, 0.45);
}
.q-card.revealed .opt.is-correct .opt-letter { color: #059669; }
html.dark .q-card.revealed .opt.is-correct .opt-letter { color: #34d399; }
.q-exp {
  display: none; margin-top: 0.75rem; padding: 0.75rem 0.9rem; border-radius: 0.65rem;
  background: hsl(var(--muted) / 0.65); border-left: 3px solid #10b981; font-size: 0.87rem;
}
.q-card.revealed .q-exp { display: block; }

/* Note Prose */
.prose h2 { margin-top: 1.6rem; font-size: 1.3rem; font-weight: 800; }
.prose h3 { margin-top: 1.25rem; font-size: 1.08rem; font-weight: 700; }
.prose p, .prose li { font-size: 0.96rem; line-height: 1.7; }
.prose table { width: 100%; border-collapse: collapse; margin: 1rem 0; font-size: 0.88rem; overflow-x: auto; display: block; }
.prose th, .prose td { border: 1px solid hsl(var(--border)); padding: 0.5rem 0.75rem; text-align: left; }
.prose th { background: hsl(var(--muted)); font-weight: 700; }
.formula-box {
  padding: 1rem 1.2rem; border-radius: 0.85rem; margin: 1rem 0;
  background: hsl(var(--muted) / 0.6); border: 1px solid hsl(var(--border)); overflow-x: auto;
}

/* Filter Tabs */
.tabs { display: flex; gap: 0.45rem; flex-wrap: wrap; margin-bottom: 1.15rem; }
.tab-btn {
  padding: 0.45rem 0.9rem; border-radius: 999px; font-size: 0.82rem; font-weight: 700;
  border: 1px solid hsl(var(--border)); background: hsl(var(--card)); color: hsl(var(--muted-fg));
  cursor: pointer;
}
.tab-btn.active { background: hsl(var(--fg)); color: hsl(var(--bg)); border-color: transparent; }

/* Footer */
.footer { border-top: 1px solid hsl(var(--border)); background: hsl(var(--muted) / 0.28); margin-top: 3rem; }
.footer-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 1.75rem; padding: 2.5rem 0; }
.footer h3 { font-size: 0.85rem; font-weight: 800; margin: 0 0 0.75rem; }
.footer ul { list-style: none; padding: 0; margin: 0; display: grid; gap: 0.45rem; }
.footer li a { font-size: 0.84rem; color: hsl(var(--muted-fg)); }
.footer li a:hover { color: hsl(var(--primary)); }
.partners-bar {
  display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 2rem;
  padding: 1.4rem 0; border-top: 1px solid hsl(var(--border));
}
.partner-pill {
  display: inline-flex; align-items: center; gap: 0.7rem; padding: 0.45rem 0.9rem;
  border-radius: 0.85rem; background: #fff; border: 1px solid hsl(var(--border)); color: #0f172a;
}
.partner-pill img { height: 34px; width: auto; object-fit: contain; display: block; }
.muted { color: hsl(var(--muted-fg)); }
.katex-display { overflow-x: auto; padding-bottom: 4px; }
@media (max-width: 720px) {
  .nav-links { display: none; }
  .hero { padding: 2rem 0; }
}
"""


THEME_HEAD_JS = """
<script>
(function(){
  try {
    var m = localStorage.getItem('prepguide-theme-mode');
    if (!m) m = window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    if (m === 'dark') document.documentElement.classList.add('dark');
  } catch(e){}
})();
</script>
"""

FOOTER_INTERACTIVE_JS = """
<script>
function toggleTheme(){
  var d = document.documentElement.classList.toggle('dark');
  try { localStorage.setItem('prepguide-theme-mode', d ? 'dark' : 'light'); } catch(e){}
}
function toggleAnswer(btn){
  var card = btn.closest('.q-card');
  if(!card) return;
  var open = card.classList.toggle('revealed');
  btn.textContent = open ? 'Hide Answer & Explanation' : 'Show Answer & Explanation';
}
function toggleAllAnswers(btn){
  var cards = document.querySelectorAll('.q-card');
  var reveal = btn.getAttribute('data-open') !== '1';
  btn.setAttribute('data-open', reveal ? '1' : '0');
  btn.textContent = reveal ? 'Hide All Answers' : 'Reveal All Answers';
  cards.forEach(function(c){
    c.classList.toggle('revealed', reveal);
    var b = c.querySelector('.ans-btn');
    if(b) b.textContent = reveal ? 'Hide Answer & Explanation' : 'Show Answer & Explanation';
  });
}
function filterTab(type, btn){
  document.querySelectorAll('.tab-btn').forEach(function(b){ b.classList.remove('active'); });
  if(btn) btn.classList.add('active');
  document.querySelectorAll('[data-kind]').forEach(function(el){
    el.style.display = (type === 'all' || el.getAttribute('data-kind') === type) ? '' : 'none';
  });
}
</script>
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/contrib/auto-render.min.js"
  onload="if(window.renderMathInElement){renderMathInElement(document.body,{delimiters:[{left:'$$',right:'$$',display:true},{left:'$',right:'$',display:false},{left:'\\\\(',right:'\\\\)',display:false},{left:'\\\\[',right:'\\\\]',display:true}],throwOnError:false});}"></script>
"""


def render_shell(*, title, description, canonical_url, og_image, depth, active_nav="", keywords=None, json_ld=None, body_html="", no_index=False):
    p = rel_prefix(depth)
    full_title = title if "PrepGuide" in title else f"{title} | PrepGuide Lite Open Archive"
    robots_val = "noindex, nofollow" if no_index else "index, follow, max-snippet:-1, max-image-preview:large, max-video-preview:-1"
    kw_list = list(dict.fromkeys([k for k in (keywords or []) if k] + [
        "PrepGuide Lite", "free mock tests", "notes", "formula sheets", "CBSE", "ICSE", "WBBSE", "JEE", "NEET", "NORCET", "UPSC", "Guide My Prep", "Launch Your Concept"
    ]))
    ld_items = []
    for obj in (json_ld or []):
        safe_json = json.dumps(obj, ensure_ascii=False).replace("<", "\\u003c")
        ld_items.append(f'<script type="application/ld+json">{safe_json}</script>')
    ld_html = "\n  ".join(ld_items)

    def nav_cls(key):
        return "nav-link active" if active_nav == key else "nav-link"

    return f"""<!doctype html>
<html lang="en-IN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{e(full_title)}</title>
  <meta name="description" content="{e(description)}" />
  <meta name="keywords" content="{e(', '.join(kw_list))}" />
  <meta name="author" content="PrepGuide Lite — Launch Your Concept" />
  <meta name="robots" content="{robots_val}" />
  <link rel="canonical" href="{e(canonical_url)}" />
  <link rel="alternate" hreflang="en-IN" href="{e(canonical_url)}" />
  <link rel="alternate" hreflang="x-default" href="{e(canonical_url)}" />
  <link rel="api-catalog" type="application/linkset+json" href="{SITE_URL}/.well-known/api-catalog" />
  <link rel="agent-card" type="application/json" href="{SITE_URL}/.well-known/agent-card.json" />
  <link rel="service-desc" type="application/json" href="{SITE_URL}/api/ai-actions/openapi.json" />
  <link rel="service-doc" type="text/html" href="{SITE_URL}/docs" />
  <link rel="alternate" type="text/plain" title="LLMs Context" href="{SITE_URL}/llms.txt" />
  <link rel="icon" type="image/png" href="{p}assets/img/prepguide-icon.png" />
  <meta property="og:type" content="website" />
  <meta property="og:site_name" content="PrepGuide Lite" />
  <meta property="og:title" content="{e(full_title)}" />
  <meta property="og:description" content="{e(description)}" />
  <meta property="og:url" content="{e(canonical_url)}" />
  <meta property="og:image" content="{e(og_image)}" />
  <meta property="og:locale" content="en_IN" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:title" content="{e(full_title)}" />
  <meta name="twitter:description" content="{e(description)}" />
  <meta name="twitter:image" content="{e(og_image)}" />
  {THEME_HEAD_JS}
  <link rel="stylesheet" href="{p}assets/styles.css" />
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css" />
  {ld_html}
</head>
<body>
  <header class="navbar">
    <div class="container nav-inner">
      <a href="{p}index.html" class="brand" aria-label="PrepGuide Lite Open Archive">
        <img src="{p}assets/img/prepguide-logo.png" alt="PrepGuide Lite" />
        <span class="lite-badge">LITE</span>
      </a>
      <nav class="nav-links" aria-label="Primary navigation">
        <a href="{p}index.html" class="{nav_cls('home')}">Home</a>
        <a href="{p}classes/index.html" class="{nav_cls('classes')}">Classes &amp; Exams</a>
        <a href="{p}notes/index.html" class="{nav_cls('notes')}">Notes &amp; Formulas</a>
        <a href="{p}search/index.html" class="{nav_cls('search')}">Search Archive</a>
        <a href="{SITE_URL}/guide-my-prep" class="nav-link" target="_blank" rel="noopener">Guide My Prep</a>
      </nav>
      <div class="nav-actions">
        <button type="button" class="icon-btn" onclick="toggleTheme()" title="Toggle Light/Dark Mode" aria-label="Toggle theme">🌓</button>
        <a href="{SITE_URL}/classes" class="btn btn-primary btn-sm" target="_blank" rel="noopener">Open Main App ↗</a>
      </div>
    </div>
  </header>

  <main>{body_html}</main>

  <footer class="footer">
    <div class="container">
      <div class="footer-grid">
        <div>
          <a href="{p}index.html" class="brand" style="margin-bottom:0.75rem;">
            <img src="{p}assets/img/prepguide-logo.png" alt="PrepGuide Lite" style="height:42px;" />
            <span class="lite-badge">LITE</span>
          </a>
          <p class="muted" style="font-size:0.84rem; margin:0 0 0.75rem;">
            100% Free Public Question Bank, Study Notes &amp; Mock Test Archive powering
            <a href="{SITE_URL}" style="color:#0284c7;font-weight:600;">prepguide.launchyourconcept.com</a>.
          </p>
        </div>
        <div>
          <h3>Archive Hubs</h3>
          <ul>
            <li><a href="{p}index.html">Home Overview</a></li>
            <li><a href="{p}classes/index.html">All Classes 1–12 &amp; Exams</a></li>
            <li><a href="{p}notes/index.html">Notes &amp; Formula Sheets</a></li>
            <li><a href="{p}search/index.html">Search Question Bank</a></li>
          </ul>
        </div>
        <div>
          <h3>Interactive App</h3>
          <ul>
            <li><a href="{SITE_URL}/tests" target="_blank" rel="noopener">All Practice &amp; Mock Tests ↗</a></li>
            <li><a href="{SITE_URL}/pyqs" target="_blank" rel="noopener">Previous Year Papers (PYQs) ↗</a></li>
            <li><a href="{SITE_URL}/materials" target="_blank" rel="noopener">Notes, Formulas &amp; Books ↗</a></li>
            <li><a href="{SITE_URL}/connect-ai" target="_blank" rel="noopener">Connect AI App (MCP) ↗</a></li>
            <li><a href="{SITE_URL}/leaderboard" target="_blank" rel="noopener">Live Leaderboards ↗</a></li>
          </ul>
        </div>
        <div>
          <h3>Ecosystem</h3>
          <ul>
            <li><a href="{SITE_URL}/guide-my-prep" target="_blank" rel="noopener">Guide My Prep (Behala, Kolkata) ↗</a></li>
            <li><a href="{SITE_URL}/launch-your-concept" target="_blank" rel="noopener">Launch Your Concept ↗</a></li>
            <li><a href="{SITE_URL}/docs" target="_blank" rel="noopener">Documentation ↗</a></li>
            <li><a href="{CDN_BASE}/test.json" target="_blank" rel="noopener">CDN Health Check ↗</a></li>
          </ul>
        </div>
      </div>

      <div class="partners-bar">
        <a href="https://guidemyprep.com" target="_blank" rel="noopener" class="partner-pill" title="Guide My Prep — Cl 8–10 All Boards & Cl 11–12 Chemistry (Behala, Kolkata)">
          <img src="{p}assets/img/guide-my-prep-logo.png" alt="Guide My Prep" />
          <span style="font-size:0.75rem;font-weight:700;">Cl 8–10 + Cl 11–12 Chem · Behala, Kolkata</span>
        </a>
        <a href="https://www.launchyourconcept.com" target="_blank" rel="noopener" class="partner-pill" title="Engineered & Maintained by Launch Your Concept">
          <img src="{p}assets/img/launch-your-concept-logo.png" alt="Launch Your Concept" />
          <span style="font-size:0.75rem;font-weight:700;">Engineered by Launch Your Concept</span>
        </a>
      </div>
      <p class="muted" style="text-align:center;font-size:0.78rem;padding:0 0 1.75rem;margin:0;">
        © {datetime.now(timezone.utc).year} PrepGuide Lite · Open Static Archive on GitHub Pages · Canonical Platform:
        <a href="{SITE_URL}" style="text-decoration:underline;">prepguide.launchyourconcept.com</a>
      </p>
    </div>
  </footer>
  {FOOTER_INTERACTIVE_JS}
</body>
</html>
"""


def write_page(out_dir: str, rel_file: str, content: str):
    full = os.path.join(out_dir, rel_file)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(content)


def render_material_body(item, data, depth):
    p = rel_prefix(depth)
    is_school, cnum, board, app_hub_path, hub_label = parse_school_meta(
        item["classSlug"], item["board"], item["classNumber"]
    )
    fslug = item["fileSlug"]
    app_mat_url = f"{SITE_URL}/material/{quote(fslug)}"
    cdn_url = f"{CDN_BASE}/{item['relPath']}"
    hub_local = f"{p}{'class' if is_school else 'exam'}/{quote(item['folderSlug'])}/index.html"

    sections = data.get("chapterSections") or []
    section_pills = ""
    sections_html = ""
    if sections:
        pills = []
        blocks = []
        for idx, sec in enumerate(sections, 1):
            sid = f"sec-{idx}"
            stitle = sec.get("topic") or sec.get("title") or f"Section {idx}"
            skind = str(sec.get("kind") or "note").upper()
            pills.append(f'<a href="#{sid}" class="badge badge-blue">{e(skind)}: {e(stitle)}</a>')
            sec_body = sanitize_fragment(sec.get("html") or "")
            sec_latex = sec.get("latex") or ""
            sec_vars = sec.get("variables") or []
            sec_links = sec.get("links") or []
            vars_html = ""
            if sec_vars:
                rows = "".join(
                    f"<tr><td><strong>${e(v.get('symbol'))}$</strong></td><td>{e(v.get('meaning'))}</td><td>{e(v.get('unit'))}</td></tr>"
                    for v in sec_vars
                )
                vars_html = f"<table><thead><tr><th>Symbol</th><th>Meaning</th><th>Unit</th></tr></thead><tbody>{rows}</tbody></table>"
            links_html = ""
            if sec_links:
                li = "".join(
                    f'<li><a href="{e(lk.get("url"))}" target="_blank" rel="noopener noreferrer" style="color:#0284c7;text-decoration:underline;">{e(lk.get("title") or lk.get("url"))} ↗</a></li>'
                    for lk in sec_links if lk.get("url")
                )
                links_html = f"<h3>Reference Links</h3><ul>{li}</ul>"
            latex_html = f'<div class="formula-box">$$ {e(sec_latex)} $$</div>' if sec_latex else ""
            blocks.append(
                f'<section id="{sid}" class="card prose" style="margin-bottom:1.25rem;">'
                f'<div class="badges"><span class="badge badge-violet">{e(skind)}</span></div>'
                f'<h2 style="margin-top:0;">{e(sec.get("title") or stitle)}</h2>'
                f'{latex_html}{sec_body}{vars_html}{links_html}</section>'
            )
        section_pills = f'<div class="badges" style="margin:1rem 0;">{"".join(pills)}</div>'
        sections_html = "".join(blocks)
    else:
        body_frag = sanitize_fragment(data.get("content") or "")
        latex = data.get("latex") or ""
        variables = data.get("variables") or []
        links = data.get("links") or []
        latex_html = f'<div class="formula-box">$$ {e(latex)} $$</div>' if latex else ""
        vars_html = ""
        if variables:
            rows = "".join(
                f"<tr><td><strong>${e(v.get('symbol'))}$</strong></td><td>{e(v.get('meaning'))}</td><td>{e(v.get('unit'))}</td></tr>"
                for v in variables
            )
            vars_html = f"<h3>Variables &amp; Units</h3><table><thead><tr><th>Symbol</th><th>Meaning</th><th>Unit</th></tr></thead><tbody>{rows}</tbody></table>"
        links_html = ""
        if links:
            li = "".join(
                f'<li><a href="{e(lk.get("url"))}" target="_blank" rel="noopener noreferrer" style="color:#0284c7;text-decoration:underline;">{e(lk.get("title") or lk.get("url"))} ↗</a></li>'
                for lk in links if lk.get("url")
            )
            links_html = f"<h3>Curated Study References</h3><ul>{li}</ul>"
        sections_html = f'<article class="card prose">{latex_html}{body_frag}{vars_html}{links_html}</article>'

    return f"""
    <section class="hero" style="padding:2.2rem 0;">
      <div class="narrow">
        <div class="breadcrumbs">
          <a href="{p}index.html">Home</a> <span>/</span>
          <a href="{hub_local}">{e(hub_label)}</a> <span>/</span>
          <span>{e(item['title'])}</span>
        </div>
        <div class="badges">
          <span class="badge badge-green">{e(item['type'].upper())}</span>
          {f'<span class="badge">{e(board)}</span>' if board else ''}
          {f'<span class="badge badge-amber">{e(item["chapter"])}</span>' if item.get("chapter") else ''}
          <span class="badge badge-blue">PrepGuide Official</span>
        </div>
        <h1 style="font-size:clamp(1.5rem,3vw,2.2rem);margin-top:0.35rem;">{e(item['title'])}</h1>
        {f'<p class="subtitle">{e(item["description"])}</p>' if item.get("description") else ''}
        <div style="display:flex;flex-wrap:wrap;gap:0.6rem;">
          <a href="{app_mat_url}" class="btn btn-primary" target="_blank" rel="noopener">Open Interactive Study View on PrepGuide Lite ↗</a>
          <a href="{SITE_URL}{app_hub_path}" class="btn" target="_blank" rel="noopener">Browse {e(hub_label)} Hub ↗</a>
          <a href="{cdn_url}" class="btn" target="_blank" rel="noopener">Raw JSON</a>
        </div>
        {section_pills}
      </div>
    </section>
    <section class="section">
      <div class="narrow">
        {sections_html}
      </div>
    </section>
    """


def render_test_body(item, data, related_tests, depth):
    p = rel_prefix(depth)
    is_school, cnum, board, app_hub_path, hub_label = parse_school_meta(
        item["classSlug"], item["board"], item["classNumber"]
    )
    fslug = item["fileSlug"]
    app_mat_url = f"{SITE_URL}/material/{quote(fslug)}"
    app_take_url = f"{SITE_URL}/take/{quote(fslug)}"
    app_clone_url = f"{SITE_URL}/create-test?clone={quote(fslug)}"
    cdn_url = f"{CDN_BASE}/{item['relPath']}"
    hub_local = f"{p}{'class' if is_school else 'exam'}/{quote(item['folderSlug'])}/index.html"

    questions = data.get("questions") or []
    topics = list(dict.fromkeys([str(q.get("subject") or "").strip() for q in questions if q.get("subject")]))
    topic_chips = "".join(f'<span class="badge badge-violet">{e(tp)}</span>' for tp in topics[:12])

    q_cards = []
    for idx, q in enumerate(questions, 1):
        opts = q.get("options") or []
        opts_li = []
        corr_letters = []
        for o in opts:
            let = o.get("letter") or ""
            txt = o.get("text") or ""
            is_c = bool(o.get("isCorrect"))
            if is_c:
                corr_letters.append(f"{let}. {txt}")
            cls = "opt is-correct" if is_c else "opt"
            opts_li.append(f'<li class="{cls}"><span class="opt-letter">{e(let)}.</span><span>{e(txt)}</span></li>')
        exp = q.get("explanation") or ""
        ans_line = ", ".join(corr_letters) or str(q.get("answer") or "")
        q_cards.append(f"""
        <article class="card q-card">
          <p class="q-stem">Q{q.get('order') or idx}. {e(q.get('question'))}</p>
          {f'<ul class="opts">{"".join(opts_li)}</ul>' if opts_li else ''}
          <div style="margin-top:0.75rem;">
            <button type="button" class="btn btn-sm ans-btn" onclick="toggleAnswer(this)">Show Answer &amp; Explanation</button>
          </div>
          <div class="q-exp">
            {f'<div><strong>Answer:</strong> {e(ans_line)}</div>' if ans_line else ''}
            {f'<div style="margin-top:0.3rem;"><strong>Explanation:</strong> {e(exp)}</div>' if exp else ''}
          </div>
        </article>
        """)

    rel_cards = ""
    if related_tests:
        rc = "".join(
            f'<a href="{p}test/{quote(rt["fileSlug"])}/index.html" class="card card-hover">'
            f'<div class="badges"><span class="badge badge-blue">{rt["totalQuestions"]}Q</span>'
            f'<span class="badge">{rt["duration"]}m</span></div>'
            f'<div style="font-weight:700;font-size:0.92rem;">{e(rt["title"])}</div>'
            f'</a>'
            for rt in related_tests[:6]
        )
        rel_cards = f'<section class="section" style="padding-top:1rem;"><div class="narrow"><h2>More Practice Tests in {e(hub_label)}</h2><div class="grid grid-3" style="margin-top:0.85rem;">{rc}</div></div></section>'

    return f"""
    <section class="hero" style="padding:2.2rem 0;">
      <div class="narrow">
        <div class="breadcrumbs">
          <a href="{p}index.html">Home</a> <span>/</span>
          <a href="{hub_local}">{e(hub_label)}</a> <span>/</span>
          <span>{e(item['title'])}</span>
        </div>
        <div class="badges">
          <span class="badge badge-blue">{e(item['testType'].replace('-', ' ').title())}</span>
          {f'<span class="badge">{e(board)}</span>' if board else ''}
          <span class="badge badge-green">100% Free · Official</span>
        </div>
        <h1 style="font-size:clamp(1.5rem,3vw,2.25rem);margin-top:0.35rem;">{e(item['title'])}</h1>
        {f'<p class="subtitle">{e(item["description"])}</p>' if item.get("description") else ''}
        <div class="stats-row">
          <div class="stat-chip"><div class="val" style="color:#2563eb;">{len(questions)}</div><div class="lbl">Questions</div></div>
          <div class="stat-chip"><div class="val" style="color:#d97706;">{item['duration']}m</div><div class="lbl">Duration</div></div>
          <div class="stat-chip"><div class="val" style="color:#059669;">{item['totalMarks'] or len(questions)}</div><div class="lbl">Total Marks</div></div>
        </div>
        <div style="display:flex;flex-wrap:wrap;gap:0.6rem;">
          <a href="{app_take_url}" class="btn btn-primary" target="_blank" rel="noopener">Start Timed Mock Test on PrepGuide Lite ↗</a>
          <a href="{app_mat_url}" class="btn" target="_blank" rel="noopener">Open in Main App ↗</a>
          <a href="{app_clone_url}" class="btn" target="_blank" rel="noopener">Clone &amp; Customize ↗</a>
          <a href="{cdn_url}" class="btn" target="_blank" rel="noopener">Raw JSON</a>
        </div>
        {f'<div class="badges" style="margin-top:1rem;">{topic_chips}</div>' if topic_chips else ''}
      </div>
    </section>

    <section class="section">
      <div class="narrow">
        <div class="section-head">
          <div>
            <h2>Questions &amp; Answer Key ({len(questions)} Questions)</h2>
            <p>Click any question&rsquo;s button to verify your answer, or attempt the timed exam on PrepGuide Lite.</p>
          </div>
          <button type="button" class="btn btn-sm" data-open="0" onclick="toggleAllAnswers(this)">Reveal All Answers</button>
        </div>
        {"".join(q_cards)}
      </div>
    </section>
    {rel_cards}
    """


def build_site(out_dir: str, pages_base: str = PAGES_BASE):
    global PAGES_BASE
    PAGES_BASE = pages_base.rstrip("/")
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir, exist_ok=True)

    # Write static CSS, .nojekyll, and copy brand logos
    write_page(out_dir, "assets/styles.css", CSS_TEXT.strip() + "\n")
    write_page(out_dir, ".nojekyll", "")

    img_dest = os.path.join(out_dir, "assets", "img")
    os.makedirs(img_dest, exist_ok=True)
    for fname in ("prepguide-logo.png", "prepguide-icon.png", "guide-my-prep-logo.png", "launch-your-concept-logo.png"):
        src = os.path.join(ROOT, "assets", fname)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(img_dest, fname))

    items, _, _, _ = ucv.load_deduped_inventory()
    tests = [i for i in items if i["folder"] == "tests"]
    materials = [i for i in items if i["folder"] != "tests"]
    total_q = sum(i["totalQuestions"] for i in tests)

    by_folder = collections.defaultdict(list)
    for it in items:
        by_folder[it["folderSlug"]].append(it)

    sitemap_urls = [
        f"{PAGES_BASE}/",
        f"{PAGES_BASE}/classes/",
        f"{PAGES_BASE}/notes/",
        f"{PAGES_BASE}/search/",
    ]
    search_records = []

    # ── 1. Generate individual Test & Material HTML pages ──────────────────────
    for it in items:
        with open(it["absPath"], "r", encoding="utf-8") as f:
            data = json.load(f)

        is_school, cnum, board, app_hub_path, hub_label = parse_school_meta(
            it["classSlug"], it["board"], it["classNumber"]
        )
        fslug = it["fileSlug"]
        canonical = f"{SITE_URL}/material/{quote(fslug)}"
        og_img = resolve_og_image(it["classSlug"], it["board"], it["classNumber"])

        if it["folder"] == "tests":
            rel_list = [x for x in by_folder[it["folderSlug"]] if x["folder"] == "tests" and x["id"] != it["id"]]
            qs = data.get("questions") or []
            faq_entities = []
            for q in qs[:10]:
                corr = ", ".join(f"{o.get('letter')}. {o.get('text')}" for o in (q.get("options") or []) if o.get("isCorrect"))
                ans_txt = f"Answer: {corr}. {q.get('explanation') or ''}".strip()
                if q.get("question") and ans_txt:
                    faq_entities.append({
                        "@type": "Question",
                        "name": q["question"],
                        "acceptedAnswer": {"@type": "Answer", "text": ans_txt},
                    })
            ld = [
                {
                    "@context": "https://schema.org",
                    "@type": "Quiz",
                    "name": it["title"],
                    "description": it["description"] or f"{it['title']} ({len(qs)} questions)",
                    "numberOfQuestions": len(qs),
                    "isAccessibleForFree": True,
                    "url": canonical,
                    "provider": {"@type": "EducationalOrganization", "name": "PrepGuide Lite", "url": SITE_URL},
                },
                {
                    "@context": "https://schema.org",
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {"@type": "ListItem", "position": 1, "name": "Home", "item": SITE_URL},
                        {"@type": "ListItem", "position": 2, "name": hub_label, "item": f"{SITE_URL}{app_hub_path}"},
                        {"@type": "ListItem", "position": 3, "name": it["title"], "item": canonical},
                    ],
                },
            ]
            if faq_entities:
                ld.append({"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": faq_entities})

            page_html = render_shell(
                title=it["title"],
                description=it["description"] or f"{it['title']} — {len(qs)} MCQ/MSQ questions, {it['duration']} mins with explanations on PrepGuide Lite.",
                canonical_url=canonical,
                og_image=og_img,
                depth=2,
                active_nav="classes",
                keywords=[hub_label, it["subject"], it["chapter"], it["topic"], "mock test", "MCQ"],
                json_ld=ld,
                body_html=render_test_body(it, data, rel_list, depth=2),
            )
            write_page(out_dir, f"test/{fslug}/index.html", page_html)
            sitemap_urls.append(f"{PAGES_BASE}/test/{quote(fslug)}/")
            search_records.append({
                "t": it["title"], "k": "test", "c": hub_label, "b": board,
                "q": len(qs), "d": it["duration"], "u": f"test/{quote(fslug)}/index.html",
                "m": f"{SITE_URL}/material/{quote(fslug)}",
            })
        else:
            ld = [
                {
                    "@context": "https://schema.org",
                    "@type": "LearningResource",
                    "name": it["title"],
                    "description": it["description"] or f"{it['title']} study material on PrepGuide Lite.",
                    "learningResourceType": it["type"].title(),
                    "isAccessibleForFree": True,
                    "url": canonical,
                    "provider": {"@type": "EducationalOrganization", "name": "PrepGuide Lite", "url": SITE_URL},
                },
                {
                    "@context": "https://schema.org",
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {"@type": "ListItem", "position": 1, "name": "Home", "item": SITE_URL},
                        {"@type": "ListItem", "position": 2, "name": hub_label, "item": f"{SITE_URL}{app_hub_path}"},
                        {"@type": "ListItem", "position": 3, "name": it["title"], "item": canonical},
                    ],
                },
            ]
            page_html = render_shell(
                title=it["title"],
                description=it["description"] or f"{it['title']} — {it['type']} for {hub_label} on PrepGuide Lite.",
                canonical_url=canonical,
                og_image=og_img,
                depth=2,
                active_nav="notes",
                keywords=[hub_label, it["subject"], it["chapter"], it["topic"], it["type"]],
                json_ld=ld,
                body_html=render_material_body(it, data, depth=2),
            )
            write_page(out_dir, f"material/{fslug}/index.html", page_html)
            sitemap_urls.append(f"{PAGES_BASE}/material/{quote(fslug)}/")
            search_records.append({
                "t": it["title"], "k": it["type"], "c": hub_label, "b": board,
                "q": 0, "d": 0, "u": f"material/{quote(fslug)}/index.html",
                "m": f"{SITE_URL}/material/{quote(fslug)}",
            })

    # Write lightweight client search index
    write_page(out_dir, "assets/site-index.json", json.dumps(search_records, ensure_ascii=False))

    # ── 2. Generate Exam & Class Hub Pages ────────────────────────────────────
    school_hubs = []
    exam_hubs = []

    for fslug, group in sorted(by_folder.items()):
        sample = group[0]
        is_school, cnum, board, app_hub_path, hub_label = parse_school_meta(
            sample["classSlug"], sample["board"], sample["classNumber"]
        )
        prefix_dir = "class" if is_school else "exam"
        t_items = sorted([x for x in group if x["folder"] == "tests"], key=lambda x: x["title"])
        m_items = sorted([x for x in group if x["folder"] != "tests"], key=lambda x: x["title"])
        q_sum = sum(x["totalQuestions"] for x in t_items)

        hub_meta = {
            "folderSlug": fslug, "label": hub_label, "isSchool": is_school,
            "classNum": cnum, "board": board, "tests": len(t_items),
            "materials": len(m_items), "questions": q_sum,
            "localUrl": f"{prefix_dir}/{quote(fslug)}/index.html",
            "appUrl": f"{SITE_URL}{app_hub_path}",
        }
        (school_hubs if is_school else exam_hubs).append(hub_meta)

        cards_html = []
        for t in t_items:
            cards_html.append(
                f'<a href="../../test/{quote(t["fileSlug"])}/index.html" class="card card-hover" data-kind="test">'
                f'<div class="badges"><span class="badge badge-blue">TEST</span><span class="badge">{t["totalQuestions"]}Q · {t["duration"]}m</span></div>'
                f'<div style="font-weight:700;font-size:0.95rem;margin-bottom:0.35rem;">{e(t["title"])}</div>'
                f'<p class="muted" style="font-size:0.8rem;margin:0;">{e(t["description"][:110])}</p>'
                f'</a>'
            )
        for m in m_items:
            ch_badge = f'<span class="badge">{e(m["chapter"])}</span>' if m.get("chapter") else ""
            cards_html.append(
                f'<a href="../../material/{quote(m["fileSlug"])}/index.html" class="card card-hover" data-kind="{e(m["type"])}">'
                f'<div class="badges"><span class="badge badge-green">{e(m["type"].upper())}</span>'
                f'{ch_badge}</div>'
                f'<div style="font-weight:700;font-size:0.95rem;margin-bottom:0.35rem;">{e(m["title"])}</div>'
                f'<p class="muted" style="font-size:0.8rem;margin:0;">{e(m["description"][:110])}</p>'
                f'</a>'
            )

        gmp_banner = ""
        if is_school and 8 <= cnum <= 10 and board in ("ICSE", "CBSE", "West Bengal"):
            gmp_banner = (
                f'<div class="card" style="margin-bottom:1.5rem;border-color:rgba(14,165,233,0.4);background:linear-gradient(135deg,rgba(14,165,233,0.08),rgba(245,158,11,0.08));">'
                f'<strong>Guide My Prep — Offline + Digital Coaching (Behala, Kolkata)</strong>'
                f'<p class="muted" style="margin:0.35rem 0 0.7rem;font-size:0.86rem;">Classes 8–10 ({e(board)}) PCMB &amp; Computer/AI in 25-student smart AC classrooms (20% Off Whole Combo + Free Printed Notes) — 4/5 Dr. A. K. Paul Rd, near National Gems School, Chowrasta.</p>'
                f'<div style="display:flex;flex-wrap:wrap;gap:0.5rem;">'
                f'<a href="{SITE_URL}/guide-my-prep" class="btn btn-sm" target="_blank" rel="noopener">Explore Guide My Prep ↗</a>'
                f'<a href="https://guidemyprep.com/courses" class="btn btn-sm" target="_blank" rel="noopener">Timetables &amp; Fees ↗</a>'
                f'<a href="https://guidemyprep.com/calculators" class="btn btn-sm" target="_blank" rel="noopener">STEM Calculators ↗</a>'
                f'<a href="https://guidemyprep.com/learn/formulas" class="btn btn-sm" target="_blank" rel="noopener">550+ Formulas ↗</a>'
                f'</div></div>'
            )
        elif is_school and cnum in (11, 12) and board in ("ISC", "CBSE", "West Bengal"):
            gmp_banner = (
                f'<div class="card" style="margin-bottom:1.5rem;border-color:rgba(14,165,233,0.4);background:linear-gradient(135deg,rgba(14,165,233,0.08),rgba(245,158,11,0.08));">'
                f'<strong>Guide My Prep — Classes 11 &amp; 12 ONLY Chemistry (The Legendary Sarat Bhandary Sir)</strong>'
                f'<p class="muted" style="margin:0.35rem 0 0.7rem;font-size:0.86rem;">Dedicated {e(board)} Senior Secondary Physical, Organic &amp; Inorganic Chemistry (Thu Eve &amp; Sat AM · ₹1,000/mo fixed) + Computer &amp; AI batches in Behala, Kolkata.</p>'
                f'<div style="display:flex;flex-wrap:wrap;gap:0.5rem;">'
                f'<a href="https://guidemyprep.com/courses/senior-chemistry" class="btn btn-sm" target="_blank" rel="noopener">Senior Chemistry Batches ↗</a>'
                f'<a href="https://guidemyprep.com/sarat-sir" class="btn btn-sm" target="_blank" rel="noopener">Sarat Bhandary Sir Hub ↗</a>'
                f'<a href="https://guidemyprep.com/learn/formulas" class="btn btn-sm" target="_blank" rel="noopener">550+ Formulas ↗</a>'
                f'</div></div>'
            )

        note_tab_cnt = sum(1 for m in m_items if m["type"] == "note")
        form_tab_cnt = sum(1 for m in m_items if m["type"] == "formula")
        note_tab_btn = f'<button type="button" class="tab-btn" onclick="filterTab(\'note\',this)">Notes ({note_tab_cnt})</button>' if m_items else ""
        form_tab_btn = f'<button type="button" class="tab-btn" onclick="filterTab(\'formula\',this)">Formulas ({form_tab_cnt})</button>' if form_tab_cnt else ""

        hub_body = f"""
        <section class="hero" style="padding:2.2rem 0;">
          <div class="container">
            <div class="breadcrumbs">
              <a href="../../index.html">Home</a> <span>/</span>
              <a href="../../classes/index.html">Classes &amp; Exams</a> <span>/</span>
              <span>{e(hub_label)}</span>
            </div>
            <div class="badges">
              <span class="badge badge-blue">{'School Curriculum' if is_school else 'Competitive Exam'}</span>
              <span class="badge badge-green">{len(t_items)} Tests · {q_sum:,} Questions</span>
              {f'<span class="badge badge-amber">{len(m_items)} Notes &amp; Formulas</span>' if m_items else ''}
            </div>
            <h1>{e(hub_label)} — Mock Tests, Notes &amp; Question Bank</h1>
            <p class="subtitle">Browse all {len(t_items)} free mock tests and {len(m_items)} study materials for {e(hub_label)}. Launch timed practice directly on PrepGuide Lite.</p>
            <div style="display:flex;flex-wrap:wrap;gap:0.6rem;">
              <a href="{SITE_URL}{app_hub_path}" class="btn btn-primary" target="_blank" rel="noopener">Open {e(hub_label)} on PrepGuide Lite ↗</a>
              <a href="{SITE_URL}/search?q={quote(hub_label)}" class="btn" target="_blank" rel="noopener">Search Questions ↗</a>
            </div>
          </div>
        </section>
        <section class="section">
          <div class="container">
            {gmp_banner}
            <div class="tabs">
              <button type="button" class="tab-btn active" onclick="filterTab('all',this)">All ({len(group)})</button>
              <button type="button" class="tab-btn" onclick="filterTab('test',this)">Tests ({len(t_items)})</button>
              {note_tab_btn}
              {form_tab_btn}
            </div>
            <div class="grid grid-3">{"".join(cards_html)}</div>
          </div>
        </section>
        """
        hub_canonical = f"{SITE_URL}{app_hub_path}"
        hub_og = resolve_og_image(sample["classSlug"], sample["board"], sample["classNumber"])
        write_page(
            out_dir,
            f"{prefix_dir}/{fslug}/index.html",
            render_shell(
                title=f"{hub_label} — Mock Tests, Notes & Formulas",
                description=f"Free {hub_label} mock tests ({len(t_items)}), {q_sum:,} MCQ/MSQ questions, and study notes on PrepGuide Lite.",
                canonical_url=hub_canonical,
                og_image=hub_og,
                depth=2,
                active_nav="classes",
                keywords=[hub_label, f"{hub_label} mock test", f"{hub_label} notes"],
                json_ld=[{
                    "@context": "https://schema.org",
                    "@type": "Course",
                    "name": hub_label,
                    "description": f"{len(t_items)} free mock tests and {len(m_items)} study materials for {hub_label}",
                    "isAccessibleForFree": True,
                    "url": hub_canonical,
                    "provider": {"@type": "EducationalOrganization", "name": "PrepGuide Lite", "url": SITE_URL},
                }],
                body_html=hub_body,
            ),
        )
        sitemap_urls.append(f"{PAGES_BASE}/{prefix_dir}/{quote(fslug)}/")

    # ── 3. Classes & Exams Directory (/classes/) ──────────────────────────────
    def mat_badge(cnt):
        return f'<span class="badge badge-green">{cnt} Notes</span>' if cnt else ''

    school_cards = "".join(
        f'<a href="../{h["localUrl"]}" class="card card-hover">'
        f'<div style="display:flex;align-items:center;gap:0.75rem;margin-bottom:0.6rem;">'
        f'<div class="class-num" style="background:{CLASS_COLORS.get(h["classNum"], CLASS_COLORS[10])};">{h["classNum"] or "S"}</div>'
        f'<div><div style="font-weight:800;font-size:0.95rem;">{e(h["label"])}</div>'
        f'<div class="muted" style="font-size:0.75rem;">{e(h["board"])}</div></div></div>'
        f'<div class="badges"><span class="badge badge-blue">{h["tests"]} Tests</span><span class="badge">{h["questions"]:,} Qs</span>'
        f'{mat_badge(h["materials"])}</div></a>'
        for h in sorted(school_hubs, key=lambda x: (x["board"], x["classNum"]))
    )
    exam_cards = "".join(
        f'<a href="../{h["localUrl"]}" class="card card-hover">'
        f'<div style="font-weight:800;font-size:1rem;margin-bottom:0.45rem;">{e(h["label"])}</div>'
        f'<div class="badges"><span class="badge badge-blue">{h["tests"]} Tests</span><span class="badge">{h["questions"]:,} Qs</span>'
        f'{mat_badge(h["materials"])}</div></a>'
        for h in sorted(exam_hubs, key=lambda x: x["label"])
    )
    classes_body = f"""
    <section class="hero" style="padding:2.2rem 0;">
      <div class="container">
        <span class="pill">Complete Curriculum Directory</span>
        <h1>School Classes (1–12) &amp; Competitive Exams</h1>
        <p class="subtitle">Browse {len(school_hubs)} school class hubs across 7 boards and {len(exam_hubs)} competitive exams — all 100% free.</p>
        <a href="{SITE_URL}/classes" class="btn btn-primary" target="_blank" rel="noopener">Open Interactive Classes Explorer ↗</a>
      </div>
    </section>
    <section class="section">
      <div class="container">
        <div class="section-head"><div><h2>Competitive Exams ({len(exam_hubs)})</h2><p>NORCET, NEET, JEE, UPSC, SSC, Banking, CAT, GATE, CLAT, NDA, CUET &amp; Olympiads</p></div></div>
        <div class="grid grid-4" style="margin-bottom:2.75rem;">{exam_cards}</div>
        <div class="section-head"><div><h2>School Classes 1–12 ({len(school_hubs)})</h2><p>CBSE, ICSE, ISC, West Bengal (WBBSE), Maharashtra, UP Board &amp; Rajasthan</p></div></div>
        <div class="grid grid-4">{school_cards}</div>
      </div>
    </section>
    """
    write_page(
        out_dir, "classes/index.html",
        render_shell(
            title="Classes 1–12 & Competitive Exams Directory",
            description=f"Browse {len(tests):,} free mock tests and {total_q:,}+ questions across {len(school_hubs)} school classes and {len(exam_hubs)} competitive exams.",
            canonical_url=f"{SITE_URL}/classes",
            og_image=resolve_og_image(route="classes"),
            depth=1, active_nav="classes", body_html=classes_body,
        ),
    )

    # ── 4. Notes & Formulas Directory (/notes/) ───────────────────────────────
    mat_cards = "".join(
        f'<a href="../material/{quote(m["fileSlug"])}/index.html" class="card card-hover" data-kind="{e(m["type"])}">'
        f'<div class="badges"><span class="badge badge-green">{e(m["type"].upper())}</span>'
        f'<span class="badge">{e(m["classSlug"])}</span></div>'
        f'<div style="font-weight:700;font-size:0.95rem;margin-bottom:0.35rem;">{e(m["title"])}</div>'
        f'<p class="muted" style="font-size:0.8rem;margin:0;">{e(m["description"][:120])}</p></a>'
        for m in sorted(materials, key=lambda x: x["title"])
    )
    notes_body = f"""
    <section class="hero" style="padding:2.2rem 0;">
      <div class="container">
        <span class="pill">Digital Notes &amp; Formula Repository</span>
        <h1>Study Notes, Chapter Packs &amp; LaTeX Formula Sheets ({len(materials)})</h1>
        <p class="subtitle">Revision notes, worked examples, formula quick-references, and study guides — readable directly here or editable inside PrepGuide Lite.</p>
        <a href="{SITE_URL}/create-note" class="btn btn-primary" target="_blank" rel="noopener">Create Free Notes on PrepGuide Lite ↗</a>
      </div>
    </section>
    <section class="section">
      <div class="container">
        <div class="tabs">
          <button type="button" class="tab-btn active" onclick="filterTab('all',this)">All ({len(materials)})</button>
          <button type="button" class="tab-btn" onclick="filterTab('note',this)">Notes ({sum(1 for m in materials if m["type"]=="note")})</button>
          <button type="button" class="tab-btn" onclick="filterTab('formula',this)">Formulas ({sum(1 for m in materials if m["type"]=="formula")})</button>
          <button type="button" class="tab-btn" onclick="filterTab('link',this)">Study Guides ({sum(1 for m in materials if m["type"]=="link")})</button>
        </div>
        <div class="grid grid-3">{mat_cards}</div>
      </div>
    </section>
    """
    write_page(
        out_dir, "notes/index.html",
        render_shell(
            title="Study Notes, Chapter Packs & LaTeX Formula Sheets",
            description=f"Read {len(materials)} free chapter notes, LaTeX formula sheets, and study guides on PrepGuide Lite.",
            canonical_url=f"{SITE_URL}/community",
            og_image=resolve_og_image(),
            depth=1, active_nav="notes", body_html=notes_body,
        ),
    )

    # ── 5. Static Search Page (/search/) ──────────────────────────────────────
    search_js = """
    <script>
    var IDX = [];
    fetch('../assets/site-index.json').then(function(r){ return r.json(); }).then(function(d){
      IDX = d || [];
      var params = new URLSearchParams(window.location.search);
      if(params.get('q')) document.getElementById('qInput').value = params.get('q');
      runStaticSearch();
    });
    function esc(s){ return String(s||'').replace(/[&<>"]/g, function(c){ return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'})[c]; }); }
    function runStaticSearch(){
      var q = (document.getElementById('qInput').value || '').trim().toLowerCase();
      document.getElementById('deepSearchLink').href = '__SITE_URL__/search' + (q ? '?q=' + encodeURIComponent(q) : '');
      var hits = !q ? IDX.slice(0, 36) : IDX.filter(function(x){
        return (x.t + ' ' + x.c + ' ' + x.b + ' ' + x.k).toLowerCase().indexOf(q) !== -1;
      }).slice(0, 60);
      document.getElementById('sCount').textContent = (q ? 'Found ' + hits.length + ' matching items (showing up to 60)' : 'Showing latest ' + hits.length + ' of ' + IDX.length + ' archived items');
      document.getElementById('sResults').innerHTML = hits.map(function(x){
        return '<a href="../' + x.u + '" class="card card-hover">' +
          '<div class="badges"><span class="badge badge-blue">' + esc(x.k.toUpperCase()) + '</span>' +
          '<span class="badge">' + esc(x.c) + '</span>' +
          (x.q ? '<span class="badge badge-green">' + x.q + 'Q</span>' : '') + '</div>' +
          '<div style="font-weight:700;font-size:0.94rem;">' + esc(x.t) + '</div></a>';
      }).join('');
    }
    </script>
    """.replace("__SITE_URL__", SITE_URL)

    search_body = f"""
    <section class="hero" style="padding:2.2rem 0;">
      <div class="container">
        <span class="pill">Instant Archive Search</span>
        <h1>Search {len(tests):,} Tests &amp; {len(materials)} Study Materials</h1>
        <p class="subtitle">Filter instantly across all classes, boards, competitive exams, notes, and formula sheets — or search inside {total_q:,}+ individual questions on the main app.</p>
        <div class="search-box">
          <input id="qInput" type="search" placeholder="Search e.g. NORCET, Quadratic Equations, CBSE Class 10, Electrostatics..." oninput="runStaticSearch()" />
          <a id="deepSearchLink" href="{SITE_URL}/search" class="btn btn-primary btn-sm" target="_blank" rel="noopener">Full Question Search ↗</a>
        </div>
      </div>
    </section>
    <section class="section">
      <div class="container">
        <p id="sCount" class="muted" style="font-size:0.86rem;margin-bottom:1rem;">Loading archive index...</p>
        <div id="sResults" class="grid grid-3"></div>
      </div>
    </section>
    {search_js}
    """
    write_page(
        out_dir, "search/index.html",
        render_shell(
            title="Search Open Question Bank & Study Archive",
            description=f"Search {len(tests):,} free mock tests, notes, and formula sheets across 81 classes and competitive exams on PrepGuide Lite.",
            canonical_url=f"{SITE_URL}/search",
            og_image=resolve_og_image(route="search"),
            depth=1, active_nav="search", body_html=search_body,
        ),
    )

    # ── 6. Home Page (/index.html) ────────────────────────────────────────────
    top_exams_order = ["norcet", "neet-ug", "jee-mains", "jee-advanced", "upsc-cse", "ssc-cgl", "cat", "gate", "ibps-po", "clat", "cuet-ug", "nda"]
    exam_map = {h["folderSlug"]: h for h in exam_hubs}
    featured_exams = [exam_map[s] for s in top_exams_order if s in exam_map]
    featured_exam_html = "".join(
        f'<a href="./{h["localUrl"]}" class="card card-hover">'
        f'<div class="badges"><span class="badge badge-violet">Exam</span><span class="badge badge-blue">{h["tests"]} Tests</span></div>'
        f'<div style="font-weight:800;font-size:1.05rem;">{e(h["label"])}</div>'
        f'<div class="muted" style="font-size:0.78rem;margin-top:0.25rem;">{h["questions"]:,} MCQ/MSQ Questions</div></a>'
        for h in featured_exams
    )

    # Quick class 1-12 CBSE pills linking straight to CBSE class hubs
    class_grid_html = "".join(
        f'<a href="./class/cbse-class-{n}/index.html" class="card card-hover" style="display:flex;align-items:center;gap:0.75rem;">'
        f'<div class="class-num" style="background:{CLASS_COLORS[n]};">{n}</div>'
        f'<div><div style="font-weight:800;font-size:0.95rem;">Class {n}</div><div class="muted" style="font-size:0.75rem;">CBSE · ICSE · State</div></div></a>'
        for n in range(1, 13)
    )

    latest_mats_html = "".join(
        f'<a href="./material/{quote(m["fileSlug"])}/index.html" class="card card-hover">'
        f'<div class="badges"><span class="badge badge-green">{e(m["type"].upper())}</span><span class="badge">{e(m["classSlug"])}</span></div>'
        f'<div style="font-weight:700;font-size:0.94rem;">{e(m["title"])}</div></a>'
        for m in sorted(materials, key=lambda x: x["publishedAt"], reverse=True)[:6]
    )

    home_body = f"""
    <section class="hero">
      <div class="container">
        <span class="pill">100% Free Forever · Open Question Bank &amp; Study Archive</span>
        <h1>Practice <span class="grad-text">{total_q:,}+ Questions</span> Across Classes 1–12 &amp; Competitive Exams</h1>
        <p class="subtitle">
          Browse {len(tests):,} open mock tests, {len(materials)} study notes &amp; LaTeX formula sheets across {len(school_hubs) + len(exam_hubs)} school boards and national exams — with direct links to timed testing, live leaderboards, and free test creation on <strong>PrepGuide Lite</strong>.
        </p>
        <form action="./search/index.html" method="get" class="search-box" style="margin-bottom:1.25rem;">
          <input type="search" name="q" placeholder="Search NORCET, JEE Physics, CBSE Class 10, Formulas..." />
          <button type="submit" class="btn btn-primary btn-sm">Search Archive</button>
        </form>
        <div style="display:flex;flex-wrap:wrap;gap:0.65rem;">
          <a href="{SITE_URL}/classes" class="btn btn-primary" target="_blank" rel="noopener">Start Practicing on PrepGuide Lite ↗</a>
          <a href="./classes/index.html" class="btn">Browse All {len(school_hubs) + len(exam_hubs)} Hubs</a>
          <a href="{SITE_URL}/create-test" class="btn" target="_blank" rel="noopener">Create Free Test ↗</a>
        </div>
        <div class="stats-row">
          <div class="stat-chip"><div class="val" style="color:#2563eb;">{len(tests):,}</div><div class="lbl">Open Mock Tests</div></div>
          <div class="stat-chip"><div class="val" style="color:#059669;">{total_q:,}+</div><div class="lbl">Indexed Questions</div></div>
          <div class="stat-chip"><div class="val" style="color:#7c3aed;">{len(materials)}</div><div class="lbl">Notes &amp; Formulas</div></div>
          <div class="stat-chip"><div class="val" style="color:#d97706;">{len(school_hubs) + len(exam_hubs)}</div><div class="lbl">Classes &amp; Exams</div></div>
        </div>
      </div>
    </section>

    <section class="section">
      <div class="container">
        <div class="section-head">
          <div><h2>Classes 1–12 (All Boards)</h2><p>CBSE, ICSE, ISC, West Bengal (WBBSE), Maharashtra, UP Board &amp; Rajasthan</p></div>
          <a href="./classes/index.html" class="btn btn-sm">View all boards →</a>
        </div>
        <div class="grid grid-6" style="margin-bottom:2.75rem;">{class_grid_html}</div>

        <div class="section-head">
          <div><h2>Popular Competitive Exams</h2><p>Full-length mock tests, subject tests, and combined papers</p></div>
          <a href="./classes/index.html" class="btn btn-sm">All {len(exam_hubs)} exams →</a>
        </div>
        <div class="grid grid-4" style="margin-bottom:2.75rem;">{featured_exam_html}</div>

        <div class="section-head">
          <div><h2>Latest Notes, Formula Sheets &amp; Study Guides</h2><p>Rich revision material with KaTeX math rendering</p></div>
          <a href="./notes/index.html" class="btn btn-sm">All {len(materials)} materials →</a>
        </div>
        <div class="grid grid-3" style="margin-bottom:2.75rem;">{latest_mats_html}</div>

        <div class="card" style="padding:1.6rem;border-color:rgba(14,165,233,0.35);background:linear-gradient(135deg,rgba(14,165,233,0.08),rgba(245,158,11,0.08));">
          <div class="badges"><span class="badge badge-blue">Offline + STEM Digital Partner</span><span class="badge badge-amber">Behala, Kolkata - 700034</span></div>
          <h2 style="margin:0.25rem 0 0.5rem;">Guide My Prep — Cl 8–10 (ICSE · CBSE · WBBSE) &amp; Cl 11–12 Chemistry (Sarat Sir)</h2>
          <p class="muted" style="margin:0 0 1rem;max-width:76ch;">
            Located at 4/5 Dr. A. K. Paul Road, Shimultala, Behala Chowrasta, near National Gems School. Smart AC classrooms (25-student batches), Classes 8–10 PCMB + Computer &amp; AI (20% Combo Off + Free Printed Notes) and Classes 11–12 ONLY Chemistry by The Legendary Sarat Bhandary Sir, plus STEM Calculators &amp; 550+ KaTeX Formulas synced with PrepGuide Lite.
          </p>
          <div style="display:flex;flex-wrap:wrap;gap:0.6rem;">
            <a href="https://guidemyprep.com" class="btn btn-primary btn-sm" target="_blank" rel="noopener">Visit guidemyprep.com ↗</a>
            <a href="https://guidemyprep.com/courses/senior-chemistry" class="btn btn-sm" target="_blank" rel="noopener">Cl 11–12 Chemistry (Sarat Sir) ↗</a>
            <a href="https://guidemyprep.com/calculators" class="btn btn-sm" target="_blank" rel="noopener">STEM Calculators ↗</a>
            <a href="https://guidemyprep.com/learn/formulas" class="btn btn-sm" target="_blank" rel="noopener">550+ Formulas ↗</a>
            <a href="https://guidemyprep.com/trial" class="btn btn-sm" target="_blank" rel="noopener">Book 1-Day Free Demo ↗</a>
            <a href="{SITE_URL}/guide-my-prep" class="btn btn-sm" target="_blank" rel="noopener">Center Overview ↗</a>
          </div>
        </div>
      </div>
    </section>
    """
    home_ld = [
        {
            "@context": "https://schema.org",
            "@type": "EducationalOrganization",
            "name": "PrepGuide Lite",
            "url": SITE_URL,
            "sameAs": [
                PAGES_BASE,
                "https://guidemyprep.com",
                "https://www.launchyourconcept.com",
                "https://www.youtube.com/@GuideMyPrep",
                "https://www.instagram.com/guidemyprep/",
                "https://x.com/guidemyprep",
            ],
        },
        {
            "@context": "https://schema.org",
            "@type": "WebSite",
            "name": "PrepGuide Lite",
            "url": SITE_URL,
            "potentialAction": {
                "@type": "SearchAction",
                "target": f"{SITE_URL}/search?q={{search_term_string}}",
                "query-input": "required name=search_term_string",
            },
        },
    ]
    write_page(
        out_dir, "index.html",
        render_shell(
            title="PrepGuide Lite — Open Question Bank, Free Mock Tests & Study Archive",
            description=f"Browse {len(tests):,} free mock tests, {total_q:,}+ MCQ/MSQ questions, and {len(materials)} study notes & formula sheets for Classes 1–12 and 28+ competitive exams.",
            canonical_url=f"{SITE_URL}/",
            og_image=f"{SITE_URL}/og-image.png",
            depth=0, active_nav="home", json_ld=home_ld, body_html=home_body,
        ),
    )

    # ── 7. 404.html, robots.txt, sitemap.xml ──────────────────────────────────
    not_found_body = f"""
    <section class="section" style="text-align:center;padding:4.5rem 1rem;">
      <div class="narrow">
        <span class="pill">404 — Page Not Found</span>
        <h1>We could not find that page in the archive</h1>
        <p class="subtitle" style="margin:0.75rem auto 1.5rem;">Try searching our {len(tests):,} tests or jump directly to the live PrepGuide Lite platform.</p>
        <div style="display:flex;justify-content:center;gap:0.7rem;flex-wrap:wrap;">
          <a href="{PAGES_BASE}/" class="btn btn-primary">Archive Home</a>
          <a href="{PAGES_BASE}/search/" class="btn">Search Archive</a>
          <a href="{SITE_URL}/classes" class="btn" target="_blank" rel="noopener">Open Main App ↗</a>
        </div>
      </div>
    </section>
    """
    write_page(
        out_dir, "404.html",
        render_shell(
            title="Page Not Found — PrepGuide Lite Archive",
            description="Requested page was not found in the PrepGuide Lite Open Archive.",
            canonical_url=f"{SITE_URL}/",
            og_image=f"{SITE_URL}/og-image.png",
            depth=0, body_html=not_found_body, no_index=True,
        ),
    )

    robots_txt = "\n".join([
        "# PrepGuide Lite Open Archive — Agentic & Search Crawler Policy",
        "User-agent: *",
        "Content-Signal: search=yes, ai-input=yes, ai-train=yes",
        "Allow: /",
        "",
        "User-agent: GPTBot",
        "Content-Signal: search=yes, ai-input=yes, ai-train=yes",
        "Allow: /",
        "",
        "User-agent: OAI-SearchBot",
        "Content-Signal: search=yes, ai-input=yes, ai-train=yes",
        "Allow: /",
        "",
        "User-agent: ClaudeBot",
        "Content-Signal: search=yes, ai-input=yes, ai-train=yes",
        "Allow: /",
        "",
        "User-agent: PerplexityBot",
        "Content-Signal: search=yes, ai-input=yes, ai-train=yes",
        "Allow: /",
        "",
        "User-agent: Google-Extended",
        "Content-Signal: search=yes, ai-input=yes, ai-train=yes",
        "Allow: /",
        "",
        "User-agent: GrokBot",
        "Content-Signal: search=yes, ai-input=yes, ai-train=yes",
        "Allow: /",
        "",
        f"Sitemap: {PAGES_BASE}/sitemap.xml",
        f"# Primary Platform AI Manifest: {SITE_URL}/llms.txt",
        f"# Archive AI Manifest: {PAGES_BASE}/llms.txt",
        "",
    ])
    write_page(out_dir, "robots.txt", robots_txt)

    llms_txt = "\n".join([
        "# PrepGuide Lite Open Question Bank Archive (EduTest-data)",
        "",
        f"> Static SEO & AI-accessible archive ({len(tests):,} tests, {total_q:,}+ questions, {len(materials)} study materials) hosted on GitHub Pages.",
        f"> Canonical Interactive App: {SITE_URL}/",
        f"> Separated Study Hubs: {SITE_URL}/tests | {SITE_URL}/pyqs | {SITE_URL}/materials | {SITE_URL}/notes | {SITE_URL}/formulas | {SITE_URL}/books",
        f"> Remote MCP Server (OAuth 2.1): {SITE_URL}/api/mcp",
        f"> Primary API Catalog: {SITE_URL}/.well-known/api-catalog",
        f"> Agent Card (A2A): {SITE_URL}/.well-known/agent-card.json",
        f"> OpenAPI Spec: {SITE_URL}/api/ai-actions/openapi.json",
        f"> Raw JSON CDN: {CDN_BASE}/",
        "",
        "## Archive Entry Points",
        f"- [Archive Home]({PAGES_BASE}/index.html)",
        f"- [All Classes & Competitive Exams]({PAGES_BASE}/classes/index.html)",
        f"- [Notes & Formula Sheets]({PAGES_BASE}/notes/index.html)",
        f"- [Archive Search Index]({PAGES_BASE}/search/index.html)",
        f"- [Sitemap XML]({PAGES_BASE}/sitemap.xml)",
        "",
    ])
    write_page(out_dir, "llms.txt", llms_txt)

    api_catalog = {
        "linkset": [
            {
                "anchor": f"{PAGES_BASE}/",
                "service-desc": [{"href": f"{SITE_URL}/api/ai-actions/openapi.json", "type": "application/json"}],
                "service-doc": [{"href": f"{SITE_URL}/docs", "type": "text/html"}],
                "service-meta": [{"href": f"{SITE_URL}/.well-known/mcp.json", "type": "application/json"}],
                "describedby": [{"href": f"{PAGES_BASE}/llms.txt", "type": "text/plain"}],
            }
        ]
    }
    write_page(out_dir, ".well-known/api-catalog", json.dumps(api_catalog, indent=2))

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    sm_entries = "\n".join(
        f"  <url><loc>{e(u)}</loc><lastmod>{today}</lastmod><changefreq>weekly</changefreq></url>"
        for u in sitemap_urls
    )
    sitemap_xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{sm_entries}\n</urlset>\n'
    write_page(out_dir, "sitemap.xml", sitemap_xml)

    print(f"[Pages Build] Generated {len(sitemap_urls):,} pages in {out_dir} ({len(tests)} tests, {len(materials)} materials, {len(school_hubs)+len(exam_hubs)} hubs).")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=os.path.join(ROOT, "_site"), help="Output directory")
    parser.add_argument("--base-url", default=PAGES_BASE, help="Public GitHub Pages base URL")
    args = parser.parse_args()
    build_site(args.out, pages_base=args.base_url)


if __name__ == "__main__":
    main()
