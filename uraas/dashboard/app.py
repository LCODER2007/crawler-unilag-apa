import csv
import hashlib
import io
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime

from flask import (
    Flask,
    Response,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_socketio import SocketIO
from sqlalchemy import desc, extract, func, or_
from sqlalchemy.orm import selectinload

from uraas.analytics.engine import analytics
from uraas.config import config
from uraas.dashboard.auth import (
    ADMIN,
    check_credentials,
    clamped_int,
    current_role,
)
from uraas.dashboard.responses import api_error, api_ok, csv_response
from uraas.database import (
    ApiKey,
    Author,
    Collection,
    Community,
    File,
    Item,
    SessionLocal,
    db_year,
    db_year_month,
    init_db,
)
from uraas.production_config import ProductionConfig
from uraas.utils.analytics_cache import analytics_cache
from uraas.utils.pdf_downloader import stored_pdf_exists

# Fail fast on insecure production config before the app even binds.
config.validate()
# Ensure new tables (e.g. related_recommendations, related_discovery_state)
# exist on persistent volumes even if gunicorn starts without scripts/init_db.py.
try:
    init_db()
except Exception as _db_init_exc:
    logging.getLogger(__name__).warning("init_db at import skipped: %s", _db_init_exc)

app = Flask(__name__)
app.config["SECRET_KEY"] = config.DASHBOARD_SECRET_KEY
# Session-cookie hardening applies in every environment (SECURE only where TLS
# is present, i.e. production) so it is not Render-specific.
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=config.is_production(),
)
# Apply production hardening at import time so it also runs under gunicorn
# (the __main__ block below never executes in a WSGI deployment).
ProductionConfig.apply_config(app)

# SocketIO: restrict the handshake to an explicit origin allowlist (no wildcard).
socketio = SocketIO(
    app,
    cors_allowed_origins=config.cors_origins(),
    async_mode="threading",
)
logger = logging.getLogger(__name__)
crawler_process = None
crawler_lock = threading.Lock()

# Rate limiter - in-memory storage (no Redis dep). Limits login to 10 attempts
# per minute to prevent brute-force attacks on admin/viewer credentials.
limiter = Limiter(
    key_func=get_remote_address,
    app=app,
    default_limits=[],  # No global limit; only login is rate-limited.
    storage_uri="memory://",
)

# -- Access control (fail-closed) -------------------------------------------
# Everything is gated by default. Endpoints are authorised by *endpoint name*
# (function name) so path params don't matter and any NEW route is protected
# until explicitly listed here.
#
# PUBLIC_ENDPOINTS - reachable without a session (login page, health, static).
# ADMIN_ENDPOINTS - require role == admin (crawler, mutations, bulk exports,
# staff directory PII). Everything else needs any login.
PUBLIC_ENDPOINTS = {
    "login",
    "logout",
    "health_check",
    "api_version",
    "static",
    "auth_role",
}
ADMIN_ENDPOINTS = {
    "start_crawler",
    "stop_crawler",
    "crawler_status",
    "crawler_sources",
    "flush_analytics_cache",
    "prune_non_sc",
    "test_smtp",
    "recompute_alignment",
    "update_citations",
    "bulk_update_citations",
    "export_csv",
    "export_bibtex",
    "export_special_collections_csv",
    "alignment_export_csv",
    "collaboration_export_csv",
    "citations_velocity_csv",
    "staff_directory",
    "clear_half_and_recrawl",
    "admin_list_api_keys",
    "admin_create_api_key",
    "admin_revoke_api_key",
    "admin_backfill_open_access",
    "admin_backfill_keywords",
    "admin_sync_citation_graph",
    "admin_sync_citation_graphs",
    "admin_docid_backfill",
    "admin_docid_incremental",
    "admin_docid_ingest_record",
    "admin_docid_reclassify",
    "admin_docid_purge_source",
    "admin_docid_related_discover",
    # Also reachable via a valid partner API key (see PARTNER_ENDPOINTS) - # that path is checked earlier in _enforce_authentication and returns
    # before this set is ever consulted. Listing them here only closes the
    # session-cookie path: without this, any logged-in VIEWER (meant to be
    # read-only) could trigger a crawl from a browser, which the API-key
    # gate's own cooldown/scoping was never meant to be the only thing
    # standing between a viewer session and starting a crawl.
    "partner_crawl_start",
    "partner_crawl_status",
}

# Read-only data endpoints external partners (e.g. Africa PID Alliance /
# DOCiD) may reach with a server-to-server API key instead of a browser
# session - see uraas.dashboard.app._check_api_key and
# scripts/manage_api_keys.py. Deliberately a small, explicit allowlist: a
# valid key never grants anything outside it, including ADMIN_ENDPOINTS - # partner keys are read-only by construction, not just by convention.
PARTNER_ENDPOINTS = {
    "get_stats",
    "papers_tree",
    "get_paper",
    "download_paper",
    "export_single_bibtex",
    "special_collections",
    "special_collections_overview",
    "get_university_registry",
    "institution_info",
    "partner_crawl_start",
    "partner_crawl_status",
    # Keywords (uraas.services.keyword_service)
    "keyword_cloud",
    "keyword_search",
    "keyword_coverage_stats",
    "item_keywords",
    "related_keywords",
    # Citations (uraas.services.citation_tracker). The edge list and the
    # per-record counts are reads; syncing the graph is an admin action and
    # stays out of this set, because it fans out to OpenAlex and writes.
    "get_citations",
    "citation_graph",
    "citation_coverage",
    # DOCiD ingest status and the enrichment DOCiD consumes (keywords and
    # citations over their own corpus, addressed by their publication id).
    # Read only - starting an ingest writes and hits the DOCiD API, so that
    # stays admin-only.
    "docid_ingest_coverage",
    "docid_enrichment_one",
    "docid_enrichment_related",
    "docid_enrichment_bulk",
}

# Simple in-memory sliding-window limiter for API-key traffic, separate from
# the IP-keyed `limiter` above (a partner integration calls from a small,
# fixed set of IPs the per-IP limiter wasn't designed to distinguish from
# abuse). Process-local only - fine for a handful of trusted partner keys on
# a single dashboard instance; would need a shared store (e.g. Redis) behind
# multiple worker processes.
_API_KEY_RATE_LIMIT = 120  # requests per rolling 60s window, per key
_api_key_hits: dict[str, list] = {}

# A crawl is nothing like a normal read: it fans out to a dozen third-party
# APIs and can end in real, permanent DOCiD registrations via
# _auto_register_docid(). The general per-key rate limit above (120/min) is
# nowhere near strict enough for that - a separate, much longer per-key
# cooldown applies specifically to triggering one.
_PARTNER_CRAWL_COOLDOWN_S = 600  # 10 minutes between partner-triggered crawls, per key
_partner_crawl_last: dict[str, float] = {}


def _check_api_key():
    """Validate the X-API-Key header against uraas.database.ApiKey.

    Returns (True, partner_name) if valid, unrevoked, in-quota, and the
    caller updates ApiKey.last_used_at as a side effect. Returns
    (False, (response, status)) otherwise, ready to return directly from
    the before_request hook.
    """
    raw_key = request.headers.get("X-API-Key")
    if not raw_key:
        return False, None

    key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    session_db = SessionLocal()
    try:
        row = session_db.query(ApiKey).filter(ApiKey.key_hash == key_hash).first()
        if not row or row.revoked:
            return False, (
                jsonify({"status": "error", "message": "Invalid or revoked API key"}),
                401,
            )

        now = time.time()
        hits = [t for t in _api_key_hits.get(key_hash, []) if now - t < 60]
        if len(hits) >= _API_KEY_RATE_LIMIT:
            return False, (
                jsonify({"status": "error", "message": "Rate limit exceeded"}),
                429,
            )
        hits.append(now)
        _api_key_hits[key_hash] = hits

        row.last_used_at = datetime.utcnow()
        session_db.commit()
        return True, row.name
    finally:
        session_db.close()


# Source prefixes a partner must never be served back. DOCiD pulls records
# from URAAS, and URAAS now ingests records from DOCiD
# (uraas.services.docid_ingest), so a DOCiD record surfacing in the partner
# API would be handed straight back to DOCiD and re-ingested as though it
# were a UNILAG record - each side crediting the other as the source, with no
# way to tell afterwards which of them actually holds it. Matched on the
# prefix so every DOCiD environment label ("DOCiD (demo)", "DOCiD
# (production)") is covered by one rule.
PARTNER_EXCLUDED_SOURCE_PREFIXES = ("DOCiD",)


def _partner_excluded_sources():
    """Source prefixes to hide from this request, or None for a full view.

    The dashboard sees everything - the whole point of ingesting DOCiD's
    corpus is to look at it. Only partner-key callers get the narrowed view.
    """
    if getattr(g, "partner_name", None):
        return list(PARTNER_EXCLUDED_SOURCE_PREFIXES)
    return None


@app.before_request
def _enforce_authentication():
    endpoint = request.endpoint
    # Unknown endpoint (404s) and explicit public routes pass through.
    if endpoint is None or endpoint in PUBLIC_ENDPOINTS:
        return None

    if request.headers.get("X-API-Key"):
        # Check the allowlist before touching the DB/rate-limit counter at
        # all - an API key is never a path to an endpoint outside
        # PARTNER_ENDPOINTS, so there's nothing to gain by validating first.
        if endpoint not in PARTNER_ENDPOINTS:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": "This endpoint is not available via API key",
                    }
                ),
                403,
            )
        ok, result = _check_api_key()
        if not ok:
            return result
        # Record that this request came from a partner key rather than a
        # browser session. Some endpoints serve a deliberately narrower view
        # to partners than to the dashboard - see papers_tree.
        g.partner_name = result
        return None  # valid partner key, allowlisted endpoint

    role = current_role()
    if not role:
        if request.path.startswith("/api/"):
            return (
                jsonify({"status": "error", "message": "Authentication required"}),
                401,
            )
        return redirect(url_for("login", next=request.path))
    if endpoint in ADMIN_ENDPOINTS and role != ADMIN:
        return (
            jsonify({"status": "error", "message": "Administrator access required"}),
            403,
        )
    return None


def _auto_backfill_citation_share():
    """Background: fill african_citation_share for SC items that have an
    openalex_id and citations but no share value yet.  Runs after each crawl,
    so users never have to trigger this manually."""
    import time as _time

    from uraas.services.citation_tracker import CitationTracker
    from uraas.services.sc_engine import SC_FILTER

    session = SessionLocal()
    try:
        items = (
            session.query(Item)
            .filter(
                SC_FILTER,
                Item.openalex_id.isnot(None),
                Item.african_citation_share.is_(None),
                Item.cited_by_count > 0,
            )
            .order_by(Item.cited_by_count.desc())
            .limit(100)
            .all()
        )
        if not items:
            return
        logger.info(
            f"[auto-backfill] fetching african_citation_share for {len(items)} SC items"
        )
        updated = 0
        for it in items:
            share = CitationTracker.fetch_african_citation_share(it.openalex_id)
            if share is not None:
                it.african_citation_share = share
                updated += 1
            _time.sleep(1.0)
        session.commit()
        analytics_cache.invalidate_all()
        logger.info(
            f"[auto-backfill] african_citation_share set for {updated}/{len(items)} items"
        )
    except Exception as exc:
        logger.error(f"[auto-backfill] citation share backfill failed: {exc}")
        try:
            session.rollback()
        except Exception:
            pass
    finally:
        session.close()


