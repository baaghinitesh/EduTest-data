# PrepGuide Lite & Guide My Prep — Complete System Design & Product Architecture

<div align="center">

<img src="../assets/diagrams/partners-showcase-strip.png" alt="PrepGuide Ecosystem Partners" width="840" />

</div>

---

## 1. Executive Summary & Brand Ecosystem

The **PrepGuide Ecosystem** connects a free, nationwide digital assessment and study engine with structured physical + blended classroom coaching — engineered end-to-end by **Launch Your Concept**:

| Pillar | Platform / Brand | Mission & Audience | URL |
|---|---|---|---|
| **Digital Practice & Creation** | **PrepGuide Lite** | 100% free public test creator, tabbed topic-wise mock exam engine, digital notes studio, interactive formula sheets, smart search engine & live leaderboards for **Classes 1–12** (7 Boards) and **28+ Competitive Exams**. | [prepguide.launchyourconcept.com](https://prepguide.launchyourconcept.com) |
| **Classroom + Digital Coaching** | **Guide My Prep** | Behala Coaching Sanctuary (**4/5, Dr. A. K. Paul Rd, Behala Chowrasta, Kolkata - 700034**) + 4-Portal LMS & STEM Hub for **Classes 8–10** (**ICSE, CBSE, WBBSE** PCMB & Computer/AI) AND **Classes 11–12 ONLY Chemistry** (**ISC, CBSE, WBCHSE HS** by **The Legendary Sarat Bhandary Sir**), **550+ KaTeX Formulas**, **STEM Calculators**, OpenCV OMR scanner & printed DPPs (+91 79806 21001 · +91 82748 20374 · guidemyprep.edu@gmail.com). | [guidemyprep.com](https://guidemyprep.com) |
| **Engineering & Maintenance** | **Launch Your Concept** | Product architecture, full-stack React + Node/Express + MongoDB development, Cloudflare Pages CDN infrastructure, SEO/pSEO automation, and continuous platform maintenance. | [www.launchyourconcept.com](https://www.launchyourconcept.com) |

---

## 2. Visual System Architecture

<div align="center">
  <img src="../assets/diagrams/ecosystem-architecture.png" alt="PrepGuide System Architecture" width="840" />
</div>

### Mermaid Request & Content Flow

```mermaid
flowchart LR
    U[Student / Educator / Bot] --> V{Vercel Edge Rewrite}
    V -- Crawler Bot --> SSR["/api/seo/render (Express SSR + JSON-LD + Custom OG)"]
    V -- Browser User --> SPA["React 19 + Vite PWA (IndexedDB Offline + KaTeX)"]
    SPA -- Command Search Ctrl+K / /search --> IDX["In-Memory Hybrid Search Index (61,900+ Qs)"]
    SPA -- Test / Note JSON Fetch --> CDN["Cloudflare Pages Global CDN (300+ Edge POPs)"]
    CDN <-- Auto-Deploy on Push --> GH["GitHub Public Content Bank: EduTest-data"]
    GA["GitHub Actions (4x Daily AI Generator)"] --> GH
    API["Express + MongoDB Atlas (Auth, Ranks, Metadata, Sitemap XML)"] --> SPA
    API -- Octokit Publish / Delete --> GH
```

---

## 3. Topic-Wise Mock Test Engine & Automated Content Pipeline

<div align="center">
  <img src="../assets/diagrams/test-generation-flow.png" alt="Topic-Wise Test Creation and AI Flow" width="840" />
</div>

### How Tabbed Topic-Wise Exams Work
1. Every question object in `questions[]` supports an optional `subject` field (representing section/topic such as *Infection Control*, *Hand Hygiene*, *Biomedical Waste Management*, or *Quantitative Aptitude*).
2. **Creation Paths:**
   - **Smart Text Importer (`/create-test` → Bulk Import):** Authors can apply a batch section/topic header before importing OR include `Topic: ...` / `Section: ...` lines directly inside pasted raw text.
   - **Manual Question Editor:** Every individual question card exposes a **Section / Topic** input field so questions from multiple chapters coexist cleanly inside a single test.
3. **Runtime Exam UI (`ExamHeader.jsx` + `PalettePanel.jsx` + `ScrollableTabStrip.jsx`):**
   - Questions sharing a `subject` automatically group into clickable top section tabs and question-palette section tabs.
   - On desktop browsers, `ScrollableTabStrip` renders subtle left/right scroll buttons, vertical-to-horizontal wheel scrolling, and click-and-drag scrolling so users never need Shift+Scroll (mobile keeps native touch momentum).

---

## 4. Guide My Prep — Blended Classroom + Digital Design

<div align="center">
  <img src="../assets/diagrams/institutions-blended-model.png" alt="Guide My Prep Blended Learning Model" width="840" />
</div>

- **Classes 8–10 Cohorts (ICSE, CBSE & WBBSE):** 25-student smart AC micro-batches covering **PCMB** + **Computer & AI** (Java BlueJ, Python, SQL & AI), starting ₹600–700/subject/mo with **20% Whole Combo discount + Free Printed Notes & OMR Tests**, Early-Bird 2027–28, Merit Diagnostic Waivers & **1-Day Free Demo** ([Admissions](https://guidemyprep.com/admissions)).
- **Classes 11–12 ONLY Chemistry (ISC, CBSE & WBCHSE HS):** Taught exclusively by **The Legendary Sarat Bhandary Sir** (fixed ₹1,000/mo, Thu Eve & Sat AM — [Senior Chemistry](https://guidemyprep.com/courses/senior-chemistry) · [Sarat Sir Hub](https://guidemyprep.com/sarat-sir)).
- **Digital STEM Ecosystem & Backlinks:** [Enterprise STEM Calculators](https://guidemyprep.com/calculators), [550+ KaTeX Formula Vault](https://guidemyprep.com/learn/formulas), [Free Study Materials](https://guidemyprep.com/learn/study-materials), and synced **PrepGuide Lite** CBT tests ([Intro & PCMB Quiz](https://prepguide.launchyourconcept.com/material/prepguide-institutions-intro-readiness-quiz-9e4c7a50)).

---

## 5. Application UI & Screen Walkthrough

<table>
  <tr>
    <td width="50%" align="center">
      <img src="../assets/prepguide-app-ss/class-competitive-listscreen.png" alt="Classes & Competitive Exams Explorer" width="400" /><br/>
      <strong>Classes 1–12 &amp; Competitive Exam Directory</strong><br/>
      <sub>Browse 7 School Boards and 28+ National Competitive Exams with live test/material counters.</sub>
    </td>
    <td width="50%" align="center">
      <img src="../assets/prepguide-app-ss/advance-testcreation-screen.png" alt="Topic-Wise Test Creation Studio" width="400" /><br/>
      <strong>Topic-Wise Test Creation Studio</strong><br/>
      <sub>Create manual or bulk-imported tests with separate topic tabs, LaTeX math, negative marking &amp; instant publish.</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="../assets/prepguide-app-ss/exam-screen.png" alt="Tabbed Exam Interface" width="400" /><br/>
      <strong>NTA / NORCET Pattern Tabbed Exam UI</strong><br/>
      <sub>Section tabs, question palette states, timer sync, hints, and scrollable desktop tab strips.</sub>
    </td>
    <td width="50%" align="center">
      <img src="../assets/prepguide-app-ss/leaderboard-screen.png" alt="Live Real-Time Leaderboard" width="400" /><br/>
      <strong>Global, Class, Exam &amp; Test Leaderboards</strong><br/>
      <sub>Tie-broken scoring, percentage badges, completion speed rankings, and personal rank tracking.</sub>
    </td>
  </tr>
</table>

---

## 6. Smart Search (`⌘K`), Crawler SSR & SEO Architecture

1. **Command Search Modal (`CommandSearchModal.jsx`):** Theme-aware spotlight command palette accessible via Navbar or `Ctrl/Cmd+K` with keyboard navigation, `Recent` search history, `Jump to` quick tiles, and debounced live results from `GET /api/search`.
2. **Dynamic Smart Search Page (`/search`):** Full query-driven dashboard with dynamic Analytics cards (Mock Tests, Matched Questions, Discovered Topics, Study Materials), Difficulty toggles, Topic Hub deep-links (`/topic/:slug`), interactive inline Answer/Explanation reveals, and `SearchResultsPage` + `ItemList` schema.
3. **Search Engine Crawlability & Social Previews (`server/routes/seo.js` & `server/routes/content.js`):**
   - `vercel.json` rewrites crawler user-agents (`Googlebot`, `Bingbot`, `WhatsApp`, `Twitterbot`, `LinkedInBot`, `PerplexityBot`, `GPTBot`) on public routes to `/api/seo/render`.
   - Every public test (`/material/:slug`), exam (`/exam/:slug`), school class/board (`/class/:num/:board`), topic hub (`/topic/:slug`), and search page outputs full HTML + **Schema.org JSON-LD** (`Quiz`, `FAQPage`, `Course`, `BreadcrumbList`, `Article`) + its matched **1200×630 custom PNG/WebP OG card** (`/og/*.png`).
   - `/sitemap.xml` dynamically enumerates all public tests, materials, classes, boards, subjects, topic hubs, and attempted test leaderboards along with `<image:image>` sitemap image entries.
