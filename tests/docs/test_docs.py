"""Documentation verification tests for README, CONTRIBUTING, CHANGELOG, and docs/ (S10)."""

from __future__ import annotations

import argparse
import re
import struct
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from tests.conftest import DemoRunResult
from tests.test_wording import find_violations

from shop_scraper.cli import build_parser
from shop_scraper.config import Settings, ShopConfig
from shop_scraper.pipeline.demo import DEMO_BOT_TOKEN, render_summary

REPO_ROOT = Path(__file__).resolve().parents[2]
README_PATH = REPO_ROOT / "README.md"
CONTRIBUTING_PATH = REPO_ROOT / "CONTRIBUTING.md"
CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"
ARCH_DOC_PATH = REPO_ROOT / "docs" / "architecture.md"
DEMO_OUTPUT_PATH = REPO_ROOT / "docs" / "demo-output.txt"
SCREENSHOTS_DIR = REPO_ROOT / "docs" / "screenshots"
SCREENSHOTS_SCRIPT = REPO_ROOT / "scripts" / "screenshots.py"
MAKEFILE_PATH = REPO_ROOT / "Makefile"
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"

DOC_FILES: tuple[Path, ...] = (
    README_PATH,
    CONTRIBUTING_PATH,
    CHANGELOG_PATH,
    ARCH_DOC_PATH,
)

EXPECTED_SCREENSHOTS: tuple[str, ...] = (
    "runs.png",
    "run-detail.png",
    "products.png",
    "product-detail.png",
    "changes.png",
    "alerts.png",
    "demo-shop.png",
)
MAX_SCREENSHOT_BYTES = 300 * 1024
EXPECTED_SCREENSHOT_SIZE = (1280, 800)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

_HEADING_RE = re.compile(r"^#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_FENCED_BLOCK_RE = re.compile(r"```([a-zA-Z0-9_-]*)\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MAKE_CMD_RE = re.compile(r"\bmake\s+(?:-[a-zA-Z]+\s+)*([a-zA-Z0-9_-]+)\b")
_MAKE_TARGET_RE = re.compile(r"^([a-zA-Z0-9_-]+):([^=].*)?$")
_CLI_LINE_RE = re.compile(r"\bshop-scraper\s+([^\n;&|`]+)")
_MD_LINK_RE = re.compile(r"(!?)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")


def _strip_fenced_code_blocks(markdown: str) -> str:
    return _FENCED_BLOCK_RE.sub("", markdown)


def _strip_inline_code(markdown: str) -> str:
    return re.sub(r"`[^`]*`", "", markdown)


def _markdown_headings(markdown: str) -> list[str]:
    stripped = _strip_fenced_code_blocks(markdown)
    return [m.group(1).strip().lower() for m in _HEADING_RE.finditer(stripped)]


def _code_segments(markdown: str) -> list[str]:
    """Return fenced code block bodies (excluding mermaid) and inline code spans."""
    segments: list[str] = []
    for lang, body in _FENCED_BLOCK_RE.findall(markdown):
        if lang.lower() == "mermaid":
            continue
        segments.append(body)
    stripped = _FENCED_BLOCK_RE.sub("", markdown)
    segments.extend(_INLINE_CODE_RE.findall(stripped))
    return segments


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


def _live_cli_contract() -> tuple[dict[str, set[str]], set[str]]:
    """Inspect the live argparse CLI parser for subcommands, flags, and alerts subcommands."""
    parser = build_parser()
    subparsers_map: dict[str, argparse.ArgumentParser] = {}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers_map.update(action.choices)

    cmd_flags: dict[str, set[str]] = {}
    alerts_subcommands: set[str] = set()
    for name, subparser in subparsers_map.items():
        flags: set[str] = set()
        for act in subparser._actions:
            flags.update(opt for opt in act.option_strings if opt.startswith("-"))
            if name == "alerts" and isinstance(act, argparse._SubParsersAction):
                alerts_subcommands.update(act.choices.keys())
        cmd_flags[name] = flags
    return cmd_flags, alerts_subcommands


def _extract_make_targets(markdown: str) -> set[str]:
    targets: set[str] = set()
    for segment in _code_segments(markdown):
        for line in segment.splitlines():
            code_part = line.split("#", 1)[0]
            for match in _MAKE_CMD_RE.finditer(code_part):
                targets.add(match.group(1))
    return targets


def _extract_cli_invocations(markdown: str) -> list[list[str]]:
    invocations: list[list[str]] = []
    for segment in _code_segments(markdown):
        for line in segment.splitlines():
            code_part = line.split("#", 1)[0]
            for match in _CLI_LINE_RE.finditer(code_part):
                tokens = match.group(1).strip().split()
                if tokens:
                    invocations.append(tokens)
    return invocations


