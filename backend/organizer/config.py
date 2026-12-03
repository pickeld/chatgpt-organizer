"""Configuration: config.yaml (spec §14) + environment overrides for deployment and secrets.

Secrets (API keys, password hash, session secret) only ever come from the environment.
"""

from __future__ import annotations

import base64
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator


class ClassificationCfg(BaseModel):
    auto_move_threshold: float = 0.90
    review_threshold: float = 0.70
    minimum_candidate_margin: float = 0.15
    independent_verification: bool = True
    allow_no_match: bool = True
    top_k_candidates: int = 5


class ProjectManagementCfg(BaseModel):
    auto_rename: bool = True
    rename_threshold: float = 0.95
    auto_create: bool = False
    auto_merge: bool = False
    auto_delete: bool = False
    preserve_aliases: bool = True


class ConversationsCfg(BaseModel):
    scan_existing_projects: bool = True
    scan_unassigned: bool = True
    reclassify_existing: bool = True
    auto_move: bool = True
    auto_delete: bool = False
    auto_archive: bool = False
    modify_shared_projects: bool = False


class ExecutionCfg(BaseModel):
    dry_run: bool = True
    require_authorized_adapter: bool = True
    max_operations_per_batch: int = 25
    verify_after_operation: bool = True
    stop_on_unexpected_error: bool = True
    rollback_enabled: bool = True


class SyncCfg(BaseModel):
    incremental: bool = True
    interval_minutes: int = 60
    # One-shot live catch-up after a 429, a used-up budget or a backlog (scheduler/catch_up.py). Off: today's
    # hourly-only behavior, and no automatic min-gap.
    catch_up_enabled: bool = True
    catch_up_min_gap_minutes: float = Field(5.0, ge=0, le=24 * 60)  # between automatic live attempts
    catch_up_max_runs_per_day: int = Field(48, ge=0)  # started sync jobs in 24 h above which no catch-up is armed
    catch_up_min_progress: int = Field(5, ge=0)  # details fetched for an attempt to count as healthy progress


class PrivacyCfg(BaseModel):
    store_credentials: bool = False
    redact_sensitive_data: bool = True
    local_processing_preferred: bool = True


class CalibrationCfg(BaseModel):
    min_heldout_labels: int = 200
    max_ece: float = 0.05
    min_auto_move_precision: float = 0.98


class LLMCfg(BaseModel):
    provider: Literal["openai_compatible", "ollama", "fake"] = "fake"
    chat_model: str = ""
    verifier_model: str = ""
    base_url: str = ""
    api_key: SecretStr | None = None
    timeout_seconds: float = 90
    max_concurrency: int = 4


class EmbeddingsCfg(BaseModel):
    provider: Literal["openai_compatible", "ollama", "fastembed", "hashing"] = "hashing"
    model: str = ""
    base_url: str = ""
    api_key: SecretStr | None = None
    dimensions: int = 0
    local_fallback_model: str = "intfloat/multilingual-e5-large"


class LangfuseCfg(BaseModel):
    host: str = ""
    public_key: str = ""
    secret_key: SecretStr | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.host and self.public_key and self.secret_key)


class WebAdapterCfg(BaseModel):
    """Automated write path through ChatGPT's internal web endpoints. Disabled skeleton (kill switch off)."""

    enabled: bool = False                      # global kill switch, default OFF
    base_url: str = "https://chatgpt.com"
    session_token: SecretStr | None = None     # only from the secret store (env / *_FILE), never the DB
    min_interval_seconds: float = 10.0         # rate limit between write calls
    max_writes_per_run: int = 25


