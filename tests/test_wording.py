"""Enforce wording, host allowlist, and hygiene policy across all tracked text files."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from urllib.parse import urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SELF_REL_PATH = Path("tests/test_wording.py")

FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden-term:bypass", re.compile(r"bypass", re.IGNORECASE)),
    ("forbidden-term:captcha", re.compile(r"captcha", re.IGNORECASE)),
    ("forbidden-term:anti-bot", re.compile(r"anti[\s-]?bot", re.IGNORECASE)),
    ("forbidden-term:protected-sites", re.compile(r"protected\s+sites?", re.IGNORECASE)),
    ("forbidden-term:evasion", re.compile(r"\bevas(?:ion|ive)\b", re.IGNORECASE)),
    ("forbidden-term:evade", re.compile(r"\bevad(?:e|ed|es|ing)\b", re.IGNORECASE)),
    ("forbidden-term:stealth", re.compile(r"\bstealth\b", re.IGNORECASE)),
    ("forbidden-term:fingerprint", re.compile(r"fingerprint", re.IGNORECASE)),
    ("forbidden-term:proxy-rotation", re.compile(r"proxy\s+rotation", re.IGNORECASE)),
    ("forbidden-term:rotating-proxies", re.compile(r"rotating\s+prox(?:y|ies)", re.IGNORECASE)),
    ("forbidden-term:undetected", re.compile(r"\bundetected\b", re.IGNORECASE)),
    ("forbidden-trailer:co-authored-by", re.compile(r"co-authored-by", re.IGNORECASE)),
    ("forbidden-path:home", re.compile(r"(?<![A-Za-z0-9_])/home/")),
)

COMMIT_EXTRA_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden-trailer:generated-with", re.compile(r"generated\s+with", re.IGNORECASE)),
    (
        "forbidden-author-mention",
        re.compile(
            r"\b(?:claude|anthropic|openai|chatgpt|codex|copilot|gemini|antigravity)\b",
            re.IGNORECASE,
        ),
    ),
)

IPV4_RE = re.compile(
    r"(?<![0-9.])"
    r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])"
    r"(?:\.(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])){3}"
    r"(?![0-9.])"
)
ALLOWED_IPV4: frozenset[str] = frozenset({"127.0.0.1", "0.0.0.0"})

URL_RE = re.compile(r"""https?://[^\s"'<>`)\]}]+""")

ALLOWED_URL_HOSTS: frozenset[str] = frozenset(
    {
        "127.0.0.1",
        "0.0.0.0",
        "localhost",
        "::1",
        "example.com",
        "example.org",
        "example.net",
        # Compose service names
        "app",
        "demo-shop",
        "mock-chat",
        "postgres",
        # Package registries, standards, and documentation hosts
        "pypi.org",
        "files.pythonhosted.org",
        "github.com",
        "raw.githubusercontent.com",
        "mcr.microsoft.com",
        "ghcr.io",
        "htmx.org",
        "registry.npmjs.org",
        "www.w3.org",
        "playwright.dev",
        "docs.astral.sh",
        "fastapi.tiangolo.com",
        "docs.pydantic.dev",
        "docs.sqlalchemy.org",
        "opensource.org",
        "spdx.org",
    }
)

ALLOWED_URL_SUFFIXES: tuple[str, ...] = (
    ".example.com",
    ".test",
    ".invalid",
)


def _is_allowed_host(host: str) -> bool:
    normalized = host.lower().rstrip(".")
    if any(ch in normalized for ch in ("{", "}", "$", "<", ">")):
        return True
    if normalized in ALLOWED_URL_HOSTS:
        return True
    return any(normalized.endswith(suffix) for suffix in ALLOWED_URL_SUFFIXES)


