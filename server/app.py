"""OmniState web app: FastAPI mounting MCP (Streamable HTTP) + REST API + dashboard."""
from __future__ import annotations

import hmac
import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from .config import Config, GithubConfig, token_env_ref
from .github_client import GithubClient
from .indexer import discover_projects_and_workspaces, import_legacy, register_project
from .mcp_server import create_server
from .store import Store
from .supermemory_client import SupermemoryClient, SupermemoryError
from .version import get_version

DASHBOARD_DIR = Path(__file__).parent / "dashboard"


def _same_origin_referer(referer: str, host: str) -> bool:
    """True when the Referer URL points exactly at this server's host.

    Uses an exact netloc comparison so a referer like
    ``http://host.evil.com/`` does not prefix-match host ``host``, and so an
    empty/missing host can never let an arbitrary https referer through.
    """
    if not referer or not host:
        return False
    try:
        netloc = urlparse(referer).netloc
    except ValueError:
        return False
    if netloc and urlparse(referer).scheme in ("http", "https"):
        return netloc.lower() == host.lower()
    return False


def _download_no_redirect(url: str, *, timeout: int) -> bytes:
    """Fetch a URL with redirects disabled so a trusted host cannot bounce the
    request to an internal address (SSRF). Mirrors the GithubClient policy of
    follow_redirects=False."""
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(url, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        # 3xx with redirects disabled surfaces as HTTPError: reject it.
        if 300 <= e.code < 400:
            raise ValueError(f"Download URL attempted a redirect ({e.code})")
        raise



class App:
    METRICS_TTL_SECONDS = 60.0
    RATE_LIMIT_WINDOW = 60.0
    RATE_LIMIT_MAX_REQUESTS = 300

    def __init__(self, cfg: Config, store: Store):
        self.cfg = cfg
        self.store = store
        self.fastapi = FastAPI(title="OmniState", version=get_version())
        self._scan_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._rate_limit_store: dict[str, list[float]] = {}
        self._rate_limit_lock = threading.Lock()
        self.logger = logging.getLogger("omnistate.app")
        # Dashboard list cache: all_project_metrics() runs tiktoken on every
        # memory row, which is wasteful on every poll. TTL-bounded + explicitly
        # invalidated by writes/scans so a "Scan now" always shows fresh counts.
        # Only the *metrics* are cached; category/gh_state stay decision data and
        # are recomputed on every poll (cheap SQL, must never go stale silently).
        self._metrics_cache: dict[int, dict[str, Any]] | None = None
        self._metrics_cache_ts = 0.0
        self._metrics_lock = threading.Lock()
        # Bolt: cache archived repo names with the same TTL as metrics so the
        # dashboard poll doesn't re-query gh_repos on every request.
        # Keyed by the latest gh_scans id so a new scan auto-invalidates.
        self._archived_cache: set[str] | None = None
        self._archived_cache_scan: int | None = None
        self._setup_routes()

    def invalidate_metrics_cache(self) -> None:
        """Drop the cached dashboard project list (call after any data write)."""
        with self._metrics_lock:
            self._metrics_cache = None
            self._metrics_cache_ts = 0.0
            self._archived_cache = None
            self._archived_cache_scan = None

    # ---------- MCP mount ----------

    def mount_mcp(self) -> None:
        """Mount the MCP Streamable HTTP app at / and compose its lifespan into
        the parent app, so the MCP session manager starts on uvicorn startup."""
        mcp_server = create_server(self.cfg, self.store, app=self)
        mcp_app = mcp_server.streamable_http_app(streamable_http_path="/mcp", host="0.0.0.0")
        self.fastapi.mount("/", mcp_app)

        parent_lifespan = self.fastapi.router.lifespan_context

        @asynccontextmanager
        async def lifespan(app):
            async with parent_lifespan(app):
                async with mcp_app.router.lifespan_context(mcp_app):
                    yield

        self.fastapi.router.lifespan_context = lifespan

    # ---------- helpers ----------

    def _archived_repo_names(self) -> set[str]:
        """Lower-cased repo names (and full names) flagged archived in the latest GitHub scan.

        Bolt: cached alongside the metrics TTL so dashboard polls don't re-query
        gh_repos on every request; invalidated by invalidate_metrics_cache().
        Keyed by the latest gh_scans id so a new scan (even one written straight
        to the store) never serves a stale set.
        """
        scan = self.store.latest_gh_scan()
        scan_id = int(scan["id"]) if scan else None
        if self._archived_cache is not None and self._archived_cache_scan == scan_id:
            return self._archived_cache
        names: set[str] = set()
        if scan is not None:
            # Optimization: Fetch only archived repos directly using SQL to avoid materializing
            # thousands of unused repo dictionaries in Python during every dashboard poll.
            rows = self.store.q(
                "SELECT name, full_name FROM gh_repos WHERE scan_id = ? AND is_archived = 1",
                (int(scan["id"]),)
            )
            for r in rows:
                if r.get("name"):
                    names.add(str(r["name"]).lower())
                if r.get("full_name"):
                    names.add(str(r["full_name"]).lower())
        self._archived_cache = names
        self._archived_cache_scan = scan_id
        return names

    @staticmethod
    def _project_category(project: dict[str, Any], archived_names: set[str]) -> str:
        """Dashboard lifecycle — GitHub wins over the local disk:
        deleted (path gone OR repo deleted on GitHub) > archived (GitHub) > active."""
        # GitHub state takes priority over local disk status
        if project.get("gh_state") == "deleted":
            return "deleted"
        if project.get("gh_state") == "archived":
            return "archived"
        # Then fall back to local disk checks
        if project.get("status") == "removed":
            return "deleted"
        if str(project.get("name", "")).lower() in archived_names:
            return "archived"
        return "active"

    def _gh_deleted_is_trusted(self, repo: str) -> bool:
        """A 404 proves deletion only with a token that can see the owner's repos
        (unauthenticated 404s are also private/unknown repos)."""
        if not self.cfg.github.token:
            return False
        owner = repo.split("/", 1)[0].lower()
        return any(owner == a.strip().lower() for a in self.cfg.github.accounts if a and a.strip())

    def check_projects_github_state(self, *, force: bool = False) -> dict[str, str]:
        """Refresh gh_state per project 'gh_repo' (parsed from .git/config at registration).

        Queries api.github.com at most once per scan_interval_hours per project.
        'deleted' is applied only when trusted; network/rate-limit errors leave
        the previous state untouched ('unknown').
        """
        ttl = max(1, self.cfg.github.scan_interval_hours) * 3600
        client = GithubClient(self.cfg.github.token, stale_days=self.cfg.github.stale_days)
        out: dict[str, str] = {}
        changed = False
        for p in self.store.list_projects():
            repo = p.get("gh_repo")
            if not repo:
                continue
            checked = p.get("gh_checked_at")
            if not force and checked:
                try:
                    ts = datetime.strptime(str(checked), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - ts).total_seconds() < ttl:
                        continue
                except ValueError:
                    pass
            state = client.repo_state(repo)
            if state == "deleted" and not self._gh_deleted_is_trusted(repo):
                state = "unknown"
            if state != "unknown":
                self.store.set_project_gh_state(p["name"], state)
                changed = True
            elif not p.get("gh_state"):
                self.store.set_project_gh_state(p["name"], "unknown")
                changed = True
            out[p["name"]] = state if state != "unknown" else (p.get("gh_state") or "unknown")
        if changed:
            self.invalidate_metrics_cache()
        return out

    def _get_cached_metrics(self) -> dict[int, dict[str, Any]]:
        """Return the TTL-cached dictionary of metrics keyed by project_id."""
        now = time.time()
        with self._metrics_lock:
            if (
                self._metrics_cache is not None
                and now - self._metrics_cache_ts < self.METRICS_TTL_SECONDS
            ):
                return dict(self._metrics_cache)

        # Cache miss or expired
        cached_metrics = self.store.all_project_metrics()
        with self._metrics_lock:
            self._metrics_cache = dict(cached_metrics)
            self._metrics_cache_ts = now
        return cached_metrics

    def get_project_metrics(self, project_id: int) -> dict[str, Any]:
        """O(1) lookup of a single project's metrics from cache."""
        metrics = self._get_cached_metrics().get(project_id)
        if metrics is None:
            metrics = self.store.project_metrics(project_id)
        return {k: v for k, v in metrics.items()
                if k in ["activeTasks", "doneTasks", "totalTasks", "snapshots", "storedTokens", "loadedTokens", "tokenSavings"]}

    def _project_metrics_list(self) -> list[dict[str, Any]]:
        """Dashboard list. The expensive token-counting metrics are TTL-cached
        (see __init__); category/gh_state are recomputed per poll so a scan that
        changed a repo's archived/deleted state is visible immediately."""
        cached_metrics = self._get_cached_metrics()
        archived_names = self._archived_repo_names()
        # Root directory names to exclude from project list
        root_names = {Path(r.container).name for r in self.cfg.roots} | {Path(r.host).name for r in self.cfg.roots}
        out = []
        for p in self.store.list_projects():
            if p["name"] in root_names:
                continue
            pid = int(p["id"])
            metrics = cached_metrics.get(pid)
            if metrics is None:
                metrics = self.store.project_metrics(pid)
            out.append({
                "name": p["name"],
                "host_path": p["host_path"],
                "status": p["status"],
                "gh_repo": p.get("gh_repo"),
                "gh_state": p.get("gh_state"),
                "category": self._project_category(p, archived_names),
                "workspace": p.get("workspace"),
                **metrics,
            })
        return out

    def _github_config_view(self) -> dict[str, Any]:
        info = GithubClient(self.cfg.github.token).token_info()
        return {
            "accounts": self.cfg.github.accounts,
            "extended": self.cfg.github.extended,
            "include_forks": self.cfg.github.include_forks,
            "include_archived": self.cfg.github.include_archived,
            "scan_interval_hours": self.cfg.github.scan_interval_hours,
            "stale_days": self.cfg.github.stale_days,
            "token": info,
        }

    # ---------- Supermemory auto-update helpers ----------

    def _sm_current_version(self) -> str:
        import re
        try:
            text = Path("/app/supermemory_server.py").read_text(encoding="utf-8")
        except Exception:
            try:
                text = (Path(__file__).parent.parent / "supermemory_server.py").read_text(encoding="utf-8")
            except Exception:
                return "unknown"
        m = re.search(r'version="([^"]+)"', text)
        return m.group(1) if m else "unknown"

    def _sm_latest_version(self) -> tuple[str | None, str | None]:
        import json
        try:
            release_bytes = _download_no_redirect(
                "https://api.github.com/repos/spupuz/Omnistate/releases/latest",
                timeout=10,
            )
            data = json.loads(release_bytes)
            tag = data.get("tag_name", "").lstrip("v")
            # Validate tag name to prevent path traversal in the constructed URL
            import re
            if not re.fullmatch(r"[A-Za-z0-9._-]+", data.get("tag_name", "")):
                return None, None
            raw_url = f"https://raw.githubusercontent.com/spupuz/Omnistate/{data.get('tag_name', 'main')}/supermemory_server.py"
            text = _download_no_redirect(raw_url, timeout=10).decode("utf-8")
            import re
            m = re.search(r'version="([^"]+)"', text)
            ver = m.group(1) if m else tag
            return ver, raw_url
        except Exception:
            return None, None

    def _check_supermemory_update(self) -> dict[str, Any] | None:
        try:
            current = self._sm_current_version()
            latest, url = self._sm_latest_version()
            return {
                "current": current,
                "latest": latest,
                "update_available": bool(latest and latest != current),
                "download_url": url,
            }
        except Exception:
            return None

    # ---------- routes ----------

    def _setup_routes(self) -> None:
        app = self.fastapi

        @app.get("/output.css")
        async def output_css():
            file_path = Path(__file__).parent.parent / "public" / "output.css"
            if file_path.exists():
                return Response(content=file_path.read_text(), media_type="text/css")
            else:
                return Response(content="", media_type="text/css", status_code=404)

        @app.middleware("http")
        async def _structured_log(request: Request, call_next):
            """Structured JSON access log."""
            start = time.time()
            response = await call_next(request)
            duration = round(time.time() - start, 4)
            log_entry = {
                "time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "duration_ms": round(duration * 1000, 2),
                "client": request.client.host if request.client else None,
            }
            logging.getLogger("omnistate.access").info(json.dumps(log_entry))
            return response

        @app.middleware("http")
        async def _auth_required(request, call_next):
            """Optional network auth (OMNISTATE_AUTH_TOKEN): everything reachable
            from the LAN must present a Bearer token when one is configured.

            - GET / (static dashboard shell) and /health stay open so the
              healthcheck and the token prompt still work.
            - /api/* requires the header on every call.
            - /mcp is checked at session creation (POST without an
              Mcp-Session-Id); follow-ups on an already-authenticated session
              pass without resending the header.

            If `dashboard_auth=False` (via OMNISTATE_DASHBOARD_AUTH=0), the
            dashboard routes (/, /favicon.*, /manifest.json, /output.css)
            are accessible without a token. The dashboard's API calls will
            still require auth unless the request appears to originate from
            the dashboard itself (Accept: text/html or Referer from same origin).
            """
            token = self.cfg.auth_token
            if not token:
                return await call_next(request)
            path = request.url.path
            # Always open: health, favicon, manifest, CSS
            if path in ("/", "/health", "/favicon.svg", "/favicon.ico", "/manifest.json", "/output.css"):
                return await call_next(request)
            # Dashboard static assets and UI: open if dashboard_auth disabled
            if not self.cfg.dashboard_auth:
                # Allow dashboard shell and its static assets
                if path == "/" or path.startswith("/favicon") or path == "/manifest.json" or path == "/output.css":
                    return await call_next(request)
                # For API calls from browser (dashboard), allow if they look like
                # a browser request (Accept: text/html or Referer from same origin)
                accept = request.headers.get("accept", "")
                referer = request.headers.get("referer", "")
                host = request.headers.get("host", "")
                # Referer uses an exact netloc comparison: a crafted referer such
                # as http://host.evil.com must not prefix-match host, and an
                # empty host must not let an arbitrary https referer through.
                is_browser = "text/html" in accept or _same_origin_referer(referer, host)
                if is_browser and path.startswith("/api/"):
                    return await call_next(request)
            protected = path.startswith("/api/") or path.startswith("/mcp")
            if not protected:
                return await call_next(request)
            provided = request.headers.get("authorization", "")
            expected = f"Bearer {token}"
            if not hmac.compare_digest(provided, expected):
                return JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return await call_next(request)

        @app.middleware("http")
        async def _security_headers(request, call_next):
            response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline' https://cdn.tailwindcss.com https://fonts.googleapis.com https://cdn.jsdelivr.net; "
                "font-src 'self' data: https://fonts.gstatic.com https://frontend-cdn.perplexity.ai; "
                "img-src 'self' data: https:; "
                "connect-src 'self' https:; "
                "frame-ancestors 'none'; "
                "base-uri 'self'; "
                "form-action 'self'"
            )
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
            response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
            response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
            return response

        @app.middleware("http")
        async def _rate_limit(request: Request, call_next):
            """Simple IP-based rate limiter for /api/* and /mcp."""
            path = request.url.path
            if not (path.startswith("/api/") or path == "/mcp"):
                return await call_next(request)
            client = request.client.host or "unknown"
            now = time.time()
            with self._rate_limit_lock:
                window = self._rate_limit_store.get(client, [])
                window = [t for t in window if now - t < self.RATE_LIMIT_WINDOW]
                if len(window) >= self.RATE_LIMIT_MAX_REQUESTS:
                    return JSONResponse(
                        {"error": "rate limited"},
                        status_code=429,
                        headers={"Retry-After": str(int(self.RATE_LIMIT_WINDOW))},
                    )
                window.append(now)
                self._rate_limit_store[client] = window
                # cleanup stale IPs to prevent unbounded growth
                if len(self._rate_limit_store) > 5000:
                    cutoff = now - self.RATE_LIMIT_WINDOW * 2
                    stale = [ip for ip, w in self._rate_limit_store.items() if w and w[-1] < cutoff]
                    for ip in stale:
                        del self._rate_limit_store[ip]
            return await call_next(request)

        @app.middleware("http")
        async def _request_size(request: Request, call_next):
            """Reject oversized JSON bodies (>1MB)."""
            content_length = request.headers.get("content-length")
            try:
                if content_length and int(content_length) > 1_000_000:
                    return JSONResponse({"error": "payload too large"}, status_code=413)
                if not content_length:
                    body = await request.body()
                    if len(body) > 1_000_000:
                        return JSONResponse({"error": "payload too large"}, status_code=413)
            except (ValueError, TypeError):
                return JSONResponse({"error": "invalid content-length"}, status_code=400)
            return await call_next(request)

        @app.middleware("http")
        async def _no_store_api(request, call_next):
            """Never let a browser/proxy cache the dashboard API: a scan must be
            visible immediately after it finishes (stale PR counts otherwise)."""
            response = await call_next(request)
            if request.url.path.startswith("/api/") or request.url.path == "/health":
                response.headers["Cache-Control"] = "no-store, must-revalidate"
                response.headers["Pragma"] = "no-cache"
            return response

        @app.get("/", response_class=HTMLResponse)
        def index() -> Response:
            fallback = f"<h1>OmniState v{get_version()}</h1>"
            if not DASHBOARD_DIR.exists() or not any(DASHBOARD_DIR.glob("*.html")):
                return HTMLResponse(fallback)
            # Assemble the dashboard from its split component files (sorted by
            # filename) so the single-page behaviour is preserved while the
            # source stays maintainable.
            html = "".join(p.read_text(encoding="utf-8") for p in sorted(DASHBOARD_DIR.glob("*.html")))
            ver = get_version()
            # Replace hardcoded badge with real version (keeps dashboard.html static for dev)
            html = html.replace('data-version="v2"', f'data-version="v{ver}"').replace('>v2</span>', f'>v{ver}</span>', 1)
            resp = HTMLResponse(html)
            resp.headers["Cache-Control"] = "no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
            return resp

        @app.get("/favicon.svg")
        def favicon_svg() -> Response:
            p = Path(__file__).parent / "favicon.svg"
            return Response(p.read_text(encoding="utf-8"), media_type="image/svg+xml") if p.exists() else Response(status_code=404)

        @app.get("/manifest.json")
        def manifest_json() -> Response:
            p = Path(__file__).parent / "manifest.json"
            return Response(content=p.read_text() if p.exists() else "{}", media_type="application/json")

        @app.get("/favicon.ico")
        def favicon_ico() -> Response:
            # Serve the SVG for the legacy path too (browsers accept it via the
            # <link rel=icon> in the dashboard head).
            p = Path(__file__).parent / "favicon.svg"
            return Response(p.read_text(encoding="utf-8"), media_type="image/svg+xml") if p.exists() else Response(status_code=404)

        @app.get("/health")
        def health() -> dict[str, Any]:
            return {"status": "ok", "version": get_version(), "data_dir": str(self.cfg.data_dir)}

        @app.get("/api/version")
        def api_version() -> dict[str, Any]:
            return {"version": get_version()}

        @app.get("/api/projects")
        def api_projects(category: str = "all") -> list[dict[str, Any]]:
            items = self._project_metrics_list()
            cat = (category or "all").strip().lower()
            if cat in ("active", "archived", "deleted"):
                return [p for p in items if p.get("category") == cat]
            return items

        @app.post("/api/register")
        def api_register(body: dict[str, Any]) -> dict[str, Any]:
            host_path = (body.get("path") or "").strip()
            if not host_path:
                return JSONResponse({"error": "path required"}, status_code=400)
            root = self.cfg.resolve_host_root(host_path)
            if root is None:
                return JSONResponse(
                    {"error": f"path '{host_path}' is outside the configured roots"}, status_code=400
                )
            container_path = root.host_to_container(host_path)
            project = register_project(self.cfg, self.store, container_path)
            if project is None:
                return JSONResponse({"error": "cannot register project"}, status_code=400)
            self.invalidate_metrics_cache()
            return {"registered": True, "project": project}

        @app.post("/api/discover")
        def api_discover() -> dict[str, Any]:
            registered = self.run_discovery()
            return {"registered": registered}

        @app.get("/api/projects/{name}")
        def api_project(name: str) -> dict[str, Any]:
            row = self.store.get_project(name)
            if row is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            entries = self.store.memory_for_project(int(row["id"]), limit=50)

            return {
                "project": row,
                "category": self._project_category(row, self._archived_repo_names()),
                "metrics": self.get_project_metrics(int(row["id"])),
                "memory": entries,
            }

        @app.post("/api/projects/{name}/remove")
        def api_project_remove(name: str) -> dict[str, Any]:
            row = self.store.get_project(name)
            if row is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            self.store.mark_project_removed(name)
            self.invalidate_metrics_cache()
            return {"removed": name, "status": "removed"}

        @app.post("/api/projects/{name}/archive")
        def api_project_archive(name: str) -> dict[str, Any]:
            row = self.store.get_project(name)
            if row is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            self.store.set_project_gh_state(name, "archived")
            self.invalidate_metrics_cache()
            return {"archived": name, "status": "archived"}

        @app.post("/api/projects/{name}/restore")
        def api_project_restore(name: str) -> dict[str, Any]:
            row = self.store.get_project(name)
            if row is None:
                return JSONResponse({"error": "not found"}, status_code=404)
            self.store.set_project_gh_state(name, "active")
            self.invalidate_metrics_cache()
            return {"restored": name, "status": "active"}

        @app.post("/api/projects/merge")
        def api_project_merge(body: dict[str, Any]) -> dict[str, Any]:
            source = (body.get("source") or "").strip()
            target = (body.get("target") or "").strip()
            if not source or not target:
                return JSONResponse({"error": "source and target required"}, status_code=400)
            if source == target:
                return JSONResponse({"error": "source and target must differ"}, status_code=400)
            if self.store.get_project(source) is None or self.store.get_project(target) is None:
                return JSONResponse({"error": "project not found"}, status_code=404)
            try:
                result = self.store.merge_projects(source, target)
            except ValueError as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            self.invalidate_metrics_cache()
            return result

        @app.get("/api/workspaces")
        def api_workspaces() -> list[dict[str, Any]]:
            return self.store.list_workspaces()

        @app.get("/api/workspaces/{name}/projects")
        def api_workspace_projects(name: str) -> list[dict[str, Any]]:
            ws = self.store.get_workspace(name)
            if ws is None:
                return JSONResponse({"error": "workspace not found"}, status_code=404)
            return self.store.get_projects_in_workspace(name)

        @app.get("/api/memory")
        def api_memory(q: str = "", project: str = "", scope: str = "all", limit: int = 20,
                       startDate: str = "", endDate: str = "", include_outdated: bool = False,
                       tags: str = "", cursor: str = "") -> Any:
            # Without a cursor this still returns a plain list (legacy shape).
            return self.store.search_memory(
                q, project=project or None, scope=scope, limit=limit,
                cursor=cursor or None, paginate=bool(cursor),
                start_date=startDate or None, end_date=endDate or None,
                include_outdated=include_outdated,
                tags=tags.split(",") if tags else None,
            )

        @app.get("/api/memory/recent")
        def api_memory_recent(project: str = "", limit: int = 10,
                              include_outdated: bool = False) -> list[dict[str, Any]]:
            return self.store.list_recent_memories(limit=limit, project=project or None,
                                                  include_outdated=include_outdated)

        @app.post("/api/memory/{mem_id}/reinforce")
        def api_memory_reinforce(mem_id: int, body: dict[str, Any]) -> dict[str, Any]:
            signal = (body.get("signal") or "").strip()
            reason = (body.get("reason") or "").strip()
            try:
                result = self.store.reinforce_memory(mem_id, signal, reason)
            except ValueError as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            self.invalidate_metrics_cache()
            return result

        @app.delete("/api/memory/{mem_id}")
        def api_memory_forget(mem_id: int, reason: str = "") -> dict[str, Any]:
            ok = self.store.delete_memory(mem_id, reason=reason)
            if not ok:
                return JSONResponse({"error": "memory not found"}, status_code=404)
            self.invalidate_metrics_cache()
            return {"deleted": True, "memory_id": mem_id}

        @app.get("/api/memory/export")
        def api_memory_export(name: str = "") -> dict[str, Any]:
            # Timestamped by default so repeated "Export All" clicks never collide.
            # The store still validates that the path stays inside the data dir.
            from datetime import datetime, timezone
            import uuid
            fname = name or f"memory-export-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}.json"
            return self.store.export_memories(fname)

        @app.get("/api/memory/export-markdown")
        def api_memory_export_markdown() -> dict[str, Any]:
            return self.store.export_memories_markdown("memory-export")

        @app.get("/api/memory/{mem_id}/feedback")
        def api_memory_feedback(mem_id: int) -> list[dict[str, Any]]:
            return self.store.memory_feedback_for(mem_id)

        @app.get("/api/shared")
        def api_shared() -> list[dict[str, Any]]:
            return self.store.shared_memory()

        @app.post("/api/shared")
        def api_shared_add(body: dict[str, Any]) -> dict[str, Any]:
            text = (body.get("text") or "").strip()
            if not text:
                return JSONResponse({"error": "text required"}, status_code=400)
            tags = [t.strip() for t in (body.get("tags") or "").split(",") if t.strip()]
            mem_id = self.store.add_memory(
                project_id=None, scope="shared", kind="note", title=text[:120], content=text, tags=tags
            )
            self.invalidate_metrics_cache()
            return {"memory_id": mem_id, "scope": "shared"}

        @app.delete("/api/shared/{mem_id}")
        def api_shared_delete(mem_id: int) -> dict[str, Any]:
            row = self.store.get_memory(mem_id)
            if row is None or row.get("scope") != "shared":
                return JSONResponse({"error": "shared entry not found"}, status_code=404)
            self.store.delete_memory(mem_id)
            self.invalidate_metrics_cache()
            return {"deleted": True, "memory_id": mem_id}

        @app.get("/api/handoffs")
        def api_handoffs(project: str = "") -> list[dict[str, Any]]:
            return self.store.handoffs(project=project or None)

        @app.post("/api/handoffs")
        def api_handoffs_add(body: dict[str, Any]) -> dict[str, Any]:
            project = (body.get("project") or "").strip()
            if not project:
                return JSONResponse({"error": "project required"}, status_code=400)
            row = self.store.get_project(project)
            if row is None:
                return JSONResponse({"error": "project not found"}, status_code=404)
            def _parse(s: str) -> list[str]:
                return [x.strip() for x in (s or "").splitlines() if x.strip()]
            mem_id = self.store.memory_handoff(
                project_id=int(row["id"]),
                current_state=body.get("current_state") or "",
                completed=_parse(body.get("completed")),
                next_steps=_parse(body.get("next_steps")),
                risks=_parse(body.get("risks")),
                validation=_parse(body.get("validation")),
            )
            self.invalidate_metrics_cache()
            return {"handoff_id": mem_id, "project": project}

        @app.get("/api/backups")
        def api_backups() -> list[dict[str, Any]]:
            import sqlite3
            from datetime import datetime, timezone
            p = self.cfg.data_dir / "backups"
            if not p.exists():
                return []
            out = []
            for f in sorted(p.glob("index_*.db"), reverse=True)[:7]:
                stat = f.stat()
                conn = sqlite3.connect(f"{f.resolve().as_uri()}?mode=ro", uri=True)
                mems = conn.execute("SELECT COUNT(*) FROM memory").fetchone()[0]
                conn.close()
                out.append({
                    "file": f.name,
                    "date": f.name.replace("index_", "").replace(".db", ""),
                    "size_mb": round(stat.st_size / 1024 / 1024, 2),
                    "memories": mems,
                    "mtime": datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%Y-%m-%d %H:%M"),
                })
            return out

        @app.post("/api/backups/create")
        def api_backup_create() -> dict[str, Any]:
            """Create a new DB backup (SHA-256 checksum + rotation per config)."""
            info = self.store.db_backup(retention_days=self.cfg.backup_retention_days)
            return info

        @app.post("/api/backups/maintain")
        def api_backup_maintain(body: dict[str, Any] | None = None) -> dict[str, Any]:
            """Compact the DB (WAL checkpoint + VACUUM) and purge stale audit rows."""
            body = body or {}
            try:
                purge_days = int(body.get("purge_days", 90))
                purge_exposures_days = int(body.get("purge_exposures_days", 60))
            except (ValueError, TypeError):
                return JSONResponse({"error": "purge_days/purge_exposures_days must be integers"}, status_code=400)
            return self.store.db_maintenance(
                vacuum=bool(body.get("vacuum", True)),
                purge_days=purge_days,
                purge_exposures_days=purge_exposures_days,
            )

        @app.get("/api/metrics")
        def api_metrics_route() -> dict[str, Any]:
            stats = self.store.stats()
            metrics_list = self._project_metrics_list()
            active = sum(1 for p in metrics_list if p["category"] == "active")
            return {
                "db_path": str(self.store.db_path),
                "writable": self.store.db_path.parent.exists(),
                "projects_active": active,
                "projects_total": len(metrics_list),
                "memory_entries": stats["memoryEntries"],
                "gh_scans": stats["ghScans"],
                "version": get_version(),
            }

        @app.get("/metrics")
        def metrics_prometheus() -> Response:
            """Prometheus-style metrics endpoint."""
            stats = self.store.stats()
            metrics_list = self._project_metrics_list()
            active = sum(1 for p in metrics_list if p["category"] == "active")
            lines = [
                "# HELP omnistate_projects_active Number of active projects",
                "# TYPE omnistate_projects_active gauge",
                f"omnistate_projects_active {active}",
                "# HELP omnistate_memory_entries Total memory entries",
                "# TYPE omnistate_memory_entries gauge",
                f"omnistate_memory_entries {stats['memoryEntries']}",
                "# HELP omnistate_gh_scans Total GitHub scans",
                "# TYPE omnistate_gh_scans counter",
                f"omnistate_gh_scans {stats['ghScans']}",
                "# HELP omnistate_version Server version",
                "# TYPE omnistate_version gauge",
                f'omnistate_version{{version="{get_version()}"}} 1',
            ]
            return Response(content="\n".join(lines) + "\n", media_type="text/plain")

        @app.get("/api/stats")
        def api_stats() -> dict[str, Any]:
            stats = self.store.stats()
            # "Progetti" = only truly active ones: excludes removed paths and
            # projects matching a GitHub repo flagged archived in the latest scan.
            metrics_list = self._project_metrics_list()
            stats["projects"] = sum(
                1 for p in metrics_list if p["category"] == "active"
            )

            stored_tokens = sum(p["storedTokens"] for p in metrics_list if p["category"] == "active")
            loaded_tokens = sum(p["loadedTokens"] for p in metrics_list if p["category"] == "active")
            stats["tokenSavings"] = max(0, stored_tokens - loaded_tokens)
            stats["storedTokens"] = stored_tokens
            stats["loadedTokens"] = loaded_tokens
            # Include backup count from /data/backups (not from DB — separate from metrics)
            stats["backups"] = len(list((self.cfg.data_dir / "backups").glob("index_*.db"))) if (self.cfg.data_dir / "backups").exists() else 0
            return stats

        # ---- GitHub PR Health ----

        @app.post("/api/github/scan")
        def api_github_scan(body: dict[str, Any] | None = None) -> dict[str, Any]:
            body = body or {}
            try:
                scan_id, summary = self.run_github_scan(
                    accounts=body.get("accounts"),
                    extended=body.get("extended"),
                    include_forks=body.get("include_forks"),
                    include_archived=body.get("include_archived"),
                )
            except (ValueError, RuntimeError) as e:
                return JSONResponse({"error": str(e)}, status_code=400)
            except Exception as e:  # noqa: BLE001
                return JSONResponse({"error": str(e)}, status_code=502)
            return {"scan_id": scan_id, **summary}

        @app.get("/api/github/metrics")
        def api_github_metrics() -> dict[str, Any]:
            scan = self.store.latest_gh_scan()
            if scan is None:
                return {"error": "no scans yet"}
            prev = self.store.one("SELECT * FROM gh_scans ORDER BY id DESC LIMIT 1 OFFSET 1")
            return {**scan, "delta_vs_previous": (scan["total_prs"] - prev["total_prs"]) if prev else None}

        @app.get("/api/github/delta")
        def api_github_delta() -> dict[str, Any]:
            scans = self.store.gh_history(limit=2)
            if len(scans) < 2:
                return {"error": "need at least two scans"}
            latest, prev = scans[-1], scans[-2]
            return {
                "latest": latest["timestamp"],
                "previous": prev["timestamp"],
                "delta_prs": latest["total_prs"] - prev["total_prs"],
                "delta_repos": latest["total_repos"] - prev["total_repos"],
            }

        @app.get("/api/github/history")
        def api_github_history(top_n: int = 5, limit: int = 30) -> dict[str, Any]:
            scans = self.store.gh_history(limit=limit)
            trend = [{"timestamp": s["timestamp"], "total_prs": s["total_prs"]} for s in scans]
            per_repo = self.store.gh_per_repo_trend(top_n=top_n, limit=limit)
            return {"trend": trend, "per_repo": per_repo}

        @app.get("/api/github/repos")
        def api_github_repos(scan_id: int = 0) -> list[dict[str, Any]]:
            scan = self.store.latest_gh_scan()
            if scan is None:
                return []
            return self.store.gh_scan_repos(scan_id or int(scan["id"]))

        @app.get("/api/github/authors")
        def api_github_authors(limit: int = 10) -> list[dict[str, Any]]:
            return self.store.gh_top_authors(limit=limit)

        @app.get("/api/github/labels")
        def api_github_labels(limit: int = 10) -> list[dict[str, Any]]:
            return self.store.gh_top_labels(limit=limit)

        @app.get("/api/github/config")
        def api_github_config() -> dict[str, Any]:
            return self._github_config_view()

        @app.post("/api/github/config")
        def api_github_config_save(body: dict[str, Any]) -> dict[str, Any]:
            """Save GitHub configuration (accounts, token, scan settings)."""
            # Validate and extract accounts
            accounts = body.get("accounts")
            if accounts is not None:
                if not isinstance(accounts, list):
                    return JSONResponse({"error": "accounts must be a list"}, status_code=400)
                accounts = [a.strip() for a in accounts if isinstance(a, str) and a.strip()]
                self.cfg.github.accounts = accounts

            # Optional fields
            for field_name in ("token", "extended", "include_forks", "include_archived",
                               "scan_interval_hours", "stale_days"):
                if field_name in body:
                    value = body[field_name]
                    if field_name == "token":
                        token_value = str(value or "").strip()
                        if token_env_ref(token_value):
                            return JSONResponse(
                                {"error": "token looks like an env-var placeholder, not a real token"},
                                status_code=400,
                            )
                        if token_value:
                            info = GithubClient(token_value, stale_days=self.cfg.github.stale_days).token_info()
                            if not info.get("valid"):
                                status = info.get("status") or info.get("error") or "unknown"
                                return JSONResponse(
                                    {"error": f"token rejected by GitHub ({status})"},
                                    status_code=400,
                                )
                        self.cfg.github.token = token_value
                    elif field_name in ("extended", "include_forks", "include_archived"):
                        self.cfg.github.__dict__[field_name] = bool(value)
                    elif field_name in ("scan_interval_hours", "stale_days"):
                        try:
                            self.cfg.github.__dict__[field_name] = int(value)
                        except (ValueError, TypeError):
                            return JSONResponse({f"error": f"{field_name} must be an integer"}, status_code=400)

            # Persist to config.json
            from .config import save_config
            save_config(self.cfg)

            return {"saved": True, "config": self._github_config_view()}

        # ---------- Supermemory auto-update ----------

        @app.get("/api/supermemory/update-check")
        def api_supermemory_update_check() -> dict[str, Any]:
            info = self._check_supermemory_update()
            if info is None:
                return {"error": "Failed to check for updates"}
            return info

        @app.post("/api/supermemory/update")
        def api_supermemory_update() -> dict[str, Any]:
            info = self._check_supermemory_update()
            if not info or not info.get("update_available"):
                return {"message": "No update available", "current": info.get("current") if info else "unknown"}
            url = info.get("download_url")
            if not url:
                return {"error": "No download URL available"}
            # Validate download URL host to prevent SSRF / arbitrary code execution
            from urllib.parse import urlparse
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.netloc not in ("raw.githubusercontent.com", "github.com"):
                return {"error": "Untrusted download URL"}
            try:
                new_content = _download_no_redirect(url, timeout=30)[: 10 * 1024 * 1024 + 1]
                if len(new_content) > 10 * 1024 * 1024:
                    return {"error": "Downloaded update exceeds size limit"}
                # Write to temp file first, then atomically replace
                target = Path("/app/supermemory_server.py")
                backup = target.with_suffix(".bak")
                try:
                    if target.exists():
                        target.rename(backup)
                except Exception:
                    pass
                tmp = target.with_suffix(".tmp")
                tmp.write_bytes(new_content)
                tmp.replace(target)
                # Clean up backup
                try:
                    backup.unlink(missing_ok=True)
                except Exception:
                    pass
                # Attempt to restart the Supermemory server process
                try:
                    import subprocess, signal
                    # Find and kill the running supermemory_server.py process
                    subprocess.run(["pkill", "-f", "supermemory_server.py"], capture_output=True, timeout=5)
                    time.sleep(1)
                    # Restart it
                    subprocess.Popen(
                        ["python3", str(target)],
                        stdout=open("/tmp/supermemory.log", "a"),
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                except Exception as e:
                    self.logger.warning(f"Failed to restart Supermemory server: {e}")
                    return {"message": "Update applied but restart failed", "version": info.get("latest"), "restart_required": True, "restart_error": str(e)}
                return {"message": "Update applied and server restarted", "version": info.get("latest"), "restart_required": False}
            except Exception as e:
                return {"error": f"Update failed: {e}"}

        # ---------- Supermemory bridge ----------

        def _sm_enabled() -> tuple[bool, str | None]:
            if not self.cfg.supermemory.enabled:
                return False, "Supermemory integration is disabled. Set SUPERMEMORY_ENABLED=1."
            if not self.cfg.supermemory.api_key:
                return False, "Supermemory API key not configured. Set SUPERMEMORY_API_KEY."
            return True, None

        def _sm_client() -> SupermemoryClient:
            return SupermemoryClient(self.cfg)

        @app.get("/api/supermemory/status")
        def api_supermemory_status() -> dict[str, Any]:
            client = _sm_client()
            enabled, err = _sm_enabled()
            return {
                "enabled": self.cfg.supermemory.enabled,
                "api_key_configured": bool(self.cfg.supermemory.api_key),
                "base_url": self.cfg.supermemory.base_url,
                "api_version": self.cfg.supermemory.api_version,
                "default_space": self.cfg.supermemory.default_space,
                "status": "configured" if enabled else "not_configured",
                "error": err,
            }

        @app.get("/api/supermemory/search")
        def api_supermemory_search(
            q: str = "",
            namespace: str = "",
            limit: int = 10,
            scope: str = "shared",
            search_mode: str = "hybrid",
        ) -> dict[str, Any]:
            enabled, err = _sm_enabled()
            if not enabled:
                return JSONResponse({"error": err}, status_code=400)
            client = _sm_client()
            try:
                if (q or "").strip():
                    result = client.search(namespace=namespace, query=q, limit=limit, search_mode=search_mode)
                else:
                    result = client.list_memories(namespace=namespace, limit=limit)
            except SupermemoryError as e:
                # Return a user-friendly error rather than 502 when the Supermemory
                # backend is unreachable; the frontend can display a graceful warning.
                return JSONResponse({"error": str(e)}, status_code=502)
            except Exception as e:  # noqa: BLE001
                # Catch connection errors, timeouts, etc. and return a clear message
                # instead of a raw 502 that confuses users.
                return JSONResponse(
                    {"error": f"Supermemory backend unavailable: {e}"},
                    status_code=502,
                )
            result["scope"] = scope
            return result

        @app.get("/api/supermemory/profile")
        def api_supermemory_profile(namespace: str = "") -> dict[str, Any]:
            enabled, err = _sm_enabled()
            if not enabled:
                return JSONResponse({"error": err}, status_code=400)
            client = _sm_client()
            try:
                return client.profile(namespace=namespace)
            except SupermemoryError as e:
                return JSONResponse({"error": str(e)}, status_code=502)
            except Exception as e:  # noqa: BLE001
                return JSONResponse(
                    {"error": f"Supermemory backend unavailable: {e}"},
                    status_code=502,
                )

        @app.post("/api/supermemory/add")
        def api_supermemory_add(body: dict[str, Any] | None = None) -> dict[str, Any]:
            body = body or {}
            enabled, err = _sm_enabled()
            if not enabled:
                return JSONResponse({"error": err}, status_code=400)
            client = _sm_client()
            try:
                return client.add(
                    namespace=body.get("namespace", "") or "",
                    content=body.get("content", ""),
                    title=body.get("title", "") or "",
                    tags=body.get("tags", "") or "",
                    source=body.get("source", "") or "",
                    metadata=body.get("metadata"),
                )
            except SupermemoryError as e:
                return JSONResponse({"error": str(e)}, status_code=502)
            except Exception as e:  # noqa: BLE001
                return JSONResponse(
                    {"error": f"Supermemory backend unavailable: {e}"},
                    status_code=502,
                )

        @app.post("/api/supermemory/sync")
        def api_supermemory_sync(body: dict[str, Any] | None = None) -> dict[str, Any]:
            body = body or {}
            enabled, err = _sm_enabled()
            if not enabled:
                return JSONResponse({"error": err}, status_code=400)
            client = _sm_client()
            try:
                return client.sync_from_store(
                    self.store,
                    project=body.get("project", "") or "",
                    namespace=body.get("namespace", "") or "",
                    limit=int(body.get("limit", 50)),
                )
            except SupermemoryError as e:
                return JSONResponse({"error": str(e)}, status_code=502)
            except Exception as e:  # noqa: BLE001
                return JSONResponse(
                    {"error": f"Supermemory backend unavailable: {e}"},
                    status_code=502,
                )

    def run_supermemory_sync(self) -> dict[str, Any]:
        """Run Supermemory sync from background scheduler."""
        enabled, err = _sm_enabled()
        if not enabled:
            return {"status": "disabled", "error": err}
        client = _sm_client()
        try:
            return client.sync_from_store(self.store)
        except SupermemoryError as e:
            return {"status": "error", "error": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"status": "error", "error": f"Supermemory backend unavailable: {e}"}

        # ---------- hooks endpoints (auto-population via OpenCode plugin) ----------

        @app.post("/api/hooks/remember")
        def api_hooks_remember(body: dict[str, Any]) -> dict[str, Any]:
            """Auto-remember: called by the OpenCode plugin on user prompts."""
            text = (body.get("text") or "").strip()
            if not text:
                return {"remembered": False, "reason": "empty text"}
            scope = body.get("scope", "shared")
            if scope not in ("shared", "project"):
                scope = "shared"
            tags = body.get("tags") or []
            source = body.get("source") or "opencode-session"
            project = (body.get("project") or "").strip()
            if scope == "project" and project:
                row = self.store.get_project(project)
                if row is None:
                    return JSONResponse({"error": "project not found"}, status_code=404)
                pid = int(row["id"])
                mem_id = self.store.add_memory(project_id=pid, scope="project", kind="note",
                                               title=text[:120], content=text, tags=tags, source=source)
            else:
                mem_id = self.store.add_memory(project_id=None, scope="shared", kind="note",
                                               title=text[:120], content=text, tags=tags, source=source)
            self.invalidate_metrics_cache()
            return {"remembered": True, "memory_id": mem_id}

        @app.post("/api/hooks/session/start")
        def api_hooks_session_start(body: dict[str, Any]) -> dict[str, Any]:
            """Auto session-start: called when a new OpenCode session begins."""
            project = (body.get("project") or "").strip()
            if not project:
                return JSONResponse({"error": "project required"}, status_code=400)
            row = self.store.get_project(project)
            if row is None:
                return JSONResponse({"error": "project not found"}, status_code=404)
            ctx = self.store.session_context(int(row["id"]))
            # Return the dict, not a JSON string: FastAPI serializes it once.
            # Returning json.dumps() here produced a double-encoded body that
            # every client (the OpenCode plugin included) could not parse.
            return {"session_started": True, "project": project, **ctx}

        @app.post("/api/hooks/session/snapshot")
        def api_hooks_session_snapshot(body: dict[str, Any]) -> dict[str, Any]:
            """Auto session-snapshot: called on session end/compaction."""
            project = (body.get("project") or "").strip()
            if not project:
                return JSONResponse({"error": "project required"}, status_code=400)
            row = self.store.get_project(project)
            if row is None:
                return JSONResponse({"error": "project not found"}, status_code=404)
            pid = int(row["id"])
            done = self.store.archive_done_tasks(pid)
            content = body.get("summary") or f"Auto-snapshot for {project}."
            chunk_count = self.store.one(
                "SELECT COUNT(*) AS c FROM memory WHERE kind = 'chunk' AND project_id = ?",
                (pid,),
            )["c"]
            chunk_id = self.store.add_memory(
                project_id=pid, scope="project", kind="chunk",
                title=f"Session {chunk_count + 1}",
                content=content[:4000],
            )
            existing = self.store.one(
                "SELECT id FROM memory WHERE project_id = ? AND kind = 'summary' "
                "ORDER BY updated_at DESC LIMIT 1",
                (pid,),
            )
            if body.get("summary", "").strip():
                if existing:
                    self.store.update_memory(int(existing["id"]), content=body["summary"][:4000])
                else:
                    self.store.add_memory(project_id=pid, scope="project", kind="summary",
                                          title="Project Summary", content=body["summary"][:4000])
            elif existing:
                self.store.update_memory(int(existing["id"]))
            self.invalidate_metrics_cache()

            # Auto-sync to Supermemory on session end (if enabled)
            sm_result = {"status": "disabled"}
            if self.cfg.supermemory.enabled and self.cfg.supermemory.sync_on_session_end:
                enabled, err = _sm_enabled()
                if enabled:
                    client = _sm_client()
                    try:
                        sm_result = client.sync_from_store(self.store, project=project, limit=50)
                    except Exception:
                        sm_result = {"status": "error", "error": "Supermemory sync failed"}

            return {"snapshot_created": chunk_id, "archived_tasks": [t["title"] for t in done], "archived_count": len(done), "supermemory_sync": sm_result}

        @app.post("/api/hooks/task/add")
        def api_hooks_task_add(body: dict[str, Any]) -> dict[str, Any]:
            """Auto-task: create a task for a project."""
            project = (body.get("project") or "").strip()
            title = (body.get("title") or "").strip()
            if not project or not title:
                return JSONResponse({"error": "project and title required"}, status_code=400)
            row = self.store.get_project(project)
            if row is None:
                return JSONResponse({"error": "project not found"}, status_code=404)
            mem_id = self.store.add_memory(
                project_id=int(row["id"]), scope="project", kind="task",
                title=title[:120], content=json.dumps({"title": title, "status": "todo"}),
            )
            self.invalidate_metrics_cache()
            return {"task_id": mem_id, "status": "todo"}

        @app.post("/api/hooks/task/update")
        def api_hooks_task_update(body: dict[str, Any]) -> dict[str, Any]:
            """Auto-task update: change task status."""
            project = (body.get("project") or "").strip()
            task_id = body.get("task_id")
            status = (body.get("status") or "").strip()
            if not project or task_id is None or status not in ("todo", "in_progress", "done"):
                return JSONResponse({"error": "project, task_id, valid status required"}, status_code=400)
            row = self.store.get_project(project)
            if row is None:
                return JSONResponse({"error": "project not found"}, status_code=404)
            mem = self.store.get_memory(task_id)
            if mem is None or mem.get("project_id") != int(row["id"]):
                return JSONResponse({"error": "task not found in this project"}, status_code=404)
            try:
                meta = json.loads(mem["content"])
            except Exception:
                meta = {"title": mem.get("title", "")}
            meta["status"] = status
            self.store.update_memory(task_id, json.dumps(meta), title=meta.get("title"))
            self.invalidate_metrics_cache()
            return {"task_id": task_id, "status": status}

    # ---------- background work ----------

    def sweep_missing_projects(self) -> list[str]:
        """Mark active projects whose path no longer exists as 'removed' (dashboard 'Deleted').

        A project is only evaluated when its mounted root is available, so a
        temporary mount failure never mass-marks projects as deleted.
        """
        marked: list[str] = []
        for p in self.store.list_projects():
            if p["status"] != "active":
                continue
            cp = p.get("container_path") or ""
            if not cp:
                continue
            root = next(
                (r for r in self.cfg.roots
                 if cp == r.container or cp.startswith(r.container.rstrip("/") + "/")),
                None,
            )
            if root is None or not Path(root.container).exists():
                continue
            if not Path(cp).exists():
                self.store.set_project_status(p["name"], "removed")
                marked.append(p["name"])
        return marked

    def run_discovery(self) -> list[str]:
        found_projects, found_workspaces = discover_projects_and_workspaces(self.cfg)
        registered = []
        discovered_names = set()
        
        # Register workspaces first
        for ws in found_workspaces:
            host_path = self.cfg.to_host_path(str(ws))
            if host_path:
                self.store.upsert_workspace(ws.name, host_path, str(ws))
        
        # Build a map of project container_path -> workspace_name
        project_workspace: dict[str, str] = {}
        for ws in found_workspaces:
            # All projects under this workspace directory belong to it
            for proj in found_projects:
                try:
                    if proj.is_relative_to(ws):
                        project_workspace[str(proj)] = ws.name
                except ValueError:
                    pass
        
        # Register projects and assign to workspaces
        for p in found_projects:
            discovered_names.add(p.name)
            existing = self.store.get_project(p.name)
            workspace = project_workspace.get(str(p))
            project = register_project(self.cfg, self.store, str(p))
            if project and workspace:
                # Update project with workspace
                self.store.upsert_project(project["name"], project["host_path"], project["container_path"],
                                          gh_repo=project.get("gh_repo"), workspace=workspace)
            if project:
                # Auto-import legacy v1 memory (DESIGN §6): for newly discovered
                # projects AND for registered projects that still have no memory.
                has_legacy = any((p / m).exists() for m in ("chunks", "tasks-history.json", "project-summary.md"))
                needs_import = (
                    self.cfg.auto_import_legacy
                    and has_legacy
                    and (existing is None or not self.store.memory_for_project(int(project["id"]), limit=1))
                )
                if needs_import:
                    try:
                        import_legacy(self.cfg, self.store, str(p))
                    except Exception:
                        pass
                registered.append(project["name"])

        # FIX: Update last_indexed_at for ALL registered projects under the roots,
        # even if not discovered this run (e.g., no markers, moved, or renamed).
        # This ensures auto-reindex happens on every scheduler tick.
        for root in self.cfg.roots:
            try:
                host_root = Path(root.host)
                if host_root.exists():
                    for entry in host_root.iterdir():
                        if entry.is_dir() and not entry.name.startswith("."):
                            cp = root.host_to_container(str(entry))
                            if cp:
                                proj = self.store.get_project(entry.name)
                                if proj and proj["name"] not in discovered_names:
                                    self.store.touch_last_indexed(proj["name"])
            except Exception:
                pass

        self.sweep_missing_projects()
        try:
            # FIX: Always touch ALL active projects to keep last_indexed_at current
            # This ensures auto-reindex happens even for existing projects
            self.store.touch_all_last_indexed()
        except Exception:
            pass
        try:
            self.check_projects_github_state()
        except Exception:
            pass  # network issues must never break discovery
        self.invalidate_metrics_cache()
        return registered

    def run_github_scan(
        self,
        accounts: list[str] | None = None,
        extended: bool | None = None,
        include_forks: bool | None = None,
        include_archived: bool | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Run a GitHub scan and persist it. Returns (scan_id, summary with snake_case keys)."""
        account_list = accounts if accounts else list(self.cfg.github.accounts)
        account_list = [a.strip() for a in account_list if a and a.strip()]
        if not account_list:
            raise ValueError("no GitHub accounts configured — add accounts in the dashboard or config.json")
        with self._scan_lock:
            client = GithubClient(self.cfg.github.token, stale_days=self.cfg.github.stale_days)
            result = client.scan(
                account_list,
                extended=self.cfg.github.extended if extended is None else extended,
                include_forks=self.cfg.github.include_forks if include_forks is None else include_forks,
                include_archived=self.cfg.github.include_archived if include_archived is None else include_archived,
            )
            scan_id = self.store.persist_gh_scan(result, account_list)
        # Fresh PR counts must be visible immediately after "Scan now".
        self.invalidate_metrics_cache()
        summary = {
            "method": result["method"],
            "total_repos": result["totalRepos"],
            "total_prs": result["totalPRs"],
        }
        return scan_id, summary

    def start_scheduler(self) -> threading.Thread:
        """Background loop: periodic project discovery + scheduled GitHub scans + Supermemory sync (DESIGN §6, §7b)."""
        def loop() -> None:
            import time
            discovery_interval = max(30, self.cfg.scan_interval_seconds)
            scan_interval = max(1, self.cfg.github.scan_interval_hours) * 3600
            sm_sync_interval = max(1, self.cfg.supermemory.sync_interval_hours) * 3600
            sm_update_check_interval = 3600  # check for updates every hour
            last_scan = 0.0
            last_sm_sync = 0.0
            last_sm_update_check = 0.0
            while not self._stop_event.is_set():
                try:
                    self.run_discovery()
                except Exception:
                    pass
                now = time.time()
                if self.cfg.github.accounts and now - last_scan >= scan_interval:
                    try:
                        self.run_github_scan()
                        last_scan = now
                    except Exception:
                        pass
                if self.cfg.supermemory.enabled and now - last_sm_sync >= sm_sync_interval:
                    try:
                        self.run_supermemory_sync()
                        last_sm_sync = now
                    except Exception:
                        pass
                # Auto-check Supermemory server update
                if self.cfg.supermemory.enabled and now - last_sm_update_check >= sm_update_check_interval:
                    try:
                        info = self._check_supermemory_update()
                        if info and info.get("update_available"):
                            self.logger.info(f"Supermemory server update available: {info['current']} -> {info['latest']}")
                            # Store info somewhere accessible (e.g., store dict or cfg)
                            # For now just log; dashboard can poll /api/supermemory/update-check
                    except Exception as e:
                        self.logger.warning(f"Supermemory update check failed: {e}")
                    last_sm_update_check = now
                try:
                    self.store.scheduled_purge(feedback_days=90, exposures_days=60)
                except Exception:
                    pass
                self._stop_event.wait(discovery_interval)

        thread = threading.Thread(target=loop, daemon=True, name="omnistate-scheduler")
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop_event.set()