def _auto_register_docid():
    """Background: register newly-crawled Special Collections items with the
    real Africa PID Alliance DOCiD platform after each crawl. Runs
    scripts/register_docid.py as a subprocess (reusing its tested
    login/publish flow rather than duplicating it) and streams its output
    into the live terminal feed so a user watching a crawl can see it happen - these are real, permanent, publicly-visible records, not something
    that should happen silently.

    Capped at --limit 5 per crawl on purpose: a single crawl finding dozens
    of Special Collections items should not mass-create dozens of live
    public records in one uncontrolled burst. The script itself already
    restricts candidates to affiliation_confidence == "strong" and no-op's
    cleanly (prints "[DISABLED]", exits 0) when DOCID_EMAIL/DOCID_PASSWORD
    aren't configured.

    Off by default on production (config.ENABLE_DOCID_PUSH=false) so crawls
    do not automatically publish live records to docid-core unless explicitly
    opted in via URAAS_ENABLE_DOCID_PUSH=1 (and DOCID_EMAIL/DOCID_PASSWORD
    are set).
    """
    import sys as _sys

    if not config.ENABLE_DOCID_PUSH:
        logger.info(
            "[auto-docid] push disabled (URAAS_ENABLE_DOCID_PUSH not set) - "
            "DOCiD pulls from URAAS instead; skipping."
        )
        return

    script = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "scripts",
        "register_docid.py",
    )
    try:
        proc = subprocess.Popen(
            [_sys.executable, script, "--apply", "--limit", "5"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for line in iter(proc.stdout.readline, b""):
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            socketio.emit("terminal_output", {"line": f"[DOCID] {text}"})
        proc.wait()
        if proc.returncode != 0:
            logger.warning(f"[auto-docid] register_docid.py exited {proc.returncode}")
    except Exception as exc:
        logger.error(f"[auto-docid] DOCID auto-registration failed: {exc}")


_LOG_TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
# Scrapy's own startup banner (version dict, enabled-extensions/middlewares/
# pipelines listings, "Overridden settings" dump) and Python's deprecation
# warnings are real, expected, harmless internals with zero value to someone
# watching a crawl - they're multi-line pprint() dumps that add nothing but
# noise to the live feed. Filtering them out here also fixes a real bug: the
# frontend colors any forwarded line containing "error" red regardless of
# meaning, and Scrapy's own middleware class names (e.g.
# "HttpErrorMiddleware" in the "Enabled spider middlewares" dump) were
# tripping that with zero connection to an actual problem.
_LIVE_FEED_NOISE_MARKERS = (
    "] INFO: Scrapy ",
    "] INFO: Versions:",
    "scrapy.addons] INFO: Enabled addons:",
    "] INFO: Enabled extensions:",
    "] INFO: Enabled downloader middlewares:",
    "] INFO: Enabled spider middlewares:",
    "] INFO: Enabled item pipelines:",
    "] INFO: Overridden settings:",
    "py.warnings] WARNING:",
)


class _LiveFeedFilter:
    """Stateful line filter shared by every subprocess-output-to-terminal_output
    monitor (crawl runs, test harvests) - see _LIVE_FEED_NOISE_MARKERS."""

    def __init__(self):
        self.suppressing = False

    def should_forward(self, line_decoded: str) -> bool:
        if not line_decoded:
            self.suppressing = False
            return False
        if any(marker in line_decoded for marker in _LIVE_FEED_NOISE_MARKERS):
            self.suppressing = True
            return False
        if self.suppressing:
            # Continuation lines of a suppressed multi-line dump (a
            # pprint'd dict/list, or a warning's source-line echo) have no
            # leading timestamp - the block ends at the next real
            # timestamped log line or one of our own known markers.
            if not (
                _LOG_TIMESTAMP_RE.match(line_decoded)
                or line_decoded.startswith(
                    ("[INIT]", "[VALID]", "[ERR]", "URAAS_DOWNLOAD:", "=")
                )
            ):
                return False
            self.suppressing = False
        return True


def crawler_monitor(process):
    global crawler_process
    live_filter = _LiveFeedFilter()
    try:
        for line in iter(process.stdout.readline, b""):
            with crawler_lock:
                if crawler_process is None or crawler_process != process:
                    break
            line_decoded = line.decode("utf-8", errors="replace").strip()
            if not live_filter.should_forward(line_decoded):
                continue

            if line_decoded.startswith("[INIT]"):
                socketio.emit(
                    "crawl_status", {"status": "initializing", "message": line_decoded}
                )
                socketio.emit("terminal_output", {"line": line_decoded})
            elif "URAAS_DOWNLOAD:" in line_decoded:
                socketio.emit("crawl_status", {"status": "running"})
                try:
                    title = line_decoded.split("URAAS_DOWNLOAD:", 1)[-1].strip()
                    socketio.emit("crawl_progress", {"title": title})
                except Exception:
                    pass
                socketio.emit("terminal_output", {"line": line_decoded})
            else:
                socketio.emit("terminal_output", {"line": line_decoded})
    except Exception:
        pass
    finally:
        try:
            process.stdout.close()
        except Exception:
            pass
        process.wait()
        with crawler_lock:
            if crawler_process == process:
                crawler_process = None
        analytics_cache.invalidate_all()  # Flush stale analytics after crawl
        socketio.emit("crawl_status", {"status": "stopped"})
        # Auto-populate african_citation_share for any SC items missing it.
        # Runs in a daemon thread so the crawl status response returns immediately.
        threading.Thread(target=_auto_backfill_citation_share, daemon=True).start()
        # Auto-register newly-found strong-affiliation Special Collections
        # items with the real DOCiD platform. Runs as its own subprocess
        # with its own DB session, independent of the citation-share
        # backfill thread above - no shared state to race over.
        threading.Thread(target=_auto_register_docid, daemon=True).start()


@app.context_processor
def inject_asset_version():
    """Cache-bust static assets by their file mtime so browsers always load
    the latest JS/CSS after a deploy or edit (no more stale cached app.js)."""

    def asset_version(filename):
        try:
            path = os.path.join(app.static_folder, filename)
            return str(int(os.path.getmtime(path)))
        except OSError:
            return "1"

    return {"asset_version": asset_version}


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit(
    "10 per minute",
    methods=["POST"],
    error_message="Too many login attempts - wait 60 seconds.",
)
def login():
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        role = check_credentials(username, password)
        if role:
            session.clear()
            session["role"] = role
            session["user"] = username
            session.permanent = True
            dest = request.args.get("next") or url_for("index")
            # Prevent open redirect: reject any URL with a scheme or netloc
            # (this blocks both http://evil.com AND //evil.com style redirects).
            from urllib.parse import urlparse as _urlparse

            _parsed = _urlparse(dest)
            if _parsed.scheme or _parsed.netloc or not dest.startswith("/"):
                dest = url_for("index")
            return redirect(dest)
        # Generic message - no user enumeration.
        return render_template("login.html", error="Invalid username or password"), 401
    if current_role():
        return redirect(url_for("index"))
    return render_template("login.html", error=None)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.after_request
def set_security_headers(response):
    """Defense-in-depth headers. CSP allows only the CDNs the dashboard uses."""
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' "
        "https://cdn.jsdelivr.net https://cdnjs.cloudflare.com "
        "https://unpkg.com https://cdn.tailwindcss.com; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net "
        "https://cdnjs.cloudflare.com https://fonts.googleapis.com https://unpkg.com; "
        "font-src 'self' https://fonts.gstatic.com https://cdnjs.cloudflare.com data:; "
        "img-src 'self' data: blob: https:; "
        "connect-src 'self' https://api.openalex.org https://api.crossref.org "
        "https://ror.org https://*.basemaps.cartocdn.com; "
        "worker-src 'self' blob:; "
        "frame-ancestors 'none'"
    )
    if config.is_production():
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
    return response


@socketio.on("connect")
def _socket_auth():
    """Reject WebSocket connections that are not from a logged-in session,
    so the crawler event stream can't be driven anonymously."""
    if not session.get("role"):
        return False
    return True


@app.route("/ark:/<naan>/<path:name>")
def resolve_ark(naan, name):
    """Local ARK resolver (ARK spec: resolver base + '/' + ark).

    Redirects to the dashboard with the paper modal auto-opened; the ARK
    'inflection' suffix '?' / '?info' returns the metadata record as JSON."""
    from flask import redirect

    ark = f"ark:/{naan}/{name}"
    session = SessionLocal()
    try:
        item = session.query(Item).filter_by(ark=ark).first()
        if not item:
            return jsonify({"error": "ARK not found", "ark": ark}), 404
        # ARK inflection: '?info' / '?json' returns the metadata record. (A bare
        # '?' is the spec's brief-metadata inflection, but Flask's full_path
        # always appends '?', so it can't be told apart from a plain resolve - # we require the explicit suffix.)
        wants_info = "info" in request.args or "json" in request.args
        if wants_info:
            return jsonify(
                {
                    "ark": ark,
                    "docid": item.docid or "",
                    "doi": item.doi or "",
                    "title": item.title or "",
                    "institution": item.institution or "",
                    "publication_date": (
                        item.publication_date.isoformat()
                        if item.publication_date
                        else None
                    ),
                    "authors": [a.name for a in item.authors],
                    "resolver": "URAAS / Africa PID Alliance",
                }
            )
        return redirect(f"/?paper={item.id}")
    except Exception as e:
        logger.error("resolve_ark %s: %s", ark, e)
        return jsonify({"error": "Internal server error"}), 500
    finally:
        session.close()


@app.route("/api/methodology")
def get_methodology():
    """Full per-metric methodology dictionary - feeds the ⓘ tooltips.

    Every metric on the dashboard documents its formula, data source and
    caveats here so each number can be audited (open-methodology principle)."""
    from uraas.config.methodology import METHODOLOGY

    return jsonify({"status": "success", "data": METHODOLOGY})


@app.route("/api/stats")
def get_stats():
    try:
        return jsonify(
            {
                "status": "success",
                "top_authors": analytics.get_top_authors(limit=5),
                "network_edges": analytics.get_department_collaboration_network(),
            }
        )
    except Exception as e:
        logger.error("get_stats: %s", e)
        return jsonify({"status": "error", "top_authors": [], "network_edges": []}), 500


@app.route("/api/papers/tree")
def papers_tree():
    try:
        institution = request.args.get("institution", None)
        return jsonify(
            {
                "status": "success",
                "data": analytics.get_papers_by_faculty_and_department(
                    institution=institution,
                    exclude_sources=_partner_excluded_sources(),
                ),
            }
        )
    except Exception as e:
        logger.error("papers_tree: %s", e)
        return jsonify({"status": "error", "data": []}), 500


@app.route("/api/papers/<int:item_id>")
def get_paper(item_id):
    session = SessionLocal()
    try:
        item = session.query(Item).filter_by(id=item_id).first()
        if not item:
            return jsonify({"error": "Paper not found"}), 404
        file_record = session.query(File).filter_by(item_id=item_id).first()
        collections = [
            {
                "id": c.id,
                "name": c.name,
                "faculty": c.community.name if c.community else "Unknown",
            }
            for c in item.collections
        ]
        return jsonify(
            {
                "id": item.id,
                "docid": item.docid or "",
                "source_record_id": item.source_record_id or "",
                "docid_publication_id": item.docid_publication_id
                or (
                    item.source_record_id
                    if (item.source_repository or "").startswith("DOCiD")
                    else ""
                ),
                "ark": item.ark or "",
                "ark_url": f"/{item.ark}" if item.ark else "",
                "cited_by_count": item.cited_by_count or 0,
                "african_citation_share": item.african_citation_share,
                "counts_by_year": (
                    json.loads(item.counts_by_year) if item.counts_by_year else []
                ),
                "coauthor_countries": item.coauthor_countries or "",
                "is_intra_african": bool(item.is_intra_african),
                "title": item.title or "Untitled",
                "abstract": item.abstract or "",
                "doi": item.doi or "",
                "url": item.url or "",
                "pdf_url": item.pdf_url or "",
                "publication_date": (
                    item.publication_date.isoformat() if item.publication_date else None
                ),
                "source_repository": item.source_repository or "",
                # Attribution and classification travel with the record.
                # Without these a partner pulling records into staging can't
                # tell which institution a paper is attributed to, how
                # confidently that attribution was made, or which Special
                # Collection it belongs to - the last being the whole reason
                # to ingest it. Previously all three were only reachable via
                # separate aggregate endpoints.
                "institution": item.institution or "",
                "ror": item.ror or "",
                "affiliation_confidence": item.affiliation_confidence or "",
                "special_collection_categories": [
                    c.strip()
                    for c in (item.special_collection_categories or "").split(",")
                    if c.strip()
                ],
                "special_collection_score": item.special_collection_score or 0.0,
                "authors": [{"name": a.name} for a in item.authors],
                "collections": collections,
                "dc": {
                    "title": item.dc_title or "",
                    "date_issued": item.dc_date_issued or "",
                    "identifier_uri": item.dc_identifier_uri or "",
                    "identifier_doi": item.dc_identifier_doi or "",
                    "description_provenance": item.dc_description_provenance or "",
                    "rights": item.dc_rights or "",
                },
                "file": {
                    # has_local_pdf reflects the bytes actually being on disk,
                    # not merely a File row existing - the two diverge on the
                    # deployed Space, where storage doesn't survive a rebuild.
                    "has_local_pdf": stored_pdf_exists(file_record),
                    "access_policy": (
                        file_record.access_policy if file_record else None
                    ),
                    # Present whenever the endpoint can serve something: a real
                    # local file, or an open-access URL to redirect to.
                    "download_url": (
                        f"/api/papers/{item_id}/download"
                        if (
                            stored_pdf_exists(file_record)
                            or (
                                (item.pdf_url or "").strip()
                                and _is_open_access(item, file_record)
                            )
                        )
                        else None
                    ),
                    "sha256": file_record.sha256_hash if file_record else None,
                },
                "created_at": item.created_at.isoformat() if item.created_at else None,
            }
        )
    except Exception as e:
        logger.error("get_paper %s: %s", item_id, e)
        return jsonify({"error": "Internal server error"}), 500
    finally:
        session.close()


def _is_open_access(item, file_record) -> bool:
    """Open-access when the item's rights say so OR the file is policy-Public."""
    rights = (item.dc_rights or "").lower() if item else ""
    if "openaccess" in rights.replace("/", "").replace("-", ""):
        return True
    if file_record and (file_record.access_policy or "").lower() == "public":
        return True
    return False


def _open_access_redirect(item, file_record):
    """Fall back to the record's own open-access full-text URL.

    URAAS only stores a PDF locally for a minority of records, and on the
    deployed Space local files don't survive a rebuild at all (they live
    under STORAGE_PATH, which is neither shipped in the image nor on a
    persistent volume) - so a File row can outlive the bytes it points at.
    Rather than 404 while holding a perfectly good OA link, redirect to it.
    Only ever for open-access items: this must not become a way around the
    copyright gate below.
    """
    pdf_url = (getattr(item, "pdf_url", "") or "").strip()
    if pdf_url and _is_open_access(item, file_record):
        return redirect(pdf_url)
    return None


@app.route("/api/papers/<int:item_id>/download")
def download_paper(item_id):
    session = SessionLocal()
    try:
        file_record = session.query(File).filter_by(item_id=item_id).first()
        item = session.query(Item).filter_by(id=item_id).first()
        if not item:
            return jsonify({"error": "Paper not found"}), 404
        if not file_record:
            # No local copy was ever stored - most records are metadata-only.
            # Still resolvable when the item is open access.
            redirect_resp = _open_access_redirect(item, None)
            if redirect_resp is not None:
                return redirect_resp
            return (
                jsonify(
                    {
                        "error": "No full text available",
                        "message": (
                            "URAAS holds metadata only for this record and has "
                            "no open-access link for it."
                        ),
                    }
                ),
                404,
            )

        # Copyright gate: viewers may only download verified open-access files;
        # restricted items are admin-only (see PRIVACY_NOTICE / readiness doc).
        if not _is_open_access(item, file_record) and current_role() != ADMIN:
            return (
                jsonify(
                    {
                        "error": "This item is not open access.",
                        "message": (
                            "Full text is restricted by the publisher's licence. "
                            "Use the publisher or open-access link on the record."
                        ),
                    }
                ),
                403,
            )

        # Resolve and contain the path under the project/storage root so a stored
        # path can never escape via traversal into arbitrary files.
        project_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        file_path = file_record.file_path
        if not os.path.isabs(file_path):
            file_path = os.path.join(project_root, file_path)
        real_path = os.path.realpath(file_path)
        allowed_roots = [
            os.path.realpath(project_root),
            os.path.realpath(config.STORAGE_PATH),
        ]
        if not any(
            os.path.commonpath([real_path, root]) == root for root in allowed_roots
        ):
            logger.warning(
                "download_paper %s: path escape blocked: %s", item_id, real_path
            )
            return jsonify({"error": "Access denied"}), 403
        if not os.path.exists(real_path):
            # The File row outlived the bytes (see _open_access_redirect) - # serve the open-access link rather than a dead end.
            redirect_resp = _open_access_redirect(item, file_record)
            if redirect_resp is not None:
                return redirect_resp
            return jsonify({"error": "PDF file missing from storage"}), 404

        filename = (
            f"{item.title[:50]}.pdf" if item and item.title else f"paper_{item_id}.pdf"
        )
        filename = "".join(
            c for c in filename if c.isalnum() or c in (" ", "-", "_", ".")
        ).strip()
        return send_file(
            real_path,
            mimetype="application/pdf",
            as_attachment=True,
            download_name=filename,
        )
    except Exception as e:
        logger.error("download_paper %s: %s", item_id, e)
        return jsonify({"error": "Failed to download PDF"}), 500
    finally:
        session.close()


@app.route("/api/papers/<int:item_id>/bibtex")
def export_single_bibtex(item_id):
    session = SessionLocal()
    try:
        item = session.query(Item).filter_by(id=item_id).first()
        if not item:
            return jsonify({"error": "Paper not found"}), 404
        authors = [a.name for a in item.authors]
        first_last = authors[0].split()[-1] if authors else "Unknown"
        year = str(item.publication_date.year) if item.publication_date else "nd"
        key = re.sub(r"[^a-zA-Z0-9]", "", f"{first_last}{year}")
        author_str = " and ".join(authors) if authors else "Unknown"
        title = (item.title or "Untitled").replace("{", "").replace("}", "")
        doi_line = f"  doi = {{{item.doi}}},\n" if item.doi else ""
        url_line = f"  url = {{{item.url}}},\n" if item.url else ""
        # Persistent identifiers - ARK is resolvable even without a DOI.
        note_bits = []
        if item.ark:
            note_bits.append(f"ARK: {item.ark}")
        if item.docid:
            note_bits.append(f"DocID: {item.docid}")
        note_line = f"  note = {{{'; '.join(note_bits)}}},\n" if note_bits else ""
        institution = (item.institution or "").strip() or "Unknown"
        bibtex = (
            f"@article{{{key},\n  title = {{{title}}},\n  author = {{{author_str}}},\n  year = {{{year}}},\n  institution = {{{institution}}},\n"
            + doi_line
            + url_line
            + note_line
            + "}"
        )
        return Response(
            bibtex,
            mimetype="text/plain",
            headers={
                "Content-Disposition": f"attachment; filename=paper_{item_id}.bib"
            },
        )
    except Exception as e:
        logger.error("bibtex %s: %s", item_id, e)
        return jsonify({"error": "Export failed"}), 500
    finally:
        session.close()


@app.route("/api/analytics/overview")
def analytics_overview():
    session = SessionLocal()
    institution = request.args.get("institution")
    try:
        q_item = session.query(Item)
        if institution and institution.lower() != "all":
            q_item = q_item.filter(Item.institution == institution)

        total = q_item.count()
        if total == 0:
            return jsonify(
                {
                    "total_papers": 0,
                    "total_authors": 0,
                    "total_faculties": 0,
                    "open_access_papers": 0,
                    "papers_with_local_pdf": 0,
                    "oa_percentage": 0,
                }
            )

        item_ids_query = q_item.with_entities(Item.id)

        q_author = (
            session.query(Author).join(Author.items).filter(Item.id.in_(item_ids_query))
        )
        q_comm = session.query(Community).filter(
            Community.collections.any(Collection.items.any(Item.id.in_(item_ids_query)))
        )
        q_file = session.query(File).filter(File.item_id.in_(item_ids_query))

        authors = q_author.distinct().count()
        faculties = q_comm.distinct().count()
        oa = q_item.filter(Item.dc_rights.like("%openAccess%")).count()
        pdfs = q_file.count()

        return jsonify(
            {
                "total_papers": total,
                "total_authors": authors,
                "total_faculties": faculties,
                "open_access_papers": oa,
                "papers_with_local_pdf": pdfs,
                "oa_percentage": round((oa / total * 100) if total else 0, 1),
            }
        )
    except Exception as e:
        logger.error("analytics_overview: %s", e)
        return (
            jsonify(
                {
                    "total_papers": 0,
                    "total_authors": 0,
                    "total_faculties": 0,
                    "open_access_papers": 0,
                    "papers_with_local_pdf": 0,
                    "oa_percentage": 0,
                }
            ),
            500,
        )
    finally:
        session.close()


@app.route("/api/analytics/publications-by-year")
def publications_by_year():
    institution = request.args.get("institution")
    return jsonify(analytics.get_publications_by_year(institution=institution))


@app.route("/api/analytics/papers-by-faculty")
def papers_by_faculty():
    institution = request.args.get("institution")
    return jsonify(analytics.get_papers_by_faculty(institution=institution))


@app.route("/api/analytics/top-authors")
def top_authors_analytics():
    limit = clamped_int("limit", 15, 1, 200)
    institution = request.args.get("institution")
    return jsonify(
        analytics.get_authors_by_papers(limit=limit, institution=institution)
    )


@app.route("/api/analytics/open-access-breakdown")
def oa_breakdown():
    institution = request.args.get("institution")
    return jsonify(analytics.get_open_access_breakdown(institution=institution))


@app.route("/api/analytics/recent-papers")
def recent_papers():
    limit = clamped_int("limit", 10, 1, 50)
    session = SessionLocal()
    try:
        items = session.query(Item).order_by(desc(Item.created_at)).limit(limit).all()
        return jsonify(
            [
                {
                    "id": i.id,
                    "title": i.title,
                    "doi": i.doi,
                    "authors": [a.name for a in i.authors[:3]],
                    "created_at": i.created_at.isoformat() if i.created_at else None,
                    "is_oa": "openAccess" in (i.dc_rights or ""),
                }
                for i in items
            ]
        )
    finally:
        session.close()


@app.route("/api/analytics/growth-rate")
def growth_rate():
    institution = request.args.get("institution")
    # Backward compatibility with JS which expects 'session' instead of 'month'
    data = analytics.get_institutional_growth(institution=institution)
    return jsonify([{"session": d["month"], "count": d["count"]} for d in data])


@app.route("/api/analytics/timeline")
def timeline():
    institution = request.args.get("institution")
    return jsonify(analytics.get_timeline_data(institution=institution))


@app.route("/api/analytics/papers-by-year-faculty")
def papers_by_year_faculty():
    session = SessionLocal()
    try:
        rows = (
            session.query(
                db_year(Item.publication_date).label("year"),
                Community.name.label("faculty"),
                func.count(Item.id).label("count"),
            )
            .join(Item.collections)
            .join(Collection.community)
            .filter(Item.publication_date.isnot(None))
            .group_by("year", Community.name)
            .order_by("year")
            .all()
        )
        return jsonify(
            [
                {"year": int(r.year), "faculty": r.faculty, "count": r.count}
                for r in rows
                if r.year
            ]
        )
    finally:
        session.close()


@app.route("/api/analytics/faculty-oa-breakdown")
def faculty_oa_breakdown():
    """Phase 7 fix: group-by aggregate, no per-faculty item loads."""
    institution = request.args.get("institution")
    session = SessionLocal()
    try:
        # Two aggregate queries instead of N item fetches
        base_q = (
            session.query(
                Community.name,
                func.count(Item.id).label("total"),
            )
            .join(Item.collections)
            .join(Collection.community)
        )
        oa_q = (
            session.query(
                Community.name,
                func.count(Item.id).label("oa"),
            )
            .join(Item.collections)
            .join(Collection.community)
            .filter(Item.dc_rights.like("%openAccess%"))
        )
        if institution:
            inst_name = analytics._resolve_institution_name(institution)
            if inst_name:
                base_q = base_q.filter(Item.institution.ilike(f"%{inst_name}%"))
                oa_q = oa_q.filter(Item.institution.ilike(f"%{inst_name}%"))

        totals = {row.name: row.total for row in base_q.group_by(Community.name).all()}
        oas = {row.name: row.oa for row in oa_q.group_by(Community.name).all()}

        return jsonify(
            [
                {
                    "faculty": name,
                    "oa": oas.get(name, 0),
                    "restricted": totals[name] - oas.get(name, 0),
                }
                for name in totals
            ]
        )
    except Exception as e:
        logger.error("faculty_oa_breakdown: %s", e)
        return jsonify([])
    finally:
        session.close()


@app.route("/api/analytics/impact-metrics")
def impact_metrics():
    session = SessionLocal()
    institution = request.args.get("institution")
    try:
        inst_name = (
            analytics._resolve_institution_name(institution) if institution else None
        )

        q_item = session.query(Item)
        if inst_name:
            q_item = q_item.filter(Item.institution.ilike(f"%{inst_name}%"))

        total = q_item.count()
        oa = q_item.filter(Item.dc_rights.like("%openAccess%")).count()
        with_doi = q_item.filter(Item.doi.isnot(None)).count()

        q_file = session.query(File)
        if inst_name:
            q_file = q_file.join(File.item).filter(
                Item.institution.ilike(f"%{inst_name}%")
            )
        with_pdf = q_file.count()

        q_years = session.query(db_year(Item.publication_date)).filter(
            Item.publication_date.isnot(None)
        )
        if inst_name:
            q_years = q_years.filter(Item.institution.ilike(f"%{inst_name}%"))
        years = q_years.distinct().count()

        return jsonify(
            {
                "total_papers": total,
                "open_access_papers": oa,
                "oa_rate": round(oa / total * 100, 1) if total else 0,
                "papers_with_doi": with_doi,
                "doi_rate": round(with_doi / total * 100, 1) if total else 0,
                "papers_with_local_pdf": with_pdf,
                "pdf_rate": round(with_pdf / total * 100, 1) if total else 0,
                "years_covered": years,
            }
        )
    except Exception as e:
        logger.error("impact_metrics: %s", e)
        return jsonify({"error": str(e)}), 500
    finally:
        session.close()


@app.route("/api/analytics/search")
def analytics_search():
    q = request.args.get("q", "").strip()
    faculty = request.args.get("faculty", "").strip()
    year_from = request.args.get("year_from", type=int)
    year_to = request.args.get("year_to", type=int)
    oa_only = request.args.get("oa_only", "").lower() == "true"
    limit = clamped_int("limit", 50, 1, 200)
    session = SessionLocal()
    try:
        q_obj = session.query(Item)
        if q:
            author_subq = (
                session.query(Item.id)
                .join(Item.authors)
                .filter(Author.name.ilike(f"%{q}%"))
                .subquery()
            )
            q_obj = q_obj.filter(
                or_(
                    Item.title.ilike(f"%{q}%"),
                    Item.abstract.ilike(f"%{q}%"),
                    Item.doi.ilike(f"%{q}%"),
                    Item.id.in_(author_subq),
                )
            )
        if faculty:
            q_obj = (
                q_obj.join(Item.collections)
                .join(Collection.community)
                .filter(Community.name.ilike(f"%{faculty}%"))
            )
        if year_from:
            q_obj = q_obj.filter(db_year(Item.publication_date) >= str(year_from))
        if year_to:
            q_obj = q_obj.filter(db_year(Item.publication_date) <= str(year_to))
        if oa_only:
            q_obj = q_obj.filter(Item.dc_rights.like("%openAccess%"))
        items = q_obj.order_by(desc(Item.created_at)).limit(limit).all()
        return jsonify(
            [
                {
                    "id": i.id,
                    "title": i.title,
                    "doi": i.doi,
                    "abstract_snippet": (
                        (i.abstract or "")[:200]
                        if q and i.abstract and q.lower() in (i.abstract or "").lower()
                        else None
                    ),
                    "authors": [a.name for a in i.authors[:4]],
                    "year": i.publication_date.year if i.publication_date else None,
                    "is_oa": "openAccess" in (i.dc_rights or ""),
                    "faculty": (
                        i.collections[0].community.name if i.collections else None
                    ),
                }
                for i in items
            ]
        )
    finally:
        session.close()


@app.route("/api/analytics/faculties")
def list_faculties():
    session = SessionLocal()
    institution = request.args.get("institution")
    try:
        inst_name = (
            analytics._resolve_institution_name(institution) if institution else None
        )
        q = session.query(Community.name).order_by(Community.name)
        if inst_name:
            q = q.filter(
                Community.institution.ilike(f"%{inst_name}%")
                | Community.name.ilike(f"%{inst_name}%")
            )
        rows = q.all()
        return jsonify([r[0] for r in rows])
    finally:
        session.close()


@app.route("/api/institutions")
def list_institutions():
    """List all configured institutions with their staff counts and OAI support flag."""
    from uraas.config.institutions import get_registry

    registry = get_registry()
    results = []
    for inst in registry.list_all():
        results.append(
            {
                "name": inst.name,
                "short_name": inst.short_name,
                "ror": inst.ror,
                "sub_region": inst.sub_region,
                "staff_count": len(inst.staff_names),
                "has_oai": bool(inst.oai_endpoint),
                "oai_endpoint": inst.oai_endpoint or None,
            }
        )
    return jsonify(results)


@app.route("/api/analytics/authors-search")
def authors_search():
    q = request.args.get("q", "")
    limit = clamped_int("limit", 10, 1, 100)
    institution = request.args.get("institution")
    session = SessionLocal()
    try:
        inst_name = (
            analytics._resolve_institution_name(institution) if institution else None
        )
        query = (
            session.query(Author.name, func.count(Item.id))
            .join(Author.items)
            .filter(Author.name.ilike(f"%{q}%"))
        )
        if inst_name:
            query = query.filter(Item.institution.ilike(f"%{inst_name}%"))
        authors = (
            query.group_by(Author.name)
            .order_by(desc(func.count(Item.id)))
            .limit(limit)
            .all()
        )
        return jsonify([{"name": a[0], "papers": a[1]} for a in authors])
    finally:
        session.close()


@app.route("/api/analytics/author-network")
def author_network():
    author_name = request.args.get("author", "").strip()
    return jsonify(analytics.get_author_network(author_name=author_name or None))


@app.route("/api/analytics/keyword-cloud")
def keyword_cloud():
    institution = request.args.get("institution", None)
    top_n = clamped_int("top_n", 60, 1, 150)
    return jsonify(analytics.get_keyword_cloud(top_n=top_n, institution=institution))


# Keywords - per-record access and keyword-driven discovery


@app.route("/api/keywords/search")
def keyword_search():
    """Records carrying a keyword. `sc_only=1` restricts to Special Collections."""
    q = request.args.get("q", "").strip()
    if not q:
        return api_error("query parameter 'q' is required", 400)
    limit = clamped_int("limit", 50, 1, 200)
    sc_only = request.args.get("sc_only", "").lower() in ("1", "true", "yes")
    try:
        from uraas.services.keyword_service import search_by_keyword

        results = search_by_keyword(q, limit=limit, sc_only=sc_only)
        return jsonify({"keyword": q, "count": len(results), "results": results})
    except Exception as e:
        logger.error(f"keyword_search({q}): {e}")
        return api_error(str(e))


@app.route("/api/keywords/coverage")
def keyword_coverage_stats():
    """How much of the corpus has keywords - says whether a backfill is due."""
    try:
        from uraas.services.keyword_service import keyword_coverage

        return jsonify(keyword_coverage())
    except Exception as e:
        logger.error(f"keyword_coverage_stats: {e}")
        return api_error(str(e))


@app.route("/api/keywords/<int:item_id>")
def item_keywords(item_id):
    """Keywords for one record, extracted and persisted on first read if the
    record predates keyword extraction."""
    try:
        from uraas.services.keyword_service import get_item_keywords

        data = get_item_keywords(item_id)
        if data.get("source") == "not_found":
            return api_error("Paper not found", 404)
        return jsonify(data)
    except Exception as e:
        logger.error(f"item_keywords({item_id}): {e}")
        return api_error(str(e))


@app.route("/api/keywords/<int:item_id>/related")
def related_keywords(item_id):
    """Records sharing the most keywords with this one (thematic neighbours,
    not citation neighbours - see /api/citations/<id>/graph for those)."""
    limit = clamped_int("limit", 10, 1, 50)
    id_type = (request.args.get("id_type") or "").strip().lower()
    docid_only_raw = request.args.get("docid_only", "").strip().lower()
    mode = (request.args.get("mode") or "auto").strip().lower()
    refresh = request.args.get("refresh", "").strip().lower() in ("1", "true", "yes")
    try:
        if id_type == "docid":
            from uraas.services.docid_ingest import related_by_source_id

            docid_only = docid_only_raw not in ("0", "false", "no")
            data = related_by_source_id(
                item_id,
                limit=limit,
                docid_only=docid_only,
                mode=mode,
                refresh=refresh,
            )
            if data is None:
                return api_error(
                    "No such DOCiD record has been ingested into URAAS. "
                    "See /api/docid/ingest/coverage.",
                    404,
                )
            return jsonify(data)

        from uraas.services.keyword_service import related_by_keywords

        docid_only = docid_only_raw in ("1", "true", "yes")
        results = related_by_keywords(item_id, limit=limit, docid_only=docid_only)
        return jsonify({"item_id": item_id, "count": len(results), "related": results})
    except Exception as e:
        logger.error(f"related_keywords({item_id}): {e}")
        return api_error(str(e))


@app.route("/api/admin/keywords/backfill", methods=["POST"])
def admin_backfill_keywords():
    """Fill ai_keywords for records that have none (admin only)."""
    payload = request.get_json(silent=True) or {}
    try:
        limit = max(1, min(int(payload.get("limit", 500)), 5000))
    except (TypeError, ValueError):
        limit = 500
    try:
        offset = max(0, int(payload.get("offset", 0)))
    except (TypeError, ValueError):
        offset = 0
    force = bool(payload.get("force"))
    try:
        from uraas.services.keyword_service import backfill_keywords

        stats = backfill_keywords(limit=limit, force=force, offset=offset)
        analytics_cache.invalidate_all()
        return jsonify({"status": "ok", **stats})
    except Exception as e:
        logger.error(f"admin_backfill_keywords: {e}")
        return api_error(str(e))


@app.route("/api/analytics/institution-leaderboard")
def institution_leaderboard():
    return jsonify(analytics.get_institution_leaderboard())


@app.route("/api/analytics/cache-flush", methods=["POST"])
def flush_analytics_cache():
    """Manual cache flush endpoint (admin use)."""
    analytics_cache.invalidate_all()
    return jsonify({"status": "success", "message": "Analytics cache flushed"})


@app.route("/api/admin/prune-non-sc", methods=["POST"])
def prune_non_sc():
    """Re-classify all items and delete non-SC papers (admin only).

    POST body: {"apply": true} - actually prune
    POST body: {"apply": false} - dry run (default), just return counts
    """
    from sqlalchemy import text as _text

    from uraas.database import (
        Author,
        Collection,
        Community,
    )
    from uraas.database import SessionLocal as _SL
    from uraas.database import (
        item_authors,
    )
    from uraas.services.sc_engine import is_special_collection

    data = request.get_json() or {}
    apply = bool(data.get("apply", False))

    session = _SL()
    try:
        items = session.query(Item).all()
        total = len(items)
        keep_ids, drop_ids = [], []
        samples = []

        for it in items:
            is_sc, score, cats = is_special_collection(
                it.title or "", it.abstract or "", it.dc_subject or ""
            )
            if apply:
                it.special_collection_score = float(score)
                it.special_collection_categories = ",".join(cats) if is_sc else ""
            if is_sc:
                keep_ids.append(it.id)
            else:
                drop_ids.append(it.id)
                if len(samples) < 20:
                    samples.append(
                        {
                            "id": it.id,
                            "title": (it.title or "")[:80],
                            "institution": it.institution or "",
                        }
                    )

        if apply:
            session.commit()
            # Delete non-SC items in chunks
            session.execute(_text("PRAGMA foreign_keys=ON"))
            deleted = 0
            for i in range(0, len(drop_ids), 500):
                chunk = drop_ids[i : i + 500]
                for it in session.query(Item).filter(Item.id.in_(chunk)).all():
                    session.delete(it)
                    deleted += 1
                session.commit()

            # Sweep stray association rows
            session.execute(
                _text(
                    "DELETE FROM item_authors WHERE item_id NOT IN (SELECT id FROM items) "
                    "OR author_id NOT IN (SELECT id FROM authors)"
                )
            )
            session.execute(
                _text(
                    "DELETE FROM item_collections WHERE item_id NOT IN (SELECT id FROM items) "
                    "OR collection_id NOT IN (SELECT id FROM collections)"
                )
            )
            session.commit()

            # Orphan authors
            orphan_authors = (
                session.query(Author)
                .filter(~Author.id.in_(session.query(item_authors.c.author_id)))
                .all()
            )
            for a in orphan_authors:
                session.delete(a)
            empty_colls = [c for c in session.query(Collection).all() if not c.items]
            for c in empty_colls:
                session.delete(c)
            session.commit()
            empty_comms = [
                c for c in session.query(Community).all() if not c.collections
            ]
            for c in empty_comms:
                session.delete(c)
            session.commit()

            analytics_cache.invalidate_all()

        return jsonify(
            {
                "status": "success",
                "applied": apply,
                "total_before": total,
                "kept_sc": len(keep_ids),
                "pruned_non_sc": len(drop_ids),
                "sample_dropped": samples,
            }
        )
    except Exception as e:
        logger.error("prune_non_sc: %s", e)
        session.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()


@app.route("/api/admin/test-smtp", methods=["POST"])
def test_smtp():
    """Send a test email to verify SMTP configuration (admin only)."""
    import smtplib
    from email.mime.text import MIMEText
    from email.utils import parseaddr

    from uraas.config import config
    from uraas.services.email_service import _is_smtp_configured

    if not _is_smtp_configured():
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "SMTP not configured - set SMTP_HOST, SMTP_USER, SMTP_PASSWORD in environment/secrets.",
                    "smtp_host": config.SMTP_HOST or "(not set)",
                    "smtp_user": config.SMTP_USER or "(not set)",
                }
            ),
            400,
        )

    to_email = (request.get_json(silent=True) or {}).get("to", config.SMTP_USER)
    try:
        msg = MIMEText(
            "URAAS SMTP test - configuration is working correctly.", "plain", "utf-8"
        )
        msg["Subject"] = "[URAAS] SMTP Test"
        msg["From"] = config.SMTP_FROM
        msg["To"] = to_email
        if config.SMTP_USE_TLS:
            server = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=15)
            server.ehlo()
            server.starttls()
            server.ehlo()
        else:
            server = smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=15)
        server.login(config.SMTP_USER, config.SMTP_PASSWORD)
        envelope_from = parseaddr(config.SMTP_FROM)[1] or config.SMTP_USER
        server.sendmail(envelope_from, [to_email], msg.as_bytes())
        server.quit()
        logger.info("SMTP test email sent to %s", to_email)
        return jsonify(
            {"status": "success", "message": f"Test email sent to {to_email}"}
        )
    except Exception as exc:
        logger.error("SMTP test failed: %s", exc)
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/admin/recompute-alignment", methods=["POST"])
def recompute_alignment():
    """Score all SC items against AU framework pillars and rebuild AlignmentAggregate (admin only).

    This is the web-UI equivalent of running scripts/backfill_alignment.py.
    Runs synchronously; expect 5-30 s for 100-200 papers."""
    from uraas.services.alignment_engine import (
        recompute_aggregates,
        score_item_alignment,
    )

    session = SessionLocal()
    try:
        q = session.query(Item).filter(Item.special_collection_score > 0)
        items = q.all()
        scored = 0
        for it in items:
            try:
                al_json, al_ver = score_item_alignment(
                    it.title or "", it.abstract or "", it.dc_subject or ""
                )
                it.alignment_scores = al_json
                it.alignment_version = al_ver
                scored += 1
            except Exception as e:
                logger.warning("alignment scoring failed for item %s: %s", it.id, e)
        session.commit()

        rows = recompute_aggregates(session)
        analytics_cache.invalidate_all()
        logger.info("recompute_alignment: scored=%d, aggregate_rows=%d", scored, rows)
        return jsonify({"status": "success", "scored": scored, "aggregate_rows": rows})
    except Exception as e:
        logger.error("recompute_alignment: %s", e)
        session.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        session.close()


