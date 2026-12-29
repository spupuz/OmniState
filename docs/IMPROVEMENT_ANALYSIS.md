# OmniState Improvement Analysis

*Generated: 2026-11-26*

---

## Executive Summary

OmniState v2.46.7 is a mature, feature-rich MCP server with web dashboard. The codebase shows strong engineering: thoughtful SQLite/FTS5 schema, performance optimizations (Bolt/Sentinel patterns), security hardening (SSRF prevention, auth, rate limiting), and a polished dashboard. This analysis identifies high-impact improvements across **UI/UX**, **Architecture**, **MCP/Protocol**, **Developer Experience**, and **Operational Maturity**.

---

## 1. UI / Dashboard Improvements

### 1.1 High Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **Projects Table** | 1000+ projects kills responsiveness (no virtual scroll) | Add virtual scroll to project list; currently only memory lists use it |
| **Search Results** | No "jump to project" from global search result | Add project-link button on each result row |
| **Memory Detail** | No inline edit for memory entries (only delete/reinforce) | Add "Edit" action opening a modal with title/content/tags |
| **Bulk Actions** | No multi-select for memory/project operations | Add checkbox column + bulk reinforce/forget/export |
| **Keyboard Nav** | Tab order breaks in modals/palette; focus trap missing | Implement proper focus management (focus-trap, restore on close) |
| **Mobile Sidebar** | Closes on resize but not on tab click | Auto-close mobile sidebar when a tab is selected |

### 1.2 Medium Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **Charts** | Chart.js loads lazily but no error fallback | Show "Chart unavailable" state if CDN fails |
| **GitHub Tab** | Repo table has no column sorting | Add clickable headers with sort direction toggle |
| **Settings** | No "Export all data" (JSON + Markdown) button | One-click full backup from UI |
| **Handoffs** | No filtering by date/project | Add filter controls |
| **Theme** | No custom accent color picker | Allow user to pick accent hue (stored in localStorage) |
| **Toast** | No action history / "view all" | Persistent notification center (last 20) |

### 1.3 Low Priority (Polish)

- Skeleton loading for project cards on Overview (currently only tables)
- Tooltip on health badges explaining thresholds
- Copy-to-clipboard on project host_path (currently only memory content)
- Command palette: add "New Project" and "Scan GitHub Now" items
- Dashboard language selector (currently English-only)

---

## 2. Architecture & Backend Improvements

### 2.1 High Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **Single-threaded SQLite** | All queries serialized via `RLock`; blocks MCP + dashboard under load | Migrate to **async SQLite** (`aiosqlite`) or connection pool; use `PRAGMA busy_timeout` |
| **No structured logging** | JSON access log but app logs are unstructured text | Adopt `structlog` or `loguru` with JSON output; add correlation IDs |
| **Metrics cache invalidation** | Manual `invalidate_metrics_cache()` calls scattered | Centralize with event bus (e.g., `Store` emits `on_write`; `App` subscribes) |
| **Scheduler** | Thread-based, no persistence; jobs lost on restart | Use **APScheduler** with persistent job store (SQLite) or move to external cron |
| **Config hot-reload** | `config.json` changes require restart | Watch `config.json` with `watchfiles` and hot-reload non-structural settings |

### 2.2 Medium Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **FTS5 content sync** | Triggers on every write; can lag on bulk imports | Batch FTS rebuild endpoint (`POST /api/memory/reindex`) |
| **Memory dedup** | O(N) scan on every insert (200 recent rows) | Add trigram index (`pg_trgm`-style) or use `content_hash` exact match first (already done) + background dedup job |
| **GitHub scan** | Sequential per-account; slow for many orgs | Parallelize with `asyncio.gather` + semaphore |
| **Supermemory local server** | Restart via `pkill` + `Popen` is fragile | Run as supervised subprocess (systemd-style) or separate container |
| **Backup rotation** | Hardcoded 7 days | Make configurable via env (`OMNISTATE_BACKUP_RETENTION_DAYS`) |

### 2.3 Low Priority

- Add OpenTelemetry tracing (Jaeger/Zipkin) for MCP + HTTP requests
- Health check should verify DB writability, not just existence
- Graceful shutdown: drain in-flight requests, checkpoint WAL
- Database migration framework (currently inline `ALTER TABLE`)

