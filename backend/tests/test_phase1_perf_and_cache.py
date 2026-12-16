"""Phase 1 Slice 2 tests: RecordingStore metadata cache, pooled HTTP/2 client, and parallel Vertex Eval."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import gc
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import tracemalloc
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.core import http_client
from app.core.anthropic_vertex import AnthropicVertexClient
from app.core.pricing import PRICE_TABLE
from app.engines import engine_labels
from app.evaluation.leaderboard import (
    LeaderboardFilters,
    UNKNOWN_MODEL,
    _recording_sample,
    aggregate_leaderboard,
    leaderboard_from_recordings,
)
from app.evaluation.vertex_eval import (
    EVAL_METRIC_NAMES,
    JudgeHTTPError,
    JudgeResponseError,
    VertexEvalClient,
)
from app.recording.codec import RecordingCodecError
from app.recording.store import (
    RECORDING_FORMAT_VERSION,
    Recording,
    RecordingStore,
    RecordingSummary,
    clear_recording_summary_cache,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_RECORDINGS = _PROJECT_ROOT / "data" / "recordings"
_PAIR = ("gemini-4-neon", "claude-opus-5-5")


def _make_recording(
    *,
    engine: str = "level1_naive",
    question_id: str = "q1",
    synthesis_model: str | None = "gemini-4-neon",
    judge_model: str | None = "claude-opus-5-5",
    latency_ms: int = 1234,
    engine_cost_usd: float = 0.005,
    judge_cost_usd: float = 0.01,
    dev: bool = False,
    access_persona: str | None = None,
    caller_groups: list[str] | None = None,
) -> Recording:
    model_ids: dict[str, Any] = {}
    if synthesis_model:
        model_ids["generation"] = synthesis_model
    if judge_model:
        model_ids["judge"] = judge_model
    header: dict[str, Any] = {
        "format_version": RECORDING_FORMAT_VERSION,
        "recorded_at": "2026-12-01T10:00:00Z",
        "project_id": "${GCP_PROJECT_ID}",
        "demo_mode": "record",
        "model_ids": model_ids,
        "git_sha": "deadbeef",
        "app_version": "1.6.6",
        "engine": engine,
        "question_id": question_id,
    }
    if synthesis_model:
        header["synthesis_model"] = synthesis_model
    if judge_model:
        header["judge_model"] = judge_model
    if dev:
        header["synthetic_dev_fixture"] = True
    if access_persona is not None:
        header["access_persona"] = access_persona
    if caller_groups is not None:
        header["caller_groups"] = caller_groups

    return Recording(
        header=header,
        events=(
            {"event": "stage_started", "stage": "retrieve", "t_rel_ms": 0},
            {"event": "stage_completed", "stage": "retrieve", "t_rel_ms": latency_ms, "duration_ms": latency_ms},
        ),
        result={
            "engine_id": engine,
            "engine_label": "Level 1",
            "answer": "Example answer",
            "citations": [],
            "retrieved_chunks": [{"chunk_id": "c1", "content": "X" * 4000}],
            "agent_steps": [],
            "latency_ms": latency_ms,
            "cost_usd": engine_cost_usd,
            "stage_log": [],
            "usage": {},
            "flags": {},
        },
        evaluation={
            "metrics": {"groundedness": 0.9, "qa_relevance": 0.85, "context_precision": 0.8},
            "judge_model": judge_model or "unknown",
            "reference_answer_used": True,
            "duration_ms": 200,
            "judge_cost_usd": judge_cost_usd,
            "rationale": "Long rationale text " * 20,
        },
    )


# ---------------------------------------------------------------- 1. RecordingStore metadata cache


def test_recording_store_warm_cache_skips_json_reads_and_keeps_memory_under_500kib() -> None:
    import subprocess
    import sys

    # Measure retained cold-cache memory in a fresh interpreter so tracemalloc (which only sees
    # allocations made after start()) cannot misattribute a CPython 3.12 sys.intern() global
    # PyDictKeysObject tombstone-resize (~3.7 MiB single allocation at pathlib.py:404 when
    # replacing an earlier untracked 131k-slot table accumulated across prior pytest modules).
    backend_dir = _PROJECT_ROOT / "backend"
    probe = f"""
