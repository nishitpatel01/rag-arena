"""Level 4 ``verify_citations`` core, delegated to ``rag_composer.tools.verifier``."""

from __future__ import annotations

from rag_composer.tools.verifier import (
    CLAUSE_RE,
    MAX_CLAIMS,
    MAX_DRAFT_CHARS,
    Claim,
    ClaimCheck,
    VerificationReport,
    check_claims,
    extract_claims,
    numbers_in,
    verify_against_chunks,
    verify_claims,
)

__all__ = [
    "CLAUSE_RE",
    "Claim",
    "ClaimCheck",
    "MAX_CLAIMS",
    "MAX_DRAFT_CHARS",
    "VerificationReport",
    "check_claims",
    "extract_claims",
    "numbers_in",
    "verify_against_chunks",
    "verify_claims",
]
