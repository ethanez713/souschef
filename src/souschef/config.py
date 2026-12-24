"""Application settings.

Secrets are never read from the repo. They come from the environment, from a
file whose path is given by a ``*_FILE`` env var, or from the config directory,
which is where a local install keeps the ones it generated for itself. The
config directory is deliberately not the data directory: the data directory is
what a future cloud backend would sync, and a key that syncs to a third party
is a key you have given away.
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL, make_url

REPO_ROOT = Path(__file__).resolve().parents[2]


def _default_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or "~/.config"
    return Path(base).expanduser() / "souschef"


def _read_secret(name: str, config_dir: Path) -> str | None:
    """Resolve a secret from ``$NAME_FILE``, then ``$NAME``, then the config dir."""
    path = os.environ.get(f"{name}_FILE")
    if path:
        p = Path(path)
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    from_env = os.environ.get(name)
    if from_env:
        return from_env
    local = config_dir / name.removeprefix("SOUSCHEF_").lower()
    if local.is_file():
        return local.read_text(encoding="utf-8").strip()
    return None


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SOUSCHEF_", extra="ignore")

    data_dir: Path = REPO_ROOT / "data"
    config_dir: Path = Field(default_factory=_default_config_dir)
    db_path: Path = Path()  # defaults to souschef.db in data_dir
    # Postgres for a hosted deployment; empty means the SQLite file at db_path. Read only
    # from the environment, never the config directory: a file there would silently point
    # every local command, tests included, at the hosted kitchen.
    database_url: str = Field(default="", repr=False)
    storage_backend: str = "local"

    # IANA name of the kitchen's timezone; empty means the machine's own. A hosted server
    # runs in UTC, where "today" becomes tomorrow in the middle of an American dinner.
    timezone: str = ""
    # Hostnames answered besides loopback and *.ts.net, comma separated.
    allowed_hosts: str = ""

    # Blocks every outbound third-party call. The test suite turns it on so a test can never
    # hit a real service.
    no_external: bool = False
    debug: bool = False
    log_level: str = "INFO"

    # Days for the low bound of an unverified level to halve. Bulk staples drift
    # faster than countable items: you know you have four eggs, but nobody knows
    # how much rice is in the jar. Config so it can be re-tuned against real use.
    confidence_half_life_discrete_days: float = 45.0
    confidence_half_life_bulk_days: float = 18.0
    # A cook's debit is an estimate: the level moves by it, the range by it +/- this fraction.
    cook_estimate_error: float = 0.25
    # Max items the pre-shop audit will ever ask you to physically check.
    audit_max_items: int = 10

    secret_key: str = Field(default="", repr=False)  # AES-GCM key for stored creds

    @field_validator("data_dir", "config_dir", mode="after")
    @classmethod
    def _abs(cls, v: Path) -> Path:
        return v.expanduser().resolve()

    def model_post_init(self, _ctx: object) -> None:
        if self.db_path == Path():
            object.__setattr__(self, "db_path", self.data_dir / "souschef.db")
        if not self.secret_key:
            object.__setattr__(
                self, "secret_key", _read_secret("SOUSCHEF_SECRET_KEY", self.config_dir) or ""
            )

    @property
    def sqlalchemy_url(self) -> URL:
        if not self.database_url:
            return make_url(f"sqlite+pysqlite:///{self.db_path}")
        # Providers hand out postgres:// or postgresql://, which SQLAlchemy reads as psycopg2.
        return make_url(self.database_url.replace("postgres://", "postgresql://", 1)).set(
            drivername="postgresql+psycopg"
        )

    @property
    def database_label(self) -> str:
        """Which database this is, without its credentials."""
        if not self.database_url:
            return str(self.db_path)
        url = self.sqlalchemy_url
        return f"{url.host}/{url.database}"

    @property
    def allowed_host_names(self) -> frozenset[str]:
        return frozenset(h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip())


@lru_cache
def get_settings() -> Settings:
    return Settings()


def local_date(moment: datetime) -> date:
    """The calendar day a moment falls on in the kitchen, wherever the server is."""
    name = get_settings().timezone
    return moment.astimezone(ZoneInfo(name) if name else None).date()


def local_today() -> date:
    return local_date(datetime.now(UTC))


def ensure_local_secrets() -> list[str]:
    """Generate the keys this install needs, if nobody has supplied them.

    A local install has no operator to hand it a key, and refusing to start
    would be a setup step that buys nothing: the alternative to a generated key
    is not a better key, it is a `.env` file with the same value typed by hand.
    Returns the names of any that were created.
    """
    import secrets as stdlib_secrets

    settings = get_settings()
    if settings.database_url:
        # A key generated on a hosted server's throwaway disk would encrypt a cookie that
        # nothing could read after the next restart. /healthz reports the missing key.
        return []
    generators = {
        "secret_key": lambda: stdlib_secrets.token_hex(32),
    }
    created = []
    for field, generate in generators.items():
        if getattr(settings, field):
            continue
        settings.config_dir.mkdir(parents=True, exist_ok=True)
        settings.config_dir.chmod(0o700)
        value = generate()
        path = settings.config_dir / field
        path.write_text(value + "\n", encoding="utf-8")
        path.chmod(0o600)
        object.__setattr__(settings, field, value)
        created.append(field)
    return created
