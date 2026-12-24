"""
Configuration package for URAAS
"""

# Import config from the root config module
import os

from dotenv import load_dotenv

from .institutions import InstitutionConfig, InstitutionRegistry, get_registry

load_dotenv()


class Config:
    # Database - defaults to SQLite for local dev.
    # In any PostgreSQL deployment, DATABASE_URL must be explicitly set as an env var.
    DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///uraas.db")

    # Redis
    REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")

    # Storage
    STORAGE_PATH = os.getenv("STORAGE_PATH", "./storage")
    STORAGE_MIN_FREE_GB = float(os.getenv("STORAGE_MIN_FREE_GB", "10.0"))

    # Crawler
    RATE_LIMIT_DELAY = float(os.getenv("RATE_LIMIT_DELAY", "2.0"))
    MAX_DEPTH = int(os.getenv("MAX_DEPTH", "10"))
    CONCURRENT_REQUESTS = int(os.getenv("CONCURRENT_REQUESTS", "16"))
    # Per-wave/query pagination ceiling. Now that spiders skip (rather than
    # count) already-known duplicates toward `target`, they need headroom to
    # search deeper into a source once the shallow window is exhausted - this
    # replaces several spiders' old hardcoded `min(total, 500)` caps.
    MAX_RESULTS_SCANNED = int(os.getenv("MAX_RESULTS_SCANNED", "2000"))
    # Test/dry-run safety valve: when set, the storage pipeline skips IR
    # auto-deposit entirely regardless of DSPACE_USERNAME/PASSWORD being
    # configured. Intended for session-scoped use during test crawls
    # ($env:URAAS_DISABLE_IR_DEPOSIT = "1"), never written to .env.
    DISABLE_IR_DEPOSIT = os.getenv("URAAS_DISABLE_IR_DEPOSIT", "false").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    # Push-to-DOCiD after each crawl. Defaults OFF on production (docid-core)
    # so crawls do not automatically publish live records unless explicitly
    # opted in via URAAS_ENABLE_DOCID_PUSH=1.
    ENABLE_DOCID_PUSH = os.getenv("URAAS_ENABLE_DOCID_PUSH", "false").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

    # Dashboard
    DASHBOARD_PORT = int(os.getenv("DASHBOARD_PORT", "8080"))
    DASHBOARD_SECRET_KEY = os.getenv("DASHBOARD_SECRET_KEY", "dev-secret-key")

    # Authentication - credentials are env-provided; passwords are stored as
    # Werkzeug hashes (generate with:
    #   python -c "from werkzeug.security import generate_password_hash as g; \
    #              print(g('your-password'))"
    # ). Two roles: admin (full control) and viewer (read + OA downloads only).
    ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH", "")
    VIEWER_USERNAME = os.getenv("VIEWER_USERNAME", "viewer")
    VIEWER_PASSWORD_HASH = os.getenv("VIEWER_PASSWORD_HASH", "")

    # Comma-separated list of allowed origins for the SocketIO handshake.
    DASHBOARD_CORS_ORIGINS = os.getenv(
        "DASHBOARD_CORS_ORIGINS", "http://localhost:8080,http://127.0.0.1:8080"
    )

    @staticmethod
    def is_production() -> bool:
        """Production when on Render OR explicitly flagged (e.g. a UNILAG DMZ host)."""
        return os.getenv("RENDER") == "true" or os.getenv("URAAS_ENV") == "production"

    def validate(self) -> None:
        """Fail fast on insecure production config. Called at app startup."""
        if self.is_production():
            if (
                not self.DASHBOARD_SECRET_KEY
                or self.DASHBOARD_SECRET_KEY == "dev-secret-key"
            ):
                raise RuntimeError(
                    "DASHBOARD_SECRET_KEY must be set to a strong unique value in "
                    "production (the 'dev-secret-key' default is not allowed)."
                )
            if not self.ADMIN_PASSWORD_HASH:
                raise RuntimeError(
                    "ADMIN_PASSWORD_HASH must be set in production "
                    "(generate with werkzeug.security.generate_password_hash)."
                )
            # Warn if CORS origins haven't been tightened for production.
            # SocketIO will restrict to localhost-only origins which breaks the
            # live dashboard for remote users connecting to the UNILAG server.
            if "localhost" in self.DASHBOARD_CORS_ORIGINS:
                import warnings

                warnings.warn(
                    "DASHBOARD_CORS_ORIGINS still contains 'localhost' in production. "
                    "Set DASHBOARD_CORS_ORIGINS to the actual UNILAG HTTPS domain "
                    "(e.g. https://repository.unilag.edu.ng) in the environment.",
                    RuntimeWarning,
                    stacklevel=2,
                )

    def cors_origins(self) -> list:
        return [o.strip() for o in self.DASHBOARD_CORS_ORIGINS.split(",") if o.strip()]

    # OpenAlex - free API key (openalex.org/settings/api); keyless access is
    # being retired, so set this in production.
    OPENALEX_API_KEY = os.getenv("OPENALEX_API_KEY", "")
    OPENALEX_MAILTO = os.getenv("OPENALEX_MAILTO", "cokiki@unilag.edu.ng")

    # ARK persistent identifiers (Archival Resource Key) - 99999 is the
    # official test NAAN until the Africa PID Alliance NAAN registration lands.
    ARK_NAAN = os.getenv("ARK_NAAN", "99999")
    # Shoulder must use the betanumeric alphabet (no vowels / no 'l').
    ARK_SHOULDER = os.getenv("ARK_SHOULDER", "z1")

    # -- Public dashboard URL (needed for approval email links) ----------------
    # Set to the URL users reach the dashboard at (no trailing slash).
    DASHBOARD_BASE_URL = os.getenv(
        "DASHBOARD_BASE_URL", "http://localhost:8080"
    ).rstrip("/")

    # -- Live DSpace IR (api-ir.unilag.edu.ng) --------------------------------
    # Backend API base - NOT the Angular frontend URL.
    DSPACE_API_URL = os.getenv(
        "DSPACE_API_URL", "https://api-ir.unilag.edu.ng/server"
    ).rstrip("/")
    DSPACE_USERNAME = os.getenv("DSPACE_USERNAME", "")
    DSPACE_PASSWORD = os.getenv("DSPACE_PASSWORD", "")
    # Target DSpace collection UUID for automatic crawl-time deposits.
    # Leave blank to skip auto-deposit; set to a collection UUID to enable it.
    DSPACE_COLLECTION_UUID = os.getenv("DSPACE_COLLECTION_UUID", "")

    # -- Africa PID Alliance DOCiD™ platform (live production by default) -----
    # Real registration API - distinct from uraas.utils.docid_generator, which
    # is a purely local placeholder hash used until real credentials exist.
    # Defaults to the live production DOCiD API (matching DOCID_INGEST_API_URL);
    # override DOCID_API_URL explicitly to target demo
    # (https://docid-demo.africapidalliance.org/api/v1) or docid-core
    # (https://docid-core.africapidalliance.org/api/v1). Leave EMAIL/PASSWORD
    # blank or URAAS_ENABLE_DOCID_PUSH=false to keep auto-push disabled.
    DOCID_API_URL = os.getenv(
        "DOCID_API_URL", "https://docid.africapidalliance.org/api"
    ).rstrip("/")
    DOCID_EMAIL = os.getenv("DOCID_EMAIL", "")
    DOCID_PASSWORD = os.getenv("DOCID_PASSWORD", "")

    # -- DOCiD ingest (pulling THEIR records into URAAS) ---------------------
    # The opposite direction to DOCID_API_URL above, which is the push/
    # registration client. This reads the platform's publications so URAAS's
    # analytics, keyword and citation services can run over DOCiD's corpus
    # instead of only the local crawl.
    #
    # Production (default):
    #   https://docid.africapidalliance.org/api
    # Alternate / Demo:
    #   https://docid-core.africapidalliance.org/api/v1
    #   https://docid-demo.africapidalliance.org/api/v1
    # Reads are unauthenticated across all three.
    DOCID_INGEST_API_URL = os.getenv(
        "DOCID_INGEST_API_URL", "https://docid.africapidalliance.org/api"
    ).rstrip("/")

    # Stamped onto every ingested record's source_repository, so DOCiD records
    # are always distinguishable from the local crawl and from each other's
    # environments. Changing it makes previously ingested records look like a
    # different source, so it is part of the record identity, not cosmetic.
    DOCID_SOURCE_LABEL = os.getenv("DOCID_SOURCE_LABEL", "DOCiD (production)")

    # Records per list page. 1000 is accepted (verified live) and costs about
    # 5.7s; the per-record detail fetch dominates regardless.
    DOCID_INGEST_PAGE_SIZE = int(os.getenv("DOCID_INGEST_PAGE_SIZE", "100"))

    # The platform advertises no rate limit and returned no 429 under a burst,
    # so throttling is entirely our responsibility. This is the per-worker
    # delay between detail fetches; real concurrency is the Celery worker
    # count multiplied by this.
    DOCID_INGEST_DELAY_S = float(os.getenv("DOCID_INGEST_DELAY_S", "0.2"))
    DOCID_INGEST_TIMEOUT_S = int(os.getenv("DOCID_INGEST_TIMEOUT_S", "45"))

    # Keep the ingested DOCiD corpus current without a scheduler.
    #
    # The hourly catch-up in uraas.tasks.beat_schedule only fires where celery
    # beat runs, which is the Compose stack. The Hugging Face Space runs
    # gunicorn and nothing else, so on the Space an ingested corpus is a
    # frozen snapshot of whenever someone last ran a backfill by hand.
    #
    # With this on, the dashboard process runs the incremental walk itself in
    # a background thread. That fits the Space specifically: it sleeps when
    # idle and restarts on the next request, so the catch-up runs whenever
    # someone wakes it, and the periodic loop covers instances that stay up.
    #
    # Off by default - it sends recurring traffic to a third party's API, so
    # it is opted into deliberately rather than inherited by every deployment.
    DOCID_AUTO_SYNC = os.getenv("DOCID_AUTO_SYNC", "false").lower() in {
        "1",
        "true",
        "yes",
    }
    # Wait before the first run so a cold start serves requests before it
    # begins hitting an external API.
    DOCID_AUTO_SYNC_DELAY_S = int(os.getenv("DOCID_AUTO_SYNC_DELAY_S", "120"))
    DOCID_AUTO_SYNC_INTERVAL_S = int(os.getenv("DOCID_AUTO_SYNC_INTERVAL_S", "3600"))
    # Pages of newest-first records to walk per run. The walk stops early at
    # the first page holding nothing new, so this is only a ceiling for the
    # case where a great many records appeared at once.
    DOCID_AUTO_SYNC_MAX_PAGES = int(os.getenv("DOCID_AUTO_SYNC_MAX_PAGES", "5"))

    # -- Celery ----------------------------------------------------------------
    # Ingest is a background job: a full pull is one detail request per record
    # at roughly 1.6s each, which no HTTP request can wait for and which has
    # to survive a restart at corpus scale.
    #
    # With no broker configured, uraas.tasks runs every task eagerly, in
    # process, so local development and the single-container Hugging Face
    # Space keep working unchanged - just synchronously, and so only at small
    # scale. A real backfill needs the Compose stack (Redis + workers).
    CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "")
    CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "")

    # -- SMTP for batch approval emails ----------------------------------------
    SMTP_HOST = os.getenv("SMTP_HOST", "")
    SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").lower() == "true"
    SMTP_USER = os.getenv("SMTP_USER", "")
    SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
    SMTP_FROM = os.getenv("SMTP_FROM", "URAAS IR Deposit <uraas-bot@unilag.edu.ng>")
    S2_API_KEY = os.getenv("S2_API_KEY", "")
    CORE_API_KEY = os.getenv("CORE_API_KEY", "")
    NCBI_API_KEY = os.getenv("NCBI_API_KEY", "")
    LENS_API_KEY = os.getenv("LENS_API_KEY", "")

    # -- Groq LLM + citation/mention online related-DOCiD discovery -----------
    GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
    GROQ_API_URL = os.getenv(
        "GROQ_API_URL", "https://api.groq.com/openai/v1/chat/completions"
    )
    GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
    GROQ_FAST_MODEL = os.getenv("GROQ_FAST_MODEL", "openai/gpt-oss-20b")
    GROQ_FALLBACK_MODELS = [
        m.strip()
        for m in os.getenv(
            "GROQ_FALLBACK_MODELS", "openai/gpt-oss-20b,qwen/qwen3.8-27b"
        ).split(",")
        if m.strip()
    ]
    LLM_RELATED_ENABLED = os.getenv("URAAS_LLM_RELATED_ENABLED", "true").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    RELATED_CACHE_TTL_HOURS = int(os.getenv("URAAS_RELATED_CACHE_TTL_HOURS", "168"))
    PUSH_RELATED_TO_DOCID = os.getenv(
        "URAAS_PUSH_RELATED_TO_DOCID", "false"
    ).lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


config = Config()

__all__ = ["InstitutionConfig", "InstitutionRegistry", "get_registry", "config"]
