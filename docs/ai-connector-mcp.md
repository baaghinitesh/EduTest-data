# PrepGuide AI Connector, Remote MCP Server & `EduTest-data` Pipeline

External AI assistants — including **Google Gemini**, **ChatGPT**, **Anthropic Claude**, **Perplexity**, **Cursor**, and **VS Code Copilot** — can connect directly to PrepGuide Lite via **`https://prepguide.launchyourconcept.com/connect-ai`** to search the live question bank and create syllabus-aligned tests or KaTeX study notes without manual JSON editing.

---

## How AI Apps Discover & Connect

| Endpoint | Purpose |
|---|---|
| Interactive Connect Hub | `https://prepguide.launchyourconcept.com/connect-ai` |
| Streamable HTTP MCP Server | `https://prepguide.launchyourconcept.com/api/mcp` (alias `/mcp`) |
| OAuth 2.1 Protected Resource Metadata | `https://prepguide.launchyourconcept.com/.well-known/oauth-protected-resource` |
| OAuth 2.1 Authorization Server Metadata | `https://prepguide.launchyourconcept.com/.well-known/oauth-authorization-server` |
| Dynamic Client Registration (RFC 7591) | `https://serverprepguide.launchyourconcept.com/api/oauth/register` |
| ChatGPT Custom GPT OpenAPI 3.1 Spec | `https://prepguide.launchyourconcept.com/api/ai-actions/openapi.json` |
| API Catalog (RFC 9727 `linkset+json`) | `https://prepguide.launchyourconcept.com/.well-known/api-catalog` |
| A2A Agent Card (v0.3 JSON) | `https://prepguide.launchyourconcept.com/.well-known/agent-card.json` |
| MCP Server Card | `https://prepguide.launchyourconcept.com/.well-known/mcp.json` |
| Agent & Bot Discovery Manifest | `https://prepguide.launchyourconcept.com/.well-known/agent-manifest.json` |
| Markdown for Agents Negotiation | Send `Accept: text/markdown` on any public route or `?format=md` on `/api/seo/render` |
| LLM Context Files | `https://prepguide.launchyourconcept.com/llms.txt` & `/llms-full.txt` |

---

## Role-Based Publishing into `EduTest-data` & Cloudflare CDN

Every authenticated user receives least-privilege OAuth 2.1 scopes synced dynamically with their PrepGuide account role:

1. **Guest / Unauthenticated Agents (`mcp:read`)**:
   - Read-only public access via `https://prepguidedata.launchyourconcept.com/`, `https://prepguide.launchyourconcept.com/api/content`, and `/api/content/public/{slug}?format=json|md`.
2. **Students (`mcp:student`, `mcp:write_draft`, `mcp:submit_review`, `mcp:rate`)**:
   - AI-created tests and notes stay as **Private Drafts** (taking & saving offline in browser IndexedDB anytime) or enter **Community Pending Review** (`pending_review`).
   - Only tests passing daily automated quality checks or **Admin Approval** are promoted live into `data/student/{classSlug}/` in `EduTest-data` and served globally via Cloudflare Pages CDN.
3. **Teachers / Educators (`+ mcp:educator`)**:
   - Everything Students can do plus peer-reviewing pending Community tests with structured quality ratings/opinions.
4. **Admins & SuperAdmins (`mcp:admin`, `mcp:superadmin`, `mcp:publish_live`, `mcp:moderate`)**:
   - Full curriculum gap auditing across all 81+ classes/exams plus direct live publishing into `data/admin/{classSlug}/` in `EduTest-data`, Cloudflare D1 shards, and Guide My Prep (`admin_cross_app_publish` + `manage_guidemyprep_notices` + `manage_guidemyprep_tests` + `get_guidemyprep_admin_overview`).
   - Always confirm `targetApp` (`prepguide` | `guidemyprep` | `both`) with the user before cross-app edits.
5. **Eventual Consistency & Detailed Solution Queue**:
   - Newly published content across GitHub CDN (`prepguidedata.launchyourconcept.com`), Cloudflare R2 (`prepguide-edutest-vault`), and D1 FTS5 may take **5–30 seconds** (cached public feeds **1–5 min**) to propagate. Call `verify_content_propagation` before reporting missing items.
   - `EduTest-data` currently holds **2,267** test files (**89,285** questions; 100% with options, correct answers & explanations, 55,534 with hints) and **227** material packs (`0` broken JSON files). Structured step-by-step derivations (`detailedSteps[]`, `formulasUsed[]`, `keyConcept`) are enriched asynchronously via `scripts/backfill_detailed_solutions.py` draining `pg_core_hub.ai_jobs_queue`.

---

## Security Highlights

- **OAuth 2.1 + PKCE (`S256`)** with hashed refresh tokens and instant session revocation (`/api/oauth/revoke`).
- **Bounded Sliding-Window Rate Limiting** on registration, authorization, token exchange, `/api/mcp`, `/api/ai-actions`, and `/api/ai-bridge`.
- **SSRF & Open Redirect Protection** rejecting private IP ranges, loopback HTTPS URLs, and link-local metadata endpoints on OAuth redirect URIs, while enforcing trusted CDN host allowlists (`prepguidedata.launchyourconcept.com`, `raw.githubusercontent.com`) during server-side hydration.
