"""Static tests for GitHub Actions CI and scheduled-scrape workflows (AC34)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOWS_DIR / "ci.yml"
SCHEDULED_WORKFLOW = WORKFLOWS_DIR / "scheduled-scrape.yml"

SHA_PIN_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
REAL_SECRET_RE = re.compile(r"(?:\d{8,}:[A-Za-z0-9_-]{25,}|ghp_|github_pat_|sk-|xox[baprs]-)")


def _load_workflow(path: Path) -> dict[str, Any]:
    assert path.is_file(), f"Workflow file is missing: {path.name}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _workflow_triggers(data: dict[str, Any]) -> dict[str, Any]:
    # PyYAML 1.1 parses bare 'on:' as boolean True.
    raw = data.get("on", data.get(True))
    assert isinstance(raw, dict), "Workflow triggers must be a mapping"
    return raw


def _all_steps(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    steps: list[tuple[str, dict[str, Any]]] = []
    for job_name, job in data["jobs"].items():
        for step in job.get("steps", []):
            steps.append((job_name, step))
    return steps


def test_all_workflows_pin_actions_permissions_and_images() -> None:
    workflow_files = sorted(WORKFLOWS_DIR.glob("*.yml"))
    assert {p.name for p in workflow_files} >= {"ci.yml", "scheduled-scrape.yml"}

    for wf_path in workflow_files:
        raw_text = wf_path.read_text(encoding="utf-8")
        assert not REAL_SECRET_RE.search(raw_text), f"{wf_path.name} contains secret-like token"
        assert "SCRAPER_TARGET_URL" not in raw_text, (
            f"{wf_path.name} must not define SCRAPER_TARGET_URL"
        )
        assert "SCRAPER_ALLOWED_TARGET_HOSTS" not in raw_text, (
            f"{wf_path.name} must not define SCRAPER_ALLOWED_TARGET_HOSTS"
        )

        data = _load_workflow(wf_path)
        assert data.get("permissions") == {"contents": "read"}, (
            f"{wf_path.name} must set top-level permissions: contents: read"
        )

        for job_name, job in data["jobs"].items():
            assert "permissions" not in job or job["permissions"] == {"contents": "read"}, (
                f"{wf_path.name}:{job_name} must not widen permissions"
            )
            for svc_name, svc in (job.get("services") or {}).items():
                image = str(svc["image"])
                assert ":latest" not in image.lower(), (
                    f"{wf_path.name}:{job_name}.{svc_name} uses :latest"
                )
                assert ":" in image or "@sha256:" in image

        uses_count = 0
        checkout_count = 0
        for job_name, step in _all_steps(data):
            uses = step.get("uses")
            if uses is None:
                continue
            uses_count += 1
            assert SHA_PIN_RE.match(str(uses)), (
                f"{wf_path.name}:{job_name} action not pinned to 40-hex SHA: {uses!r}"
            )
            if str(uses).startswith("actions/checkout@"):
                checkout_count += 1
                step_with = step.get("with") or {}
                assert step_with.get("persist-credentials") is False, (
                    f"{wf_path.name}:{job_name} checkout must set persist-credentials: false"
                )
            if str(uses).startswith("astral-sh/setup-uv@"):
                assert step["with"]["version"] == "0.13.12"
        assert uses_count >= 2
        assert checkout_count >= 1


def test_ci_workflow_defines_check_browser_integration_and_compose_jobs() -> None:
    data = _load_workflow(CI_WORKFLOW)
    jobs: dict[str, dict[str, Any]] = data["jobs"]
    assert {"check", "browser", "integration", "compose"}.issubset(set(jobs.keys()))

    # check, browser, and integration jobs all test Python 3.11 and 3.12;
    # compose stays on the container image Python.
    for matrix_job_name in ("check", "browser", "integration"):
        matrix_job = jobs[matrix_job_name]
        strategy = matrix_job.get("strategy")
        assert isinstance(strategy, dict), f"{matrix_job_name} must define a strategy matrix"
        assert strategy.get("fail-fast") is False, f"{matrix_job_name} should set fail-fast: false"
        versions = strategy["matrix"]["python-version"]
        assert set(versions) == {"3.11", "3.12"}, (
            f"{matrix_job_name} must test Python 3.11 and 3.12, got {versions!r}"
        )
        uv_steps = [
            s
            for s in matrix_job["steps"]
            if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")
        ]
        assert len(uv_steps) == 1
        assert uv_steps[0]["with"]["python-version"] == "${{ matrix.python-version }}"

    assert "strategy" not in jobs["compose"], "compose job should stay on the image Python"

    # check job: runs uv sync --frozen and make check
    check_runs = "\n".join(str(s.get("run", "")) for s in jobs["check"]["steps"])
    assert "uv sync --frozen" in check_runs
    assert "make check" in check_runs

    # browser job: pinned Chromium, make e2e, make demo-offline twice
    browser_runs = "\n".join(str(s.get("run", "")) for s in jobs["browser"]["steps"])
    assert "uv run playwright install --with-deps chromium" in browser_runs
    assert "make e2e" in browser_runs
    assert browser_runs.count("make demo-offline") >= 2

    # integration job: Postgres 17.12-alpine service container + -m integration
    integ_job = jobs["integration"]
    pg_service = integ_job["services"]["postgres"]
    assert pg_service["image"] == "postgres:17.12-alpine"
    assert "pg_isready" in str(pg_service.get("options", ""))
    pg_password = str(pg_service["env"]["POSTGRES_PASSWORD"])
    assert pg_password.startswith("replace-with-")

    integ_runs = "\n".join(str(s.get("run", "")) for s in integ_job["steps"])
    assert "uv sync --frozen --extra postgres" in integ_runs
    assert "uv run --frozen --extra postgres pytest -q -m integration" in integ_runs

    step_envs = [step.get("env", {}) for step in integ_job["steps"]]
    pg_urls = [str(env["TEST_POSTGRES_URL"]) for env in step_envs if "TEST_POSTGRES_URL" in env]
    assert pg_urls, "integration job must set TEST_POSTGRES_URL"
    assert all(
        url.startswith("postgresql+psycopg://") and "@127.0.0.1:5432/" in url for url in pg_urls
    )

    # compose job: config check, up --wait, run-once, curl healthz, always down -v
    compose_steps = jobs["compose"]["steps"]
    compose_runs = "\n".join(str(s.get("run", "")) for s in compose_steps)
    assert "docker compose config -q" in compose_runs
    assert "docker compose up -d" in compose_runs
    assert "--wait" in compose_runs
    assert "docker compose exec" in compose_runs
    assert "shop-scraper run-once" in compose_runs
    assert "http://127.0.0.1:8610/healthz" in compose_runs

    teardown_steps = [
        step for step in compose_steps if "docker compose down -v" in str(step.get("run", ""))
    ]
    assert teardown_steps, "compose job must tear down with docker compose down -v"
    assert any(step.get("if") == "always()" for step in teardown_steps)


def test_scheduled_scrape_workflow_triggers_command_artifact_and_no_urls() -> None:
    raw_text = (
        SCHEDULED_WORKFLOW.read_text(encoding="utf-8") if SCHEDULED_WORKFLOW.is_file() else ""
    )
    data = _load_workflow(SCHEDULED_WORKFLOW)

    # No URL or target configuration anywhere in the scheduled workflow (AC34, PLAN S9.5).
    assert not URL_RE.search(raw_text), "scheduled-scrape.yml must contain no URLs"
    assert "TARGET_URL" not in raw_text.upper()
    assert "--target" not in raw_text

    triggers = _workflow_triggers(data)
    assert "schedule" in triggers and triggers["schedule"], "Missing schedule trigger"
    assert "workflow_dispatch" in triggers, "Missing workflow_dispatch trigger"
    cron_expr = str(triggers["schedule"][0]["cron"])
    assert len(cron_expr.split()) == 5, f"Expected 5-field cron expression, got {cron_expr!r}"

    all_steps = [step for _, step in _all_steps(data)]
    run_text = "\n".join(str(step.get("run", "")) for step in all_steps)
    assert "uv sync --frozen" in run_text
    assert "uv run playwright install --with-deps chromium" in run_text
    assert "shop-scraper run-once --with-demo-shop" in run_text

    upload_steps = [
        step
        for step in all_steps
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert len(upload_steps) == 1
    assert upload_steps[0].get("if") == "${{ !cancelled() }}"
    upload_with = upload_steps[0]["with"]
    assert upload_with["path"] == "exports/*.csv"
    assert int(upload_with["retention-days"]) == 14
    assert upload_with.get("if-no-files-found") == "error"