@app.route("/api/analytics/faculty-comparison")
def faculty_comparison():
    faculties = request.args.getlist("faculty")
    institution = request.args.get("institution", None)
    session = SessionLocal()
    try:
        result = {}
        # If no specific faculties given, return all
        if not faculties:
            q = session.query(Community)
            if institution:
                q = q.filter(Community.institution.ilike(f"%{institution}%"))
            comms = q.all()
        else:
            comms = []
            for fac_name in faculties:
                comm = (
                    session.query(Community)
                    .filter(Community.name.ilike(f"%{fac_name}%"))
                    .first()
                )
                if comm:
                    comms.append(comm)

        for comm in comms:
            # Skip vague community names that are actually institution names
            if comm.name and len(comm.name) < 5:
                continue
            items = (
                session.query(Item)
                .join(Item.collections)
                .join(Collection.community)
                .filter(Community.id == comm.id)
                .options(selectinload(Item.authors))
                .all()
            )
            if not items:
                continue
            oa_count = sum(1 for i in items if "openAccess" in (i.dc_rights or ""))
            years = [i.publication_date.year for i in items if i.publication_date]
            authors_set = set(a.name for i in items for a in i.authors)
            # Top 3 keywords across all papers
            from collections import Counter

            kw_counter = Counter()
            for i in items:
                for kw in (i.ai_keywords or "").split(","):
                    kw = kw.strip()
                    if len(kw) > 3:
                        kw_counter[kw] += 1
            top_keywords = [k for k, _ in kw_counter.most_common(5)]
            result[comm.name] = {
                "total_papers": len(items),
                "open_access": oa_count,
                "restricted": len(items) - oa_count,
                "oa_rate": round(oa_count / len(items) * 100, 1) if items else 0,
                "unique_authors": len(authors_set),
                "year_range": [min(years), max(years)] if years else [],
                "peak_year": max(set(years), key=years.count) if years else None,
                "departments": len(comm.collections),
                "top_keywords": top_keywords,
                "institution": comm.institution or "Unknown",
            }
        return jsonify(result)
    finally:
        session.close()