import gc, json, sys, tracemalloc
from pathlib import Path
import app.core.acl  # noqa: F401
from app.recording.store import RecordingStore, RecordingSummary, clear_recording_summary_cache

rec_dir = Path({str(_RECORDINGS)!r})
clear_recording_summary_cache(rec_dir)
store = RecordingStore(rec_dir)
gc.collect()

tracemalloc.start()
before_snap = tracemalloc.take_snapshot()
before_mem, _ = tracemalloc.get_traced_memory()
summaries = store.list_recording_summaries()
gc.collect()
after_mem, _ = tracemalloc.get_traced_memory()
retained = after_mem - before_mem
top = [str(s) for s in tracemalloc.take_snapshot().compare_to(before_snap, "lineno")[:15]] if retained >= 500 * 1024 else []
tracemalloc.stop()

assert len(summaries) >= 180
assert all(isinstance(s, RecordingSummary) for s in summaries)
assert not hasattr(summaries[0], "events")
assert not hasattr(summaries[0], "retrieved_chunks")
print(json.dumps({{"count": len(summaries), "retained_bytes": retained, "top": top}}))
"""
    existing_pp = os.environ.get("PYTHONPATH", "")
    env = {**os.environ, "PYTHONPATH": f"{backend_dir}{os.pathsep}{existing_pp}" if existing_pp else str(backend_dir)}
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"memory probe failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    measured = json.loads(proc.stdout.strip().splitlines()[-1])
    retained_bytes = int(measured["retained_bytes"])
    if retained_bytes >= 500 * 1024:
        top = "\n  ".join(measured["top"])
        raise AssertionError(f"Expected <500 KiB retained metadata, got {retained_bytes} bytes\ntop_allocs:\n  {top}")

    clear_recording_summary_cache(_RECORDINGS)
    store = RecordingStore(_RECORDINGS)
    summaries = store.list_recording_summaries()
    assert len(summaries) >= 180

    # Warm hits (even through freshly constructed RecordingStore instances, as in routes.py) must not re-read JSON.
    with patch.object(RecordingStore, "_read", side_effect=AssertionError("warm cache must not re-read JSON")):
        fresh_store = RecordingStore(_RECORDINGS)
        pairs = fresh_store.recorded_pairs()
        warm_summaries = fresh_store.list_recording_summaries()
        demos = fresh_store.recorded_acl_demos()
        board = leaderboard_from_recordings(fresh_store, level_labels=engine_labels())

    assert pairs and warm_summaries == summaries
    assert len(demos) >= 6
    assert sum(r["runs"] for g in board["groups"] for r in g["rows"]) == 183


def test_recording_store_cache_invalidates_on_nested_write_delete_and_save() -> None:
    with tempfile.TemporaryDirectory(prefix="rag_arena_cache_") as tmp:
        root = Path(tmp)
        store = RecordingStore(root, allow_dev_fixtures=False)
        rec1 = _make_recording(question_id="q1", latency_ms=1111)
        target1 = store.save(rec1)
        assert store.recorded_pairs() == [
            {"engine": "level1_naive", "synthesis_model": _PAIR[0], "judge_model": _PAIR[1], "question_ids": ["q1"]}
        ]

        # 1. Direct nested filesystem write 3 levels deep (root dir mtime unchanged!) MUST invalidate cache.
        rec2 = _make_recording(question_id="q2", latency_ms=2222)
        target2 = store.path_for("level1_naive", "q2", pair=_PAIR)
        root_mtime_before = root.stat().st_mtime_ns
        target2.write_text(json.dumps(rec2.to_json_dict()), encoding="utf-8")
        assert root.stat().st_mtime_ns == root_mtime_before

        pairs_after_write = store.recorded_pairs()
        assert pairs_after_write[0]["question_ids"] == ["q1", "q2"]

        # 2. Direct nested modification with updated latency_ms MUST invalidate cache.
        rec2_updated = _make_recording(question_id="q2", latency_ms=3333)
        target2.write_text(json.dumps(rec2_updated.to_json_dict()), encoding="utf-8")
        st = target2.stat()
        os.utime(target2, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        by_qid = {s.question_id: s for s in store.list_recording_summaries()}
        assert by_qid["q2"].latency_ms == 3333

        # 3. Direct nested deletion MUST invalidate cache.
        target2.unlink()
        assert store.recorded_pairs()[0]["question_ids"] == ["q1"]

        # 4. Explicit RecordingStore.save() invalidation works even if file size & mtime_ns are identical.
        orig_stat = target1.stat()
        rec1_same_len = _make_recording(question_id="q1", latency_ms=9999)
        store.save(rec1_same_len)
        os.utime(target1, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        assert target1.stat().st_size == orig_stat.st_size
        assert store.list_recording_summaries()[0].latency_ms == 9999

        # 5. ACL and _dev isolation remain intact.
        acl_rec = _make_recording(
            question_id="q1__acl_engineering_analyst",
            access_persona="engineering_analyst",
            caller_groups=["corp_all"],
        )
        store.save(acl_rec)
        assert [s.question_id for s in store.list_recording_summaries()] == ["q1"]
        assert len(store.list_recording_summaries(include_acl=True)) == 2
        assert len(store.recorded_acl_demos()) == 1
        assert store.recorded_acl_demos()[0]["access_persona"] == "engineering_analyst"

        dev_rec = _make_recording(question_id="dev_q01", dev=True)
        store.save(dev_rec, dev=True)
        assert [s.question_id for s in store.list_recording_summaries(include_dev=True)] == ["q1"]
        permissive = RecordingStore(root, allow_dev_fixtures=True)
        assert sorted(s.question_id for s in permissive.list_recording_summaries(include_dev=True)) == ["dev_q01", "q1"]


def test_leaderboard_from_recordings_matches_uncached_byte_for_byte_and_handles_missing_pair() -> None:
    clear_recording_summary_cache(_RECORDINGS)
    store = RecordingStore(_RECORDINGS)
    labels = engine_labels()
    fixed_ts = "2026-12-14T16:50:00Z"

    with patch("app.evaluation.leaderboard.utc_now_iso", return_value=fixed_ts):
        uncached_samples = [
            _recording_sample(rec)
            for rec in store.list_recordings(include_dev=store.allow_dev_fixtures)
            if not rec.is_dev_fixture
        ]
        uncached_board = aggregate_leaderboard(
            uncached_samples,
            source="recordings",
            filters=LeaderboardFilters(),
            level_labels=labels,
            notes=["Recordings are live runs captured with DEMO_MODE=record; synthetic dev fixtures are never aggregated."],
            stats={"rows_read": len(uncached_samples), "rows_matching": len(uncached_samples), "max_rows": None, "bytes_processed": None},
        )
        cold_cached_board = leaderboard_from_recordings(store, level_labels=labels)
        warm_cached_board = leaderboard_from_recordings(RecordingStore(_RECORDINGS), level_labels=labels)

    expected_bytes = json.dumps(uncached_board, sort_keys=True).encode("utf-8")
    assert json.dumps(cold_cached_board, sort_keys=True).encode("utf-8") == expected_bytes
    assert json.dumps(warm_cached_board, sort_keys=True).encode("utf-8") == expected_bytes

    # Preserve exact RecordingInvalid handling when a recording header has no synthesis/judge model pair.
    with tempfile.TemporaryDirectory(prefix="rag_arena_unknown_pair_") as tmp:
        root = Path(tmp)
        orphan = _make_recording(question_id="q_legacy", synthesis_model=None, judge_model=None)
        orphan_path = root / "level1_naive" / "legacy__pair" / "q_legacy.json"
        orphan_path.parent.mkdir(parents=True, exist_ok=True)
        orphan_path.write_text(json.dumps(orphan.to_json_dict()), encoding="utf-8")

        board = leaderboard_from_recordings(RecordingStore(root))
        assert len(board["groups"]) == 1
        group = board["groups"][0]
        assert group["synthesis_model"] == UNKNOWN_MODEL
        assert group["judge_model"] == UNKNOWN_MODEL
        assert group["pair_known"] is False
        assert group["rows"][0]["runs"] == 1


def test_recording_store_warm_latency_speedup_against_real_recordings() -> None:
    clear_recording_summary_cache(_RECORDINGS)
    store = RecordingStore(_RECORDINGS)
    labels = engine_labels()

    t0 = time.perf_counter()
    _ = store.list_recordings(include_dev=False)
    uncached_ms = (time.perf_counter() - t0) * 1000.0

    # Prime the lightweight metadata index once.
    _ = store.recorded_pairs()

    t1 = time.perf_counter()
    _ = RecordingStore(_RECORDINGS).recorded_pairs()
    warm_pairs_ms = (time.perf_counter() - t1) * 1000.0

    t2 = time.perf_counter()
    _ = leaderboard_from_recordings(RecordingStore(_RECORDINGS), level_labels=labels)
    warm_leaderboard_ms = (time.perf_counter() - t2) * 1000.0

    assert warm_pairs_ms < uncached_ms / 5.0, (
        f"Expected warm recorded_pairs ({warm_pairs_ms:.2f} ms) to be >5x faster than uncached ({uncached_ms:.2f} ms)"
    )
    assert warm_leaderboard_ms < uncached_ms / 5.0, (
        f"Expected warm leaderboard ({warm_leaderboard_ms:.2f} ms) to be >5x faster than uncached ({uncached_ms:.2f} ms)"
    )


# ---------------------------------------------------------------- 2. Pooled HTTP/2 client


def test_http_client_reuses_singleton_handles_h2_and_honors_httpx_patches() -> None:
    http_client.close_http_client()
    try:
        # 1. Singleton reuse across sequential and multi-threaded callers.
        with ThreadPoolExecutor(max_workers=6) as pool:
            clients = list(pool.map(lambda _: http_client.get_http_client(), range(12)))
        first = clients[0]
        assert isinstance(first, httpx.Client)
        assert all(c is first for c in clients)
        assert not first.is_closed
        registry = http_client.get_client_registry()
        assert isinstance(registry, http_client.ClientRegistry)
        assert registry.http_client is first

        # 2. close_http_client() closes cleanly and allows lazy reconstruction.
        http_client.close_http_client()
        assert first.is_closed
        second = http_client.get_http_client()
        assert second is not first and not second.is_closed
        http_client.close_http_client()

        # 3. Graceful h2 absent vs present detection.
        with patch("app.core.http_client.importlib.util.find_spec", return_value=None):
            assert http_client.h2_available() is False
            c_h1 = http_client.get_http_client()
            assert isinstance(c_h1, httpx.Client)
            http_client.close_http_client()

        fake_client = MagicMock(spec=httpx.Client)
        fake_client.is_closed = False
        with (
            patch("app.core.http_client.importlib.util.find_spec", return_value=object()),
            patch("app.core.http_client.httpx.Client", return_value=fake_client) as client_ctor,
        ):
            assert http_client.h2_available() is True
            got = http_client.get_http_client()
            assert got is fake_client
            assert client_ctor.call_args.kwargs["http2"] is True
            assert client_ctor.call_args.kwargs["limits"] == http_client.DEFAULT_LIMITS
        http_client.close_http_client()

        # 4. Unpatched pooled_* routes through the shared httpx.Client (verified with MockTransport).
        seen: list[tuple[str, str]] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, str(request.url)))
            return httpx.Response(200, json={"ok": True})

        mock_pooled = httpx.Client(transport=httpx.MockTransport(_handler))
        try:
            with patch("app.core.http_client.get_http_client", return_value=mock_pooled):
                r1 = http_client.pooled_post("https://example.test/p", json={"a": 1})
                r2 = http_client.pooled_get("https://example.test/g")
                r3 = http_client.pooled_request("DELETE", "https://example.test/d")
            assert (r1.status_code, r2.status_code, r3.status_code) == (200, 200, 200)
            assert seen == [
                ("POST", "https://example.test/p"),
                ("GET", "https://example.test/g"),
                ("DELETE", "https://example.test/d"),
            ]

            # 5. Patching httpx.post / httpx.get / httpx.request bypasses pool so existing unit mocks work.
            mock_resp = httpx.Response(200, json={"patched": True}, request=httpx.Request("POST", "https://example.test/x"))
            with patch("httpx.post", return_value=mock_resp) as patched_post:
                out = http_client.pooled_post("https://example.test/x", json={"b": 2})
                assert out is mock_resp and patched_post.call_count == 1
                # Explicit client override still uses the explicit client even when httpx.post is patched.
                explicit_out = http_client.pooled_post("https://example.test/explicit", client=mock_pooled)
                assert explicit_out.status_code == 200 and seen[-1] == ("POST", "https://example.test/explicit")

            with patch("httpx.get", return_value=mock_resp) as patched_get:
                assert http_client.pooled_get("https://example.test/y") is mock_resp and patched_get.call_count == 1

            with patch("httpx.request", return_value=mock_resp) as patched_req:
                assert http_client.pooled_request("PATCH", "https://example.test/z") is mock_resp and patched_req.call_count == 1

            # 6. Wired REST clients (e.g. AnthropicVertexClient) still honor module-scoped patch("...httpx.post").
            av_reply = httpx.Response(
                200,
                json={"id": "msg_1", "content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 1, "output_tokens": 1}},
                request=httpx.Request("POST", "https://aiplatform.googleapis.com/v1/x:rawPredict"),
            )
            av = AnthropicVertexClient(
                project_id="acme-test",
                model="claude-opus-5-5",
                location="global",
                attempt_timeout_seconds=5.0,
                budget_seconds=15.0,
                token_provider=lambda: "tok",
            )
            with patch("app.core.anthropic_vertex.httpx.post", return_value=av_reply) as av_post:
                doc, attempts = av.post_messages({"anthropic_version": "vertex-2023-10-16", "max_tokens": 16, "messages": []})
            assert doc["id"] == "msg_1" and attempts == 1 and av_post.call_count == 1
        finally:
            mock_pooled.close()
    finally:
        http_client.close_http_client()


# ---------------------------------------------------------------- 3. Parallel 3-metric VertexEvalClient


def test_vertex_eval_runs_three_metrics_concurrently_and_preserves_canonical_order() -> None:
    barrier = threading.Barrier(len(EVAL_METRIC_NAMES), timeout=5.0)
    completion_order: list[str] = []
    order_lock = threading.Lock()

    def _concurrent_post(url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        req = httpx.Request("POST", url)
        # All 3 metric threads MUST arrive together; sequential execution would time out with BrokenBarrierError.
        barrier.wait()
        if "groundednessInput" in body:
            time.sleep(0.06)
            metric = "GROUNDEDNESS"
            payload = {
                "groundednessResult": {"score": 0.91, "explanation": "Groundedness detail."},
                "usageMetadata": {"promptTokenCount": 300, "candidatesTokenCount": 30},
            }
        elif "questionAnsweringQualityInput" in body:
            time.sleep(0.03)
            metric = "QUESTION_ANSWERING_QUALITY"
            payload = {
                "questionAnsweringQualityResult": {"score": 4.2, "explanation": "QA quality detail."},
                "usageMetadata": {"promptTokenCount": 400, "candidatesTokenCount": 40},
            }
        else:
            metric = "FULFILLMENT"
            payload = {
                "fulfillmentResult": {"score": 3.4, "explanation": "Fulfillment detail."},
                "usageMetadata": {"promptTokenCount": 500, "candidatesTokenCount": 50},
            }
        with order_lock:
            completion_order.append(metric)
        return httpx.Response(200, json=payload, request=req)

    client = VertexEvalClient(
        project_id="acme-eval",
        location="us-central1",
        attempt_timeout_seconds=10.0,
        budget_seconds=30.0,
        token_provider=lambda: "tok",
        autorater_price=PRICE_TABLE["gemini-3.8-flash"],
    )
    with patch("app.evaluation.vertex_eval.httpx.post", side_effect=_concurrent_post):
        res = client.evaluate(
            query="What is CLIN-0004-AB?",
            context="Amendment 0001 sets CLIN-0004-AB to $245/hr.",
            candidate_answer="CLIN-0004-AB is $245/hr.",
            reference_answer="$245/hr",
        )

    # Even though FULFILLMENT finished before GROUNDEDNESS, rationale & metric_scores MUST follow EVAL_METRIC_NAMES.
    assert completion_order[0] == "FULFILLMENT"
    assert list(res.metric_scores.keys()) == list(EVAL_METRIC_NAMES)
    assert res.rationale == (
        "[Groundedness] Groundedness detail. "
        "[QA Quality] QA quality detail. "
        "[Context Fulfillment] Fulfillment detail."
    )
    assert (res.input_tokens, res.output_tokens, res.attempts) == (1200, 120, 3)

    # Error propagation: if one metric returns non-retryable 400, JudgeHTTPError propagates cleanly.
    def _failing_post(url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        req = httpx.Request("POST", url)
        if "questionAnsweringQualityInput" in body:
            return httpx.Response(400, text="bad payload on acme-eval", request=req)
        return httpx.Response(
            200,
            json={
                "groundednessResult": {"score": 0.9, "explanation": "ok"},
                "fulfillmentResult": {"score": 4.0, "explanation": "ok"},
            },
            request=req,
        )

    with patch("app.evaluation.vertex_eval.httpx.post", side_effect=_failing_post):
        raised_err: JudgeHTTPError | None = None
        try:
            client.evaluate(query="Q?", context="ctx", candidate_answer="ans")
        except JudgeHTTPError as exc:
            raised_err = exc
        assert raised_err is not None, "Expected JudgeHTTPError to be raised"
    assert raised_err.status_code == 400
    assert "acme-eval" not in str(raised_err) and "${GCP_PROJECT_ID}" in str(raised_err)


def test_vertex_eval_cancellation_never_masks_root_cause_and_wakes_backoff_immediately() -> None:
    client = VertexEvalClient(
        project_id="acme-eval",
        location="us-central1",
        attempt_timeout_seconds=10.0,
        budget_seconds=30.0,
        token_provider=lambda: "tok",
        autorater_price=PRICE_TABLE["gemini-3.8-flash"],
    )

    # (a) GROUNDEDNESS hits retryable 503 and enters real-time backoff (1.0s), then FULFILLMENT fails with 403.
    # Must raise the root-cause 403 (not 503, not TimeoutError) AND wake backoff immediately (<0.6s).
    g_sent_503 = threading.Event()

    def _post_503_and_403(url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        req = httpx.Request("POST", url)
        if "groundednessInput" in body:
            g_sent_503.set()
            return httpx.Response(503, text="transient overload", request=req)
        if "fulfillmentInput" in body:
            g_sent_503.wait(timeout=2.0)
            time.sleep(0.03)
            return httpx.Response(403, text="permission denied on acme-eval", request=req)
        return httpx.Response(
            200,
            json={"questionAnsweringQualityResult": {"score": 4.0, "explanation": "ok"}},
            request=req,
        )

    t0 = time.perf_counter()
    with patch("app.evaluation.vertex_eval.httpx.post", side_effect=_post_503_and_403):
        err_403: JudgeHTTPError | None = None
        try:
            client.evaluate(query="Q?", context="ctx", candidate_answer="ans")
        except JudgeHTTPError as exc:
            err_403 = exc
    elapsed = time.perf_counter() - t0
    assert err_403 is not None and err_403.status_code == 403
    assert elapsed < 0.6, f"Expected immediate cancel_event wakeup (<0.6s), took {elapsed:.3f}s"

    # (b) GROUNDEDNESS delayed until after FULFILLMENT already failed with 403 and set cancel_event.
    # Cancelled GROUNDEDNESS must NOT raise a bogus budget TimeoutError masking the real 403.
    orig_post_with_retries = client._post_with_retries

    def _delayed_groundedness(
        metric_name: str, body: dict[str, Any], deadline: float, *, cancel_event: threading.Event | None = None
    ) -> tuple[dict[str, Any], int]:
        if metric_name == "GROUNDEDNESS" and cancel_event is not None:
            assert cancel_event.wait(timeout=2.0), "expected FULFILLMENT 403 to trigger cancel_event"
        return orig_post_with_retries(metric_name, body, deadline, cancel_event=cancel_event)

    def _post_fulfillment_403(url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        req = httpx.Request("POST", url)
        if "fulfillmentInput" in body:
            return httpx.Response(403, text="denied on acme-eval", request=req)
        return httpx.Response(
            200,
            json={
                "groundednessResult": {"score": 0.9, "explanation": "ok"},
                "questionAnsweringQualityResult": {"score": 4.0, "explanation": "ok"},
            },
            request=req,
        )

    with (
        patch.object(client, "_post_with_retries", side_effect=_delayed_groundedness),
        patch("app.evaluation.vertex_eval.httpx.post", side_effect=_post_fulfillment_403),
    ):
        err_delayed: JudgeHTTPError | None = None
        try:
            client.evaluate(query="Q?", context="ctx", candidate_answer="ans")
        except JudgeHTTPError as exc:
            err_delayed = exc
    assert err_delayed is not None and err_delayed.status_code == 403

    # (c) FULFILLMENT raises JudgeResponseError while GROUNDEDNESS retries a ReadTimeout -> JudgeResponseError propagates.
    g_timed_out = threading.Event()

    def _post_timeout_and_bad_json(url: str, **kwargs: Any) -> httpx.Response:
        body = kwargs.get("json") or {}
        req = httpx.Request("POST", url)
        if "groundednessInput" in body:
            g_timed_out.set()
            raise httpx.ReadTimeout("slow")
        if "fulfillmentInput" in body:
            g_timed_out.wait(timeout=2.0)
            return httpx.Response(200, json={"unexpected": {}}, request=req)
        return httpx.Response(
            200,
            json={"questionAnsweringQualityResult": {"score": 4.0, "explanation": "ok"}},
            request=req,
        )

    with patch("app.evaluation.vertex_eval.httpx.post", side_effect=_post_timeout_and_bad_json):
        err_resp: JudgeResponseError | None = None
        try:
            client.evaluate(query="Q?", context="ctx", candidate_answer="ans")
        except JudgeResponseError as exc:
            err_resp = exc
    assert err_resp is not None and "FULFILLMENT" in str(err_resp)


def test_recording_store_cold_cache_invalidation_race_and_eval_token_parity() -> None:
    # (a) Cold-cache race: concurrent save() during an unlocked cold read must prevent stale v1 from committing.
    with tempfile.TemporaryDirectory(prefix="rag_arena_cold_race_") as tmp:
        root = Path(tmp)
        target = RecordingStore(root).path_for("level1_naive", "q1", pair=_PAIR)
        target.parent.mkdir(parents=True, exist_ok=True)
        rec_v1 = _make_recording(question_id="q1", latency_ms=1111)
        target.write_text(json.dumps(rec_v1.to_json_dict(), indent=2, sort_keys=False), encoding="utf-8")
        orig_stat = target.stat()
        clear_recording_summary_cache(root)

        reader_paused = threading.Event()
        save_done = threading.Event()
        orig_read = RecordingStore._read

        def _slow_read(self: RecordingStore, path: Path) -> Recording:
            rec = orig_read(self, path)
            reader_paused.set()
            assert save_done.wait(timeout=5.0)
            return rec

        cold_results: list[list[RecordingSummary]] = []

        def _cold_reader() -> None:
            with patch.object(RecordingStore, "_read", _slow_read):
                cold_results.append(RecordingStore(root).list_recording_summaries())

        reader_thread = threading.Thread(target=_cold_reader)
        reader_thread.start()
        assert reader_paused.wait(timeout=5.0)

        # Save equal-length v2 and force identical mtime_ns (simulating coarse ext4 timestamp tick).
        rec_v2 = _make_recording(question_id="q1", latency_ms=9999)
        RecordingStore(root).save(rec_v2)
        os.utime(target, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))
        assert target.stat().st_size == orig_stat.st_size
        save_done.set()
        reader_thread.join(timeout=5.0)
        assert not reader_thread.is_alive()
        assert cold_results and cold_results[0][0].latency_ms == 1111

        # Next read MUST see fresh v2 (9999), never stale v1 (1111).
        fresh = RecordingStore(root).list_recording_summaries()
        assert len(fresh) == 1 and fresh[0].latency_ms == 9999

    # (b) Parity with eval_outcome_from_dict: malformed input_tokens / output_tokens raise RecordingCodecError.
    for bad_key in ("input_tokens", "output_tokens"):
        with tempfile.TemporaryDirectory(prefix="rag_arena_bad_tok_") as tmp:
            root = Path(tmp)
            rec = _make_recording(question_id="q_bad_tok")
            doc = rec.to_json_dict()
            doc["evaluation"][bad_key] = "not_an_int"
            target = RecordingStore(root).path_for("level1_naive", "q_bad_tok", pair=_PAIR)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(doc), encoding="utf-8")

            raised_codec: RecordingCodecError | None = None
            try:
                leaderboard_from_recordings(RecordingStore(root))
            except RecordingCodecError as exc:
                raised_codec = exc
            assert raised_codec is not None, f"Expected RecordingCodecError for malformed {bad_key}"