class LiveSyncCfg(BaseModel):
    """Read-only ChatGPT live sync (GET only, imports through the importer; never a write path).

    Credentials are not settings: `integrations.chatgpt_auth.load_credentials` reads them from the environment
    (or `*_FILE`) at the start of every run, so a rotated secret file is picked up without a restart.
    """

    enabled: bool = False                      # enables imports, not writes; a probe runs while this is off
    auth_mode: Literal["bearer_only", "session_context"] = "bearer_only"
    page_size: int = Field(100, ge=1, le=100)
    min_interval_seconds: float = Field(2.0, ge=0, le=600)
    # Floor for detail requests in a live run: details use max(min_interval_seconds, this); listings and probes don't.
    detail_min_interval_seconds: float = Field(3.0, ge=0, le=600)
    max_requests_per_run: int = Field(300, ge=1, le=10_000)
    include_archived: bool = True
    fetch_deadline_seconds: float = Field(900.0, gt=0)
    request_timeout_seconds: float = Field(30.0, gt=0, le=300)  # per request, headers and whole body
    max_response_bytes: int = Field(32 * 1024**2, ge=1024)
    # Validated details staged for one write batch (held parsed, ~3x): a batch is flushed before it would overflow.
    max_staged_bytes: int = Field(64 * 1024**2, ge=1024)
    batch_size: int = Field(50, ge=1, le=10_000)  # validated details per write batch (a flush commits them)


class AuthCfg(BaseModel):
    """Built-in single-user login. Disabled only when explicitly allowed (tests / local dev)."""

    admin_user: str = "admin"
    admin_password_hash: SecretStr | None = None  # argon2 hash
    session_secret: SecretStr | None = None
    mcp_token: SecretStr | None = None  # bearer for the HTTP MCP endpoint
    disabled: bool = False
    session_max_age_hours: int = 24 * 7
    secure_cookies: bool = False  # LAN deployment over plain HTTP


class OrganizerCfg(BaseModel):
    language: list[str] = Field(default_factory=lambda: ["he", "en"])
    classification: ClassificationCfg = ClassificationCfg()
    project_management: ProjectManagementCfg = ProjectManagementCfg()
    conversations: ConversationsCfg = ConversationsCfg()
    execution: ExecutionCfg = ExecutionCfg()
    sync: SyncCfg = SyncCfg()
    privacy: PrivacyCfg = PrivacyCfg()
    calibration: CalibrationCfg = CalibrationCfg()
    llm: LLMCfg = LLMCfg()
    embeddings: EmbeddingsCfg = EmbeddingsCfg()


DEFAULT_MCP_ALLOWED_HOSTS = [
    "127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]:*", "192.168.127.253:3100",
]


class Settings(BaseModel):
    organizer: OrganizerCfg = OrganizerCfg()
    data_dir: Path = Path("./data")
    auth: AuthCfg = AuthCfg()
    langfuse: LangfuseCfg = LangfuseCfg()
    web_adapter: WebAdapterCfg = WebAdapterCfg()
    live_sync: LiveSyncCfg = LiveSyncCfg()
    scheduler_enabled: bool = True
    max_upload_bytes: int = 1024**3  # 1 GiB: largest accepted export upload
    # Host header allowlist of the HTTP MCP endpoint (DNS rebinding protection; "host:*" = any port).
    mcp_allowed_hosts: list[str] = Field(default_factory=lambda: list(DEFAULT_MCP_ALLOWED_HOSTS))

    @field_validator("mcp_allowed_hosts", mode="before")
    @classmethod
    def _split_hosts(cls, v: Any) -> Any:
        if isinstance(v, str):
            return [h.strip() for h in v.split(",") if h.strip()]
        return v

    @property
    def db_path(self) -> Path:
        return self.data_dir / "organizer.sqlite"

    @property
    def inbox_dir(self) -> Path:
        """Drop new export zips here; the sync job imports them."""
        return self.data_dir / "inbox"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"