@app.route("/api/analytics/department-comparison")
def department_comparison():
    faculty = request.args.get("faculty", "")
    session = SessionLocal()
    try:
        comm = (
            session.query(Community)
            .filter(Community.name.ilike(f"%{faculty}%"))
            .first()
        )
        if not comm:
            return jsonify({})
        result = {}
        for coll in comm.collections:
            items = (
                session.query(Item)
                .join(Item.collections)
                .filter(Collection.id == coll.id)
                .options(selectinload(Item.authors))
                .all()
            )
            if not items:
                continue
            oa = sum(1 for i in items if "openAccess" in (i.dc_rights or ""))
            years = [i.publication_date.year for i in items if i.publication_date]
            result[coll.name] = {
                "total": len(items),
                "open_access": oa,
                "restricted": len(items) - oa,
                "oa_rate": round(oa / len(items) * 100, 1) if items else 0,
                "unique_authors": len(set(a.name for i in items for a in i.authors)),
                "years": sorted(set(years)),
            }
        return jsonify(result)
    finally:
        session.close()


@app.route("/api/analytics/lecturer-profile")
def lecturer_profile():
    name = request.args.get("name", "").strip()
    session = SessionLocal()
    try:
        author = session.query(Author).filter(Author.name.ilike(f"%{name}%")).first()
        if not author:
            return jsonify({"error": "Author not found"}), 404
        # Eager-load the relationships walked below (collections->community, authors)
        # so the profile renders in a handful of queries instead of one-per-paper.
        items = (
            session.query(Item)
            .filter(Item.authors.any(Author.id == author.id))
            .options(
                selectinload(Item.authors),
                selectinload(Item.collections).selectinload(Collection.community),
            )
            .all()
        )
        oa = sum(1 for i in items if "openAccess" in (i.dc_rights or ""))
        years = sorted(
            set(i.publication_date.year for i in items if i.publication_date)
        )
        faculties = list(
            set(c.community.name for i in items for c in i.collections if c.community)
        )
        depts = list(set(c.name for i in items for c in i.collections))
        co_authors = {}
        for item in items:
            for a in item.authors:
                if a.name != author.name:
                    co_authors[a.name] = co_authors.get(a.name, 0) + 1
        top_co = sorted(co_authors.items(), key=lambda x: -x[1])[:10]
        return jsonify(
            {
                "name": author.name,
                "total_papers": len(items),
                "open_access": oa,
                "oa_rate": round(oa / len(items) * 100, 1) if items else 0,
                "active_years": years,
                "faculties": faculties,
                "departments": depts,
                "top_collaborators": [{"name": n, "papers": c} for n, c in top_co],
                "papers": [
                    {
                        "id": i.id,
                        "title": i.title,
                        "doi": i.doi,
                        "year": i.publication_date.year if i.publication_date else None,
                        "is_oa": "openAccess" in (i.dc_rights or ""),
                    }
                    for i in sorted(
                        items,
                        key=lambda x: x.publication_date
                        or __import__("datetime").datetime.min,
                        reverse=True,
                    )[:20]
                ],
            }
        )
    finally:
        session.close()


@app.route("/api/analytics/language-research")
def language_research():
    """Language & Culture research - returns SC papers matched by language keywords."""
    from uraas.config.language_research import score_item
    from uraas.services.sc_engine import SC_FILTER

    session = SessionLocal()
    try:
        institution = request.args.get("institution", "").strip()
        q = session.query(Item).filter(SC_FILTER)
        if institution:
            q = q.filter(Item.institution.ilike(f"%{institution}%"))
        items = q.all()

        matches = []
        keyword_counts: dict = {}
        for item in items:
            try:
                score, matched = score_item(item.title or "", item.abstract or "")
                if not score:
                    continue
                # Count only the actual matched language terms (not all words)
                for term in matched:
                    t = term.lower()
                    keyword_counts[t] = keyword_counts.get(t, 0) + 1
                matches.append(
                    {
                        "id": item.id,
                        "title": item.title,
                        "year": (
                            item.publication_date.year
                            if item.publication_date
                            else None
                        ),
                        "authors": [a.name for a in item.authors[:4]],
                        "is_oa": "openAccess" in (item.dc_rights or ""),
                        "score": score,
                        "matched_terms": matched[:6],
                    }
                )
            except Exception as e:
                logger.error("language_research item %s: %s", item.id, e)
                continue

        matches.sort(key=lambda x: (-x["score"], -(x.get("year") or 0)))
        top_keywords = sorted(keyword_counts.items(), key=lambda x: -x[1])[:20]
        return jsonify(
            {
                "total_language_papers": len(matches),
                "top_keywords": [{"keyword": k, "count": v} for k, v in top_keywords],
                "papers": matches[:50],
            }
        )
    except Exception as e:
        logger.error("language_research: %s", e)
        return (
            jsonify(
                {
                    "error": "Internal server error",
                    "total_language_papers": 0,
                    "top_keywords": [],
                    "papers": [],
                }
            ),
            500,
        )
    finally:
        session.close()


# Multi-Institution Comparator (APA Core Feature)


@app.route("/api/comparator/compare", methods=["POST"])
def compare_institutions():
    """
    Compare multiple institutions across all metrics.
    Request body: {"ror_ids": ["ror1", "ror2", "ror3"]}
    """
    try:
        from uraas.services.comparator_engine import ComparatorEngine

        data = request.get_json()
        ror_ids = data.get("ror_ids", [])

        if not ror_ids or len(ror_ids) < 2:
            return jsonify({"error": "Provide at least 2 ROR IDs"}), 400

        if len(ror_ids) > 15:
            return jsonify({"error": "Maximum 15 institutions"}), 400

        comparison = ComparatorEngine.compare_institutions(ror_ids)
        return jsonify(comparison)

    except Exception as e:
        logger.error(f"compare_institutions: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/comparator/collaboration-mesh", methods=["POST"])
def collaboration_mesh():
    """
    Get collaboration network data for geographic visualization.
    Request body: {"ror_ids": ["ror1", "ror2", "ror3"]}
    """
    try:
        from uraas.services.comparator_engine import ComparatorEngine

        data = request.get_json()
        ror_ids = data.get("ror_ids", [])

        if not ror_ids:
            return jsonify({"error": "Provide ROR IDs"}), 400

        mesh = ComparatorEngine.get_collaboration_matrix(ror_ids)
        return jsonify(mesh)

    except Exception as e:
        logger.error(f"collaboration_mesh: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/comparator/senate-report", methods=["POST"])
def generate_senate_report():
    """
    Generate comprehensive senate report.
    Request body: {"ror_ids": ["ror1", "ror2"], "format": "json"}
    """
    try:
        from uraas.services.comparator_engine import ComparatorEngine

        data = request.get_json()
        ror_ids = data.get("ror_ids", [])
        format_type = data.get("format", "json")

        if not ror_ids:
            return jsonify({"error": "Provide ROR IDs"}), 400

        report = ComparatorEngine.generate_senate_report(ror_ids, format_type)

        if format_type == "json":
            return jsonify(report)
        elif format_type == "csv":
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(
                [
                    "Institution",
                    "ROR",
                    "SC Papers",
                    "SC Authors",
                    "OA Rate %",
                    "Indigenous Knowledge",
                    "African Literature",
                    "Papers/Author",
                ]
            )
            for inst in report["detailed_comparison"]["institutions"]:
                m = inst["metrics"]
                writer.writerow(
                    [
                        inst["name"],
                        inst["ror_id"],
                        m.get("total_papers", 0),
                        m.get("total_authors", 0),
                        m.get("oa_rate", 0),
                        m.get("indigenous_knowledge", 0),
                        m.get("african_literature", 0),
                        m.get("papers_per_author", 0),
                    ]
                )
            output.seek(0)
            return Response(
                output.getvalue(),
                mimetype="text/csv",
                headers={
                    "Content-Disposition": "attachment; filename=senate_report.csv"
                },
            )
        elif format_type == "pdf":
            # Plain-text report (PDF rendering would need reportlab; keep deps minimal)
            lines = [
                report["title"],
                "=" * len(report["title"]),
                f"Generated: {report['generated_at']}",
                f"Institutions: {report['institutions_analyzed']}",
                "",
                "Executive Summary:",
            ]
            for k, v in report["executive_summary"].items():
                lines.append(f"  {k}: {v}")
            lines += ["", "Recommendations:"]
            for r in report.get("recommendations", []):
                lines.append(f"  - {r}")
            return Response(
                "\n".join(lines),
                mimetype="text/plain",
                headers={
                    "Content-Disposition": "attachment; filename=senate_report.txt"
                },
            )
        else:
            return jsonify({"error": "Invalid format"}), 400

    except Exception as e:
        logger.error(f"generate_senate_report: {e}")
        return jsonify({"error": str(e)}), 500


# Citation Tracking & Bibliometrics


@app.route("/api/citations/<int:item_id>")
def get_citations(item_id):
    """Get citation data for a paper - enriched with ARK + Pan-African share (Phase 5).

    Citation count resolution (highest trustworthy value wins, never clobbered
    to zero):
      1. cited_by_count captured at crawl time from OpenAlex (authoritative).
      2. CitationMetrics row, if a separate citation update has run.
      3. Lazy live fetch from OpenAlex/Crossref when we have a DOI but no count
         yet - result is persisted back to cited_by_count for next time.
    """
    session = SessionLocal()
    doi = None
    try:
        item = session.query(Item).filter_by(id=item_id).first()
        # Base citation count from DB (fast, no API call)
        base = {
            "item_id": item_id,
            "citation_count": (item.cited_by_count or 0) if item else 0,
            "ark": (item.ark or "") if item else "",
            "docid": (item.docid or "") if item else "",
            "african_citation_share": item.african_citation_share if item else None,
            "openalex_id": (item.openalex_id or "") if item else "",
        }
        doi = item.doi if item else None
    except Exception:
        base = {"item_id": item_id, "citation_count": 0}
    finally:
        session.close()

    # Supplement with live CitationMetrics record (citing-paper list + count),
    # but never let it overwrite a good count with zero.
    try:
        from uraas.services.citation_tracker import get_paper_citations

        live = get_paper_citations(item_id)
        live_count = live.pop("citation_count", 0) or 0
        base.update(live)  # citing_papers, last_updated, etc.
        base["citation_count"] = max(base.get("citation_count", 0) or 0, live_count)
    except Exception as e:
        logger.debug(f"get_citations live lookup {item_id}: {e}")

    # Lazy live fetch: if we still have zero citations but do have a DOI, query
    # OpenAlex/Crossref once and persist the result so it sticks next time.
    if not base.get("citation_count") and doi:
        try:
            from uraas.services.citation_tracker import CitationTracker

            count = CitationTracker.fetch_citations_crossref(doi)
            if not count:
                oa = CitationTracker.fetch_citations_openalex(doi)
                count = (oa or {}).get("citation_count", 0)
            if count:
                base["citation_count"] = count
                s2 = SessionLocal()
                try:
                    it = s2.query(Item).filter_by(id=item_id).first()
                    if it and not (it.cited_by_count or 0):
                        it.cited_by_count = int(count)
                        s2.commit()
                finally:
                    s2.close()
        except Exception as e:
            logger.debug(f"get_citations lazy fetch {item_id}: {e}")

    return jsonify(base)


@app.route("/api/citations/velocity/export.csv")
def citations_velocity_csv():
    """Phase 4 - Streaming CSV export of the citation velocity time-series.

    Columns: year, citations_received, pan_african_share_pct, items_covered
    Query param: ?institution=<short_name>
    """
    try:
        institution = request.args.get("institution", "").strip().lower() or None
        data = analytics.get_citation_velocity(institution)
        series = data.get("by_year", [])
        share = data.get("pan_african_share_pct")
        covered = data.get("pan_african_share_items", 0)

        def gen():
            yield [
                "Year",
                "Citations Received",
                "Pan-African Share %",
                "Items Covered (pan-African)",
            ]
            for row in series:
                yield [
                    row["year"],
                    row["citations"],
                    share if share is not None else "",
                    covered,
                ]

        return csv_response(gen(), "citation_velocity.csv")
    except Exception as e:
        logger.error(f"citations_velocity_csv: {e}")
        return api_error(str(e))


@app.route("/api/citations/<int:item_id>/graph")
def citation_graph(item_id):
    """The stored citation edge list for one record, both directions.

    `citing` are works that cite this record, `references` are works it
    cites. Most of both are external to the corpus, so each entry carries
    its own DOI/OpenAlex id and an `internal_id` that is null unless URAAS
    also holds that work. Empty until the graph has been synced for this
    record (see /api/citations/coverage).
    """
    limit = clamped_int("limit", 200, 1, 500)
    try:
        from uraas.services.citation_tracker import get_paper_citations

        data = get_paper_citations(item_id, limit=limit)
        return jsonify(
            {
                "item_id": item_id,
                "citation_count": data.get("citation_count", 0),
                "last_updated": data.get("last_updated"),
                "citing": data.get("citing_papers", []),
                "references": data.get("references", []),
                "edges_stored": data.get("edges_stored", {}),
            }
        )
    except Exception as e:
        logger.error(f"citation_graph({item_id}): {e}")
        return api_error(str(e))


@app.route("/api/citations/coverage")
def citation_coverage():
    """How much of the corpus has a stored citation graph."""
    try:
        from uraas.services.citation_tracker import get_citation_graph_coverage

        return jsonify(get_citation_graph_coverage())
    except Exception as e:
        logger.error(f"citation_coverage: {e}")
        return api_error(str(e))


@app.route("/api/citations/update/<int:item_id>", methods=["POST"])
def update_citations(item_id):
    """Manually trigger citation update for a paper."""
    try:
        from uraas.services.citation_tracker import CitationTracker

        success = CitationTracker.update_paper_citations(item_id)
        return jsonify({"success": success, "item_id": item_id})
    except Exception as e:
        logger.error(f"update_citations {item_id}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/admin/citations/sync-graph/<int:item_id>", methods=["POST"])
def admin_sync_citation_graph(item_id):
    """Fetch and store one record's citation edge list (admin only)."""
    try:
        from uraas.services.citation_tracker import CitationTracker

        return jsonify(CitationTracker.sync_citation_graph(item_id))
    except Exception as e:
        logger.error(f"admin_sync_citation_graph({item_id}): {e}")
        return api_error(str(e))


# DOCiD auto-sync: keep the ingested corpus current without a scheduler.
#
# The hourly catch-up in uraas.tasks.beat_schedule only fires where celery
# beat runs, which is the Compose stack. The Space runs gunicorn and nothing
# else, so without this an ingested corpus is frozen at whenever someone last
# ran a backfill by hand. Opt-in via DOCID_AUTO_SYNC, because it sends
# recurring traffic to a third party.
_docid_auto_sync_started = False
_docid_auto_sync_state = {"runs": 0, "last_result": None, "last_error": None}
_docid_ingest_lock = threading.Lock()


def _docid_auto_sync_loop():
    """Walk DOCiD's newest records periodically and ingest anything new.

    Only ever catches NEW records. The API has no modified_since filter, so a
    record edited in place on the platform keeps its original `published`
    timestamp and never resurfaces here - picking those up needs a full
    re-ingest, or that filter, which is the first thing worth asking the
    Africa PID Alliance for.
    """
    import time as _time

    from uraas.tasks import docid_incremental

    _time.sleep(max(0, config.DOCID_AUTO_SYNC_DELAY_S))
    while True:
        if not _docid_ingest_lock.acquire(blocking=False):
            logger.info(
                "[docid-auto-sync] skipped tick because another ingest is running"
            )
            _time.sleep(max(60, config.DOCID_AUTO_SYNC_INTERVAL_S))
            continue
        try:
            result = docid_incremental(max_pages=config.DOCID_AUTO_SYNC_MAX_PAGES)
            _docid_auto_sync_state["runs"] += 1
            _docid_auto_sync_state["last_result"] = result
            _docid_auto_sync_state["last_error"] = None
            if result.get("created"):
                logger.info(
                    "[docid-auto-sync] ingested %s new record(s)", result["created"]
                )
                analytics_cache.invalidate_all()
        except Exception as exc:
            # A third party being down must never take the dashboard with it.
            _docid_auto_sync_state["last_error"] = str(exc)
            logger.error("[docid-auto-sync] failed: %s", exc)
        finally:
            _docid_ingest_lock.release()
        _time.sleep(max(60, config.DOCID_AUTO_SYNC_INTERVAL_S))


def start_docid_auto_sync():
    """Start the auto-sync thread once per process."""
    global _docid_auto_sync_started
    if _docid_auto_sync_started or not config.DOCID_AUTO_SYNC:
        return False
    _docid_auto_sync_started = True
    threading.Thread(
        target=_docid_auto_sync_loop, name="docid-auto-sync", daemon=True
    ).start()
    logger.info(
        "[docid-auto-sync] enabled: first run in %ss, then every %ss",
        config.DOCID_AUTO_SYNC_DELAY_S,
        config.DOCID_AUTO_SYNC_INTERVAL_S,
    )
    return True


start_docid_auto_sync()


