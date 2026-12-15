"""Shared measured stage helpers, delegated to ``rag_composer.engines.common_stages``."""

from __future__ import annotations

from typing import Any

from app.core.models import TokenUsage
from app.core.models_catalog import ModelSpec
from app.core.telemetry import StageEmitter
from app.engines.synthesis import SYNTHESIS_INSTRUCTION, build_synthesizer
from rag_composer.engines.common_stages import (
    embed_query_stage as _base_embed_query_stage,
    embedding_token_count,
    format_context_block,
    synthesize_stage as _base_synthesize_stage,
)


async def embed_query_stage(
    engine: Any, prepared: str, genai_client: Any, emitter: StageEmitter, model: str | None = None
) -> tuple[list[float], int]:
    """Embed ``prepared`` with ``TEXT_EMBEDDING_MODEL`` (or override) and emit ``embed_query``."""
    return await _base_embed_query_stage(
        engine,
        prepared,
        genai_client,
        emitter,
        model=model or engine.settings.text_embedding_model,
    )


async def synthesize_stage(
    engine: Any,
    spec: ModelSpec,
    query: str,
    context_block: str,
    context_chunks: int,
    emitter: StageEmitter,
    embedding_tokens: int,
    *,
    instruction: str | None = None,
    embedding_model: str | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> tuple[str, TokenUsage]:
    """Answer with the run's selected synthesis model using RAG Arena's procurement default instruction."""
    synthesizer = build_synthesizer(spec, engine.settings)
    return await _base_synthesize_stage(
        engine,
        spec,
        synthesizer,
        query,
        context_block,
        context_chunks,
        emitter,
        embedding_tokens,
        instruction=instruction if instruction is not None else SYNTHESIS_INSTRUCTION,
        embedding_model=embedding_model or engine.settings.text_embedding_model,
        extra_payload=extra_payload,
    )


__all__ = ["embed_query_stage", "embedding_token_count", "format_context_block", "synthesize_stage"]
