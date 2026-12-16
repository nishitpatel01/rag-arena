"""Phase 1 packaging regressions: pruned lockfiles, replay manifest, multi-stage Dockerfile, and CI dev deps."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = PROJECT_ROOT / "backend"


def _locked_packages(lock_path: Path) -> dict[str, str]:
    """Parse ``name==version`` entries from a pip lockfile, ignoring comment and blank lines."""
    assert lock_path.is_file(), f"Missing lockfile: {lock_path.relative_to(PROJECT_ROOT)}"
    packages: dict[str, str] = {}
    for raw in lock_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        assert "==" in line, f"Unpinned entry in {lock_path.name}: {line!r}"
        name, version = line.split("==", 1)
        packages[name.strip().lower()] = version.strip()
    return packages


def _assert_public_pypi_lockfile(lock_path: Path) -> None:
    text = lock_path.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines and lines[0].startswith("# Locked for the Cloud Run "), f"Missing header in {lock_path.name}"
    for bad in ("uplink" + ".goog", "air" + "lock", "artifact" + "-foundry"):
        assert bad not in text.lower(), f"Internal registry token {bad!r} leaked in {lock_path.name}"
    for line in lines:
        stripped = line.strip()
        assert not stripped.startswith(("--index-url", "-i ", "--extra-index-url")), (
            f"Pip index directive must not appear in {lock_path.name}: {stripped!r}"
        )


def _dockerfile_stages(text: str) -> list[tuple[str, str]]:
    """Split Dockerfile into ``(stage_name, stage_body)`` pairs in declaration order."""
    matches = list(re.finditer(r"^FROM\s+\S+\s+AS\s+([A-Za-z0-9_.-]+)\s*$", text, flags=re.MULTILINE))
    stages: list[tuple[str, str]] = []
    for idx, match in enumerate(matches):
        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        stages.append((match.group(1), text[start:end]))
    return stages


def test_requirements_lock_prunes_dead_and_pymupdf_ml_bloat_and_pins_http2() -> None:
    lock_path = BACKEND_DIR / "requirements.lock"
    _assert_public_pypi_lockfile(lock_path)
    pkgs = _locked_packages(lock_path)
    lines = lock_path.read_text(encoding="utf-8").splitlines()

    forbidden = (
        "onnxruntime",
        "numpy",
        "networkx",
        "pymupdf-layout",
        "pymupdf4llm",
        "pytest",
        "pytest-asyncio",
        "google-cloud-documentai",
        "google-cloud-discoveryengine",
    )
    for name in forbidden:
        assert name not in pkgs, f"{name} must be pruned from backend/requirements.lock"

    assert any(line.startswith("h2==") for line in lines), "h2== must be locked for HTTP/2 pooling"
    assert any(line.startswith("starlette==") for line in lines), "starlette== must be locked"
    assert any(line.startswith("rag-composer==") for line in lines), "rag-composer== must be locked"
    assert "google-adk==2.12.0" in lines, "google-adk==2.12.0 pin must be preserved"
    assert pkgs.get("pymupdf", "").startswith("1."), f"pymupdf must stay on 1.x, got {pkgs.get('pymupdf')!r}"


def test_requirements_txt_and_dev_txt_separate_runtime_from_test_deps() -> None:
    req_lines = [
        line.strip().lower()
        for line in (BACKEND_DIR / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    req_names = {re.split(r"[<>=!\[]", line, maxsplit=1)[0] for line in req_lines}
    for removed in (
        "fastapi",
        "pydantic",
        "python-multipart",
        "google-cloud-documentai",
        "google-cloud-discoveryengine",
        "pytest",
        "pytest-asyncio",
    ):
        assert removed not in req_names, f"{removed} must not be a direct dep in backend/requirements.txt"
    for required in (
        "starlette",
        "uvicorn",
        "rag-composer",
        "google-genai",
        "google-adk",
        "google-cloud-bigquery",
        "pymupdf",
        "httpx",
        "h2",
        "google-auth",
        "psycopg",
    ):
        assert required in req_names, f"{required} missing from backend/requirements.txt"
    assert any(line.startswith("pymupdf") and "<2" in line for line in req_lines), "pymupdf must be capped <2"

    dev_path = BACKEND_DIR / "requirements-dev.txt"
    assert dev_path.is_file(), "backend/requirements-dev.txt must exist"
    dev_text = dev_path.read_text(encoding="utf-8")
    assert "pytest>=" in dev_text and "pytest-asyncio>=" in dev_text


def test_requirements_replay_lock_is_minimal_and_excludes_live_sdks() -> None:
    replay_req = BACKEND_DIR / "requirements-replay.txt"
    replay_lock = BACKEND_DIR / "requirements-replay.lock"
    assert replay_req.is_file(), "backend/requirements-replay.txt must exist"
    _assert_public_pypi_lockfile(replay_lock)

    pkgs = _locked_packages(replay_lock)
    lines = replay_lock.read_text(encoding="utf-8").splitlines()

    assert any(line.startswith("starlette==") for line in lines)
    assert any(line.startswith("uvicorn==") for line in lines)
    assert any(line.startswith("rag-composer==") for line in lines)
    assert any(line.startswith("pymupdf==1.") for line in lines)
    # Replay app.main currently imports httpx (uploads/evaluation modules) and requests (app.core.auth) at module load.
    assert "httpx" in pkgs and "requests" in pkgs

    forbidden = (
        "google-adk",
        "google-genai",
        "google-cloud-bigquery",
        "psycopg",
        "psycopg-binary",
        "psycopg-pool",
        "grpcio",
        "onnxruntime",
        "numpy",
        "networkx",
        "pymupdf-layout",
        "fastapi",
        "pytest",
        "pytest-asyncio",
    )
    for name in forbidden:
        assert name not in pkgs, f"{name} must not appear in backend/requirements-replay.lock"


def test_pyproject_toml_matches_pruned_runtime_and_optional_groups() -> None:
    data = tomllib.loads((BACKEND_DIR / "pyproject.toml").read_text(encoding="utf-8"))
    deps: list[str] = data["project"]["dependencies"]
    dep_names = {re.split(r"[<>=!\[]", dep.lower(), maxsplit=1)[0] for dep in deps}

    for removed in (
        "fastapi",
        "pydantic",
        "python-multipart",
        "google-cloud-documentai",
        "google-cloud-discoveryengine",
        "pytest",
        "pytest-asyncio",
    ):
        assert removed not in dep_names, f"{removed} must not be in pyproject.toml dependencies"
    for required in ("starlette", "rag-composer", "h2", "google-adk", "pymupdf", "google-auth", "psycopg"):
        assert required in dep_names, f"{required} missing from pyproject.toml dependencies"
    assert "google-adk>=2.12.0,<3" in deps
    assert "pymupdf>=1.24.0,<2" in deps
    assert any(d.startswith("google-auth[requests]") for d in deps)
    assert any(d.startswith("psycopg[binary]") for d in deps)
    assert any(d.startswith("psycopg-pool") for d in deps)

    optional = data["project"]["optional-dependencies"]
    assert "dev" in optional and "replay" in optional
    assert any(d.startswith("pytest>=") for d in optional["dev"])
    assert any(d.startswith("pytest-asyncio>=") for d in optional["dev"])
    assert any(d.startswith("starlette") for d in optional["replay"])
    assert any(d.startswith("uvicorn") for d in optional["replay"])
    assert any(d.startswith("rag-composer") for d in optional["replay"])
    assert any(d.startswith("pymupdf") and "<2" in d for d in optional["replay"])


def test_dockerfile_defines_replay_and_live_stages_with_selective_compileall_and_non_root() -> None:
    text = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    stages = _dockerfile_stages(text)
    stage_names = [name for name, _ in stages]
    assert stage_names == ["spa", "runtime-replay", "runtime"], f"Unexpected stages: {stage_names}"

    stage_map = dict(stages)
    replay_stage = stage_map["runtime-replay"]
    runtime_stage = stage_map["runtime"]

    assert "pip install --no-cache-dir -r backend/requirements-replay.lock" in replay_stage
    assert "backend/requirements.lock" not in replay_stage
    assert "pip install --no-cache-dir -r backend/requirements.lock" in runtime_stage
    assert "google.adk.__version__" in runtime_stage

    for name, body in (("runtime-replay", replay_stage), ("runtime", runtime_stage)):
        assert "python -m compileall -q" in body, f"{name} must precompile selective bytecode"
        for target in (
            "backend/app",
            "/usr/local/lib/python3.12/site-packages/rag_composer",
            "/usr/local/lib/python3.12/site-packages/starlette",
            "/usr/local/lib/python3.12/site-packages/uvicorn",
            "/usr/local/lib/python3.12/site-packages/anyio",
        ):
            assert target in body, f"{name} compileall must target {target}"
        # Never precompile all site-packages (bloats image with compiled SDK bytecode).
        assert not re.search(r"/site-packages(?:\s|$|\\)", body), f"{name} must not compile entire site-packages"
        assert "USER 10001" in body, f"{name} must run as non-root USER 10001"
        assert body.index("compileall") < body.index("USER 10001"), f"{name} must compileall before dropping to USER 10001"
        assert "EXPOSE 8080" in body
        assert "app.main:app" in body


def test_release_docs_workflow_installs_dev_requirements() -> None:
    wf_text = (PROJECT_ROOT / ".github" / "workflows" / "release-docs.yml").read_text(encoding="utf-8")
    assert "-r backend/requirements.lock -r backend/requirements-dev.txt" in wf_text
    assert "backend/requirements-dev.txt" in wf_text
