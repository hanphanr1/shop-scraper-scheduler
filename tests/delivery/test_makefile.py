"""Static tests for Makefile delivery targets and commands (PLAN S9.3, SPEC §13)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MAKEFILE = REPO_ROOT / "Makefile"

REQUIRED_TARGETS = (
    "help",
    "install",
    "check",
    "lint",
    "format",
    "typecheck",
    "test",
    "e2e",
    "demo-offline",
    "up",
    "down",
    "demo",
    "test-integration",
    "screenshots",
)

_TARGET_LINE_RE = re.compile(r"^([a-zA-Z0-9_-]+):([^=].*)?$")


def _parse_makefile(path: Path) -> tuple[set[str], dict[str, tuple[str, list[str]]]]:
    """Return (phony_targets, {target: (header_rest, recipe_lines)})."""
    phony: set[str] = set()
    targets: dict[str, tuple[str, list[str]]] = {}
    current: str | None = None

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        if raw_line.startswith(".PHONY:"):
            phony.update(raw_line.split(":", 1)[1].split())
            current = None
            continue
        if raw_line.startswith("\t"):
            if current is not None:
                targets[current][1].append(raw_line.lstrip("\t"))
            continue
        match = _TARGET_LINE_RE.match(raw_line)
        if match is not None:
            name = match.group(1)
            rest = (match.group(2) or "").strip()
            targets[name] = (rest, [])
            current = name
        else:
            current = None

    return phony, targets


def test_makefile_declares_all_spec_targets_as_phony_and_documented() -> None:
    assert MAKEFILE.is_file()
    phony, targets = _parse_makefile(MAKEFILE)

    missing_targets = set(REQUIRED_TARGETS) - set(targets.keys())
    assert not missing_targets, f"Makefile missing targets: {sorted(missing_targets)}"

    missing_phony = set(REQUIRED_TARGETS) - phony
    assert not missing_phony, f"Makefile .PHONY missing targets: {sorted(missing_phony)}"

    for name in REQUIRED_TARGETS:
        header, _ = targets[name]
        assert "## " in header, f"Target {name!r} must include a '## ' help description"


def test_makefile_delivery_recipes_match_plan_contract() -> None:
    _, targets = _parse_makefile(MAKEFILE)

    demo_offline_recipe = "\n".join(targets["demo-offline"][1])
    assert "uv run shop-scraper demo-offline" in demo_offline_recipe

    up_recipe = "\n".join(targets["up"][1])
    assert "docker compose up" in up_recipe
    assert "--wait" in up_recipe

    down_recipe = "\n".join(targets["down"][1])
    assert "docker compose down" in down_recipe

    demo_header, demo_lines = targets["demo"]
    demo_prereqs = demo_header.split("##", 1)[0].split()
    demo_recipe = "\n".join(demo_lines)
    assert "up" in demo_prereqs
    assert "http://127.0.0.1:8610/healthz" in demo_recipe
    assert "http://127.0.0.1:8610" in demo_recipe
    assert "shop-scraper export" not in demo_recipe
    assert "docker compose exec -T app shop-scraper run-once" in demo_recipe
    assert "docker compose cp" in demo_recipe
    assert demo_recipe.index("docker compose exec -T app shop-scraper run-once") < (
        demo_recipe.index("docker compose cp")
    )
    assert "-ne 3" in demo_recipe or "-eq 3" in demo_recipe
    assert "exports" in demo_recipe

    integ_recipe = "\n".join(targets["test-integration"][1])
    assert "docker compose up" in integ_recipe
    assert "postgres" in integ_recipe
    assert "TEST_POSTGRES_URL=" in integ_recipe
    assert "127.0.0.1:5432" in integ_recipe
    assert "replace-with-" in integ_recipe
    assert "--extra postgres" in integ_recipe
    assert "uv run --frozen --extra postgres pytest -q -m integration" in integ_recipe

    screenshots_recipe = "\n".join(targets["screenshots"][1])
    assert "scripts/screenshots.py" in screenshots_recipe

    makefile_text = MAKEFILE.read_text(encoding="utf-8")
    assert "playwright install" not in makefile_text


def test_make_help_lists_all_required_targets() -> None:
    result = subprocess.run(
        ["make", "-s", "help"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    listed = {line.strip().split()[0] for line in result.stdout.splitlines() if line.strip()}
    missing = set(REQUIRED_TARGETS) - listed
    assert not missing, f"make help output missing targets: {sorted(missing)}"


def test_make_demo_dry_run_shell_syntax_is_valid() -> None:
    dry_run = subprocess.run(
        ["make", "-n", "demo"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "shop-scraper export" not in dry_run.stdout
    assert "docker compose exec -T app shop-scraper run-once" in dry_run.stdout
    syntax = subprocess.run(
        ["sh", "-n"],
        input=dry_run.stdout,
        capture_output=True,
        text=True,
    )
    assert syntax.returncode == 0, f"Invalid shell syntax in make demo:\n{syntax.stderr}"


def test_make_demo_run_once_retry_loop_behaviour() -> None:
    dry_run = subprocess.run(
        ["make", "-n", "demo"],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    # Extract the retry loop block between 'mkdir -p exports' and 'docker compose cp'.
    lines = dry_run.stdout.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("rc="))
    end = next(i for i, line in enumerate(lines) if "docker compose cp" in line)
    loop_script = "\n".join(lines[start:end])

    def run_loop(exit_codes: list[int]) -> subprocess.CompletedProcess[str]:
        codes_str = " ".join(str(code) for code in exit_codes)
        harness = (
            f'CODES="{codes_str}"\n'
            "CALLS=0\n"
            "sleep() { :; }\n"
            "docker() {\n"
            "  CALLS=$((CALLS + 1))\n"
            "  set -- $CODES\n"
            '  code="${1:-0}"\n'
            '  if [ $# -gt 1 ]; then shift; CODES="$*"; fi\n'
            '  return "$code"\n'
            "}\n"
            f"{loop_script}\n"
            'echo "CALLS=$CALLS"\n'
        )
        return subprocess.run(["sh", "-c", harness], capture_output=True, text=True)

    # Retries lock-busy (3) until run-once succeeds (0).
    res_ok = run_loop([3, 3, 0])
    assert res_ok.returncode == 0, res_ok.stderr
    assert "CALLS=3" in res_ok.stdout

    # Fails with exit 3 when lock stays busy across all attempts.
    res_busy = run_loop([3, 3, 3, 3, 3, 3])
    assert res_busy.returncode == 3
    assert "lock-busy" in res_busy.stderr

    # Fails fast on non-3 exit codes without retrying.
    res_partial = run_loop([4, 0])
    assert res_partial.returncode == 4
