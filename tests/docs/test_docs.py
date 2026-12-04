"""Static documentation checks for README, CONTRIBUTING, CHANGELOG, and docs/ (S10 Phase A)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest
from tests.test_wording import find_violations

from shop_scraper.config import Settings, ShopConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
README_PATH = REPO_ROOT / "README.md"
CONTRIBUTING_PATH = REPO_ROOT / "CONTRIBUTING.md"
CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"
ARCH_DOC_PATH = REPO_ROOT / "docs" / "architecture.md"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"

DOC_FILES: tuple[Path, ...] = (
    README_PATH,
    CONTRIBUTING_PATH,
    CHANGELOG_PATH,
    ARCH_DOC_PATH,
)

# SPEC §11 CLI subcommand contract (live --help cross-check completes in Phase B after S7 lands).
SPEC_CLI_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "run-once",
        "serve",
        "shop",
        "chat",
        "export",
        "alerts",
        "init-db",
        "demo-offline",
    }
)
SPEC_ALERTS_SUBCOMMANDS: frozenset[str] = frozenset({"dispatch", "requeue-dead"})

_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_-]*)\n(.*?)```", re.DOTALL)
_MAKE_CMD_RE = re.compile(r"\bmake\s+(?:-[a-zA-Z]+\s+)*([a-zA-Z0-9_-]+)\b")
_MAKE_TARGET_RE = re.compile(r"^([a-zA-Z0-9_-]+):([^=].*)?$")
_CLI_CMD_RE = re.compile(r"\bshop-scraper\s+([a-zA-Z0-9_-]+)(?:\s+([a-zA-Z0-9_-]+))?")
_MD_LINK_RE = re.compile(r"(!?)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def _strip_fenced_code_blocks(markdown: str) -> str:
    return _FENCED_BLOCK_RE.sub("", markdown)


def _strip_inline_code(markdown: str) -> str:
    return re.sub(r"`[^`]*`", "", markdown)


def _markdown_headings(markdown: str) -> list[str]:
    stripped = _strip_fenced_code_blocks(markdown)
    return [m.group(1).strip().lower() for m in _HEADING_RE.finditer(stripped)]


def _makefile_targets() -> set[str]:
    targets: set[str] = set()
    for line in MAKEFILE_PATH.read_text(encoding="utf-8").splitlines():
        if line.startswith(("\t", ".PHONY:")):
            continue
        match = _MAKE_TARGET_RE.match(line)
        if match is not None:
            targets.add(match.group(1))
    return targets


def _expected_env_vars() -> set[str]:
    scraper_vars = {f"SCRAPER_{name.upper()}" for name in Settings.model_fields}
    shop_vars = {f"SHOP_{name.upper()}" for name in ShopConfig.model_fields}
    return scraper_vars | shop_vars


def test_readme_has_required_sections() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    headings = _markdown_headings(text)

    required_keywords = (
        "architecture",
        "quick start",
        "demo output",
        "screenshots",
        "configuration",
        "scheduling",
        "exports",
        "alerts",
        "security",
        "limitations",
        "responsible use",
    )
    missing = [kw for kw in required_keywords if not any(kw in heading for heading in headings)]
    assert not missing, f"README.md missing required sections: {missing}; found: {headings}"


def test_readme_has_mermaid_architecture_diagram() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    mermaid_blocks = [
        body.strip() for lang, body in _FENCED_BLOCK_RE.findall(text) if lang.lower() == "mermaid"
    ]
    assert mermaid_blocks, "README.md must include at least one fenced mermaid diagram"
    assert any(re.search(r"\b(?:flowchart|graph)\b", block) for block in mermaid_blocks), (
        "README.md mermaid block must define a flowchart/graph"
    )


def test_readme_configuration_table_covers_all_settings() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    missing = sorted(var for var in _expected_env_vars() if f"`{var}`" not in text)
    assert not missing, f"README.md configuration table missing env vars: {missing}"


def test_readme_includes_plan_commands_and_cron_example() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    required_snippets = (
        "uv sync --frozen",
        "make check",
        "make e2e",
        "make demo-offline",
        "uv run shop-scraper run-once --with-demo-shop",
        "uv run shop-scraper serve",
        "*/30 * * * * cd /opt/shop-scraper-scheduler && uv run shop-scraper run-once",
        ".github/workflows/scheduled-scrape.yml",
        "observations.csv",
        "changes.csv",
        "latest_prices.csv",
    )
    missing = [snippet for snippet in required_snippets if snippet not in text]
    assert not missing, f"README.md missing required command/reference snippets: {missing}"


def test_readme_states_key_limitations_and_responsible_use() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    lower = text.lower()

    # SPEC §12.1 pitch & responsible use
    assert "javascript-heavy" in lower or "dynamic sites" in lower
    assert "demo shop" in lower
    assert "permission" in lower

    # SPEC §15 + S6 append-only CSV database reset note + at-least-once alert window
    assert "at-least-once" in lower
    assert "fcntl" in lower
    assert "reset" in lower and "export" in lower
    assert "ids" in lower or "id" in lower


def test_readme_phase_b_placeholders_present() -> None:
    text = README_PATH.read_text(encoding="utf-8")
    assert "<!-- PHASE-B:DEMO-OUTPUT -->" in text
    assert "<!-- PHASE-B:SCREENSHOTS -->" in text


_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")


def _code_segments(markdown: str) -> list[str]:
    """Return fenced code block bodies and inline code spans from markdown."""
    segments: list[str] = []
    for lang, body in _FENCED_BLOCK_RE.findall(markdown):
        if lang.lower() == "mermaid":
            continue
        segments.append(body)
    stripped = _FENCED_BLOCK_RE.sub("", markdown)
    segments.extend(_INLINE_CODE_RE.findall(stripped))
    return segments


def _extract_make_targets(markdown: str) -> set[str]:
    targets: set[str] = set()
    for segment in _code_segments(markdown):
        for line in segment.splitlines():
            code_part = line.split("#", 1)[0]
            for match in _MAKE_CMD_RE.finditer(code_part):
                targets.add(match.group(1))
    return targets


def _extract_cli_invocations(markdown: str) -> list[tuple[str, str | None]]:
    found: list[tuple[str, str | None]] = []
    for segment in _code_segments(markdown):
        for line in segment.splitlines():
            code_part = line.split("#", 1)[0]
            for match in _CLI_CMD_RE.finditer(code_part):
                found.append((match.group(1), match.group(2)))
    return found


@pytest.mark.parametrize("doc_path", DOC_FILES, ids=lambda p: p.relative_to(REPO_ROOT).as_posix())
def test_referenced_make_targets_exist_in_makefile(doc_path: Path) -> None:
    assert doc_path.is_file(), f"Missing documentation file: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")
    known_targets = _makefile_targets()

    referenced = _extract_make_targets(text)
    if doc_path in {README_PATH, CONTRIBUTING_PATH}:
        assert referenced, f"{doc_path.name} should document at least one make target"
    unknown = sorted(referenced - known_targets)
    assert not unknown, f"{doc_path.name} references unknown Makefile targets: {unknown}"


@pytest.mark.parametrize("doc_path", DOC_FILES, ids=lambda p: p.relative_to(REPO_ROOT).as_posix())
def test_referenced_cli_subcommands_match_spec_contract(doc_path: Path) -> None:
    assert doc_path.is_file(), f"Missing documentation file: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")

    invocations = _extract_cli_invocations(text)
    if doc_path == README_PATH:
        seen_subcmds = {sub for sub, _ in invocations}
        missing_from_readme = sorted(SPEC_CLI_SUBCOMMANDS - seen_subcmds)
        assert not missing_from_readme, (
            f"README.md does not document CLI subcommands: {missing_from_readme}"
        )

    unknown: list[str] = []
    for subcmd, second in invocations:
        if subcmd.startswith("-"):
            continue
        if subcmd not in SPEC_CLI_SUBCOMMANDS:
            unknown.append(subcmd)
            continue
        if (
            subcmd == "alerts"
            and second
            and not second.startswith("-")
            and second not in SPEC_ALERTS_SUBCOMMANDS
        ):
            unknown.append(f"alerts {second}")
    assert not unknown, (
        f"{doc_path.name} references unknown CLI subcommands: {sorted(set(unknown))}"
    )


def test_doc_command_extractors_catch_invalid_references() -> None:
    sample = "Run `make nonexistent-target` and `uv run shop-scraper bogus-cmd`.\n"
    assert _extract_make_targets(sample) == {"nonexistent-target"}
    assert _extract_cli_invocations(sample) == [("bogus-cmd", None)]
    prose = "Never make live requests when writing tests.\n"
    assert _extract_make_targets(prose) == set()


@pytest.mark.parametrize("doc_path", DOC_FILES, ids=lambda p: p.relative_to(REPO_ROOT).as_posix())
def test_markdown_relative_links_and_images_exist(doc_path: Path) -> None:
    assert doc_path.is_file(), f"Missing documentation file: {doc_path}"
    text = _strip_inline_code(_strip_fenced_code_blocks(doc_path.read_text(encoding="utf-8")))

    missing: list[str] = []
    for _bang, raw_target in _MD_LINK_RE.findall(text):
        target = raw_target.strip()
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        rel = target.split("#", 1)[0].split("?", 1)[0]
        if not rel:
            continue
        resolved = (doc_path.parent / rel).resolve()
        if not resolved.exists():
            missing.append(target)

    assert not missing, f"{doc_path.name} has broken relative links/images: {missing}"


def test_contributing_covers_setup_gates_markers_and_wording_policy() -> None:
    assert CONTRIBUTING_PATH.is_file(), "CONTRIBUTING.md must exist"
    text = CONTRIBUTING_PATH.read_text(encoding="utf-8")
    lower = text.lower()

    required_snippets = (
        "uv sync --frozen",
        "playwright install --dry-run chromium",
        "make check",
        "make lint",
        "make typecheck",
        "make test",
        "make e2e",
        "make test-integration",
        "tests/test_wording.py",
        "scripts/check_commits.sh",
    )
    missing = [snippet for snippet in required_snippets if snippet not in text]
    assert not missing, f"CONTRIBUTING.md missing required snippets: {missing}"
    assert "browser" in lower and "integration" in lower


def test_changelog_documents_current_package_version() -> None:
    assert CHANGELOG_PATH.is_file(), "CHANGELOG.md must exist"
    pyproject = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    text = CHANGELOG_PATH.read_text(encoding="utf-8")

    assert f"## [{version}]" in text or f"## {version}" in text, (
        f"CHANGELOG.md must contain a heading for version {version}"
    )
    assert "### Added" in text


def test_architecture_doc_exists_with_diagram_and_key_topics() -> None:
    assert ARCH_DOC_PATH.is_file(), "docs/architecture.md must exist"
    text = ARCH_DOC_PATH.read_text(encoding="utf-8")
    lower = text.lower()

    mermaid_blocks = [
        body.strip() for lang, body in _FENCED_BLOCK_RE.findall(text) if lang.lower() == "mermaid"
    ]
    assert mermaid_blocks, "docs/architecture.md must contain a mermaid diagram"
    for topic in ("pagesource", "run lock", "sqlite", "postgres", "dashboard", "mock chat"):
        assert topic in lower, f"docs/architecture.md missing topic: {topic}"


@pytest.mark.parametrize("doc_path", DOC_FILES, ids=lambda p: p.relative_to(REPO_ROOT).as_posix())
def test_docs_comply_with_wording_policy(doc_path: Path) -> None:
    assert doc_path.is_file(), f"Missing documentation file: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")
    violations = find_violations(text, source=doc_path.relative_to(REPO_ROOT).as_posix())
    assert not violations, "Wording violations in docs:\n" + "\n".join(violations)