# DOCiD ingest - pulling Africa PID Alliance records into URAAS


@app.route("/api/docid/ingest/coverage")
def docid_ingest_coverage():
    """How much of the DOCiD corpus URAAS holds, and whether a real worker
    is available to pull the rest.

    `?remote=0` answers from the local database alone, skipping the live
    call to the DOCiD platform that fetches their total.
    """
    probe = request.args.get("remote", "1").lower() not in ("0", "false", "no")
    try:
        from uraas.services.docid_ingest import ingest_coverage
        from uraas.tasks import queue_status

        return jsonify(
            {
                **ingest_coverage(probe_remote=probe),
                "queue": queue_status(),
                "auto_sync": {
                    "enabled": config.DOCID_AUTO_SYNC,
                    "running": _docid_auto_sync_started,
                    "interval_s": config.DOCID_AUTO_SYNC_INTERVAL_S,
                    **_docid_auto_sync_state,
                },
            }
        )
    except Exception as e:
        logger.error(f"docid_ingest_coverage: {e}")
        return api_error(str(e))


@app.route("/api/docid/enrichment/<publication_id>")
def docid_enrichment_one(publication_id):
    """Keywords and citations for one DOCiD record, by THEIR publication id.

    DOCiD knows publication 4185, not URAAS item 58, so this is addressed by
    their id rather than ours. 404 means the record has not been ingested
    yet, which /api/docid/ingest/coverage will confirm.
    """
    try:
        from uraas.services.docid_ingest import enrichment_by_source_id

        data = enrichment_by_source_id(publication_id)
        if data is None:
            return api_error(
                "No such DOCiD record has been ingested into URAAS. "
                "See /api/docid/ingest/coverage.",
                404,
            )
        return jsonify(data)
    except Exception as e:
        logger.error(f"docid_enrichment_one({publication_id}): {e}")
        return api_error(str(e))


@app.route("/api/docid/enrichment/<publication_id>/related")
def docid_enrichment_related(publication_id):
    """Related records for one DOCiD publication, addressed by THEIR publication id.

    Uses Groq LLM + OpenAlex/Europe PMC citations, mentions, and online paper
    discovery when `GROQ_API_KEY` is configured (`?mode=auto|llm|keywords`).
    When LLM mode is active and `docid_only` is omitted, defaults to
    `docid_only=False` so newly discovered & ingested online papers are
    returned alongside in-DOCiD matches. Pass `?docid_only=1` or `?docid_only=0`
    to control filtering explicitly, and `?refresh=1` to bypass the TTL cache.
    """
    limit = clamped_int("limit", 10, 1, 50)
    mode = (request.args.get("mode") or "auto").strip().lower()
    refresh = request.args.get("refresh", "").strip().lower() in ("1", "true", "yes")
    docid_only_raw = request.args.get("docid_only")
    if docid_only_raw is None or docid_only_raw.strip() == "":
        llm_active = config.LLM_RELATED_ENABLED and bool(config.GROQ_API_KEY)
        docid_only = not (mode == "llm" or (mode == "auto" and llm_active))
    else:
        docid_only = docid_only_raw.strip().lower() not in ("0", "false", "no")
    try:
        from uraas.services.docid_ingest import related_by_source_id

        data = related_by_source_id(
            publication_id,
            limit=limit,
            docid_only=docid_only,
            mode=mode,
            refresh=refresh,
        )
        if data is None:
            return api_error(
                "No such DOCiD record has been ingested into URAAS. "
                "See /api/docid/ingest/coverage.",
                404,
            )
        return jsonify(data)
    except Exception as e:
        logger.error(f"docid_enrichment_related({publication_id}): {e}")
        return api_error(str(e))


@app.route("/api/docid/enrichment")
def docid_enrichment_bulk():
    """Paginated enrichment for every ingested DOCiD record.

    The bulk feed, so a partner does not have to make one request per record
    across a corpus. `?citations=1` includes citation data, which is off by
    default because it is a per-record read that is empty for the large
    majority of this corpus.
    """
    page = clamped_int("page", 1, 1, 1_000_000)
    page_size = clamped_int("page_size", 100, 1, 500)
    citations = request.args.get("citations", "").lower() in ("1", "true", "yes")
    try:
        from uraas.services.docid_ingest import enrichment_page

        return jsonify(
            enrichment_page(page=page, page_size=page_size, include_citations=citations)
        )
    except Exception as e:
        logger.error(f"docid_enrichment_bulk: {e}")
        return api_error(str(e))


@app.route("/api/admin/docid/ingest/backfill", methods=["POST"])
def admin_docid_backfill():
    """Pull the DOCiD corpus into URAAS (admin only).

    Dispatches one Celery task per index page and returns immediately. With
    no broker configured the tasks run inline instead, which for anything
    beyond a few pages will outlast the request - the response says which
    mode is in effect via `queue.eager`, and `max_pages` is there to keep an
    eager run bounded.
    """
    payload = request.get_json(silent=True) or {}

    def _int(name, default, lo, hi):
        try:
            return max(lo, min(int(payload.get(name, default)), hi))
        except (TypeError, ValueError):
            return default

    start_page = _int("start_page", 1, 1, 10_000_000)
    page_size = _int("page_size", config.DOCID_INGEST_PAGE_SIZE, 1, 1000)
    max_pages = payload.get("max_pages")
    max_pages = _int("max_pages", 5, 1, 100_000) if max_pages is not None else None

    try:
        from uraas.tasks import EAGER, docid_backfill, queue_status

        if EAGER and max_pages is None:
            # An unbounded eager backfill is one upstream request per record
            # in the request thread. Refuse rather than hang: the caller
            # almost certainly meant to run this against a real worker.
            return api_error(
                "No Celery broker configured, so this would run inline. "
                "Pass max_pages to bound it, or start the Compose stack "
                "(deploy/docker-compose.prod.yml) for a real backfill.",
                400,
            )

        def run():
            with _docid_ingest_lock:
                try:
                    result = docid_backfill(
                        start_page=start_page,
                        max_pages=max_pages,
                        page_size=page_size,
                    )
                    logger.info("docid backfill finished dispatching: %s", result)
                    analytics_cache.invalidate_all()
                except Exception as exc:
                    logger.error("docid backfill failed: %s", exc)

        threading.Thread(target=run, daemon=True).start()
        return jsonify(
            {
                "status": "started",
                "start_page": start_page,
                "page_size": page_size,
                "max_pages": max_pages,
                "queue": queue_status(),
                "poll": "/api/docid/ingest/coverage",
            }
        )
    except Exception as e:
        logger.error(f"admin_docid_backfill: {e}")
        return api_error(str(e))


@app.route("/api/admin/docid/ingest/incremental", methods=["POST"])
def admin_docid_incremental():
    """Catch up on DOCiD records published since the last ingest (admin only).

    The API exposes no modified_since filter, so this walks newest-first and
    stops at the first page holding nothing new. It therefore picks up new
    records only - edits to existing ones keep their original published
    timestamp and need a re-ingest of that record.
    """
    payload = request.get_json(silent=True) or {}
    try:
        max_pages = max(1, min(int(payload.get("max_pages", 5)), 500))
    except (TypeError, ValueError):
        max_pages = 5

    try:
        from uraas.tasks import docid_incremental, queue_status

        def run():
            with _docid_ingest_lock:
                try:
                    logger.info(
                        "docid incremental: %s", docid_incremental(max_pages=max_pages)
                    )
                    analytics_cache.invalidate_all()
                except Exception as exc:
                    logger.error("docid incremental failed: %s", exc)

        threading.Thread(target=run, daemon=True).start()
        return jsonify(
            {
                "status": "started",
                "max_pages": max_pages,
                "queue": queue_status(),
                "poll": "/api/docid/ingest/coverage",
            }
        )
    except Exception as e:
        logger.error(f"admin_docid_incremental: {e}")
        return api_error(str(e))


@app.route("/api/admin/docid/reclassify", methods=["POST"])
def admin_docid_reclassify():
    """Re-score ingested DOCiD records for Special Collections (admin only).

    For records ingested before classification was part of the ingest: they
    carry the default score of 0.0 and are therefore invisible to every
    dashboard view. Re-scores in place and deletes nothing.
    """
    payload = request.get_json(silent=True) or {}
    limit = payload.get("limit")
    try:
        limit = int(limit) if limit is not None else None
    except (TypeError, ValueError):
        limit = None
    try:
        from uraas.services.docid_ingest import reclassify_ingested

        stats = reclassify_ingested(limit=limit)
        analytics_cache.invalidate_all()
        return jsonify(stats)
    except Exception as e:
        logger.error(f"admin_docid_reclassify: {e}")
        return api_error(str(e))


@app.route("/api/admin/docid/related/discover", methods=["POST"])
def admin_docid_related_discover():
    """Pre-warm or refresh LLM + citation/mention discovery for DOCiD ids (admin only)."""
    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("publication_ids") or []
    if not isinstance(raw_ids, list):
        return api_error("publication_ids must be a list", 400)
    try:
        limit = max(1, min(int(payload.get("limit", 10)), 50))
    except (TypeError, ValueError):
        limit = 10
    refresh = bool(payload.get("refresh", False))
    try:
        from uraas.services.docid_ingest import related_by_source_id

        results = []
        for pub_id in raw_ids[:25]:
            res = related_by_source_id(
                str(pub_id),
                limit=limit,
                docid_only=False,
                mode="llm",
                refresh=refresh,
            )
            if res is None:
                results.append({"publication_id": str(pub_id), "status": "not_found"})
            else:
                results.append(
                    {
                        "publication_id": str(pub_id),
                        "status": "ok",
                        "mode": res.get("mode"),
                        "count": res.get("count", 0),
                        "ingested_new_count": res.get("ingested_new_count", 0),
                        "cached": res.get("cached", False),
                    }
                )
        return jsonify({"status": "ok", "results": results})
    except Exception as exc:
        logger.error(f"admin_docid_related_discover: {exc}")
        return api_error(str(exc))


@app.route("/api/admin/docid/purge-source", methods=["POST"])
def admin_docid_purge_source():
    """Remove an ingested DOCiD* corpus (admin only, dry-run by default)."""
    payload = request.get_json(silent=True) or {}
    source_label = payload.get("source_label", "DOCiD (demo)")
    apply = bool(payload.get("apply", False))
    allow_active = bool(payload.get("allow_active", False))
    try:
        from uraas.services.docid_ingest import purge_source_corpus

        result = purge_source_corpus(
            source_label, apply=apply, allow_active=allow_active
        )
        if result.get("deleted"):
            analytics_cache.invalidate_all()
        return jsonify(result)
    except ValueError as exc:
        return api_error(str(exc), 400)
    except Exception as exc:
        logger.error(f"admin_docid_purge_source: {exc}")
        return api_error(str(exc))


@app.route("/api/admin/docid/ingest/record/<publication_id>", methods=["POST"])
def admin_docid_ingest_record(publication_id):
    """Pull one DOCiD publication by its remote id (admin only).

    The re-drive path for records a page task listed in `failed_ids`.
    """
    try:
        from uraas.services.docid_ingest import ingest_record

        return jsonify(ingest_record(publication_id))
    except Exception as e:
        logger.error(f"admin_docid_ingest_record({publication_id}): {e}")
        return api_error(str(e))


@app.route("/api/admin/citations/sync-graph", methods=["POST"])
def admin_sync_citation_graphs():
    """Bulk citation-graph sync (admin only).

    Runs in the background: each record is several OpenAlex round trips, so
    a batch of any useful size outlasts a request. Poll
    /api/citations/coverage to watch it progress.
    """
    payload = request.get_json(silent=True) or {}
    try:
        limit = max(1, min(int(payload.get("limit", 50)), 1000))
    except (TypeError, ValueError):
        limit = 50
    sc_only = payload.get("sc_only", True) is not False
    force = bool(payload.get("force"))

    def run():
        from uraas.services.citation_tracker import CitationTracker

        try:
            stats = CitationTracker.sync_citation_graph_bulk(
                limit=limit, sc_only=sc_only, force=force
            )
            logger.info("citation graph bulk sync finished: %s", stats)
            analytics_cache.invalidate_all()
        except Exception as exc:
            logger.error("citation graph bulk sync failed: %s", exc)

    threading.Thread(target=run, daemon=True).start()
    return jsonify(
        {
            "status": "started",
            "limit": limit,
            "sc_only": sc_only,
            "force": force,
            "poll": "/api/citations/coverage",
        }
    )


@app.route("/api/admin/clear-half-recrawl", methods=["POST"])
def clear_half_and_recrawl():
    """Delete the oldest ~50% of papers then kick off a fresh crawl (admin only).

    Designed to free space on HF Spaces persistent storage and repopulate
    with fresh data.  Returns counts immediately; the crawl runs in the
    background via the normal crawler_monitor thread.
    """
    global crawler_process
    session = SessionLocal()
    try:
        total = session.query(func.count(Item.id)).scalar() or 0
        half = max(1, total // 2)
        # Delete the oldest half by primary-key order (cheapest scan)
        old_ids = [
            r[0] for r in session.query(Item.id).order_by(Item.id).limit(half).all()
        ]
        if old_ids:
            session.query(Item).filter(Item.id.in_(old_ids)).delete(
                synchronize_session=False
            )
            session.commit()
        remaining = session.query(func.count(Item.id)).scalar() or 0
        analytics_cache.invalidate_all()
        logger.info(f"clear-half: deleted {len(old_ids)} papers, {remaining} remain")
    except Exception as exc:
        session.rollback()
        logger.error(f"clear-half: {exc}")
        return api_error(str(exc))
    finally:
        session.close()

    # Kick off a fresh crawl (same logic as /api/crawler/start)
    with crawler_lock:
        if crawler_process is None or crawler_process.poll() is not None:
            try:
                cmd = [
                    sys.executable,
                    "scripts/crawl_multi_institution.py",
                    "--spider",
                    "openalex",
                    "--institutions",
                    "unilag",
                    "--target",
                    "50",
                ]
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    cwd=os.path.dirname(
                        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                    ),
                )
                crawler_process = proc
                import threading

                threading.Thread(
                    target=crawler_monitor, args=(proc,), daemon=True
                ).start()
                crawl_started = True
            except Exception as exc2:
                logger.error(f"clear-half recrawl launch failed: {exc2}")
                crawl_started = False
        else:
            crawl_started = False

    return api_ok(
        {
            "deleted": len(old_ids),
            "remaining": remaining,
            "crawl_started": crawl_started,
        },
        narrative=f"Cleared {len(old_ids)} older papers. Fresh crawl {'started' if crawl_started else 'already running'}.",
    )


@app.route("/api/admin/api-keys", methods=["GET"])
def admin_list_api_keys():
    """List partner API keys (admin only). Never returns full key values - only the prefix stored at creation, same as scripts/manage_api_keys.py."""
    session_db = SessionLocal()
    try:
        rows = session_db.query(ApiKey).order_by(ApiKey.created_at.desc()).all()
        return api_ok(
            {
                "keys": [
                    {
                        "id": r.id,
                        "name": r.name,
                        "prefix": r.key_prefix,
                        "scope": r.scope,
                        "revoked": r.revoked,
                        "created_at": (
                            r.created_at.isoformat() if r.created_at else None
                        ),
                        "last_used_at": (
                            r.last_used_at.isoformat() if r.last_used_at else None
                        ),
                    }
                    for r in rows
                ]
            }
        )
    finally:
        session_db.close()


@app.route("/api/admin/api-keys", methods=["POST"])
def admin_create_api_key():
    """Issue a new partner API key (admin only). The plaintext value is
    returned exactly once, in this response - only its hash is persisted, so
    it can never be retrieved again after this call."""
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return api_error("name is required", status=400)

    raw = "uraas_live_" + secrets.token_urlsafe(32)
    session_db = SessionLocal()
    try:
        row = ApiKey(
            name=name,
            key_hash=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            key_prefix=raw[:20],
            scope="read",
            created_by=session.get("user"),
        )
        session_db.add(row)
        session_db.commit()
        return api_ok(
            {
                "id": row.id,
                "name": row.name,
                "prefix": row.key_prefix,
                "key": raw,
            },
            narrative="Save this key now - it will not be shown again.",
        )
    finally:
        session_db.close()


@app.route("/api/admin/api-keys/<int:key_id>/revoke", methods=["POST"])
def admin_revoke_api_key(key_id):
    """Revoke a partner API key (admin only)."""
    session_db = SessionLocal()
    try:
        row = session_db.query(ApiKey).filter(ApiKey.id == key_id).first()
        if not row:
            return api_error("Key not found", status=404)
        row.revoked = True
        row.revoked_at = datetime.utcnow()
        session_db.commit()
        return api_ok({"id": row.id, "revoked": True})
    finally:
        session_db.close()


