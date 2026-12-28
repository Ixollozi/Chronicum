from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDERS = {"", "replace_me", "changeme", "xxx"}

PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ENV_CANDIDATES = (
    PROJECT_ROOT / ".env",
    Path.cwd() / ".env",
    Path(__file__).resolve().parents[1] / ".env",
)


def _env_files() -> tuple[str, ...]:
    return tuple(str(p) for p in _ENV_CANDIDATES if p.exists()) or (str(PROJECT_ROOT / ".env"),)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=_env_files(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: str = Field(default="replace_me")
    telegram_owner_id: int = 0
    groq_api_key: str = Field(default="replace_me")
    database_url: str = Field(
        default=f"sqlite+aiosqlite:///{(PROJECT_ROOT / 'data' / 'chronicum.db').as_posix()}"
    )
    redis_url: str = Field(default="redis://127.0.0.1:6379/0")

    chronicum_lite: bool = True

    ai_provider: str = "groq"
    transcribe_provider: str = "groq"
    groq_llm_model: str = "openai/gpt-oss-120b"
    groq_whisper_model: str = "whisper-large-v3"
    # Whisper language: "auto" = omit (detect), or ISO code like "ru" / "en"
    whisper_language: str = "auto"
    whisper_max_file_mb: float = 20.0
    whisper_chunk_seconds: int = 600
    youtube_prefer_captions: bool = True
    atlas_scene_detect: bool = True
    atlas_scene_threshold: float = 0.28
    ocr_concurrency: int = 3
    # CPU threads per RapidOCR call. Unlimited threads x ocr_concurrency oversubscribe the CPU.
    ocr_threads: int = 4
    embedding_provider: str = "auto"  # auto | google | local | off
    google_embedding_model: str = "gemini-embedding-001"
    google_embedding_dim: int = 768
    # Cosine floors for semantic candidates. Gemini vectors sit higher than local-hash:
    # on-topic 0.69-0.78, off-topic up to ~0.58 (measured on the real library).
    semantic_min_sim_google: float = 0.65
    # Calibrated: unrelated local-hash cards sit at 0.25–0.27; relevant ones start at ~0.28.
    semantic_min_sim_local: float = 0.28
    # Cards closer than this (embedding cosine) are checked for contradictions
    contradiction_min_sim: float = 0.80
    # Same, for cards compared by words (no shared semantic model)
    contradiction_min_lexical: float = 0.30
    # Background comparison of old cards. None = on for a local PC, off on the production server
    contradiction_scan_enabled: bool | None = None
    contradiction_scan_pause_sec: int = 45
    contradiction_scan_idle_sec: int = 900
    contradiction_scan_daily_calls: int = 30
    # Groq limits are per model; card processing uses groq_llm_model, these use another one
    contradiction_groq_model: str = "openai/gpt-oss-20b"
    # Must support Groq's built-in browser_search
    fact_check_groq_model: str = "openai/gpt-oss-20b"
    groq_vision_model: str = "meta-llama/llama-4-maverick-17b-128e-instruct"
    google_ai_api_key: str = ""
    google_ai_model: str = "gemini-flash-lite-latest"
    # Search: max seconds to wait for the AI answer before returning the sources alone (0 = no limit).
    search_llm_timeout_sec: float = 8.0
    # After Google embeddings answer 401/429, skip them for this long (local fallback meanwhile).
    google_embed_cooldown_sec: int = 600
    # External MCP servers proxied through /mcp (JSON list; keys as ${VAR} from the server env).
    mcp_upstreams: str = ""
    mcp_upstreams_file: str = "data/mcp_upstreams.json"
    # Claude folder synced with the cloud skills/rules on this computer (default ~/.claude).
    claude_dir: str = ""

    video_preview_threshold_min: int = 10
    video_full_score_threshold: int = 6
    video_preview_fraction: float = 0.2
    # How many materials (any type) may process at once in lite/in-process mode.
    job_concurrency: int = 6
    # Cap among those for heavy media (youtube/instagram/tiktok/video).
    video_concurrency: int = 3
    # Paced batch intake queue (anti-429 backpressure for multi-item pastes).
    batch_concurrency: int = 2
    batch_delay_sec: float = 3.0
    batch_instagram_delay_sec: float = 8.0
    batch_stagger_sec: float = 2.0
    batch_rate_limit_retries: int = 2
    batch_rate_limit_wait_sec: float = 45.0
    batch_max_consecutive_rate_limits: int = 3
    arq_max_jobs: int = 4
    max_api_retries: int = 3

    storage_path: str = str(PROJECT_ROOT / "data" / "files")
    max_upload_mb: int = 200
    # Optional: Netscape cookies.txt for Instagram when Meta rate-limits anonymous downloads
    media_cookies_file: str = ""
    # Optional: chrome | firefox | edge — yt-dlp --cookies-from-browser
    media_cookies_from_browser: str = ""
    # Optional HTTP/HTTPS/SOCKS proxy URL for yt-dlp, TikTok, Instagram, and web fallback
    # (e.g. socks5h://127.0.0.1:40000 for Cloudflare WARP proxy mode).
    media_proxy_url: str = ""

    # --- Media retention & disk guard ---------------------------------------------------
    media_retention_days: int = 30
    media_cleanup_dry_run: bool = True
    media_derived_retention_days: int = 90
    media_retention_min_age_hours: int = 24
    media_cleanup_max_items: int = 500
    media_orphan_sweep: bool = False
    media_orphan_days: int = 7
    media_cleanup_log_path: str = ""
    media_disk_path: str = ""
    media_disk_alert_gb: float = 5.0
    media_disk_short_window_gb: float = 3.0
    media_disk_hard_gb: float = 1.5
    media_disk_resume_gb: float = 7.0
    media_emergency_steps_days: str = "14,7,3,1"
    media_alert_cooldown_min: int = 360
    media_alert_telegram: str = "auto"
    media_protect_usefulness_min: int = 0
    log_level: str = "INFO"
    allow_placeholder_secrets: bool = True
    web_api_token: str = "chronicum-dev-token"
    # Optional dedicated Fernet secret for encrypting stored API keys (decoupled from WEB_API_TOKEN)
    secrets_encryption_key: str = ""
    # Allow ?token=... query parameter for browser <img>/<audio> requests; set false when hardened
    allow_query_token: bool = True
    # Explicit opt-in if TELEGRAM_OWNER_ID=0 should allow any user even when hardened
    telegram_allow_public: bool = False
    # When Google OAuth is configured, admin WEB_API_TOKEN is off unless this is true.
    allow_admin_token: bool = False
    # Defaults keep classic :3000 for tests/CI; local tray uses :13710 via .env
    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000,http://localhost:13710,http://127.0.0.1:13710"
    web_origin: str = "http://127.0.0.1:3000"
    # Optional comma-separated extra hostnames / host:port values allowed by MCP HTTP
    # DNS-rebinding protection behind a reverse proxy (e.g. chronicum.neosamptech.uz).
    mcp_allowed_hosts: str = ""
    chronicum_api_url: str = ""
    chronicum_api_port: int | None = None

    # Bidirectional sync with a remote Chronicum (local → prod typically)
    chronicum_sync_remote_url: str = ""
    chronicum_sync_token: str = ""
    chronicum_sync_auto: bool = True
    chronicum_sync_device_id: str = ""
    # How often to ask the remote for changes (seconds). Local writes use debounce instead.
    chronicum_sync_poll_sec: int = 60
    # Debounce after local create/update/delete before running sync (seconds, clamped 2–10).
    chronicum_sync_debounce_sec: int = 5
    # Single-tenant fallback owner for admin/auto-sync creates (never leave orphans).
    # Google archive UI only shows rows with matching user_id — null = "disappeared".
    chronicum_default_owner_user_id: str = ""

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://127.0.0.1:3000/api/auth/google/callback"
    # Optional comma-separated additional allowed Google OAuth callback URIs
    # (e.g. localhost/127.0.0.1 on :3000 + legacy :8010 during transition).
    google_redirect_uris: str = ""
    jwt_secret: str = "chronicum-dev-jwt-secret-change-me-32b"
    jwt_ttl_days: int = 30
    # OAuth login CSRF: the `state` sent to Google must come back in the browser's cookie.
    oauth_state_check: bool = True

    # --- Password auth, registration & per-user quotas -----------------------------------
    app_env: str = "development"
    dev_auto_login_owner: bool = False
    # Also auto-login other devices on the LAN (phone). Off: only this PC gets it.
    dev_auto_login_lan: bool = False
    password_auth_enabled: bool = True
    registration_open: bool = True
    owner_email: str = ""
    # Per-IP and per-username sliding-window limits on auth endpoints (per minute)
    auth_login_rate_per_min: int = 12
    auth_login_user_rate_per_min: int = 8
    auth_register_rate_per_min: int = 5
    auth_recovery_rate_per_min: int = 6
    # Consecutive failed login / recovery attempts before temporary account lockout
    auth_lockout_max_failures: int = 5
    auth_lockout_duration_minutes: int = 15
    # Daily quotas for non-owner users (LLM calls use owner's API keys)
    user_daily_materials_limit: int = 20
    user_daily_llm_calls_limit: int = 60
    user_daily_upload_mb: int = 100
    user_max_upload_mb: int = 25

    # --- HTTP hardening -------------------------------------------------------------------
    # /docs, /redoc, /openapi.json are off unless explicitly enabled (local dev only).
    api_docs_enabled: bool = False
    rate_limit_enabled: bool = True
    # Requests per minute per client IP and bucket.
    rate_limit_auth_per_min: int = 20
    rate_limit_ingest_per_min: int = 30
    rate_limit_heavy_per_min: int = 30
    rate_limit_api_per_min: int = 600
    # Brute force: this many *distinct* rejected tokens from one IP in 10 min -> lockout.
    auth_fail_distinct_tokens: int = 10
    auth_lockout_minutes: int = 15
    # Non-upload request bodies (JSON, pastes); uploads use max_upload_mb.
    max_request_body_mb: int = 10
    # Use X-Forwarded-For for the client IP (only behind a trusted reverse proxy).
    trust_proxy_headers: bool = False
    # Send Strict-Transport-Security even when the request itself arrived over plain http
    # (TLS terminated at a proxy).
    security_hsts: bool = False

    @field_validator("ai_provider", "transcribe_provider", "embedding_provider")
    @classmethod
    def normalize_provider(cls, v: str) -> str:
        return v.strip().lower()

    @property
    def is_production(self) -> bool:
        return (self.app_env or "").strip().lower() in {"production", "prod"}

    @model_validator(mode="after")
    def _apply_production_hardening(self) -> "Settings":
        if self.is_production:
            self.dev_auto_login_owner = False
            self.dev_auto_login_lan = False
            self.allow_admin_token = False
            self.allow_query_token = False
            self.api_docs_enabled = False
            if "registration_open" not in self.model_fields_set:
                self.registration_open = False
            if "allow_placeholder_secrets" not in self.model_fields_set:
                self.allow_placeholder_secrets = False
        return self

    @property
    def is_lite(self) -> bool:
        return bool(self.chronicum_lite) or self.database_url.startswith("sqlite")

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def mcp_allowed_host_list(self) -> list[str]:
        return [h.strip() for h in (self.mcp_allowed_hosts or "").split(",") if h.strip()]

    @property
    def cors_origin_list(self) -> list[str]:
        """Explicit origins only: a wildcard with credentials would let any site call the API."""
        origins = [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]
        origins = [o for o in origins if o != "*" and o.startswith(("http://", "https://"))]
        web = (self.web_origin or "").strip().rstrip("/")
        if web and web.startswith(("http://", "https://")) and web not in origins:
            origins.append(web)
        return origins

    @property
    def google_oauth_ready(self) -> bool:
        return bool(self.google_client_id.strip() and self.google_client_secret.strip())

    @property
    def google_redirect_uri_list(self) -> list[str]:
        """Allowed Google OAuth redirect URIs (primary first, deduplicated)."""
        uris: list[str] = []
        primary = (self.google_redirect_uri or "").strip()
        if primary and primary.startswith(("http://", "https://")):
            uris.append(primary)
        for raw in (self.google_redirect_uris or "").split(","):
            u = raw.strip()
            if u and u.startswith(("http://", "https://")) and u not in uris:
                uris.append(u)
        return uris

    @property
    def telegram_ready(self) -> bool:
        return self.telegram_bot_token.strip() not in _PLACEHOLDERS

    @property
    def secrets_ready(self) -> bool:
        if self.allow_placeholder_secrets:
            return self.telegram_ready and self.ai_ready
        return bool(self.telegram_bot_token and self.groq_api_key)

    @property
    def ai_ready(self) -> bool:
        return self.groq_api_key.strip() not in _PLACEHOLDERS or (
            self.ai_provider == "google" and bool(self.google_ai_api_key.strip())
        )

    def require_telegram(self) -> None:
        if not self.telegram_ready:
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN still a placeholder. "
                "Put the real token from @BotFather into .env and restart the bot."
            )

    def require_secrets(self) -> None:
        missing = []
        if self.telegram_bot_token.strip() in _PLACEHOLDERS:
            missing.append("TELEGRAM_BOT_TOKEN")
        if self.groq_api_key.strip() in _PLACEHOLDERS and self.ai_provider == "groq":
            missing.append("GROQ_API_KEY")
        if missing:
            raise RuntimeError(
                f"Missing real secrets (still placeholders): {', '.join(missing)}. "
                "Copy .env.example → .env and fill them."
            )

    @property
    def is_default_web_token(self) -> bool:
        tok = (self.web_api_token or "").strip()
        return not tok or tok in _PLACEHOLDERS or tok == "chronicum-dev-token"

    def security_warnings(self) -> list[str]:
        warnings: list[str] = []
        if self.is_default_web_token:
            warnings.append(
                "WEB_API_TOKEN is using the default/placeholder value — set a strong random token before non-localhost exposure."
            )
        if not (self.secrets_encryption_key or "").strip():
            warnings.append(
                "SECRETS_ENCRYPTION_KEY is unset (falling back to WEB_API_TOKEN) — set SECRETS_ENCRYPTION_KEY so rotating WEB_API_TOKEN does not invalidate stored API keys."
            )
        if self.allow_query_token:
            warnings.append(
                "ALLOW_QUERY_TOKEN=true accepts ?token= in URLs — set ALLOW_QUERY_TOKEN=false outside local dev to prevent token leakage in access logs."
            )
        if self.telegram_ready and not self.telegram_owner_id:
            warnings.append(
                "TELEGRAM_OWNER_ID=0 — set your Telegram user ID to restrict bot access."
            )
        if self.google_oauth_ready and (
            self.jwt_secret.strip() in {"", "chronicum-dev-jwt-secret-change-me-32b"} or len(self.jwt_secret) < 32
        ):
            warnings.append(
                "JWT_SECRET is the default or shorter than 32 chars — anyone who knows it can mint sessions; set a long random value."
            )
        if "*" in [o.strip() for o in self.cors_origins.split(",")]:
            warnings.append("CORS_ORIGINS contains '*' — ignored; list the web origins explicitly.")
        if not self.rate_limit_enabled:
            warnings.append("RATE_LIMIT_ENABLED=false — API endpoints are not rate limited.")
        if self.dev_auto_login_owner:
            warnings.append(
                "DEV_AUTO_LOGIN_OWNER=true — requests from this PC auto-login as owner without password or Google. Disable outside local dev."
            )
        if self.dev_auto_login_owner and self.dev_auto_login_lan:
            warnings.append(
                "DEV_AUTO_LOGIN_LAN=true — any device on the local network gets the owner's account without a password."
            )
        if self.is_production and self.registration_open:
            warnings.append(
                "REGISTRATION_OPEN=true in production — anyone can register a new account and consume owner AI quotas unless closed."
            )
        if self.is_production and self.is_lite:
            warnings.append(
                "Lite mode in production uses SQLite WAL — run strictly 1 uvicorn worker (--workers 1) with single-process lock."
            )
        return warnings

    def validate_security_posture(self) -> None:
        """Fail fast on insecure defaults when ALLOW_PLACEHOLDER_SECRETS=false or in production."""
        if self.allow_placeholder_secrets and not self.is_production:
            return
        if self.is_default_web_token:
            raise RuntimeError(
                "ALLOW_PLACEHOLDER_SECRETS=false requires a non-default WEB_API_TOKEN."
            )
        if (self.google_oauth_ready or self.is_production) and (
            self.jwt_secret.strip() == "chronicum-dev-jwt-secret-change-me-32b" or len(self.jwt_secret) < 32
        ):
            raise RuntimeError(
                "ALLOW_PLACEHOLDER_SECRETS=false with Google OAuth or production requires JWT_SECRET of 32+ random chars."
            )


