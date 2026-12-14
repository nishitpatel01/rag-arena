"""Recording store adapter delegating to ``rag_composer.recording.store`` (spec P3/P6)."""

from __future__ import annotations

from pathlib import Path

from rag_composer.recording.store import (
    DEFAULT_ACL_MARKER,
    DEV_FIXTURES_DIRNAME,
    PAIR_SEPARATOR,
    RECORDING_FORMAT_VERSION,
    Recording,
    RecordingError,
    RecordingInvalid,
    RecordingNotFound,
    RecordingRefused,
    RecordingStore as _SdkRecordingStore,
    RecordingSummary,
    _SUMMARY_CACHES,
    _SUMMARY_CACHE_LOCK,
    _scan_recording_leaves,
    _summarize_recording,
    clear_recording_summary_cache,
    is_acl_recording_question_id,
    pair_dirname,
    validate_recording_document,
    validate_recording_id,
)

from app.core.acl import ACL_RECORDING_MARKER


class RecordingStore(_SdkRecordingStore):
    """RAG Arena recording store wired to ``ACL_RECORDING_MARKER`` and ``ALLOW_DEV_FIXTURES=1`` diagnostics."""

    def __init__(
        self,
        root: Path,
        *,
        allow_dev_fixtures: bool = False,
        acl_marker: str = ACL_RECORDING_MARKER,
    ) -> None:
        super().__init__(root, allow_dev_fixtures=allow_dev_fixtures, acl_marker=acl_marker)

    def load(self, engine: str, question_id: str, *, pair: tuple[str, str]) -> Recording:
        """Load the recording for ``(engine, pair, question_id)``; preserve Arena's ``ALLOW_DEV_FIXTURES=1`` hint."""
        try:
            return super().load(engine, question_id, pair=pair)
        except RecordingRefused as exc:
            raise RecordingRefused(
                str(exc).replace("enable allow_dev_fixtures=True", "set ALLOW_DEV_FIXTURES=1")
            ) from exc


__all__ = [
    "ACL_RECORDING_MARKER",
    "DEFAULT_ACL_MARKER",
    "DEV_FIXTURES_DIRNAME",
    "PAIR_SEPARATOR",
    "RECORDING_FORMAT_VERSION",
    "Recording",
    "RecordingError",
    "RecordingInvalid",
    "RecordingNotFound",
    "RecordingRefused",
    "RecordingStore",
    "RecordingSummary",
    "clear_recording_summary_cache",
    "is_acl_recording_question_id",
    "pair_dirname",
    "validate_recording_document",
    "validate_recording_id",
]
