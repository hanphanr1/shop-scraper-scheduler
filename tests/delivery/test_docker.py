"""Static tests for Dockerfile and .dockerignore hardening and pinning (AC34)."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = REPO_ROOT / "Dockerfile"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"

EXPECTED_BASE_IMAGE = "mcr.microsoft.com/playwright/python:v1.65.3-noble"
EXPECTED_UV_IMAGE = "ghcr.io/astral-sh/uv:0.13.12"

_FROM_RE = re.compile(r"^FROM\s+(?:--platform=\S+\s+)?(?P<image>\S+)", re.IGNORECASE)
_COPY_FROM_RE = re.compile(r"--from=(?P<source>\S+)", re.IGNORECASE)


def _logical_instructions(path: Path) -> list[tuple[str, str]]:
    """Parse a Dockerfile into (INSTRUCTION, argument) tuples with line continuations joined."""
    instructions: list[tuple[str, str]] = []
    buffer = ""
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1].rstrip() + " "
            continue
        full_line = (buffer + stripped).strip()
        buffer = ""
        parts = full_line.split(None, 1)
        keyword = parts[0].upper()
        arg = parts[1] if len(parts) > 1 else ""
        instructions.append((keyword, arg))
    if buffer.strip():
        parts = buffer.strip().split(None, 1)
        instructions.append((parts[0].upper(), parts[1] if len(parts) > 1 else ""))
    return instructions


def _assert_pinned_image(image_ref: str) -> None:
    assert ":latest" not in image_ref.lower(), f"Image must not use :latest: {image_ref!r}"
    assert ":" in image_ref or "@sha256:" in image_ref, (
        f"Image must be pinned by tag or digest: {image_ref!r}"
    )


def test_dockerfile_base_image_uv_pin_and_sync_command() -> None:
    assert DOCKERFILE.is_file(), "Dockerfile is missing"
    instructions = _logical_instructions(DOCKERFILE)

    from_images: list[str] = []
    stage_names: set[str] = set()
    for keyword, arg in instructions:
        if keyword == "FROM":
            match = _FROM_RE.match(f"FROM {arg}")
            assert match is not None
            image = match.group("image")
            from_images.append(image)
            _assert_pinned_image(image)
            as_match = re.search(r"\bAS\s+(\S+)", arg, re.IGNORECASE)
            if as_match:
                stage_names.add(as_match.group(1))

    assert from_images, "Dockerfile must declare at least one FROM instruction"
    assert from_images[-1] == EXPECTED_BASE_IMAGE

    copy_from_images: list[str] = []
    for keyword, arg in instructions:
        if keyword == "COPY":
            for match in _COPY_FROM_RE.finditer(arg):
                source = match.group("source")
                if source not in stage_names and not source.isdigit():
                    copy_from_images.append(source)
                    _assert_pinned_image(source)

    assert EXPECTED_UV_IMAGE in copy_from_images, (
        f"Dockerfile must copy uv from pinned {EXPECTED_UV_IMAGE}"
    )

    run_args = [arg for keyword, arg in instructions if keyword == "RUN"]
    assert any("uv sync --frozen --no-dev --extra postgres" in arg for arg in run_args), (
        "Dockerfile must install locked runtime dependencies with postgres extra"
    )


def test_dockerfile_non_root_user_container_bind_and_healthcheck() -> None:
    assert DOCKERFILE.is_file(), "Dockerfile is missing"
    instructions = _logical_instructions(DOCKERFILE)

    users = [arg.strip() for keyword, arg in instructions if keyword == "USER"]
    assert users, "Dockerfile must set a non-root USER"
    final_user = users[-1].split(":", 1)[0].strip().lower()
    assert final_user not in {"", "root", "0"}, (
        f"Final container USER must be non-root, got {users[-1]!r}"
    )

    env_text = "\n".join(arg for keyword, arg in instructions if keyword == "ENV")
    assert re.search(r"\bSCRAPER_ALLOW_CONTAINER_BIND\s*=\s*1\b", env_text), (
        "Dockerfile must set SCRAPER_ALLOW_CONTAINER_BIND=1"
    )

    healthchecks = [arg for keyword, arg in instructions if keyword == "HEALTHCHECK"]
    assert healthchecks, "Dockerfile must define a HEALTHCHECK"
    assert any("/healthz" in hc and "127.0.0.1" in hc for hc in healthchecks)

    cmds = [arg for keyword, arg in instructions if keyword in {"CMD", "ENTRYPOINT"}]
    assert cmds, "Dockerfile must define CMD or ENTRYPOINT"
    assert any(arg.startswith("[") and "shop-scraper" in arg for arg in cmds), (
        "Dockerfile CMD/ENTRYPOINT must use exec form invoking shop-scraper"
    )


def test_dockerfile_does_not_copy_env_or_secrets() -> None:
    assert DOCKERFILE.is_file(), "Dockerfile is missing"
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert ".env" not in text
    assert ":latest" not in text.lower()


def test_dockerfile_limits_runtime_ownership_and_disables_python_downloads() -> None:
    assert DOCKERFILE.is_file(), "Dockerfile is missing"
    instructions = _logical_instructions(DOCKERFILE)

    env_text = "\n".join(arg for keyword, arg in instructions if keyword == "ENV")
    assert re.search(r"\bUV_PYTHON_DOWNLOADS\s*=\s*never\b", env_text), (
        "Dockerfile must set UV_PYTHON_DOWNLOADS=never so uv uses the image system Python"
    )

    copy_args = [arg for keyword, arg in instructions if keyword == "COPY"]
    for arg in copy_args:
        assert "--chown=" not in arg.lower(), (
            f"Installed code should stay root-owned, not chowned in COPY: {arg!r}"
        )

    run_args = [arg for keyword, arg in instructions if keyword == "RUN"]
    chown_segments: list[str] = []
    for arg in run_args:
        for segment in re.split(r"&&|;|\n", arg):
            stripped = segment.strip()
            if re.search(r"\bchown\b", stripped):
                chown_segments.append(stripped)

    assert chown_segments, "Dockerfile must chown writable runtime directories to pwuser"
    for segment in chown_segments:
        tokens = segment.split()
        chown_idx = tokens.index("chown")
        positional = [t for t in tokens[chown_idx + 1 :] if not t.startswith("-")]
        assert len(positional) >= 2, f"Unexpected chown invocation: {segment!r}"
        owner, paths = positional[0], positional[1:]
        assert owner == "pwuser:pwuser", f"Expected pwuser:pwuser ownership, got {owner!r}"
        assert set(paths) == {"/app/data", "/app/exports"}, (
            f"Dockerfile must chown only /app/data and /app/exports, got {paths!r} in {segment!r}"
        )


def test_dockerignore_excludes_local_state_secrets_and_dev_artifacts() -> None:
    assert DOCKERIGNORE.is_file(), ".dockerignore is missing"
    entries = {
        line.strip().rstrip("/")
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }

    required = {
        ".git",
        ".venv",
        ".env",
        ".env.*",
        "data",
        "exports",
        "tests",
        "secrets",
        "*.db",
        "*.sqlite*",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
    missing = required - entries
    assert not missing, f".dockerignore is missing required exclusions: {sorted(missing)}"