---

## 3. MCP / Protocol Improvements

### 3.1 High Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **Tool discoverability** | 30+ tools flat list; no grouping/categories | Add MCP `tool_categories` or `x-category` extension; group in client |
| **No streaming responses** | Large searches block until complete | Implement MCP `streaming` for `memory_search` / `github_scan` |
| **Error codes** | All errors → `ToolError` (string) | Define typed error codes (`NOT_FOUND`, `VALIDATION_ERROR`, `UNAUTHORIZED`, `RATE_LIMITED`) |
| **Pagination** | `memory_search` has `limit` but no cursor/offset | Add `cursor` + `has_more` for infinite scroll in clients |
| **Resource subscriptions** | No `resources/subscribe` for live updates | Implement SSE/WebSocket for `omnistate://memory/recent` |

### 3.2 Medium Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **Batch operations** | No `memory_remember_batch`, `task_add_batch` | Add batch variants (reduce round-trips) |
| **Project context** | `project` param repeated on every call | Add `default_project` to MCP session metadata |
| **Tool versioning** | No deprecation path for tool changes | Add `x-deprecated-since` in tool annotations |
| **Auth in MCP** | Token only on session creation | Support per-request `Authorization` header for stateless clients |

### 3.3 New Tool Proposals

| Tool | Purpose |
|------|---------|
| `project_archive` | Move to Archived (set `gh_state=archived`) without delete |
| `project_restore` | Restore from removed/archived to active |
| `memory_search_semantic` | Vector search (requires embeddings) |
| `github_pr_details` | Fetch single PR details (commits, files, checks) |
| `config_get` / `config_set` | Read/write non-secret config via MCP |
| `dashboard_screenshot` | Capture dashboard as PNG (for handoffs) |

---

## 4. Developer Experience (DX) Improvements

### 4.1 High Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **Local dev loop** | No `docker compose watch` / hot reload for Python | Add `uvicorn --reload` dev profile; mount source read-only |
| **Type safety** | No `py.typed`, partial type hints | Add full type stubs; enable `mypy --strict` in CI |
| **API docs** | OpenAPI exists but no Scalar/Redoc UI | Mount `/docs` (Scalar) and `/redoc` in dev mode |
| **Test coverage** | Tests git-ignored; CI doesn't run them | Move tests to `tests/` tracked by git; run in CI on PR |
| **Pre-commit** | No lint/format hooks | Add `ruff`, `black`, `mypy`, `hadolint` (Dockerfile) via pre-commit |

### 4.2 Medium Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **CLI parity** | `omnistate-pp-cli` lags behind MCP tools | Auto-generate CLI from OpenAPI on release (already designed) |
| **Plugin SDK** | OpenCode plugin hardcoded | Extract generic `OmniStatePlugin` class for other editors |
| **VS Code extension** | None | Build minimal extension: status bar, commands, memory view |
| **Migration tooling** | `project_import_legacy` only one-shot | Add `omnistate migrate --from v1 --to v2` CLI command |

### 4.3 Documentation

- Add **Architecture Decision Records (ADR)** for major choices (e.g., why SQLite, why MCP 2.x)
- Interactive dashboard tour (Shepherd.js) for first-time users
- Video demos in README (as GIFs or links)

---

## 5. Operational Maturity

### 5.1 High Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **Secrets in config** | `config.json` holds GitHub token ref (env var) — not the token, but still a reference | Encrypt sensitive fields in `config.json` at rest (age/GPG) |
| **No audit log** | Only `memory_feedback` has audit trail | Append-only audit log for all mutating operations (who, what, when) |
| **Backup verification** | No automatic restore test | Weekly CI job: restore latest backup to temp DB, run integrity check |
| **Multi-host** | Single container; no HA | Document multi-instance setup with shared `DATA_HOST_DIR` (SQLite WAL + lock) |
| **Version skew** | Dashboard version from `/health` but CSS may be stale | Embed version in `output.css` filename (`output.v2.46.7.css`) |

### 5.2 Medium Priority