@lru_cache
def get_settings() -> Settings:
    return Settings()


def resolve_storage_root(settings: Settings | None = None) -> Path:
    """Resolve `storage_path` consistently against PROJECT_ROOT when relative."""
    cfg = settings or get_settings()
    root = Path(cfg.storage_path)
    if not root.is_absolute():
        root = PROJECT_ROOT / root
    return root.resolve()


def resolve_media_cleanup_log_path(settings: Settings | None = None) -> Path:
    """Resolve JSONL media-cleanup log path against PROJECT_ROOT when relative."""
    cfg = settings or get_settings()
    raw = (getattr(cfg, "media_cleanup_log_path", "") or "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (PROJECT_ROOT / p)
    return PROJECT_ROOT / "data" / "logs" / "media-cleanup.log"


def resolve_media_disk_path(settings: Settings | None = None) -> Path:
    """Resolve filesystem path whose mountpoint free space is monitored."""
    cfg = settings or get_settings()
    raw = (getattr(cfg, "media_disk_path", "") or "").strip()
    target = Path(raw) if raw else resolve_storage_root(cfg)
    if not target.is_absolute():
        target = PROJECT_ROOT / target
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return probe


_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})


def resolve_media_proxy_url(settings: Settings | None = None) -> str:
    """Return validated MEDIA_PROXY_URL or empty string when unset."""
    cfg = settings or get_settings()
    raw = (getattr(cfg, "media_proxy_url", "") or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme.lower() not in _ALLOWED_PROXY_SCHEMES or not parsed.hostname:
        raise ValueError(f"Invalid MEDIA_PROXY_URL: {raw!r}")
    return raw