# env var -> dotted path inside Settings
_ENV_MAP: dict[str, str] = {
    "ORGANIZER_DATA_DIR": "data_dir",
    "ORGANIZER_SCHEDULER_ENABLED": "scheduler_enabled",
    "ORGANIZER_LLM_PROVIDER": "organizer.llm.provider",
    "ORGANIZER_LLM_BASE_URL": "organizer.llm.base_url",
    "ORGANIZER_LLM_API_KEY": "organizer.llm.api_key",
    "ORGANIZER_LLM_CHAT_MODEL": "organizer.llm.chat_model",
    "ORGANIZER_LLM_VERIFIER_MODEL": "organizer.llm.verifier_model",
    "ORGANIZER_EMBED_PROVIDER": "organizer.embeddings.provider",
    "ORGANIZER_EMBED_MODEL": "organizer.embeddings.model",
    "ORGANIZER_EMBED_BASE_URL": "organizer.embeddings.base_url",
    "ORGANIZER_EMBED_API_KEY": "organizer.embeddings.api_key",
    "ORGANIZER_REDACT": "organizer.privacy.redact_sensitive_data",
    "ORGANIZER_SYNC_INTERVAL_MINUTES": "organizer.sync.interval_minutes",
    "ORGANIZER_SYNC_CATCH_UP": "organizer.sync.catch_up_enabled",
    "ORGANIZER_ADMIN_USER": "auth.admin_user",
    "ORGANIZER_ADMIN_PASSWORD_HASH": "auth.admin_password_hash",
    "ORGANIZER_SESSION_SECRET": "auth.session_secret",
    "ORGANIZER_MCP_TOKEN": "auth.mcp_token",
    "ORGANIZER_AUTH_DISABLED": "auth.disabled",
    "ORGANIZER_SECURE_COOKIES": "auth.secure_cookies",
    "ORGANIZER_WEB_ADAPTER_ENABLED": "web_adapter.enabled",
    "ORGANIZER_CHATGPT_SESSION_TOKEN": "web_adapter.session_token",
    "ORGANIZER_LIVE_SYNC_ENABLED": "live_sync.enabled",
    "ORGANIZER_LIVE_SYNC_AUTH_MODE": "live_sync.auth_mode",
    "ORGANIZER_LIVE_SYNC_PAGE_SIZE": "live_sync.page_size",
    "ORGANIZER_LIVE_SYNC_MIN_INTERVAL_SECONDS": "live_sync.min_interval_seconds",
    "ORGANIZER_LIVE_SYNC_MAX_REQUESTS_PER_RUN": "live_sync.max_requests_per_run",
    "ORGANIZER_LIVE_SYNC_INCLUDE_ARCHIVED": "live_sync.include_archived",
    "ORGANIZER_LIVE_SYNC_BATCH_SIZE": "live_sync.batch_size",
    "ORGANIZER_DRY_RUN": "organizer.execution.dry_run",
    "ORGANIZER_MAX_UPLOAD_BYTES": "max_upload_bytes",
    "ORGANIZER_MCP_ALLOWED_HOSTS": "mcp_allowed_hosts",
    "LANGFUSE_HOST": "langfuse.host",
    "LANGFUSE_PUBLIC_KEY": "langfuse.public_key",
    "LANGFUSE_SECRET_KEY": "langfuse.secret_key",
}


def _set_path(d: dict[str, Any], dotted: str, value: Any) -> None:
    parts = dotted.split(".")
    cur = d
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    cur[parts[-1]] = value


def _read_file_env(name: str) -> str | None:
    """Support NAME_FILE (docker secrets style) as well as NAME."""
    if (v := os.environ.get(name)) not in (None, ""):
        return v
    if (f := os.environ.get(f"{name}_FILE")) and Path(f).is_file():
        return Path(f).read_text().strip()
    return None


def load_settings(config_path: str | os.PathLike[str] | None = None) -> Settings:
    path = Path(config_path or os.environ.get("ORGANIZER_CONFIG", "config.yaml"))
    raw: dict[str, Any] = {}
    if path.is_file():
        raw = yaml.safe_load(path.read_text()) or {}
    for env, dotted in _ENV_MAP.items():
        v = _read_file_env(env)
        if v is not None and v.startswith("b64:"):
            # docker compose interpolates `$` in env files; argon2 hashes are passed base64-encoded.
            v = base64.b64decode(v[4:]).decode()
        if v is not None:
            if v.lower() in ("true", "false"):
                _set_path(raw, dotted, v.lower() == "true")
            else:
                _set_path(raw, dotted, v)
    return Settings.model_validate(raw)


@lru_cache
def get_settings() -> Settings:
    return load_settings()
