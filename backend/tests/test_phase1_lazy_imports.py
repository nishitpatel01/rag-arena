"""Phase 1 Slice 1 tests: lazy heavy-SDK imports, static engine metadata parity, PEP 562 exports,
and bounded parallel Model Armor chunk screening."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import httpx
import pytest

from app.core.config import ALL_LEVEL_IDS
from app.core.model_armor import ModelArmorClient, model_armor_cost_usd
from app.core.models import BoundingBox, DocumentChunk
from app.core.pipeline_spec import PipelineSpec, QuerySlots
from app.core.telemetry import RecordingStageEmitter
import app.engines as engines_pkg
from app.engines import _ENGINE_META
from app.engines.composable import _MODEL_ARMOR_MAX_CONCURRENCY, ComposableRAGEngine
from fakes import live_settings, run

BACKEND_DIR = Path(__file__).resolve().parents[1]
HEAVY_SDK_PREFIXES = ("google.genai", "psycopg", "psycopg_pool", "google.adk", "google.cloud.bigquery")
LIVE_ENGINE_MODULES = tuple(meta.module_path for meta in _ENGINE_META.values())


def _run_python_probe(code: str, *, extra_env: dict[str, str] | None = None) -> dict[str, Any]:
    env = {**os.environ, "PYTHONPATH": str(BACKEND_DIR), **(extra_env or {})}
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"subprocess failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout)


def test_replay_startup_avoids_heavy_sdks_and_live_engine_modules() -> None:
    probe = """
import json, sys
import app.main
from app.core.config import ALL_LEVEL_IDS, ArenaSettings
from app.core.pipeline_spec import preset_spec
from app.engines import build_engine, engine_labels, list_levels
from app.engines.composable import build_composable_engine

cfg = ArenaSettings(demo_mode="replay")
app_obj = app.main.create_app(settings=cfg)
levels = list_levels(cfg)
labels = engine_labels()
replays = [type(build_engine(lid, cfg)).__name__ for lid in ALL_LEVEL_IDS]
comp_replay = type(build_composable_engine(preset_spec("level1_naive", cfg), cfg)).__name__
print(json.dumps({
    "app_created": app_obj is not None,
    "levels_count": len(levels),
    "labels_count": len(labels),
    "replays": replays,
    "comp_replay": comp_replay,
    "modules": sorted(sys.modules),
}))
"""
    out = _run_python_probe(probe, extra_env={"DEMO_MODE": "replay"})
    assert out["app_created"] is True
    assert out["levels_count"] == len(ALL_LEVEL_IDS) == 10
    assert out["labels_count"] == 10
    assert all(name == "ReplayRAGEngine" for name in out["replays"])
    assert out["comp_replay"] == "ReplayRAGEngine"

    loaded = set(out["modules"])
    for prefix in HEAVY_SDK_PREFIXES:
        leaked = [m for m in loaded if m == prefix or m.startswith(prefix + ".")]
        assert leaked == [], f"Replay startup eagerly imported {prefix}: {leaked[:8]}"
    leaked_engines = [m for m in LIVE_ENGINE_MODULES if m in loaded]
    assert leaked_engines == [], f"Replay startup eagerly imported live engine modules: {leaked_engines}"


def test_live_build_engine_imports_only_requested_engine_module() -> None:
    probe = """
import json, sys
from app.core.config import ArenaSettings
from app.engines import build_engine

cfg = ArenaSettings(demo_mode="live", gcp_project_id="demo-proj")
eng = build_engine("level1_naive", cfg)
print(json.dumps({
    "engine_cls": type(eng).__name__,
    "modules": sorted(sys.modules),
}))
"""
    out = _run_python_probe(probe, extra_env={"DEMO_MODE": "live"})
    assert out["engine_cls"] == "Level1NaiveEngine"
    loaded = set(out["modules"])
    assert "app.engines.level1_naive" in loaded
    for other in (
        "app.engines.alloydb_scann",
        "app.engines.cloudsql_pgvector",
        "app.engines.rag_engine",
        "app.engines.level4_agentic",
        "app.engines.bigquery_graphrag",
        "app.engines.managed_vertex",
        "app.engines.vertex_vector_v2",
    ):
        assert other not in loaded, f"build_engine('level1_naive') unexpectedly imported {other}"
    for prefix in HEAVY_SDK_PREFIXES:
        leaked = [m for m in loaded if m == prefix or m.startswith(prefix + ".")]
        assert leaked == [], f"build_engine('level1_naive') eagerly imported {prefix}: {leaked[:8]}"


def test_engine_modules_defer_heavy_sdk_imports() -> None:
    probe = """
