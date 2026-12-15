"""Google Cloud Model Armor REST v1 client, delegated to ``rag_composer.clients.model_armor``."""

from __future__ import annotations

from typing import Any

import httpx  # noqa: F401 - preserved for module-scoped httpx patching in tests

from app.core.config import ArenaSettings
from app.core.http_client import pooled_send
from rag_composer.clients.model_armor import (
    BACKOFF_BASE_SECONDS,
    DEFAULT_MAX_CONCURRENCY,
    MAX_ATTEMPTS,
    MAX_SANITIZE_TEXT_CHARS,
    MODEL_ARMOR_FREE_TIER_TOKENS,
    MODEL_ARMOR_PRICE_AS_OF,
    MODEL_ARMOR_PRICING_SOURCE,
    MODEL_ARMOR_SERVICE_LABEL,
    MODEL_ARMOR_TEMPLATE_MONTHLY_USD,
    MODEL_ARMOR_USD_PER_1M_TOKENS,
    RETRYABLE_STATUS,
    ChunkScreeningOutcome,
    FilterVerdict,
    ModelArmorClient as _BaseModelArmorClient,
    ModelArmorConfigurationError,
    ModelArmorHTTPError,
    ModelArmorResponseError,
    SanitizationOutcome,
    extract_short_template_id,
    model_armor_cost_usd,
    model_armor_host,
    model_armor_pricing_summary,
    model_armor_tokens,
    parse_sanitization_response,
    redact_model_armor_text,
    sanitize_model_response_url,
    sanitize_user_prompt_url,
    template_resource_url,
    templates_collection_url,
    validate_location,
    validate_model_armor_config,
)


def ensure_model_armor_configured(settings: ArenaSettings) -> tuple[str, str]:
    """Return ``(location, short_template_id)`` or fail loud with ``provision_model_armor.py --apply`` guidance."""
    if not isinstance(settings, ArenaSettings):
        raise TypeError("settings must be an ArenaSettings instance")
    loc = validate_location(settings.model_armor_location)
    raw_tpl = settings.model_armor_template_id.strip()
    if not raw_tpl:
        raise ModelArmorConfigurationError(
            "MODEL_ARMOR_TEMPLATE_ID is not set for live Google Cloud Model Armor screening. "
            "Provision the $0/mo guardrail template with "
            "`PYTHONPATH=backend .venv/bin/python scripts/provision_model_armor.py --apply` "
            "and add MODEL_ARMOR_TEMPLATE_ID to your git-ignored .env."
        )
    return validate_model_armor_config(loc, raw_tpl)


class ModelArmorClient(_BaseModelArmorClient):
    """``rag_composer.ModelArmorClient`` defaulting to the shared ``ClientRegistry`` HTTP/2 pool."""

    def __init__(self, **kwargs: Any) -> None:
        if (
            kwargs.get("send") is None
            and kwargs.get("http_client") is None
            and kwargs.get("registry") is None
        ):
            post = kwargs.pop("post", None)
            if post is not None:
                kwargs["send"] = (
                    lambda method, url, _post=post, **kw: (
                        _post(url, **kw) if method.upper() == "POST" else pooled_send(method, url, **kw)
                    )
                )
            else:
                kwargs["send"] = pooled_send
        super().__init__(**kwargs)


def build_model_armor_client(settings: ArenaSettings) -> ModelArmorClient:
    """Construct a live ``ModelArmorClient`` from ``ArenaSettings`` (fails loud when unconfigured)."""
    from app.core.gcp_clients import get_access_token

    loc, short_tpl = ensure_model_armor_configured(settings)
    budget = float(min(30, max(5, settings.query_timeout_seconds // 2)))
    return ModelArmorClient(
        project_id=settings.gcp_project_id,
        location=loc,
        template_id=short_tpl,
        token_provider=lambda: get_access_token(settings),
        attempt_timeout_seconds=min(10.0, budget),
        budget_seconds=budget,
    )


__all__ = [
    "BACKOFF_BASE_SECONDS",
    "ChunkScreeningOutcome",
    "DEFAULT_MAX_CONCURRENCY",
    "FilterVerdict",
    "MAX_ATTEMPTS",
    "MAX_SANITIZE_TEXT_CHARS",
    "MODEL_ARMOR_FREE_TIER_TOKENS",
    "MODEL_ARMOR_PRICE_AS_OF",
    "MODEL_ARMOR_PRICING_SOURCE",
    "MODEL_ARMOR_SERVICE_LABEL",
    "MODEL_ARMOR_TEMPLATE_MONTHLY_USD",
    "MODEL_ARMOR_USD_PER_1M_TOKENS",
    "ModelArmorClient",
    "ModelArmorConfigurationError",
    "ModelArmorHTTPError",
    "ModelArmorResponseError",
    "RETRYABLE_STATUS",
    "SanitizationOutcome",
    "build_model_armor_client",
    "ensure_model_armor_configured",
    "extract_short_template_id",
    "model_armor_cost_usd",
    "model_armor_host",
    "model_armor_pricing_summary",
    "model_armor_tokens",
    "parse_sanitization_response",
    "redact_model_armor_text",
    "sanitize_model_response_url",
    "sanitize_user_prompt_url",
    "template_resource_url",
    "templates_collection_url",
    "validate_location",
]