def _run_open_access_backfill():
    """Background: resolve real open-access status for records that predate
    the spiders recording it (see scripts/backfill_open_access.py)."""
    import subprocess
    import sys as _sys

    script = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "scripts",
        "backfill_open_access.py",
    )
    try:
        proc = subprocess.Popen(
            [_sys.executable, script, "--apply"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        for line in iter(proc.stdout.readline, b""):
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                socketio.emit("terminal_output", {"line": f"[OA-BACKFILL] {text}"})
        proc.wait()
        analytics_cache.invalidate_all()
        logger.info("[oa-backfill] finished with code %s", proc.returncode)
    except Exception as exc:
        logger.error("[oa-backfill] failed: %s", exc)


@app.route("/api/admin/backfill-open-access", methods=["POST"])
def admin_backfill_open_access():
    """Resolve open-access status for existing records (admin only).

    Item.dc_rights was never written by any code path until 2026-09, so
    every record crawled before then sits at the restrictedAccess model
    default regardless of its real licence - which zeroed every OA metric
    and made /api/papers/<id>/download 403 for all non-admin callers. The
    spiders now set it at crawl time; this repairs the backlog. Runs in a
    background thread (it makes one Unpaywall call per record) and streams
    progress to the dashboard's live feed.
    """
    threading.Thread(target=_run_open_access_backfill, daemon=True).start()
    return api_ok(
        {"started": True},
        narrative="Open-access backfill started - progress is streaming to the live feed.",
    )


@app.route("/api/author/<int:author_id>/metrics")
def get_author_metrics(author_id):
    """Get bibliometric indicators for an author (h-index, citations, etc.)."""
    try:
        from uraas.services.citation_tracker import get_author_bibliometrics

        return jsonify(get_author_bibliometrics(author_id))
    except Exception as e:
        logger.error(f"get_author_metrics {author_id}: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/citations/bulk-update", methods=["POST"])
def bulk_update_citations():
    """Bulk update citations for papers (admin endpoint)."""
    try:
        from uraas.services.citation_tracker import CitationTracker

        limit = clamped_int("limit", 50, 1, 200)
        force = request.args.get("force", "false").lower() == "true"
        stats = CitationTracker.bulk_update_citations(limit=limit, force=force)
        return jsonify(stats)
    except Exception as e:
        logger.error(f"bulk_update_citations: {e}")
        return jsonify({"error": str(e)}), 500


# Advanced Search


@app.route("/api/search/advanced")
def advanced_search():
    """
    Advanced search with Boolean operators and field-specific queries.

    Query examples:
        ?q="machine learning" AND author:smith
        ?q=(covid OR pandemic) AND year:2020
        ?q=title:cancer NOT lung
        ?q=author:okonkwo AND faculty:science

    Supported fields:
        title, abstract, author, year, doi, faculty, department, keyword, language, oa

    Operators:
        AND, OR, NOT, parentheses for grouping, "quotes" for phrases
    """
    try:
        from uraas.services.advanced_search import SearchQuery

        query = request.args.get("q", "").strip()
        limit = clamped_int("limit", 50, 1, 200)
        offset = clamped_int("offset", 0, 0, 100000)
        sort_by = request.args.get(
            "sort", "relevance"
        )  # relevance, date, citations, title

        filters = {
            "year_from": request.args.get("year_from", type=int),
            "year_to": request.args.get("year_to", type=int),
            "oa_only": request.args.get("oa_only", "false").lower() == "true",
            "faculty": request.args.get("faculty"),
            "has_pdf": request.args.get("has_pdf", "false").lower() == "true",
        }

        results = SearchQuery.execute_search(
            query=query, limit=limit, offset=offset, sort_by=sort_by, filters=filters
        )

        return jsonify(results)

    except Exception as e:
        logger.error(f"advanced_search: {e}")
        return jsonify({"error": str(e), "total": 0, "results": []}), 500


@app.route("/api/search/suggest")
def search_suggestions():
    """Get autocomplete suggestions for search queries."""
    try:
        from uraas.services.advanced_search import SearchQuery

        partial = request.args.get("q", "").strip()
        field = request.args.get("field", "all")

        suggestions = SearchQuery.get_search_suggestions(partial, field)
        return jsonify({"suggestions": suggestions})

    except Exception as e:
        logger.error(f"search_suggestions: {e}")
        return jsonify({"suggestions": []}), 500


# APA Novel Metrics


@app.route("/api/analytics/tk-vitality-score")
def tk_vitality_score():
    institution = request.args.get("institution", None)
    return jsonify(analytics.get_tk_vitality_score(institution=institution))


@app.route("/api/analytics/linguistic-diversity-index")
def linguistic_diversity_index():
    return jsonify(analytics.get_linguistic_diversity_index())


@app.route("/api/analytics/pid-coverage")
def pid_coverage():
    institution = request.args.get("institution", None)
    return jsonify(analytics.get_pid_coverage(institution=institution))


@app.route("/api/analytics/knowledge-repatriation")
def knowledge_repatriation():
    institution = request.args.get("institution", None)
    return jsonify(analytics.get_knowledge_repatriation(institution=institution))


@app.route("/api/analytics/research-diversity")
def research_diversity():
    institution = request.args.get("institution", None)
    return jsonify(analytics.get_research_diversity(institution=institution))


@app.route("/api/analytics/open-science-health")
def open_science_health():
    institution = request.args.get("institution", None)
    return jsonify(analytics.get_open_science_health(institution=institution))


@app.route("/api/analytics/special-collections")
def special_collections():
    institution = request.args.get("institution", None)
    return jsonify(analytics.get_special_collections_metrics(institution=institution))


@app.route("/api/analytics/special-collections/overview")
def special_collections_overview():
    institution = request.args.get("institution", None)
    return jsonify(analytics.get_special_collections_overview(institution=institution))


@app.route("/api/analytics/special-collections/export.csv")
def export_special_collections_csv():
    """Download special collections data as CSV."""
    try:
        rows = analytics.get_special_collections_csv_data()
        output = io.StringIO()
        writer = csv.writer(output)
        for row in rows:
            writer.writerow(row)
        output.seek(0)
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={
                "Content-Disposition": "attachment; filename=uraas_special_collections.csv"
            },
        )
    except Exception as e:
        logger.error(f"export_special_collections_csv: {e}")
        return jsonify({"error": str(e)}), 500


# -- Framework Alignment endpoints (AU charters / Agenda 2063 / blocs) --------
# Scores are precomputed at ingest / by scripts/backfill_alignment.py and read
# from alignment_aggregates - these endpoints never score at request time.


def _resolve_inst_name():
    institution = request.args.get("institution", "").strip().lower()
    return analytics._resolve_institution_name(institution) if institution else None


def _alignment_top_papers(session, top_item_ids, framework, pillar):
    """Evidence chips: resolve top item ids to titles + matched keywords."""
    from uraas.services.alignment_engine import get_alignment

    ids = [int(i) for i in (top_item_ids or "").split(",") if i]
    papers = []
    for item in session.query(Item).filter(Item.id.in_(ids)).all():
        pdata = (
            get_alignment(item).get(framework, {}).get("pillars", {}).get(pillar, {})
        )
        papers.append(
            {
                "id": item.id,
                "title": item.title or "Untitled",
                "score": pdata.get("score", 0),
                "matched_keywords": pdata.get("matched_keywords", [])[:4],
            }
        )
    papers.sort(key=lambda p: -p["score"])
    return papers


@app.route("/api/alignment/frameworks")
def alignment_frameworks():
    """All frameworks + pillar metadata for the selector UI."""
    from uraas.config.alignment_frameworks import FRAMEWORK_GROUPS, FRAMEWORKS
    from uraas.services.alignment_engine import scoring_mode

    frameworks = [
        {
            "key": fkey,
            "name": f["name"],
            "type": f["type"],
            "year": f.get("year"),
            "color": f.get("color", "#3b82f6"),
            "pillars": [
                {"key": pk, "name": p["name"], "description": p["description"]}
                for pk, p in f["pillars"].items()
            ],
        }
        for fkey, f in FRAMEWORKS.items()
    ]
    return api_ok(
        {"frameworks": frameworks, "groups": FRAMEWORK_GROUPS, "mode": scoring_mode()}
    )


@app.route("/api/alignment/profile")
def alignment_profile():
    """Radar-chart profile for one framework: per-pillar avg score + evidence."""
    from uraas.config.alignment_frameworks import FRAMEWORKS, GAP_THRESHOLD
    from uraas.database import AlignmentAggregate
    from uraas.services.narratives import narrate

    framework = request.args.get("framework", "agenda2063")
    if framework not in FRAMEWORKS:
        return api_error(f"Unknown framework: {framework}", 400)
    inst_name = _resolve_inst_name()

    cache_key = f"align_profile_{framework}_{inst_name or 'all'}"
    cached = analytics_cache.get(cache_key)
    if cached:
        return jsonify(cached)

    session = SessionLocal()
    try:
        fdef = FRAMEWORKS[framework]
        rows = {
            r.pillar: r
            for r in session.query(AlignmentAggregate)
            .filter_by(institution=inst_name or "", framework=framework)
            .all()
        }
        pillars = []
        for pkey, pdef in fdef["pillars"].items():
            r = rows.get(pkey)
            avg = r.avg_score if r else 0.0
            pillars.append(
                {
                    "key": pkey,
                    "name": pdef["name"],
                    "avg_score": avg,
                    "paper_count": r.paper_count if r else 0,
                    "is_gap": avg < GAP_THRESHOLD,
                    "top_papers": (
                        _alignment_top_papers(session, r.top_item_ids, framework, pkey)
                        if r
                        else []
                    ),
                }
            )

        scores = [p["avg_score"] for p in pillars]
        top = max(pillars, key=lambda p: p["avg_score"]) if pillars else None
        data = {
            "framework": framework,
            "framework_name": fdef["name"],
            "color": fdef.get("color", "#3b82f6"),
            "institution": inst_name or "All Institutions",
            "pillars": pillars,
            "overall_score": round(sum(scores) / len(scores), 1) if scores else 0,
            "gap_threshold": GAP_THRESHOLD,
        }
        narrative = (
            narrate(
                "alignment_profile",
                institution=inst_name or "The repository",
                top_pillar=top["name"],
                top_score=top["avg_score"],
                top_count=top["paper_count"],
                gap_count=sum(1 for p in pillars if p["is_gap"]),
                pillar_count=len(pillars),
                threshold=GAP_THRESHOLD,
            )
            if top
            else ""
        )
        resp = api_ok(data, narrative=narrative, methodology_key="alignment_score")
        analytics_cache.set(cache_key, resp.get_json(), ttl=1800)
        return resp
    except Exception as e:
        logger.error(f"alignment_profile: {e}")
        return api_error(str(e))
    finally:
        session.close()


@app.route("/api/alignment/matrix")
def alignment_matrix():
    """Heatmap cells: every (framework, pillar) avg score for one institution."""
    from uraas.config.alignment_frameworks import FRAMEWORKS
    from uraas.database import AlignmentAggregate

    inst_name = _resolve_inst_name()
    cache_key = f"align_matrix_{inst_name or 'all'}"
    cached = analytics_cache.get(cache_key)
    if cached:
        return jsonify(cached)

    session = SessionLocal()
    try:
        rows = (
            session.query(AlignmentAggregate)
            .filter_by(institution=inst_name or "")
            .all()
        )
        scored = {(r.framework, r.pillar): r for r in rows}
        cells = []
        for fkey, f in FRAMEWORKS.items():
            for pkey, pdef in f["pillars"].items():
                r = scored.get((fkey, pkey))
                cells.append(
                    {
                        "framework": fkey,
                        "framework_name": f["name"],
                        "pillar": pkey,
                        "pillar_name": pdef["name"],
                        "avg_score": r.avg_score if r else 0.0,
                        "paper_count": r.paper_count if r else 0,
                    }
                )
        data = {
            "institution": inst_name or "All Institutions",
            "frameworks": [
                {"key": k, "name": f["name"], "color": f.get("color")}
                for k, f in FRAMEWORKS.items()
            ],
            "cells": cells,
        }
        resp = api_ok(data, methodology_key="alignment_score")
        analytics_cache.set(cache_key, resp.get_json(), ttl=1800)
        return resp
    except Exception as e:
        logger.error(f"alignment_matrix: {e}")
        return api_error(str(e))
    finally:
        session.close()


@app.route("/api/alignment/gaps")
def alignment_gaps():
    """Research Gap Radar: pillars below threshold, ascending by score."""
    from uraas.config.alignment_frameworks import FRAMEWORKS, GAP_THRESHOLD
    from uraas.database import AlignmentAggregate
    from uraas.services.narratives import narrate

    inst_name = _resolve_inst_name()
    try:
        threshold = float(request.args.get("threshold", GAP_THRESHOLD))
    except ValueError:
        threshold = GAP_THRESHOLD

    session = SessionLocal()
    try:
        rows = {
            (r.framework, r.pillar): r
            for r in session.query(AlignmentAggregate)
            .filter_by(institution=inst_name or "")
            .all()
        }
        gaps = []
        for fkey, f in FRAMEWORKS.items():
            for pkey, pdef in f["pillars"].items():
                r = rows.get((fkey, pkey))
                avg = r.avg_score if r else 0.0
                if avg < threshold:
                    gaps.append(
                        {
                            "framework": fkey,
                            "framework_name": f["name"],
                            "pillar": pkey,
                            "pillar_name": pdef["name"],
                            "avg_score": avg,
                            "paper_count": r.paper_count if r else 0,
                        }
                    )
        gaps.sort(key=lambda g: g["avg_score"])
        worst = gaps[0] if gaps else None
        narrative = (
            narrate(
                "alignment_gaps",
                gap_count=len(gaps),
                framework_count=len({g["framework"] for g in gaps}),
                worst_pillar=worst["pillar_name"],
                worst_framework=worst["framework_name"],
                worst_score=worst["avg_score"],
            )
            if worst
            else ""
        )
        return api_ok(
            {
                "gaps": gaps,
                "threshold": threshold,
                "institution": inst_name or "All Institutions",
            },
            narrative=narrative,
            methodology_key="alignment_gap",
        )
    except Exception as e:
        logger.error(f"alignment_gaps: {e}")
        return api_error(str(e))
    finally:
        session.close()


@app.route("/api/alignment/export.csv")
def alignment_export_csv():
    """CSV of the full alignment matrix for the selected institution."""
    from uraas.config.alignment_frameworks import FRAMEWORKS
    from uraas.database import AlignmentAggregate

    inst_name = _resolve_inst_name()
    session = SessionLocal()
    try:
        rows = {
            (r.framework, r.pillar): r
            for r in session.query(AlignmentAggregate)
            .filter_by(institution=inst_name or "")
            .all()
        }

        def generate():
            yield ["Framework", "Pillar", "Avg Score (0-100)", "Aligned Papers"]
            for fkey, f in FRAMEWORKS.items():
                for pkey, pdef in f["pillars"].items():
                    r = rows.get((fkey, pkey))
                    yield [
                        f["name"],
                        pdef["name"],
                        r.avg_score if r else 0.0,
                        r.paper_count if r else 0,
                    ]

        return csv_response(generate(), "alignment_matrix.csv")
    except Exception as e:
        logger.error(f"alignment_export_csv: {e}")
        return api_error(str(e))
    finally:
        session.close()


# -- Intra-African collaboration endpoints -------------------------------------


@app.route("/api/collaboration/overview")
def collaboration_overview():
    """Intra-African Collaboration Index + benchmark context."""
    from uraas.services.narratives import narrate

    try:
        institution = request.args.get("institution", "").strip().lower() or None
        data = analytics.get_collaboration_overview(institution)
        partners = data.get("top_partner_countries", [])
        narrative = narrate(
            "intra_african" if partners else "intra_african_no_partner",
            pct=data.get("intra_african_pct", 0),
            ratio=data.get("ratio_vs_baseline", 0),
            baseline=data.get("baseline_pct", 8.4),
            top_partner=partners[0]["name"] if partners else "",
        )
        return api_ok(
            data,
            narrative=narrative,
            methodology_key="intra_african_collaboration",
        )
    except Exception as e:
        logger.error(f"collaboration_overview: {e}")
        return api_error(str(e))


@app.route("/api/collaboration/matrix")
def collaboration_matrix():
    """African country-pair co-publication matrix."""
    from uraas.services.narratives import narrate

    try:
        institution = request.args.get("institution", "").strip().lower() or None
        data = analytics.get_country_pair_matrix(institution)
        top = data["pairs"][0] if data["pairs"] else None
        narrative = (
            narrate(
                "country_pairs",
                pair_count=len(data["pairs"]),
                country_a=top["source_name"],
                country_b=top["target_name"],
                count=top["count"],
            )
            if top
            else ""
        )
        return api_ok(data, narrative=narrative, methodology_key="country_pair_matrix")
    except Exception as e:
        logger.error(f"collaboration_matrix: {e}")
        return api_error(str(e))


@app.route("/api/institution/info")
def institution_info():
    """Return home-country ISO2 for the selected institution.

    Used by the frontend to highlight the institution's country on the
    Africa choropleth even when no intra-African collaboration data exists.
    """
    from uraas.config.african_countries import COUNTRY_NAMES
    from uraas.config.institutions import get_registry

    institution = request.args.get("institution", "").strip().lower() or None
    if not institution:
        return api_ok(
            {"country_code": None, "country_name": None, "institution_name": None}
        )

    registry = get_registry()
    inst_cfg = registry.get(institution)
    if not inst_cfg:
        return api_ok(
            {"country_code": None, "country_name": None, "institution_name": None}
        )

    country_name = getattr(inst_cfg, "country", None) or ""
    name_to_iso2 = {v.lower(): k for k, v in COUNTRY_NAMES.items()}
    country_code = name_to_iso2.get(country_name.lower())

    return api_ok(
        {
            "country_code": country_code,
            "country_name": country_name,
            "institution_name": inst_cfg.name,
        }
    )


@app.route("/api/collaboration/countries")
def collaboration_countries():
    """Per-country paper counts for the Africa choropleth."""
    try:
        institution = request.args.get("institution", "").strip().lower() or None
        return api_ok(
            {"countries": analytics.get_country_aggregates(institution)},
            methodology_key="intra_african_collaboration",
        )
    except Exception as e:
        logger.error(f"collaboration_countries: {e}")
        return api_error(str(e))


@app.route("/api/collaboration/arcs")
def collaboration_arcs():
    """GeoJSON great-circle arcs for the collaboration map (bare GeoJSON)."""
    try:
        institution = request.args.get("institution", "").strip().lower() or None
        return jsonify(analytics.get_collaboration_arcs(institution))
    except Exception as e:
        logger.error(f"collaboration_arcs: {e}")
        return api_error(str(e))


@app.route("/api/collaboration/network")
def collaboration_network():
    """Author collaboration network with Louvain communities + centrality."""
    try:
        author = request.args.get("author", "").strip() or None
        limit = clamped_int("limit", 30, 1, 100)
        return api_ok(analytics.get_author_network(author, limit))
    except Exception as e:
        logger.error(f"collaboration_network: {e}")
        return api_error(str(e))


@app.route("/api/citations/velocity")
def citations_velocity():
    """Repository citation velocity + Pan-African citation share."""
    from uraas.services.narratives import narrate

    try:
        institution = request.args.get("institution", "").strip().lower() or None
        data = analytics.get_citation_velocity(institution)
        series = data.get("by_year", [])
        recent = series[-1]["citations"] if series else 0
        parts = []
        if series:
            parts.append(
                narrate(
                    "citation_velocity",
                    recent_rate=recent,
                    avg_first2y=data.get("avg_first2y", 0),
                )
            )
        if data.get("pan_african_share_pct") is not None:
            parts.append(
                narrate(
                    "pan_african_share",
                    share=data["pan_african_share_pct"],
                    covered=data.get("pan_african_share_items", 0),
                )
            )
        return api_ok(
            data,
            narrative=" ".join(p for p in parts if p),
            methodology_key="citation_velocity",
        )
    except Exception as e:
        logger.error(f"citations_velocity: {e}")
        return api_error(str(e))


@app.route("/api/collaboration/export.csv")
def collaboration_export_csv():
    """CSV export - ?view=matrix (default) or ?view=countries."""
    try:
        institution = request.args.get("institution", "").strip().lower() or None
        view = request.args.get("view", "matrix")
        if view == "countries":
            rows_data = analytics.get_country_aggregates(institution)

            def gen_countries():
                yield ["Country", "ISO2", "Papers", "Intra-African Papers"]
                for r in rows_data:
                    yield [r["name"], r["code"], r["papers"], r["intra_african"]]

            return csv_response(gen_countries(), "collaboration_countries.csv")

        matrix = analytics.get_country_pair_matrix(institution)

        def gen_matrix():
            yield ["Country A", "Country B", "Co-publications"]
            for p in matrix["pairs"]:
                yield [p["source_name"], p["target_name"], p["count"]]

        return csv_response(gen_matrix(), "collaboration_matrix.csv")
    except Exception as e:
        logger.error(f"collaboration_export_csv: {e}")
        return api_error(str(e))


@app.route("/api/analytics/staff-directory")
def staff_directory():
    """
    Returns real staff records with name, department, faculty, ORCID for each institution.
    Query params: ?institution=unilag (optional; returns all if omitted)
    """
    from uraas.config.institutions import get_registry

    registry = get_registry()
    institution_filter = request.args.get("institution", "").strip().lower()

    result = []
    insts = (
        [registry.get(institution_filter)]
        if institution_filter
        else registry.list_all()
    )
    insts = [i for i in insts if i]  # filter None

    for inst in insts:
        # Get dynamic authors from database
        dynamic_authors = analytics.get_top_authors(
            limit=5000, institution=inst.short_name
        )

        # Merge dynamic ORCIDs/RORs with static departments
        staff_data = []
        static_lookup = {r["name"].lower(): r for r in inst.staff_records}

        for author in dynamic_authors:
            a_name = author.get("author", "")
            static_rec = static_lookup.get(a_name.lower(), {})

            staff_data.append(
                {
                    "name": a_name,
                    "orcid": author.get("orcid") or static_rec.get("orcid"),
                    "ror": author.get("ror"),
                    "department": static_rec.get("department"),
                    "faculty": static_rec.get("faculty"),
                    "paper_count": author.get("count", 0),
                }
            )

        result.append(
            {
                "institution": inst.name,
                "short_name": inst.short_name,
                "country": inst.country,
                "staff": staff_data,
                "staff_count": len(staff_data),
                "staff_with_orcid": sum(1 for s in staff_data if s.get("orcid")),
                "departments": inst.departments,
            }
        )

    return jsonify(result)


# Export


@app.route("/api/export/papers.csv")
def export_csv():
    """Streaming CSV of every paper (yield_per avoids loading all rows)."""
    from sqlalchemy.orm import selectinload

    def generate():
        session = SessionLocal()
        try:
            yield [
                "ID",
                "Title",
                "Authors",
                "DOI",
                "ARK",
                "DocID",
                "Year",
                "Faculty",
                "Open Access",
                "Source",
            ]
            # selectinload (not joinedload) is required with yield_per - joined
            # eager loads against collections need row-uniquing, which yield_per
            # forbids.
            q = (
                session.query(Item)
                .options(
                    selectinload(Item.authors),
                    selectinload(Item.collections).selectinload(Collection.community),
                )
                .order_by(desc(Item.created_at))
            )
            for i in q.yield_per(200):
                authors = "; ".join(a.name for a in i.authors)
                faculty = i.collections[0].community.name if i.collections else ""
                year = i.publication_date.year if i.publication_date else ""
                yield [
                    i.id,
                    i.title or "",
                    authors,
                    i.doi or "",
                    i.ark or "",
                    i.docid or "",
                    year,
                    faculty,
                    "Yes" if "openAccess" in (i.dc_rights or "") else "No",
                    i.source_repository or "",
                ]
        finally:
            session.close()

    return csv_response(generate(), "uraas_papers.csv")


@app.route("/api/export/papers.bibtex")
def export_bibtex():
    session = SessionLocal()
    try:
        items = session.query(Item).order_by(desc(Item.created_at)).all()
        entries = []
        for i in items:
            authors = [a.name for a in i.authors]
            first_last = authors[0].split()[-1] if authors else "Unknown"
            year = str(i.publication_date.year) if i.publication_date else "nd"
            key = __import__("re").sub(r"[^a-zA-Z0-9]", "", f"{first_last}{year}")
            author_str = " and ".join(authors) if authors else "Unknown"
            title = (i.title or "Untitled").replace("{", "").replace("}", "")
            doi_line = f"  doi = {{{i.doi}}},\n" if i.doi else ""
            url_line = f"  url = {{{i.url}}},\n" if i.url else ""
            institution = (i.institution or "").strip() or "Unknown"
            entries.append(
                f"@article{{{key},\n  title = {{{title}}},\n  author = {{{author_str}}},\n  year = {{{year}}},\n  institution = {{{institution}}},\n"
                + doi_line
                + url_line
                + "}"
            )
        return Response(
            "\n\n".join(entries),
            mimetype="text/plain",
            headers={"Content-Disposition": "attachment; filename=uraas_papers.bib"},
        )
    finally:
        session.close()


# Crawler control

# Discovery sources and the API key (if any) each one needs to run. A source
# whose required key is unset is reported as unavailable by /api/crawler/sources
# and rejected by start_crawler - the UI greys it out so it can't be selected.
# `config_attr` is the attribute on `config` that holds the key (empty string
# when missing). Sources with config_attr=None need no key.
CRAWLER_SOURCES = [
    {
        "id": "openalex",
        "label": "OpenAlex (Default - 250M+ papers)",
        "config_attr": None,
    },
    {"id": "all", "label": "All Sources (Maximum Coverage)", "config_attr": None},
    {"id": "crossref", "label": "Crossref (DOI Registry)", "config_attr": None},
    {
        "id": "semantic_scholar",
        "label": "Semantic Scholar (AI-indexed)",
        "config_attr": None,
    },
    {"id": "doaj", "label": "DOAJ (African Open Access Journals)", "config_attr": None},
    {"id": "ajol", "label": "AJOL (African Journals Online)", "config_attr": None},
    {"id": "europepmc", "label": "EuropePMC (Biomedical)", "config_attr": None},
    {
        "id": "core",
        "label": "CORE (Global OA Repositories)",
        "config_attr": "CORE_API_KEY",
    },
    {
        "id": "pubmed",
        "label": "PubMed (Ethnobotany / Trad. Medicine)",
        "config_attr": None,
    },
    {"id": "openaire", "label": "OpenAIRE (EU/African Networks)", "config_attr": None},
    {"id": "arxiv", "label": "arXiv (STEM Preprints)", "config_attr": None},
    {"id": "orcid", "label": "ORCID (Author Registry)", "config_attr": None},
    {"id": "oai", "label": "OAI-PMH (Institutional Repository)", "config_attr": None},
]


def _source_available(src) -> bool:
    """A source is available unless it needs an API key that isn't configured."""
    attr = src.get("config_attr")
    if not attr:
        return True
    return bool(getattr(config, attr, "") or os.environ.get(attr, ""))


@app.route("/api/crawler/sources")
def crawler_sources():
    """Discovery sources + whether each is usable (its API key is configured).

    The dashboard uses this to disable any source whose key is missing so it
    can't be selected. Keeping the gating server-driven means adding a key in
    the environment is all it takes to light a source back up - no code change.
    """
    sources = [
        {
            "id": src["id"],
            "label": src["label"],
            "available": _source_available(src),
            "requires_key": src.get("config_attr") or None,
        }
        for src in CRAWLER_SOURCES
    ]
    return jsonify({"status": "success", "sources": sources})


@app.route("/api/crawler/start", methods=["POST"])
def start_crawler():
    global crawler_process
    with crawler_lock:
        if crawler_process and crawler_process.poll() is None:
            return (
                jsonify({"status": "error", "message": "Crawler already running"}),
                400,
            )
        data = request.get_json() or {}
        target = min(max(int(data.get("target", 20)), 1), 250)
        institution = data.get("institution", "unilag")
        # Validate institution against registry before passing to subprocess.
        if institution != "all":
            from uraas.config.institutions import get_registry as _get_reg

            _reg = _get_reg()
            if not _reg.get(institution):
                return (
                    jsonify(
                        {
                            "status": "error",
                            "message": f"Unknown institution: {institution}",
                        }
                    ),
                    400,
                )
        # Default ON - heavy bias toward Special Collections in every crawl.
        boost_special = bool(data.get("boost_special", True))
        sc_only = bool(data.get("sc_only", False))
        # Optional spider selection (allowlisted). "oai" = read-only harvest of
        # the institution's own repository (theses/grey literature).
        spider = data.get("spider", "openalex")
        _allowed_spiders = (
            "openalex",
            "crossref",
            "arxiv",
            "orcid",
            "oai",
            "semantic_scholar",
            "europepmc",
            "core",
            "pubmed",
            "openaire",
            "doaj",
            "ajol",
            "all",
        )
        if spider not in _allowed_spiders:
            return (
                jsonify({"status": "error", "message": f"Unknown spider: {spider}"}),
                400,
            )
        # Reject sources whose required API key isn't configured (the UI greys
        # these out, but enforce server-side too so the crawl can't be triggered
        # via a direct API call).
        _src = next((s for s in CRAWLER_SOURCES if s["id"] == spider), None)
        if _src and not _source_available(_src):
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": f"Source '{spider}' is unavailable - {_src['config_attr']} is not configured.",
                    }
                ),
                400,
            )
        # OAI date window - accept only a safe YYYY-MM-DD shape; ignore anything else.
        _date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
        from_date = data.get("from_date")
        until_date = data.get("until_date")
        from_date = (
            from_date if (from_date and _date_re.match(str(from_date))) else None
        )
        until_date = (
            until_date if (until_date and _date_re.match(str(until_date))) else None
        )
        try:
            # Derive project root and script path
            project_root = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
            script_path = os.path.join(
                project_root, "scripts", "crawl_multi_institution.py"
            )

            cmd = [__import__("sys").executable, script_path, "--target", str(target)]
            if institution != "all":
                cmd.extend(["--institutions", institution])
            cmd.extend(["--spider", spider])
            if spider == "oai":
                if from_date:
                    cmd.extend(["--from-date", from_date])
                if until_date:
                    cmd.extend(["--until-date", until_date])
            else:
                if not boost_special:
                    cmd.append("--no-boost-special")
                if sc_only:
                    cmd.append("--sc-only")

            logger.info(f"Executing crawler command: {' '.join(cmd)}")

            # Pass PYTHONUNBUFFERED so terminal output appears in real-time order
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
                env=env,
            )
            crawler_process = process
            thread = threading.Thread(
                target=crawler_monitor, args=(process,), daemon=True
            )
            thread.start()
            return jsonify(
                {
                    "status": "success",
                    "message": f"Crawler started  target {target} papers",
                }
            )
        except FileNotFoundError:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": f"Crawler script not found at {script_path}",
                    }
                ),
                500,
            )
        except Exception as e:
            logger.error("start_crawler: %s", e)
            return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/crawler/stop", methods=["POST"])