| Area | Issue | Recommendation |
|------|-------|----------------|
| **Log rotation** | Container logs unbounded | Add `logrotate` in entrypoint or use Loki/Promtail |
| **DB integrity** | No `PRAGMA integrity_check` on startup | Run quick check on boot; alert if corrupted |
| **Resource limits** | No CPU/memory limits in compose | Add `deploy.resources.limits` in `docker-compose.yml` |
| **Update notifications** | Only Supermemory has auto-update check | Add OmniState self-update check (GitHub releases) |

### 5.3 Compliance / Security

- Add **SBOM** generation (Syft) in release workflow
- Run **Trivy** scan on Docker image in CI
- Document **threat model** (STRIDE) in `SECURITY.md`
- Add `SECURITY.txt` with responsible disclosure contact

---

## 6. Proposed Roadmap (Prioritized)

### Q1 2027 — Foundation
1. **Async SQLite migration** (`aiosqlite`) — removes GIL contention
2. **Structured logging + correlation IDs** — observability baseline
3. **Test suite in CI** — prevent regressions
4. **Pre-commit hooks** — code quality gate
5. **MCP tool categories + typed errors** — client DX

### Q2 2027 — Dashboard & Protocol
6. **Virtual scroll for projects** — scale to 10k+ projects
7. **Streaming MCP responses** — large searches don't block
8. **Resource subscriptions (SSE)** — live dashboard updates
9. **Bulk memory actions** — power user workflows
10. **Keyboard navigation audit** — WCAG 2.1 AA

### Q3 2027 — Intelligence & Integrations
11. **Semantic search** (local embeddings via `sentence-transformers`)
12. **GitHub PR details tool** — deeper integration
13. **VS Code extension (MVP)** — status bar, quick memory access
14. **Config hot-reload** — zero-downtime config changes

### Q4 2027 — Operations & Scale
15. **Audit log + tamper-evident storage**
16. **Backup restore verification job**
17. **Multi-instance HA docs +-compose**
18. **Self-update check + notification**
19. **SBOM + vulnerability scanning in CI**

---

## 7. Quick Wins (Do This Week)

| Task | Effort | Impact |
|------|--------|--------|
| Add `project_archive` / `project_restore` MCP tools | 30 min | High |
| Expose `config_get` / `config_set` (non-secrets) | 20 min | Medium |
| Add cursor pagination to `memory_search` | 1 hr | High |
| Make backup retention configurable | 15 min | Low |
| Add "Export All" button to Settings tab | 30 min | Medium |
| Fix mobile sidebar close-on-tab-click | 20 min | Medium |
| Add `data-version` to `output.css` cache-busting | 10 min | Low |

---

## 8. Skills / Context Files to Create

The following files should be added to the repo to codify improvements and guide future work:

| File | Purpose |
|------|---------|
| `docs/ARCHITECTURE.md` | Deep-dive: data flow, DB schema, caching, scheduler |
| `docs/THREAT_MODEL.md` | STRIDE analysis, mitigations, security boundaries |
| `docs/ADR/0001-sqlite-over-postgres.md` | Why single-file SQLite |
| `docs/ADR/0002-mcp-streamable-http.md` | Why not stdio/WebSocket |
| `docs/ADR/0003-no-orm.md` | Raw SQL rationale |
| `.github/workflows/ci.yml` | PR validation: lint, type-check, test, security scan |
| `.pre-commit-config.yaml` | Ruff, Black, MyPy, Hadolint |
| `skills/mcp-tool-design.md` | Guidelines for adding new MCP tools |
| `skills/dashboard-component.md` | Patterns for new dashboard fragments |
| `skills/release-checklist.md` | Extended version of the release workflow |

---

## 9. Conclusion

OmniState is **production-ready** with excellent security posture and unique features (cross-project memory, GitHub PR Health, Supermemory bridge). The highest-leverage investments are:

1. **Async I/O** — unlocks horizontal scaling
2. **MCP streaming + subscriptions** — transforms agent UX
3. **CI + type safety** — enables confident velocity
4. **Dashboard virtualization** — removes project-count ceiling

All improvements are backward-compatible and can be shipped incrementally without breaking existing deployments.