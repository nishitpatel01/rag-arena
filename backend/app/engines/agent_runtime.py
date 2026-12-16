"""Level 4 ADK runtime — thin adapter over ``rag_composer.engines.adk``.

Delegates ``LlmAgent`` construction, ``BuiltInPlanner`` thinking config, session-backed execution, event translation,
token/turn dataclasses, and fail-loud runtime errors to ``rag_composer.engines.adk.AgentRuntime`` and
``TurnTranslator``. Preserves RAG Arena's procurement-specific prompt (including the authoritative ``check_amendments``
negative-lookup rule), Gemini-only guard (``AgentModelNotSupportedError``), ``AGENT_MAX_TURNS`` error text, per-turn
tool-call limits, and ``repair``-turn tagging for ``verify_citations``.

Pure stdlib + ``rag_composer`` at import time — ``google.adk`` and ``google.genai`` load lazily only when building or
running an agent without an injected ``runner_factory``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import time
from typing import Any, Callable

from app.core.config import ArenaSettings
from app.core.models_catalog import ModelSpec, PROVIDER_VERTEX_GEMINI
from app.core.telemetry import BaseStageEmitter
from app.engines.agent_ledger import AgentLedger
from rag_composer.engines.adk import (
    AgentLimitError, AgentOutcome, AgentProtocolError, AgentRuntime as _SdkAgentRuntime, AgentTimeoutError,
    AgenticConfig, MAX_ARGS_PREVIEW_CHARS, MAX_RUNNER_EVENTS, MAX_TEXT_PREVIEW_CHARS, MODEL_CALL_ATTEMPTS,
    ModelTurn, TurnTokens, TurnTranslator as _SdkTurnTranslator, VERIFY_TOOL as _SDK_VERIFY_TOOL,
)

APP_NAME = "rag_arena_level4"
AGENT_NAME = "procurement_agent"
USER_ID = "arena_user"
_VERIFY_CITATION_TOOL = "verify_citations"
_CANONICAL_TOOLS: tuple[str, ...] = (
    "search_procurement_corpus", "check_amendments", "calculate_contract_pricing", "verify_citations",
)
AGENT_INSTRUCTION = (
    "You are an enterprise procurement analyst agent. Answer ONLY from tool results — never from memory.\n"
    "Workflow:\n"
    "1. Call search_procurement_corpus to find the relevant clauses, CLIN pricing tables, SLA matrices or diagrams. "
    "For questions spanning several solicitations, search each solicitation separately (solicitation_id filter).\n"
    "2. For every CLIN or clause whose value you report, call check_amendments with its solicitation_id; when an "
    "amendment supersedes it, the latest amendment governs — report the superseded and the governing value. "
    "check_amendments is authoritative for amendment lookups: when it returns zero amendments (no amendments found), "
    "the base clause governs — do NOT call search_procurement_corpus again just to hunt for amendments.\n"
    "3. Compute every total, discount, credit or sum with calculate_contract_pricing (pass every number as a variable); "
    "never do arithmetic yourself.\n"
    "4. Before answering, call verify_citations with your full draft answer and the chunk_ids that support it. If it "
    "reports unsupported claims or unknown chunk ids, repair the draft (correct or remove those claims, or retrieve "
    "support) and call verify_citations exactly once more.\n"
    "5. Final answer: concise, cite document names, state amendment supersession explicitly, and end with exactly one "
    "line `CITED_CHUNK_IDS: <comma-separated chunk_ids>` listing only chunk_ids returned by tools that support the answer.\n"
    "Be efficient: batch independent tool calls in one turn, avoid redundant calculations, keep the answer under 250 words."
)


def agent_instruction(max_tool_calls_per_turn: int) -> str:
    """The instruction sent to the model, including the per-turn tool-call bound the runtime enforces."""
    return f"{AGENT_INSTRUCTION}\nRequest at most {max_tool_calls_per_turn} tool calls in a single turn."


def agent_instruction_for_tools(
    max_tool_calls_per_turn: int,
    enabled_tools: tuple[str, ...] = ("search_procurement_corpus", "check_amendments", "calculate_contract_pricing", "verify_citations"),
) -> str:
    """Build an ADK system instruction tailored to the enabled subset of tools (exact Level 4 prompt when all 4 enabled)."""
    if tuple(enabled_tools) == _CANONICAL_TOOLS:
        return agent_instruction(max_tool_calls_per_turn)
    steps = [
        "1. Call search_procurement_corpus to find relevant clauses, CLIN pricing tables, SLA matrices or diagrams."
    ]
    if "check_amendments" in enabled_tools:
        steps.append(
            f"{len(steps) + 1}. Call check_amendments for reported CLINs or clauses; the latest amendment governs. "
            "check_amendments is authoritative: when it returns zero amendments (no amendments found), do NOT call "
            "search_procurement_corpus again just to hunt for amendments."
        )
    if "calculate_contract_pricing" in enabled_tools:
        steps.append(
            f"{len(steps) + 1}. Compute totals, discounts, credits or sums with calculate_contract_pricing."
        )
    if "verify_citations" in enabled_tools:
        steps.append(
            f"{len(steps) + 1}. Call verify_citations on your draft and cited chunk_ids; repair once if unsupported claims remain."
        )
    steps.append(
        f"{len(steps) + 1}. Final answer: concise, cite document names, and end with `CITED_CHUNK_IDS: <comma-separated chunk_ids>` "
        "listing only chunk_ids returned by tools."
    )
    body = (
        "You are an enterprise procurement analyst agent. Answer ONLY from tool results — never from memory.\n"
        f"Available tools: {', '.join(enabled_tools)}.\nWorkflow:\n"
        + "\n".join(steps)
        + f"\nRequest at most {max_tool_calls_per_turn} tool calls in a single turn."
    )
    return body


class AgentModelNotSupportedError(ValueError):
    """The selected model cannot drive the ADK agent in this release (HTTP 400 at request validation)."""


@dataclass(frozen=True)
class AgentLimits:
    max_turns: int
    max_tool_calls_per_turn: int
    budget_seconds: float

    def __post_init__(self) -> None:
        if not (1 <= self.max_turns <= 16):
            raise ValueError("max_turns must be between 1 and 16")
        if not (1 <= self.max_tool_calls_per_turn <= 8):
            raise ValueError("max_tool_calls_per_turn must be between 1 and 8")
        if not (0 < self.budget_seconds <= 600):
            raise ValueError("budget_seconds must be in (0, 600]")


def ensure_agent_model(spec: ModelSpec) -> None:
    """Level 8 agent models must be Gemini (ADK's Claude adapter needs the undeclared ``anthropic`` package)."""
    if spec.provider != PROVIDER_VERTEX_GEMINI:
        raise AgentModelNotSupportedError(
            f"Level 8 agent model must be a Gemini model in this release (got {spec.id}, provider {spec.provider})"
        )


def _runtime_for_build(spec: ModelSpec, settings: ArenaSettings) -> _SdkAgentRuntime:
    # rag-composer 0.2.0 derives Gemini's per-call HTTP timeout from AgenticConfig.timeout_seconds.
    cfg = AgenticConfig(
        model=spec.id, location=spec.location or settings.vertex_genai_location, project_id=settings.gcp_project_id,
        thinking_level=settings.agent_thinking_level.upper(),
        max_tool_calls=settings.agent_max_turns * settings.agent_max_tool_calls_per_turn,
        max_llm_calls=settings.agent_max_turns, timeout_seconds=float(settings.agent_model_call_timeout_seconds),
        app_name=APP_NAME, agent_name=AGENT_NAME, embedding_model=settings.multimodal_embedding_model,
    )
    return _SdkAgentRuntime(
        cfg, user_id=USER_ID, max_output_tokens=settings.synthesis_max_tokens,
        max_tool_calls_per_turn=settings.agent_max_tool_calls_per_turn,
    )


def agent_client_kwargs(spec: ModelSpec, settings: ArenaSettings) -> dict[str, Any]:
    """google-genai Client options for the agent model: Vertex routing + per-call timeout + one bounded retry."""
    from google.genai import types

    kwargs = _runtime_for_build(spec, settings)._client_kwargs(types)
    kwargs.setdefault("vertexai", True)
    kwargs.setdefault("project", settings.gcp_project_id)
    kwargs.setdefault("location", spec.location or settings.vertex_genai_location)
    return kwargs


def build_agent(
    spec: ModelSpec,
    settings: ArenaSettings,
    tools: list[Callable[..., Any]],
    *,
    enabled_tools: tuple[str, ...] = ("search_procurement_corpus", "check_amendments", "calculate_contract_pricing", "verify_citations"),
) -> Any:
    """``LlmAgent`` on Vertex AI Gemini (explicit per-agent Vertex routing via ``client_kwargs``)."""
    ensure_agent_model(spec)
    agent = _runtime_for_build(spec, settings).build_agent(
        tools, instruction=agent_instruction_for_tools(settings.agent_max_tool_calls_per_turn, enabled_tools),
    )
    agent.description = "Multi-hop procurement RAG agent: search, amendment supersession, exact pricing math, citation check."
    return agent


class TurnTranslator(_SdkTurnTranslator):
    """ADK event translator accepting ``AgentLimits`` and tagging repair turns for ``verify_citations``."""

    def __init__(self, ledger: AgentLedger, limits: AgentLimits, clock: Callable[[], float] = time.perf_counter) -> None:
        self._limits = limits
        super().__init__(
            ledger, max_llm_calls=limits.max_turns, max_tool_calls=limits.max_turns * limits.max_tool_calls_per_turn,
            agent_name=AGENT_NAME, max_tool_calls_per_turn=limits.max_tool_calls_per_turn, clock=clock,
        )

    @staticmethod
    def _needs_repair(resp: Any) -> bool:
        body = getattr(resp, "response", None)
        return isinstance(body, Mapping) and getattr(resp, "name", "") in (_VERIFY_CITATION_TOOL, _SDK_VERIFY_TOOL) and bool(
            body.get("unsupported_claims") or body.get("unknown_chunk_ids")
        )

    def _model_fields(self, event: Any, calls: list[Any]) -> list[dict[str, Any]]:
        if self._turn + 1 > self._limits.max_turns:
            raise AgentLimitError(f"agent exceeded AGENT_MAX_TURNS={self._limits.max_turns}")
        return super()._model_fields(event, calls)


class _RepairRelayEmitter(BaseStageEmitter):
    """Forward ``agent_turn`` events while tagging repair turns after ``verify_citations`` flags issues."""

    def __init__(self, inner: BaseStageEmitter, ledger: AgentLedger) -> None:
        super().__init__(run_id=inner.run_id, engine=inner.engine)
        self._inner, self._ledger = inner, ledger
        self._seen_verifications = len(ledger.verifications)
        self._repair_pending = False
        self._repair_turns: set[int] = set()

    async def _emit(self, event: dict[str, Any]) -> None:  # pragma: no cover - bypassed by agent_turn
        return None

    async def agent_turn(self, **fields: Any) -> None:
        kind, turn = fields.get("kind"), int(fields.get("turn_index") or 0)
        if kind == "model" and self._repair_pending:
            self._repair_turns.add(turn)
            self._repair_pending = False
        if turn in self._repair_turns:
            fields["repair"] = True
        if kind == "tool_result" and fields.get("tool_name") == _VERIFY_CITATION_TOOL:
            reports = self._ledger.verifications
            if len(reports) > self._seen_verifications:
                new_reports = reports[self._seen_verifications :]
                self._seen_verifications = len(reports)
                self._repair_pending = self._repair_pending or any(r.unsupported or r.unknown_chunk_ids for r in new_reports)
        await self._inner.agent_turn(**fields)


async def run_agent(
    agent: Any,
    user_message: str,
    *,
    limits: AgentLimits,
    ledger: AgentLedger,
    emitter: BaseStageEmitter,
    runner_factory: Callable[..., Any] | None = None,
) -> AgentOutcome:
    """Run ``agent`` once in a fresh in-memory session; emit ``agent_turn`` per ADK event as it arrives."""
    if not isinstance(emitter, BaseStageEmitter):
        raise TypeError("emitter must be a BaseStageEmitter (agent_turn events are required)")
    runtime = _SdkAgentRuntime(
        AgenticConfig(
            max_llm_calls=limits.max_turns, max_tool_calls=limits.max_turns * limits.max_tool_calls_per_turn,
            timeout_seconds=limits.budget_seconds, app_name=APP_NAME, agent_name=AGENT_NAME,
        ),
        runner_factory=runner_factory, user_id=USER_ID, max_tool_calls_per_turn=limits.max_tool_calls_per_turn,
    )
    try:
        return await runtime.run(
            user_message, tools=list(getattr(agent, "tools", None) or ()), ledger=ledger,
            emitter=_RepairRelayEmitter(emitter, ledger), agent=agent, timeout_seconds=limits.budget_seconds,
        )
    except AgentLimitError as exc:
        if f"max_llm_calls={limits.max_turns}" in str(exc):
            raise AgentLimitError(f"agent exceeded AGENT_MAX_TURNS={limits.max_turns}") from exc
        raise


__all__ = [
    "AGENT_INSTRUCTION", "AGENT_NAME", "APP_NAME", "AgentLimitError", "AgentLimits", "AgentModelNotSupportedError",
    "AgentOutcome", "AgentProtocolError", "AgentTimeoutError", "ModelTurn", "TurnTokens", "TurnTranslator",
    "agent_instruction", "agent_instruction_for_tools", "build_agent", "ensure_agent_model", "run_agent",
]
