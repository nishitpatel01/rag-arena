"""Recording redaction (spec §10 leak rule), delegating core scrubbing to ``rag_composer.recording.redaction``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rag_composer.recording.redaction import (
    MAX_REDACTION_DEPTH,
    PROJECT_NUMBER_PLACEHOLDER,
    RedactionError,
    Redactor,
    normalize_tokens,
)

from app.core.config import ArenaSettings

_MAX_DEPTH = MAX_REDACTION_DEPTH
_MIN_TOKEN_CHARS = 4
POSTGRES_DSN_PLACEHOLDER = "postgresql://${ALLOYDB_DSN}"


def redaction_tokens(settings: ArenaSettings, *, home: str | None = None) -> tuple[tuple[str, str], ...]:
    """``(value, placeholder)`` pairs, longest value first so nested values (bucket ⊃ project) redact correctly."""
    if not isinstance(settings, ArenaSettings):
        raise TypeError("settings must be an ArenaSettings instance")
    home_dir = str(Path.home()) if home is None else home
    proj = settings.gcp_project_id.strip() if isinstance(settings.gcp_project_id, str) else ""
    eff_upload_bucket = (
        settings.upload_bucket.strip()
        if isinstance(settings.upload_bucket, str) and settings.upload_bucket.strip()
        else (f"{proj}-rag-arena-uploads" if proj else "")
    )
    candidates = (
        (settings.gcp_project_id, "${GCP_PROJECT_ID}"),
        (settings.gcs_corpus_bucket, "${GCS_CORPUS_BUCKET}"),
        (eff_upload_bucket, "${UPLOAD_BUCKET}"),
        (settings.rag_engine_corpus_id, "${RAG_ENGINE_CORPUS_ID}"),
        (settings.model_armor_template_id, "${MODEL_ARMOR_TEMPLATE_ID}"),
        (settings.alloydb_dsn, "${ALLOYDB_DSN}"),
        (settings.cloudsql_dsn, "${CLOUDSQL_DSN}"),
        (settings.iap_jwt_audience, "${IAP_JWT_AUDIENCE}"),
        (settings.cloudsdk_config, "${CLOUDSDK_CONFIG}"),
        (settings.google_application_credentials, "${GOOGLE_APPLICATION_CREDENTIALS}"),
        (home_dir, "${HOME}"),
    )
    str_candidates = [(v, label) for v, label in candidates if isinstance(v, str)]
    return normalize_tokens(str_candidates, min_token_chars=_MIN_TOKEN_CHARS)


def _redactor(tokens: tuple[tuple[str, str], ...]) -> Redactor:
    return Redactor(
        tokens,
        min_token_chars=1,
        postgres_dsn_placeholder=POSTGRES_DSN_PLACEHOLDER,
    )


def redact_text(text: str, tokens: tuple[tuple[str, str], ...]) -> str:
    """Redact one string (identity tokens + project numbers)."""
    return _redactor(tokens).redact_text(text)


def redact_value(value: Any, tokens: tuple[tuple[str, str], ...], _depth: int = 0) -> Any:
    """Recursively redact strings, dict keys, lists and tuples (tuples become lists, as in JSON)."""
    return _redactor(tokens).redact_value(value, _depth=_depth)


def assert_redacted(value: Any, tokens: tuple[tuple[str, str], ...]) -> None:
    """Raise ``RedactionError`` naming the placeholder of any identity value still present."""
    _redactor(tokens).assert_redacted(value)


__all__ = [
    "POSTGRES_DSN_PLACEHOLDER",
    "PROJECT_NUMBER_PLACEHOLDER",
    "RedactionError",
    "Redactor",
    "assert_redacted",
    "normalize_tokens",
    "redact_text",
    "redact_value",
    "redaction_tokens",
]
