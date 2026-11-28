"""
Centralized configuration loading for the defectdojo-github-bridge.

All secrets and tunables are read from environment variables (optionally
populated from a local .env file via python-dotenv). Nothing in this module
performs network I/O.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv

# Load .env if present. Real environment variables always take precedence
# over values defined in .env (default dotenv behavior: override=False).
load_dotenv()

# Severity ordering used to implement the MIN_SEVERITY threshold filter.
# DefectDojo's own severity values.
SEVERITY_ORDER = ["Info", "Low", "Medium", "High", "Critical"]


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ConfigError(f"Required environment variable {name!r} is not set")
    return value


def _get_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name!r} must be an integer") from exc


def _get_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name!r} must be a number") from exc


@dataclass(frozen=True)
class Config:
    dojo_api_url: str
    dojo_api_token: str
    dojo_product_id: Optional[int]
    dojo_product_name: Optional[str]

    github_token: str
    github_owner: str
    github_repo: str

    min_severity: str

    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str
    db_sslmode: Optional[str]

    last_sync_state_path: str

    http_max_retries: int
    http_backoff_base_seconds: float
    http_timeout_seconds: float

    def min_severity_index(self) -> int:
        try:
            return SEVERITY_ORDER.index(self.min_severity)
        except ValueError:
            raise ConfigError(
                f"MIN_SEVERITY={self.min_severity!r} is not one of {SEVERITY_ORDER}"
            )


def load_config() -> Config:
    """Read and validate all configuration from environment variables."""
    dojo_product_id_raw = os.environ.get("DOJO_PRODUCT_ID")
    dojo_product_id = int(dojo_product_id_raw) if dojo_product_id_raw else None
    dojo_product_name = os.environ.get("DOJO_PRODUCT_NAME") or None

    if dojo_product_id is None and not dojo_product_name:
        raise ConfigError(
            "Either DOJO_PRODUCT_ID or DOJO_PRODUCT_NAME must be set"
        )

    min_severity = os.environ.get("MIN_SEVERITY", "High")
    if min_severity not in SEVERITY_ORDER:
        raise ConfigError(f"MIN_SEVERITY={min_severity!r} is not one of {SEVERITY_ORDER}")

    cfg = Config(
        dojo_api_url=_require("DOJO_API_URL").rstrip("/"),
        dojo_api_token=_require("DOJO_API_TOKEN"),
        dojo_product_id=dojo_product_id,
        dojo_product_name=dojo_product_name,
        github_token=_require("GITHUB_TOKEN"),
        github_owner=_require("GITHUB_OWNER"),
        github_repo=_require("GITHUB_REPO"),
        min_severity=min_severity,
        db_host=_require("BRIDGE_DB_HOST"),
        db_port=_get_int("BRIDGE_DB_PORT", 5432),
        db_name=_require("BRIDGE_DB_NAME"),
        db_user=_require("BRIDGE_DB_USER"),
        db_password=_require("BRIDGE_DB_PASSWORD"),
        db_sslmode=os.environ.get("BRIDGE_DB_SSLMODE") or None,
        last_sync_state_path=os.environ.get("LAST_SYNC_STATE_PATH", "./last_sync_state.json"),
        http_max_retries=_get_int("HTTP_MAX_RETRIES", 5),
        http_backoff_base_seconds=_get_float("HTTP_BACKOFF_BASE_SECONDS", 1.0),
        http_timeout_seconds=_get_float("HTTP_TIMEOUT_SECONDS", 30.0),
    )
    return cfg