def find_violations(
    text: str,
    source: str = "<input>",
    *,
    commit_mode: bool = False,
) -> list[str]:
    """Return a list of policy violations found in text."""
    violations: list[str] = []
    patterns = FORBIDDEN_PATTERNS + (COMMIT_EXTRA_PATTERNS if commit_mode else ())
    for line_no, line in enumerate(text.splitlines(), start=1):
        for label, pattern in patterns:
            match = pattern.search(line)
            if match is not None:
                violations.append(f"{source}:{line_no}: {label} ({match.group(0)!r})")

        for ip_match in IPV4_RE.finditer(line):
            ip = ip_match.group(0)
            if ip not in ALLOWED_IPV4:
                violations.append(f"{source}:{line_no}: non-loopback-ipv4 ({ip!r})")

        for url_match in URL_RE.finditer(line):
            raw_url = url_match.group(0).rstrip(".,;:")
            parsed = urlparse(raw_url)
            host = parsed.hostname
            if host and not _is_allowed_host(host):
                violations.append(f"{source}:{line_no}: disallowed-url-host ({host!r})")

    return violations


def _tracked_files(repo_root: Path) -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    entries = [p for p in result.stdout.decode("utf-8").split("\x00") if p]
    return [Path(entry) for entry in entries]


def test_tracked_files_comply_with_wording_policy() -> None:
    violations: list[str] = []
    for rel_path in _tracked_files(REPO_ROOT):
        if rel_path == SELF_REL_PATH:
            continue
        full_path = REPO_ROOT / rel_path
        if not full_path.is_file():
            continue
        raw = full_path.read_bytes()
        if b"\x00" in raw:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        violations.extend(find_violations(text, source=rel_path.as_posix()))

    assert not violations, "Wording/hygiene policy violations found:\n" + "\n".join(violations)


@pytest.mark.parametrize(
    "sample",
    [
        "This tool can bypass site limits",
        "Auto-solve CAPTCHA prompts",
        "Built for anti-bot handling",
        "Handles antibot checks",
        "Works on protected sites easily",
        "Includes stealth mode",
        "Supports evasion techniques",
        "Can evade rate limits",
        "Uses fingerprint spoofing",
        "Enables proxy rotation out of the box",
        "With rotating proxies",
        "Runs undetected headless",
        "Co-Authored-By: Someone <a@example.com>",
        "Located at /home/alice/project",
        "Connect to 10.20.30.40:8080",
        "Fetch from https://unapproved-vendor.example/items",
        "Fetch from https://unapproved-vendor.example/{item_id}",
    ],
)
def test_wording_self_test_catches_planted_samples(sample: str) -> None:
    violations = find_violations(sample, source="planted.txt")
    assert violations, f"Expected violation for planted sample: {sample!r}"


def test_wording_self_test_allows_clean_samples() -> None:
    clean = "\n".join(
        [
            "Polite, permission-based extraction from a self-hosted demo shop.",
            "Handles JavaScript-heavy / dynamic sites.",
            "Dashboard: http://127.0.0.1:8610/runs",
            "Bind default: 127.0.0.1 (container: 0.0.0.0)",
            "User-Agent: shop-scraper-scheduler/0.1 (+https://example.com/bot)",
            "Compose internal target: http://demo-shop:8611/",
            "Test fixture host: https://shop.test/product/P0001",
            "Invalid target host: https://blocked.invalid/",
            "Template URL: http://{display_host}:{actual_port}",
        ]
    )
    assert find_violations(clean, source="clean.txt") == []


def test_check_commits_script_enforces_policy(tmp_path: Path) -> None:
    script = REPO_ROOT / "scripts" / "check_commits.sh"
    assert script.is_file()

    def run_git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )

    run_git("init", "-b", "main")
    run_git("config", "user.name", "Test User")
    run_git("config", "user.email", "test@example.com")
    (tmp_path / "file.txt").write_text("hello\n", encoding="utf-8")
    run_git("add", "file.txt")
    run_git("commit", "-m", "chore: initial commit")

    (tmp_path / "file.txt").write_text("hello world\n", encoding="utf-8")
    run_git("add", "file.txt")
    run_git("commit", "-m", "feat: add polite demo shop client")

    ok_res = subprocess.run(
        [str(script), "HEAD~1..HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr

    (tmp_path / "file.txt").write_text("hello again\n", encoding="utf-8")
    run_git("add", "file.txt")
    run_git("commit", "-m", "feat: add stealth mode")

    bad_res = subprocess.run(
        [str(script), "HEAD~1..HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert bad_res.returncode != 0
    assert "stealth" in (bad_res.stdout + bad_res.stderr).lower()