def _extract_readme_demo_output_block(readme_text: str) -> str:
    section_match = re.search(
        r"^##\s+Demo Output\s*$(.*?)(?=^##\s+|\Z)",
        readme_text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert section_match is not None, "README.md missing '## Demo Output' section"
    blocks = _FENCED_BLOCK_RE.findall(section_match.group(1))
    assert blocks, "README.md '## Demo Output' section must contain a fenced code block"
    return blocks[0][1]


def _read_png_dimensions(raw: bytes) -> tuple[int, int]:
    assert len(raw) >= 24 and raw.startswith(_PNG_MAGIC) and raw[12:16] == b"IHDR"
    width, height = struct.unpack(">II", raw[16:24])
    return int(width), int(height)


def test_readme_has_required_sections_and_no_placeholders() -> None:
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
    assert "PHASE-B:" not in text, "README.md still contains unreplaced PHASE-B placeholders"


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
        "make test-integration",
        "make screenshots",
        "uv run shop-scraper run-once --with-demo-shop",
        "uv run shop-scraper serve",
        (
            "*/30 * * * * cd /opt/shop-scraper-scheduler && mkdir -p logs "
            "&& uv run shop-scraper run-once >> logs/cron.log 2>&1"
        ),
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

    assert "javascript-heavy" in lower or "dynamic sites" in lower
    assert "demo shop" in lower
    assert "permission" in lower

    assert "at-least-once" in lower
    assert "fcntl" in lower
    assert "reset" in lower and "export" in lower
    assert "ids" in lower or "id" in lower
    assert "export_failed" in text


def test_readme_quickstart_mock_chat_sets_bot_token() -> None:
    readme_text = README_PATH.read_text(encoding="utf-8")
    section_match = re.search(
        r"^##\s+Quick Start\s*$(.*?)(?=^##\s+|\Z)",
        readme_text,
        flags=re.MULTILINE | re.DOTALL,
    )
    assert section_match is not None, "README.md missing '## Quick Start' section"
    quick_start = section_match.group(1)

    chat_lines = [
        line.strip()
        for _lang, body in _FENCED_BLOCK_RE.findall(quick_start)
        for line in body.splitlines()
        if "shop-scraper chat" in line.split("#", 1)[0]
    ]
    assert chat_lines, "README.md Quick Start must include a `shop-scraper chat` command"
    for line in chat_lines:
        assert re.search(r"\bSCRAPER_CHAT_BOT_TOKEN=\S+", line), (
            f"Quick Start mock-chat command must set SCRAPER_CHAT_BOT_TOKEN: {line!r}"
        )
    assert "same" in quick_start.lower() and "SCRAPER_CHAT_BOT_TOKEN" in quick_start


def test_cli_help_runs_cleanly_and_lists_all_subcommands() -> None:
    top_help = subprocess.run(
        [sys.executable, "-m", "shop_scraper", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert top_help.returncode == 0, top_help.stderr
    cmd_flags, alerts_subcommands = _live_cli_contract()
    for subcmd in cmd_flags:
        assert subcmd in top_help.stdout, f"CLI --help missing subcommand {subcmd!r}"

    alerts_help = subprocess.run(
        [sys.executable, "-m", "shop_scraper", "alerts", "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert alerts_help.returncode == 0, alerts_help.stderr
    for subcmd in alerts_subcommands:
        assert subcmd in alerts_help.stdout, f"CLI alerts --help missing {subcmd!r}"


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
def test_referenced_cli_commands_and_flags_exist_in_live_cli(doc_path: Path) -> None:
    assert doc_path.is_file(), f"Missing documentation file: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")
    cmd_flags, alerts_subcommands = _live_cli_contract()

    invocations = _extract_cli_invocations(text)
    if doc_path == README_PATH:
        seen_subcmds = {tokens[0] for tokens in invocations if not tokens[0].startswith("-")}
        missing_from_readme = sorted(set(cmd_flags) - seen_subcmds)
        assert not missing_from_readme, (
            f"README.md does not document CLI subcommands: {missing_from_readme}"
        )

    unknown: list[str] = []
    for tokens in invocations:
        subcmd = tokens[0]
        if subcmd.startswith("-"):
            continue
        if subcmd not in cmd_flags:
            unknown.append(subcmd)
            continue
        if (
            subcmd == "alerts"
            and len(tokens) > 1
            and not tokens[1].startswith("-")
            and tokens[1] not in alerts_subcommands
        ):
            unknown.append(f"alerts {tokens[1]}")
        for token in tokens[1:]:
            if token.startswith("-"):
                flag_name = token.split("=", 1)[0]
                if flag_name not in cmd_flags[subcmd]:
                    unknown.append(f"{subcmd} {flag_name}")

    assert not unknown, (
        f"{doc_path.name} references unknown CLI commands/flags: {sorted(set(unknown))}"
    )


def test_doc_command_extractors_catch_invalid_references() -> None:
    sample = "Run `make nonexistent-target` and `uv run shop-scraper bogus-cmd --bad-flag`.\n"
    assert _extract_make_targets(sample) == {"nonexistent-target"}
    assert _extract_cli_invocations(sample) == [["bogus-cmd", "--bad-flag"]]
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


def test_screenshots_exist_are_embedded_in_readme_and_meet_limits() -> None:
    assert SCREENSHOTS_SCRIPT.is_file(), "scripts/screenshots.py must exist"
    assert SCREENSHOTS_DIR.is_dir(), "docs/screenshots/ directory must exist"

    readme_text = _strip_fenced_code_blocks(README_PATH.read_text(encoding="utf-8"))
    embedded_images = [
        target.strip()
        for bang, target in _MD_LINK_RE.findall(readme_text)
        if bang == "!" and target.strip().startswith("docs/screenshots/")
    ]
    assert 1 <= len(embedded_images) <= 7, (
        f"README.md must embed between 1 and 7 screenshots; found {len(embedded_images)}"
    )

    embedded_names = [Path(path).name for path in embedded_images]
    assert set(embedded_names) == set(EXPECTED_SCREENSHOTS), (
        f"README.md screenshots {embedded_names} != expected {list(EXPECTED_SCREENSHOTS)}"
    )

    disk_pngs = sorted(p.name for p in SCREENSHOTS_DIR.glob("*.png"))
    assert len(disk_pngs) <= 7, f"Expected <= 7 PNGs in docs/screenshots/, found {disk_pngs}"
    assert set(disk_pngs) == set(EXPECTED_SCREENSHOTS), (
        f"docs/screenshots/ files {disk_pngs} != expected {list(EXPECTED_SCREENSHOTS)}"
    )

    for name in EXPECTED_SCREENSHOTS:
        png_path = SCREENSHOTS_DIR / name
        raw = png_path.read_bytes()
        assert 0 < len(raw) < MAX_SCREENSHOT_BYTES, (
            f"{name} size {len(raw)} bytes must be > 0 and < {MAX_SCREENSHOT_BYTES}"
        )
        dims = _read_png_dimensions(raw)
        assert dims == EXPECTED_SCREENSHOT_SIZE, (
            f"{name} dimensions {dims} != {EXPECTED_SCREENSHOT_SIZE}"
        )


def test_demo_output_file_matches_readme_embed_and_has_no_secrets() -> None:
    assert DEMO_OUTPUT_PATH.is_file(), "docs/demo-output.txt must exist"
    file_text = DEMO_OUTPUT_PATH.read_text(encoding="utf-8").strip()
    assert file_text, "docs/demo-output.txt must not be empty"
    assert DEMO_BOT_TOKEN not in file_text
    assert "Result: PASS (all 9 AC24 checks verified)" in file_text

    embedded = _extract_readme_demo_output_block(README_PATH.read_text(encoding="utf-8")).strip()
    assert embedded == file_text, "README.md demo output block differs from docs/demo-output.txt"


@pytest.mark.browser
def test_demo_output_matches_fresh_offline_demo_run(
    shared_demo_offline_run: DemoRunResult,
) -> None:
    assert DEMO_OUTPUT_PATH.is_file(), "docs/demo-output.txt must exist"
    fresh_text = render_summary(shared_demo_offline_run.summary)

    saved_text = DEMO_OUTPUT_PATH.read_text(encoding="utf-8").rstrip("\n")
    assert saved_text == fresh_text, (
        "docs/demo-output.txt is stale compared to a fresh run_demo_offline() render_summary()"
    )

    embedded = _extract_readme_demo_output_block(README_PATH.read_text(encoding="utf-8")).rstrip(
        "\n"
    )
    assert embedded == fresh_text, "README.md demo output block differs from fresh render_summary()"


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


@pytest.mark.parametrize(
    "text_path",
    (*DOC_FILES, DEMO_OUTPUT_PATH, SCREENSHOTS_SCRIPT),
    ids=lambda p: p.relative_to(REPO_ROOT).as_posix(),
)
def test_docs_and_scripts_comply_with_wording_policy(text_path: Path) -> None:
    assert text_path.is_file(), f"Missing file: {text_path}"
    text = text_path.read_text(encoding="utf-8")
    violations = find_violations(text, source=text_path.relative_to(REPO_ROOT).as_posix())
    assert not violations, "Wording violations found:\n" + "\n".join(violations)
