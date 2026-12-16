"""Recorder: turns a finished live run into a provenance-stamped Recording via ``rag_composer``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rag_composer.recording.recorder import (
    build_recording as _sdk_build_recording,
    read_git_sha as _sdk_read_git_sha,
    record_run,
)

from app.core.acl import CallerAccessContext
from app.core.config import ArenaSettings
from app.core.models import EngineResult, EvalOutcome
from app.core.models_catalog import RunModels
from app.recording.redaction import POSTGRES_DSN_PLACEHOLDER, Redactor, redaction_tokens
from app.recording.store import Recording

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_SYNTHETIC_DEV_NOTE = "SYNTHETIC development fixture generated with mocked SDK clients; not a measured live run."


def read_git_sha(repo_root: Path = _PROJECT_ROOT) -> str:
    """Resolve HEAD from ``.git`` with bounded reads; returns ``"unknown"`` outside a git checkout."""
    return _sdk_read_git_sha(repo_root)


def build_recording(
    *,
    settings: ArenaSettings,
    engine_id: str,
    question_id: str,
    query: str,
    run_id: str,
    events: tuple[dict[str, Any], ...],
    result: EngineResult,
    evaluation: EvalOutcome | None,
    synthetic_dev_fixture: bool = False,
    models: RunModels | None = None,
    caller_access: CallerAccessContext | None = None,
) -> Recording:
    """Assemble a Recording with the spec P3 provenance header, redacted of every identity value."""
    if not isinstance(settings, ArenaSettings):
        raise TypeError("settings must be an ArenaSettings instance")
    if not isinstance(result, EngineResult):
        raise TypeError("result must be an EngineResult")
    if evaluation is not None and not isinstance(evaluation, EvalOutcome):
        raise TypeError("evaluation must be an EvalOutcome or None")
    if not isinstance(events, tuple):
        raise ValueError("events must be a tuple of emitter event dicts carrying t_rel_ms")
    if models is None:
        synthesis: str | None = None if result.usage.model.strip() else settings.gemini_fast_model
        judge: str | None = (
            None if (evaluation is not None and evaluation.judge_model.strip()) else settings.judge_model
        )
        judge_provider = (
            "" if (evaluation is not None and evaluation.judge_provider.strip()) else settings.judge_provider
        )
    else:
        synthesis = models.synthesis.id
        judge = models.judge.id
        judge_provider = models.judge.provider
    restricted = caller_access is not None and caller_access.is_restricted
    redactor = Redactor(
        redaction_tokens(settings),
        min_token_chars=1,
        postgres_dsn_placeholder=POSTGRES_DSN_PLACEHOLDER,
    )
    recording = _sdk_build_recording(
        engine_id=engine_id,
        question_id=question_id,
        query=query,
        run_id=run_id,
        events=events,
        result=result,
        evaluation=evaluation,
        synthesis_model=synthesis,
        judge_model=judge,
        judge_provider=judge_provider,
        reasoning_model=settings.gemini_pro_model,
        embedding_model=settings.text_embedding_model,
        app_version=settings.app_version,
        demo_mode=settings.demo_mode,
        redactor=redactor,
        git_sha=read_git_sha(),
        synthetic_dev_fixture=synthetic_dev_fixture,
        access_persona=caller_access.persona_id if restricted else None,
        caller_groups=list(caller_access.effective_groups) if restricted else None,
    )
    if synthetic_dev_fixture:
        header = dict(recording.header)
        header["note"] = _SYNTHETIC_DEV_NOTE
        return Recording(
            header=header,
            events=recording.events,
            result=recording.result,
            evaluation=recording.evaluation,
        )
    return recording


__all__ = ["build_recording", "read_git_sha", "record_run"]