def stop_crawler():
    global crawler_process
    with crawler_lock:
        if crawler_process and crawler_process.poll() is None:
            crawler_process.terminate()
            crawler_process = None
            return jsonify({"status": "success", "message": "Crawler stopped"})
        return jsonify({"status": "warning", "message": "No crawler running"})


@app.route("/api/crawler/status")
def crawler_status():
    with crawler_lock:
        running = crawler_process is not None and crawler_process.poll() is None
    return jsonify({"status": "running" if running else "idle"})


@app.route("/api/partner/crawl/start", methods=["POST"])
def partner_crawl_start():
    """Let a partner (API key) trigger a UNILAG crawl for their own use - deliberately a much narrower capability than the admin /api/crawler/start:
    institution is always "unilag" (a key can't point the crawler anywhere
    else), target is capped far lower, and each key can only trigger one
    crawl per _PARTNER_CRAWL_COOLDOWN_S. A crawl fans out to a dozen
    third-party APIs and can end in real DOCiD registrations - nothing
    partner-triggered should be as unrestrained as the admin path.

    Shares crawler_process/crawler_lock/crawler_monitor with the admin
    trigger, so a partner crawl and an admin crawl can't run concurrently
    either way - whichever started first just holds the lock.
    """
    global crawler_process

    key_hash = hashlib.sha256(
        request.headers.get("X-API-Key", "").encode("utf-8")
    ).hexdigest()
    now = time.time()
    last = _partner_crawl_last.get(key_hash)
    if last and now - last < _PARTNER_CRAWL_COOLDOWN_S:
        wait = int(_PARTNER_CRAWL_COOLDOWN_S - (now - last))
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Crawl cooldown active - try again in {wait}s",
                }
            ),
            429,
        )

    with crawler_lock:
        if crawler_process and crawler_process.poll() is None:
            return (
                jsonify({"status": "error", "message": "A crawl is already running"}),
                400,
            )

        data = request.get_json(silent=True) or {}
        target = min(max(int(data.get("target", 20)), 1), 50)
        spider = data.get("spider", "openalex")
        _allowed_spiders = (
            "openalex",
            "crossref",
            "arxiv",
            "orcid",
            "semantic_scholar",
            "europepmc",
            "core",
            "pubmed",
            "openaire",
            "doaj",
            "ajol",
        )
        if spider not in _allowed_spiders:
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": f"Unknown or unavailable spider: {spider}",
                    }
                ),
                400,
            )
        _src = next((s for s in CRAWLER_SOURCES if s["id"] == spider), None)
        if _src and not _source_available(_src):
            return (
                jsonify(
                    {
                        "status": "error",
                        "message": f"Source '{spider}' is unavailable - {_src['config_attr']} is not configured.",
                    }
                ),
                400,
            )
        boost_special = bool(data.get("boost_special", True))

        try:
            project_root = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
            script_path = os.path.join(
                project_root, "scripts", "crawl_multi_institution.py"
            )
            cmd = [
                sys.executable,
                script_path,
                "--target",
                str(target),
                "--institutions",
                "unilag",
                "--spider",
                spider,
            ]
            if not boost_special:
                cmd.append("--no-boost-special")

            logger.info("Partner-triggered crawl: %s", " ".join(cmd))
            env = dict(os.environ, PYTHONUNBUFFERED="1")
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=1,
                env=env,
            )
            crawler_process = process
            threading.Thread(
                target=crawler_monitor, args=(process,), daemon=True
            ).start()
            _partner_crawl_last[key_hash] = now
            return jsonify(
                {
                    "status": "success",
                    "message": f"Crawl started - target {target} papers (UNILAG, {spider})",
                }
            )
        except Exception as e:
            logger.error("partner_crawl_start: %s", e)
            return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/partner/crawl/status")
def partner_crawl_status():
    with crawler_lock:
        running = crawler_process is not None and crawler_process.poll() is None
    return jsonify({"status": "running" if running else "idle"})


# Health Check Endpoint for Render


@app.route("/api/auth/role")
def auth_role():
    """Return the current session role (or null). Public endpoint used by the UI."""
    return jsonify({"role": current_role()})


@app.route("/health")
def health_check():
    """Render readiness probe (Phase 8 enhanced).

    Checks: DB connectivity + latency, disk space, analytics cache, methodology.
    Returns 200 if all checks pass, 503 if any critical check fails.
    """
    import time
    from datetime import datetime

    from sqlalchemy import text

    from uraas.config.methodology import METHODOLOGY

    t_start = time.monotonic()
    health_status = {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat(),
        "version": os.getenv("RENDER_GIT_COMMIT", "dev")[:8],
        "checks": {},
    }

    # DB check (with latency)
    t0 = time.monotonic()
    try:
        session = SessionLocal()
        session.execute(text("SELECT 1"))
        session.close()
        health_status["checks"]["database"] = {
            "status": "ok",
            "latency_ms": round((time.monotonic() - t0) * 1000, 1),
        }
    except Exception as e:
        health_status["checks"]["database"] = {"status": f"error: {str(e)}"}
        health_status["status"] = "unhealthy"
        logger.error(f"Database health check failed: {str(e)}")

    # Analytics cache probe
    try:
        analytics_cache.get("__health__")
        health_status["checks"]["cache"] = {"status": "ok"}
    except Exception as e:
        health_status["checks"]["cache"] = {"status": f"error: {str(e)}"}

    # Methodology sanity
    health_status["checks"]["methodology"] = {
        "status": "ok",
        "metric_count": len(METHODOLOGY),
    }

    # Disk space check on persistent volume
    try:
        storage_path = config.STORAGE_PATH
        if os.path.exists(storage_path):
            import shutil

            stat = shutil.disk_usage(storage_path)
            free_gb = stat.free / (1024**3)
            health_status["checks"]["disk_space_gb"] = round(free_gb, 2)
            if free_gb < 1:
                health_status["status"] = "unhealthy"
                health_status["checks"]["disk_space"] = "critical"
        else:
            health_status["checks"]["disk_space"] = "storage path not found"
    except Exception as e:
        health_status["checks"]["disk_space"] = f"error: {str(e)}"

    health_status["response_ms"] = round((time.monotonic() - t_start) * 1000, 1)
    status_code = 200 if health_status["status"] == "healthy" else 503
    return jsonify(health_status), status_code