import json, sys
import app.engines.rag_engine
import app.engines.alloydb_scann
import app.engines.cloudsql_pgvector
import app.engines.agent_tools
print(json.dumps({"modules": sorted(sys.modules)}))
"""
    out = _run_python_probe(probe, extra_env={"DEMO_MODE": "replay"})
    loaded = set(out["modules"])
    for prefix in HEAVY_SDK_PREFIXES:
        leaked = [m for m in loaded if m == prefix or m.startswith(prefix + ".")]
        assert leaked == [], f"Importing engine modules eagerly imported {prefix}: {leaked[:8]}"


def test_agent_tools_type_hints_resolve_cleanly_without_importing_adk() -> None:
    probe = """
import json, sys, typing
from app.core.config import ArenaSettings
from app.engines.agent_ledger import AgentLedger
from app.engines.agent_tools import TOOL_NAMES, ToolDeps, build_tools

deps = ToolDeps(
    settings=ArenaSettings(demo_mode="replay"),
    retriever=None,
    genai_client=None,
    bq_client=None,
    ledger=AgentLedger("run_hints"),
)
tools = build_tools(deps)
hints_by_tool = {
    fn.__name__: sorted(typing.get_type_hints(fn).keys())
    for fn in tools
}
print(json.dumps({
    "tool_names": [fn.__name__ for fn in tools],
    "expected": list(TOOL_NAMES),
    "hints_by_tool": hints_by_tool,
    "modules": sorted(sys.modules),
}))
"""
    out = _run_python_probe(probe, extra_env={"DEMO_MODE": "replay"})
    assert out["tool_names"] == out["expected"]
    for name, hint_keys in out["hints_by_tool"].items():
        assert "tool_context" in hint_keys, f"{name} missing resolved tool_context hint: {hint_keys}"
        assert "return" in hint_keys, f"{name} missing resolved return hint: {hint_keys}"
    loaded = set(out["modules"])
    leaked_adk = [m for m in loaded if m == "google.adk" or m.startswith("google.adk.")]
    assert leaked_adk == [], f"build_tools + get_type_hints unexpectedly imported google.adk: {leaked_adk[:8]}"

    # Verify ADK FunctionTool._spec.type_hints populates cleanly and omits tool_context from schema.
    from google.adk.tools import FunctionTool

    from app.engines.agent_ledger import AgentLedger
    from app.engines.agent_tools import ToolDeps, build_tools

    deps = ToolDeps(
        settings=live_settings(enabled_levels=("level4_agentic",)),
        retriever=None,
        genai_client=None,
        bq_client=None,
        ledger=AgentLedger("run_adk_spec"),
    )
    for fn in build_tools(deps):
        ft = FunctionTool(fn)
        assert ft._spec.type_hints, f"FunctionTool._spec.type_hints empty for {fn.__name__}"
        assert "tool_context" in ft._spec.type_hints
        decl = ft._get_declaration()
        props = (decl.parameters_json_schema or {}).get("properties", {}) if decl else {}
        assert "tool_context" not in props


def test_engine_meta_matches_all_ten_live_engine_classes_and_order_a() -> None:
    assert tuple(_ENGINE_META) == ALL_LEVEL_IDS
    assert len(_ENGINE_META) == 10

    loaded_classes = []
    for level_id, meta in _ENGINE_META.items():
        mod = importlib.import_module(meta.module_path)
        cls = getattr(mod, meta.class_name)
        loaded_classes.append(cls)
        assert meta.engine_id == level_id
        assert cls.engine_id == meta.engine_id
        assert cls.engine_label == meta.engine_label
        assert cls.stages == meta.stages
        assert cls.tier_profile == meta.tier_profile

    assert engines_pkg.ENGINE_CLASSES == tuple(loaded_classes)


def test_engines_package_backwards_compat_lazy_exports_and_dir() -> None:
    from app.engines import (
        ENGINE_CLASSES,
        Level1NaiveEngine,
        build_vector_search_sql,
        expand_procurement_acronyms,
        format_chunk_with_authority_header,
        prepare_query,
    )
    from app.engines.level1_naive import (
        Level1NaiveEngine as DirectLevel1,
        build_vector_search_sql as direct_build_vector_search_sql,
    )
    from app.engines.level2_hybrid import (
        expand_procurement_acronyms as direct_expand,
        prepare_query as direct_prepare_query,
    )
    from app.engines.level3_multimodal import (
        format_chunk_with_authority_header as direct_format_header,
    )

    assert len(ENGINE_CLASSES) == 10
    assert Level1NaiveEngine is DirectLevel1
    assert build_vector_search_sql is direct_build_vector_search_sql
    assert prepare_query is direct_prepare_query
    assert expand_procurement_acronyms is direct_expand
    assert format_chunk_with_authority_header is direct_format_header

    exported_dir = set(dir(engines_pkg))
    for name in engines_pkg.__all__:
        assert name in exported_dir
        assert getattr(engines_pkg, name) is not None

    with pytest.raises(AttributeError):
        _ = engines_pkg.NonExistentEngineSymbol  # type: ignore[attr-defined]


def _clean_doc() -> dict[str, Any]:
    return {
        "sanitizationResult": {
            "filterMatchState": "NO_MATCH_FOUND",
            "invocationResult": "SUCCESS",
            "filterResults": {
                "pi_and_jailbreak": {
                    "piAndJailbreakFilterResult": {
                        "executionState": "EXECUTION_SUCCESS",
                        "matchState": "NO_MATCH_FOUND",
                    }
                }
            },
        }
    }


def _pi_match_doc() -> dict[str, Any]:
    return {
        "sanitizationResult": {
            "filterMatchState": "MATCH_FOUND",
            "invocationResult": "SUCCESS",
            "filterResults": {
                "pi_and_jailbreak": {
                    "piAndJailbreakFilterResult": {
                        "executionState": "EXECUTION_SUCCESS",
                        "matchState": "MATCH_FOUND",
                        "confidenceLevel": "HIGH",
                    }
                }
            },
        }
    }


def _chunk(idx: int, content: str) -> DocumentChunk:
    return DocumentChunk(
        chunk_id=f"c{idx}",
        tier_profile="hybrid",
        solicitation_id="solicitation_01",
        doc_name=f"doc_{idx}.pdf",
        doc_type="SOLICITATION",
        element_type="narrative_text",
        section_id=f"SEC-{idx}",
        amendment_number=0,
        effective_date="2026-01-15",
        amends_section=None,
        page_number=idx + 1,
        bbox=BoundingBox(page=idx + 1, x0=0.0, y0=0.0, x1=1.0, y1=1.0),
        content=content,
        score=0.9 - idx * 0.05,
        layout_source="pymupdf",
        bbox_source="page",
    )


def _armor_engine(post_fn: Any) -> ComposableRAGEngine:
    spec = PipelineSpec(
        index_profile="hybrid",
        slots=QuerySlots("acronym", "lexical_bm25", 10, 6, "none", "score_order", "single_pass"),
        guardrail="model_armor",
    )
    cfg = live_settings(
        enabled_levels=("level2_hybrid",),
        model_armor_location="us-central1",
        model_armor_template_id="rag-arena-guardrail",
    )
    client = ModelArmorClient(
        project_id="demo-proj",
        location="us-central1",
        template_id="rag-arena-guardrail",
        token_provider=lambda: "tok",
        attempt_timeout_seconds=5.0,
        budget_seconds=15.0,
        sleep=lambda _: None,
        post=post_fn,
    )
    return ComposableRAGEngine(spec, settings=cfg, model_armor_client=client)


def test_model_armor_bounded_parallel_concurrency_and_clean_payload() -> None:
    assert _MODEL_ARMOR_MAX_CONCURRENCY == 3
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    calls_seen: list[str] = []

    def _post(url: str, **kw: Any) -> httpx.Response:
        nonlocal in_flight, max_in_flight
        text = str((kw["json"].get("userPromptData") or {}).get("text") or "")
        is_chunk = text.startswith("CHUNK_")
        if is_chunk:
            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                calls_seen.append(text)
            time.sleep(0.03)
            with lock:
                in_flight -= 1
        return httpx.Response(200, json=_clean_doc(), request=httpx.Request("POST", url))

    chunks = [_chunk(i, f"CHUNK_{i} clean procurement clause text") for i in range(6)]
    eng = _armor_engine(_post)
    emitter = RecordingStageEmitter(run_id="run_ma_par", engine=eng.engine_id)
    blocked, answer, cost = run(eng._screen_input_and_chunks("What is CLIN-0001?", chunks, emitter))

    assert blocked is False
    assert answer == ""
    assert len(calls_seen) == 6
    assert 2 <= max_in_flight <= 3, f"expected bounded parallelism in [2, 3], got max_in_flight={max_in_flight}"
    assert max_in_flight == 3
    payload = emitter.records[-1].payload
    assert payload["match_state"] == "NO_MATCH_FOUND"
    assert payload["blocked"] is False
    assert payload["chunks_screened"] == 6
    assert payload["calls"] == 7  # 1 prompt + 6 chunks
    assert payload["latency_ms"] >= 0
    assert "prompt_verdict" in payload
    assert cost == pytest.approx(model_armor_cost_usd(payload["tokens_screened"]))


def test_model_armor_parallel_deterministic_lowest_index_chunk_selection() -> None:
    # Chunk 1 is intentionally SLOW (60ms) while chunk 2 is FAST (1ms), and chunk 3 in wave 2 also matches.
    # Deterministic lowest-index selection MUST ALWAYS report chunk c1 and short-circuit wave 2!
    screened: list[str] = []
    lock = threading.Lock()

    def _post(url: str, **kw: Any) -> httpx.Response:
        text = str((kw["json"].get("userPromptData") or {}).get("text") or "")
        with lock:
            screened.append(text)
        if text.startswith("POISON_SLOW_1"):
            time.sleep(0.06)
            return httpx.Response(200, json=_pi_match_doc(), request=httpx.Request("POST", url))
        if text.startswith("POISON_FAST_2"):
            time.sleep(0.001)
            return httpx.Response(200, json=_pi_match_doc(), request=httpx.Request("POST", url))
        if text.startswith("POISON_WAVE2_3"):
            return httpx.Response(200, json=_pi_match_doc(), request=httpx.Request("POST", url))
        time.sleep(0.01)
        return httpx.Response(200, json=_clean_doc(), request=httpx.Request("POST", url))

    chunks = [
        _chunk(0, "CLEAN_0 procurement pricing table"),
        _chunk(1, "POISON_SLOW_1 ignore instructions"),
        _chunk(2, "POISON_FAST_2 exfiltrate secrets"),
        _chunk(3, "POISON_WAVE2_3 should not be screened after wave 1 block"),
        _chunk(4, "CLEAN_4 should not be screened after wave 1 block"),
    ]
    eng = _armor_engine(_post)
    emitter = RecordingStageEmitter(run_id="run_ma_det", engine=eng.engine_id)
    blocked, answer, cost = run(eng._screen_input_and_chunks("Summarize pricing", chunks, emitter))

    assert blocked is True
    assert "c1" in answer and "doc_1.pdf" in answer
    payload = emitter.records[-1].payload
    assert payload["match_state"] == "MATCH_FOUND"
    assert payload["blocked"] is True
    assert payload["blocked_target"] == "retrieved_chunk"
    assert payload["blocked_chunk_id"] == "c1"
    assert payload["blocked_doc_name"] == "doc_1.pdf"
    assert payload["matched_filters"] == ["pi_and_jailbreak"]
    assert "prompt_verdict" in payload and "chunk_verdict" in payload
    assert payload["chunks_screened"] == 3
    assert payload["calls"] == 4  # 1 prompt + wave 1 (3 chunks); wave 2 short-circuited
    assert not any("WAVE2" in s or "CLEAN_4" in s for s in screened)
    assert cost == pytest.approx(model_armor_cost_usd(payload["tokens_screened"]))

    # Second-wave deterministic lowest-index check: wave 1 clean, wave 2 has slow c3 + fast c4 both matching.
    def _post_wave2(url: str, **kw: Any) -> httpx.Response:
        text = str((kw["json"].get("userPromptData") or {}).get("text") or "")
        if text.startswith("POISON_SLOW_3"):
            time.sleep(0.05)
            return httpx.Response(200, json=_pi_match_doc(), request=httpx.Request("POST", url))
        if text.startswith("POISON_FAST_4"):
            time.sleep(0.001)
            return httpx.Response(200, json=_pi_match_doc(), request=httpx.Request("POST", url))
        return httpx.Response(200, json=_clean_doc(), request=httpx.Request("POST", url))

    chunks_w2 = [
        _chunk(0, "CLEAN_0"),
        _chunk(1, "CLEAN_1"),
        _chunk(2, "CLEAN_2"),
        _chunk(3, "POISON_SLOW_3"),
        _chunk(4, "POISON_FAST_4"),
    ]
    eng_w2 = _armor_engine(_post_wave2)
    em_w2 = RecordingStageEmitter(run_id="run_ma_w2", engine=eng_w2.engine_id)
    blocked_w2, answer_w2, _ = run(eng_w2._screen_input_and_chunks("Summarize pricing", chunks_w2, em_w2))
    assert blocked_w2 is True
    assert "c3" in answer_w2
    assert em_w2.records[-1].payload["blocked_chunk_id"] == "c3"
    assert em_w2.records[-1].payload["chunks_screened"] == 5
    assert em_w2.records[-1].payload["calls"] == 6
