"""Pure Identity-Aware Document ACL & Row-Level Security domain model (v1.6.3).

Core types, fail-closed narrowing, recording-key helpers, and stage metadata delegate to
``rag_composer.core.acl``; this module defines RAG Arena's procurement group taxonomy, 5 personas,
and deterministic 45-PDF corpus classifier.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from rag_composer.core.acl import (
    ACL_RECORDING_MARKER,
    ALL_ACCESS_PERSONA_ID,
    ARCHITECTURE_ACL_CAPABILITIES,
    AclEnforcementUnsupportedError,
    AclPersona,
    AclPolicy,
    AclValidationError,
    ArchitectureAclCapability,
    CallerAccessContext,
    acl_recording_question_id,
    acl_refusal_answer as _sdk_acl_refusal_answer,
    acl_stage_metadata as _sdk_acl_stage_metadata,
    is_acl_recording_question_id,
)

VALID_ACL_GROUPS: tuple[str, ...] = (
    "corp_all",
    "procurement_pricing",
    "security_soc2",
    "legal_contracts",
    "exec_admin",
)
_GROUP_ORDER: dict[str, int] = {g: idx for idx, g in enumerate(VALID_ACL_GROUPS)}
_GENERATED_PREFIX_RE = re.compile(r"^\d{2}_")

ACL_PERSONAS: tuple[AclPersona, ...] = (
    AclPersona(
        persona_id="all_access",
        label="All Access (Admin)",
        short_label="All Access",
        description="Unrestricted executive/procurement administrator across all corpus groups.",
        groups=VALID_ACL_GROUPS,
        blocked_summary="None — all 45 benchmark documents authorized",
    ),
    AclPersona(
        persona_id="engineering_analyst",
        label="Engineering Analyst",
        short_label="Engineering",
        description="Technical architecture, base RFPs, SOWs, and vendor Q&A only.",
        groups=("corp_all",),
        blocked_summary="Blocks pricing CLIN rate cards, rate amendments, SOC2/IR matrices, MSA, and CUAD contracts",
    ),
    AclPersona(
        persona_id="pricing_finance",
        label="Pricing & Finance",
        short_label="Pricing & Finance",
        description="General solicitations plus commercial CLIN pricing schedules and rate amendments.",
        groups=("corp_all", "procurement_pricing"),
        blocked_summary="Blocks SOC2/incident-response matrices, MSA, and third-party CUAD contracts",
    ),
    AclPersona(
        persona_id="security_soc2",
        label="Security & SOC2",
        short_label="Security & SOC2",
        description="General solicitations plus SOC2 compliance matrices and incident response SLAs.",
        groups=("corp_all", "security_soc2"),
        blocked_summary="Blocks CLIN pricing schedules, rate amendments, MSA, and third-party CUAD contracts",
    ),
    AclPersona(
        persona_id="legal_counsel",
        label="Legal Counsel",
        short_label="Legal Counsel",
        description="General solicitations plus Master Services Agreement and third-party CUAD agreements.",
        groups=("corp_all", "legal_contracts"),
        blocked_summary="Blocks CLIN pricing schedules, rate amendments, and SOC2/incident-response matrices",
    ),
)


def allowed_groups_for_doc(doc_name: str, doc_type: str = "") -> tuple[str, ...]:
    """Deterministic O(1) mapping from a corpus PDF filename (and optional doc_type) to ``allowed_groups``.

    Every corpus document grants ``exec_admin`` so ``all_access`` is always a strict superset.
    """
    name = str(doc_name or "").strip()
    lower = name.lower()
    dtype = str(doc_type or "").strip().upper()

    if not name or not _GENERATED_PREFIX_RE.match(name):
        return ("legal_contracts", "exec_admin")
    if "master_services_agreement" in lower or "_msa" in lower or dtype == "MSA":
        return ("legal_contracts", "exec_admin")
    if "soc2" in lower or "compliance" in lower or "incident_response" in lower:
        return ("security_soc2", "exec_admin")
    if (
        "pricing" in lower
        or "clin" in lower
        or "amendment_0001" in lower
        or "amendments_and_addenda" in lower
        or dtype == "PRICING_CLIN"
    ):
        return ("procurement_pricing", "exec_admin")
    return ("corp_all", "exec_admin")


ARENA_ACL_POLICY = AclPolicy.from_personas(
    VALID_ACL_GROUPS,
    ACL_PERSONAS,
    doc_classifier=allowed_groups_for_doc,
    default_persona_id=ALL_ACCESS_PERSONA_ID,
)


def list_acl_personas() -> tuple[AclPersona, ...]:
    """Return the ordered tuple of supported enterprise access personas."""
    return ARENA_ACL_POLICY.list_personas()


def resolve_caller_access(
    requested_persona: str | None,
    *,
    ceiling_groups: tuple[str, ...] = VALID_ACL_GROUPS,
) -> CallerAccessContext:
    """Resolve and strictly narrow caller access (``ceiling_groups ∩ persona.groups``; fail-closed)."""
    ctx = ARENA_ACL_POLICY.resolve(requested_persona, ceiling_groups=ceiling_groups)
    return CallerAccessContext(
        persona_id=ctx.persona_id,
        label=ctx.label,
        effective_groups=tuple(sorted(ctx.effective_groups, key=lambda g: _GROUP_ORDER[g])),
        caller_ceiling_groups=tuple(sorted(ctx.caller_ceiling_groups, key=lambda g: _GROUP_ORDER[g])),
        is_restricted=ctx.is_restricted,
    )


def is_doc_authorized(doc_name: str, access: CallerAccessContext | None, doc_type: str = "") -> bool:
    """True when ``access`` is None/unrestricted or intersects ``allowed_groups_for_doc(doc_name)``."""
    return ARENA_ACL_POLICY.is_doc_authorized(
        doc_name,
        access,
        doc_groups=allowed_groups_for_doc(doc_name, doc_type=doc_type),
    )


def corpus_acl_summary(doc_names: Iterable[str]) -> dict[str, Any]:
    """Summarize corpus document visibility across all personas and groups (pure)."""
    raw = ARENA_ACL_POLICY.corpus_summary(doc_names)
    return {
        "total_docs": raw["total_docs"],
        "authorized_by_group": {g: raw["authorized_by_group"][g] for g in VALID_ACL_GROUPS},
        "authorized_by_persona": raw["authorized_by_persona"],
    }


def acl_refusal_answer(access: CallerAccessContext, query: str) -> str:
    """Deterministic zero-leak refusal emitted when row-level security filters out all candidate rows."""
    return _sdk_acl_refusal_answer(access, query).replace(
        "so no restricted content was passed to synthesis.",
        "so no restricted pricing, compliance, or legal content was passed to synthesis.",
    )


def acl_stage_metadata(level_id: str, access: CallerAccessContext | None) -> dict[str, Any]:
    """Structured ACL telemetry merged into retrieve/stage payloads (honest labels, zero secrets)."""
    ctx = resolve_caller_access(None) if access is None else access
    return _sdk_acl_stage_metadata(level_id, ctx, capabilities=ARCHITECTURE_ACL_CAPABILITIES)


__all__ = [
    "ACL_PERSONAS",
    "ACL_RECORDING_MARKER",
    "ALL_ACCESS_PERSONA_ID",
    "ARCHITECTURE_ACL_CAPABILITIES",
    "ARENA_ACL_POLICY",
    "AclEnforcementUnsupportedError",
    "AclPersona",
    "AclPolicy",
    "AclValidationError",
    "ArchitectureAclCapability",
    "CallerAccessContext",
    "VALID_ACL_GROUPS",
    "acl_recording_question_id",
    "acl_refusal_answer",
    "acl_stage_metadata",
    "allowed_groups_for_doc",
    "corpus_acl_summary",
    "is_acl_recording_question_id",
    "is_doc_authorized",
    "list_acl_personas",
    "resolve_caller_access",
]