@app.route("/api/university-registry", methods=["GET"])
def get_university_registry():
    """
    The African university registry (52 institutions across 17 countries as
    of this writing) URAAS crawls against - name, ROR, country, sub-region.

    Previously read from data/university_registry.json, a file that never
    actually existed in this repo (a genuine pre-existing bug, not a
    deployment gap - it 500'd locally too, live-verified 2026-09). The real
    registry has lived in uraas.config.institutions.InstitutionRegistry all
    along; serving it directly here means this endpoint can never drift out
    of sync with the registry the crawler itself uses.
    """
    from uraas.config.institutions import get_registry

    try:
        registry = get_registry()
        data = [
            {
                "key": inst.short_name,
                "name": inst.name,
                "ror": inst.ror,
                "country": inst.country,
                "sub_region": inst.sub_region,
            }
            for inst in registry.list_all()
        ]
        return jsonify({"status": "success", "count": len(data), "data": data})
    except Exception as e:
        logger.error(f"get_university_registry: {e}")
        return jsonify({"status": "error", "message": str(e)}), 500


@app.route("/api/reports/unilag-subregion", methods=["GET"])
def get_unilag_report():
    """
    Generate draft report of UNILAG contributions to African languages in West Africa.
    """
    session = SessionLocal()
    try:
        import json
        from datetime import datetime

        from uraas.utils.ai_classifier import AU_CHARTER_TARGETS, classify_au_targets

        # UNILAG ROR
        unilag_ror = "https://ror.org/05rk03822"

        # 1. Fetch UNILAG items
        unilag_items = session.query(Item).filter(Item.ror == unilag_ror).all()
        total_unilag = len(unilag_items)

        # 2. Fetch West Africa items (excluding UNILAG, e.g. UI and Covenant)
        west_africa_rors = [
            "https://ror.org/01js2sh04",
            "https://ror.org/0545s4788",
        ]  # UI and Covenant
        wa_items = session.query(Item).filter(Item.ror.in_(west_africa_rors)).all()
        total_wa = len(wa_items)

        # 3. Analyze UNILAG papers against AU Charter Target 2 (African Languages)
        target2_compliant = 0
        keywords_found = set()
        by_year = {}

        for item in unilag_items:
            results = classify_au_targets(
                item.title or "", item.abstract or "", item.dc_subject or ""
            )
            for r in results:
                if r["target_number"] == 2:
                    target2_compliant += 1
                    keywords_found.update(r["matched_keywords"])
                    year = item.publication_date.year if item.publication_date else None
                    if year:
                        by_year[year] = by_year.get(year, 0) + 1

        # Determine gaps
        all_t2_keywords = AU_CHARTER_TARGETS[2]["keywords"]
        keywords_gap = [kw for kw in all_t2_keywords if kw not in keywords_found]

        # 4. Compare with West African average
        wa_target2_compliant = 0
        for item in wa_items:
            results = classify_au_targets(
                item.title or "", item.abstract or "", item.dc_subject or ""
            )
            for r in results:
                if r["target_number"] == 2:
                    wa_target2_compliant += 1

        unilag_compliance_rate = (
            round(target2_compliant / total_unilag * 100, 1) if total_unilag else 0.0
        )
        wa_compliance_rate = (
            round(wa_target2_compliant / total_wa * 100, 1) if total_wa else 0.0
        )

        report_data = {
            "title": "Decolonizing Knowledge: UNILAG Contributions to African Languages & Cultural Renaissance in West Africa",
            "metadata": {
                "institution": "University of Lagos (UNILAG)",
                "subregion": "West Africa",
                "generated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
            },
            "introduction": (
                "This report evaluates the academic contributions of the University of Lagos (UNILAG) "
                "toward the development of African languages and the decolonization of science in the West African sub-region. "
                "Aligned with the African Union Charter for African Cultural Renaissance, specifically Target 2 (Development of African Languages), "
                "this analysis highlights the intersection of linguistic preservation, local knowledge systems, and active "
                "institutional engagement in decolonial research."
            ),
            "statistics": {
                "total_curated": total_unilag,
                "compliant_count": target2_compliant,
                "compliance_rate": unilag_compliance_rate,
                "gaps_count": total_unilag - target2_compliant,
                "keywords_found": list(keywords_found),
                "keywords_gap": keywords_gap,
            },
            "scores_and_trends": {
                "timeline": [
                    {"year": y, "count": by_year[y]} for y in sorted(by_year.keys())
                ],
                "comparison": {
                    "unilag_rate": unilag_compliance_rate,
                    "west_africa_rate": wa_compliance_rate,
                    "unilag_compliant": target2_compliant,
                    "west_africa_compliant": wa_target2_compliant,
                },
            },
            "conclusion": (
                f"UNILAG shows solid alignment with the African Union Charter targets, with a decolonial compliance rate of {unilag_compliance_rate}%. "
                f"Linguistic preservation is robust, particularly with keywords like '{', '.join(list(keywords_found)[:4])}' being highly active. "
                f"However, critical gaps remain in the development of scientific literature in local languages. "
                f"To bridge this gap, future research should focus on areas like '{', '.join(keywords_gap[:4])}' to ensure a more comprehensive "
                "contribution to the African Union's Renaissance targets."
            ),
        }
        return jsonify(report_data)
    except Exception as e:
        logger.error(f"get_unilag_report: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        session.close()


# -- Live IR connection + batch deposit ---------------------------------------
# All write endpoints are admin-only (ADMIN_ENDPOINTS list at the top of this
# file gates them automatically).  The approve/reject token endpoints are
# intentionally PUBLIC - the token itself is the credential.

ADMIN_ENDPOINTS.update(
    {
        "ir_status",
        "ir_collections",
        "ir_live_stats",
        "ir_queue_batch",
        "ir_list_batches",
        "ir_batch_status",
        "ir_test_harvest",
    }
)


@app.route("/api/ir/test-harvest", methods=["POST"])
def ir_test_harvest():
    """Dry-run OAI harvest: collect SC papers, send preview email, save JSON.

    Body JSON:
      institution   - short name (default: "unilag")
      count         - max SC papers to collect (default: 50, max: 100)
      email         - confirmation address (required)
      from_date     - OAI from date YYYY-MM-DD (optional)

    DOES NOT save to DB. DOES NOT deposit to IR.
    Runs in a background thread; returns immediately with a job ID.
    """
    data = request.get_json(silent=True) or {}
    institution = (data.get("institution") or "unilag").strip().lower()
    count = min(max(int(data.get("count") or 50), 1), 100)
    email = (data.get("email") or "").strip()
    from_date = (data.get("from_date") or "").strip() or None

    if not email or "@" not in email:
        return (
            jsonify(
                {"status": "error", "message": "A valid email address is required"}
            ),
            400,
        )

    from uraas.config.institutions import get_registry as _get_reg

    _reg = _get_reg()
    inst_cfg = _reg.get(institution)
    if not inst_cfg:
        return (
            jsonify(
                {"status": "error", "message": f"Unknown institution: {institution}"}
            ),
            400,
        )
    if not inst_cfg.oai_endpoint:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"'{institution}' has no OAI endpoint configured",
                }
            ),
            400,
        )

    import subprocess
    import sys as _sys

    script_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "scripts",
        "test_harvest_50.py",
    )
    cmd = [
        _sys.executable,
        script_path,
        "--institution",
        institution,
        "--count",
        str(count),
        "--email",
        email,
    ]
    if from_date:
        cmd.extend(["--from-date", from_date])

    try:
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            env=env,
        )

        # Stream output via existing SocketIO terminal
        def _monitor():
            live_filter = _LiveFeedFilter()
            for line in iter(process.stdout.readline, b""):
                line_text = line.decode("utf-8", errors="replace").strip()
                if live_filter.should_forward(line_text):
                    socketio.emit("terminal_output", {"line": line_text})
            process.wait()
            socketio.emit("terminal_output", {"line": "[TEST HARVEST] Complete."})

        threading.Thread(target=_monitor, daemon=True).start()

        return (
            jsonify(
                {
                    "status": "started",
                    "message": f"Dry-run harvest started for {inst_cfg.name}. Preview will be emailed to {email}.",
                    "institution": inst_cfg.name,
                    "count": count,
                    "email": email,
                }
            ),
            202,
        )
    except Exception as exc:
        logger.error("ir_test_harvest: %s", exc)
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/ir/status")
def ir_status():
    """Check connectivity to the live DSpace IR (no credentials needed for read)."""
    from uraas.services.ir_client import DSpaceClient

    client = DSpaceClient()
    result = client.probe()
    return jsonify(result), 200 if result.get("ok") else 503


@app.route("/api/ir/collections")
def ir_collections():
    """List DSpace collections the configured account can submit to."""
    from uraas.services.ir_client import DSpaceClient

    try:
        client = DSpaceClient()
        client.login()
        cols = client.get_submittable_collections()
        return jsonify({"status": "success", "collections": cols})
    except Exception as exc:
        logger.error("ir_collections: %s", exc)
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/ir/live-stats")
def ir_live_stats():
    """Composite live stats tile pulled directly from the UNILAG DSpace IR."""
    from uraas.services.ir_client import DSpaceClient

    try:
        client = DSpaceClient()
        stats = client.get_live_stats()
        return jsonify({"status": "success", "data": stats})
    except Exception as exc:
        logger.error("ir_live_stats: %s", exc)
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/ir/deposit/queue", methods=["POST"])
def ir_queue_batch():
    """Deposit a batch of local items directly to the live UNILAG IR.

    No email-approval step: the batch is deposited straight to DSpace using the
    configured crawler credentials (DSPACE_USERNAME / DSPACE_PASSWORD).

    Body JSON:
      item_ids         - list of local Item.id values to deposit
      collection_uuid  - DSpace collection UUID (from /api/ir/collections)
      collection_name  - display name (optional)
      approval_email   - optional; recorded for audit only, no email is sent
    """
    from uraas.services.batch_approval import queue_batch

    data = request.get_json(silent=True) or {}
    item_ids = data.get("item_ids", [])
    collection_uuid = (data.get("collection_uuid") or "").strip()
    collection_name = (data.get("collection_name") or "").strip()
    approval_email = (data.get("approval_email") or "").strip()
    requested_by = session.get("user", "admin")

    if not item_ids:
        return jsonify({"status": "error", "message": "item_ids required"}), 400
    if not isinstance(item_ids, list) or not all(isinstance(i, int) for i in item_ids):
        return (
            jsonify(
                {"status": "error", "message": "item_ids must be a list of integers"}
            ),
            400,
        )
    if len(item_ids) > 500:
        return (
            jsonify({"status": "error", "message": "Maximum 500 items per batch"}),
            400,
        )
    if not collection_uuid:
        return jsonify({"status": "error", "message": "collection_uuid required"}), 400

    try:
        result = queue_batch(
            item_ids=item_ids,
            collection_uuid=collection_uuid,
            collection_name=collection_name,
            approval_email=approval_email,
            requested_by=requested_by,
        )
        return jsonify(result), 201
    except Exception as exc:
        logger.error("ir_queue_batch: %s", exc)
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/ir/batch/<token>/approve", methods=["GET"])
def ir_approve_batch(token):
    """Email approval link - no login required; token is the credential.

    Renders a plain HTML confirmation page so it works directly in a browser
    after the approver clicks the link in their email.
    """
    # Minimal token sanity-check (URL-safe base64 chars only)
    import re as _re

    from uraas.services.batch_approval import approve_batch

    if not token or not _re.match(r"^[A-Za-z0-9_\-]{10,128}$", token):
        return (
            _approval_html("Invalid Link", "The approval link is malformed.", ok=False),
            400,
        )

    result = approve_batch(token)

    if result["status"] == "approved":
        return (
            _approval_html(
                "Deposit Approved",
                result["message"],
                ok=True,
            ),
            200,
        )
    elif result["status"] == "already_actioned":
        return (
            _approval_html(
                "Already Actioned",
                result["message"],
                ok=True,
            ),
            200,
        )
    elif result["status"] == "expired":
        return _approval_html("Link Expired", result["message"], ok=False), 410
    else:
        return _approval_html("Not Found", result["message"], ok=False), 404


@app.route("/api/ir/batch/<token>/reject", methods=["GET"])
def ir_reject_batch(token):
    """Email rejection link - no login required; token is the credential."""
    import re as _re

    from uraas.services.batch_approval import reject_batch

    if not token or not _re.match(r"^[A-Za-z0-9_\-]{10,128}$", token):
        return (
            _approval_html(
                "Invalid Link", "The rejection link is malformed.", ok=False
            ),
            400,
        )

    reason = request.args.get("reason", "Rejected via email link")
    result = reject_batch(token, reason=reason)

    if result["status"] == "rejected":
        return (
            _approval_html(
                "Batch Rejected",
                result["message"],
                ok=False,
            ),
            200,
        )
    elif result["status"] == "already_actioned":
        return _approval_html("Already Actioned", result["message"], ok=True), 200
    else:
        return _approval_html("Not Found", result["message"], ok=False), 404


@app.route("/api/ir/batches")
def ir_list_batches():
    """List all deposit batches (admin panel)."""
    from uraas.services.batch_approval import get_batches

    try:
        limit = min(int(request.args.get("limit", 50)), 200)
        batches = get_batches(limit=limit)
        return jsonify({"status": "success", "batches": batches})
    except Exception as exc:
        logger.error("ir_list_batches: %s", exc)
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/ir/batch/<token>/status")
def ir_batch_status(token):
    """Get status of a specific batch (admin polling)."""
    import re as _re

    from uraas.services.batch_approval import get_batch

    if not token or not _re.match(r"^[A-Za-z0-9_\-]{10,128}$", token):
        return jsonify({"status": "error", "message": "Invalid token"}), 400
    batch = get_batch(token)
    if not batch:
        return jsonify({"status": "error", "message": "Batch not found"}), 404
    return jsonify({"status": "success", "batch": batch})


def _approval_html(title: str, message: str, ok: bool) -> str:
    colour = "#1a7a4a" if ok else "#c0392b"
    icon = "" if ok else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>URAAS - {title}</title>
  <style>
    body{{margin:0;padding:0;background:#f4f4f4;font-family:Arial,sans-serif;display:flex;align-items:center;justify-content:center;min-height:100vh}}
    .card{{background:#fff;border-radius:10px;box-shadow:0 2px 16px rgba(0,0,0,.12);padding:48px 40px;max-width:480px;text-align:center}}
    .icon{{font-size:52px;color:{colour};margin-bottom:16px}}
    h1{{margin:0 0 12px;font-size:24px;color:#1a3a5c}}
    p{{color:#555;font-size:15px;line-height:1.6;margin:0 0 24px}}
    a{{display:inline-block;padding:12px 28px;background:#1a3a5c;color:#fff;border-radius:6px;text-decoration:none;font-size:14px}}
  </style>
</head>
<body>
  <div class="card">
    <div class="icon">{icon}</div>
    <h1>{title}</h1>
    <p>{message}</p>
    <a href="/">Return to Dashboard</a>
  </div>
</body>
</html>"""


# Error Handlers


@app.errorhandler(404)
def not_found_error(error):
    """Custom 404 error handler."""
    if request.path.startswith("/api/"):
        return jsonify({"error": "Resource not found"}), 404
    return render_template("index.html"), 404  # SPA fallback


@app.errorhandler(500)
def internal_error(error):
    """Custom 500 error handler."""
    logger.error(f"Internal server error: {str(error)}")
    if request.path.startswith("/api/"):
        return jsonify({"error": "Internal server error"}), 500
    return jsonify({"error": "Internal server error"}), 500


# Phase 8: /api/version endpoint


@app.route("/api/version")
def api_version():
    """Version manifest - commit hash + phase badges for the dashboard UI."""
    return jsonify(
        {
            "version": os.getenv("RENDER_GIT_COMMIT", "dev")[:8],
            "env": "production" if config.is_production() else "development",
            "phases_completed": [
                "P4_citation_velocity",
                "P5_ark_pids",
                "P6_credibility",
                "P7_cleanup",
                "P8_render_prep",
            ],
        }
    )


# Run

if __name__ == "__main__":
    # Apply production configuration if on Render
    from uraas.production_config import ProductionConfig

    ProductionConfig.apply_config(app)

    # Get port from environment (Render provides this)
    port = int(os.getenv("PORT", config.DASHBOARD_PORT))

    # Determine if running in production
    is_production = ProductionConfig.is_production()

    if is_production:
        logger.info("=" * 70)
        logger.info("URAAS Dashboard Starting (Production Mode)")
        logger.info("=" * 70)
        logger.info(f"Port: {port}")
        logger.info(f"Database: {os.getenv('DATABASE_URL', 'Not configured')[:50]}...")
        logger.info(f"Storage: {config.STORAGE_PATH}")
        logger.info(f"Health check: http://0.0.0.0:{port}/health")
        logger.info("=" * 70)
    else:
        logger.info("=" * 70)
        logger.info("URAAS Dashboard Starting (Development Mode)")
        logger.info("=" * 70)
        logger.info(f"Dashboard URL: http://localhost:{port}")
        logger.info("Press Ctrl+C to stop")
        logger.info("=" * 70)

    # Run with SocketIO
    socketio.run(
        app,
        host="0.0.0.0",  # nosec B104 - required to be reachable from outside the container (HF Spaces/Docker); debug is already gated off in production below
        port=port,
        debug=not is_production,
        use_reloader=not is_production,
    )
