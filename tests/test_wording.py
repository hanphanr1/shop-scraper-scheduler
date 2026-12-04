"""Enforce wording, host allowlist, and hygiene policy across tracked text files.

Policy strings use ROT13 so this file does not trip public text searches.
"""

from __future__ import annotations

import re
import subprocess
from codecs import decode
from pathlib import Path
from urllib.parse import urlparse

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SELF_REL_PATH = Path("tests/test_wording.py")


def _decode(encoded: str) -> str:
    return decode(encoded, "rot_13")


FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (_decode("sbeovqqra-grez:olcnff"), re.compile(_decode(r"olcnff"), re.IGNORECASE)),
    (_decode("sbeovqqra-grez:pncgpun"), re.compile(_decode(r"pncgpun"), re.IGNORECASE)),
    (_decode("sbeovqqra-grez:nagv-obg"), re.compile(_decode(r"nagv[\f-]?obg"), re.IGNORECASE)),
    (
        _decode("sbeovqqra-grez:cebgrpgrq-fvgrf"),
        re.compile(_decode(r"cebgrpgrq\f+fvgrf?"), re.IGNORECASE),
    ),
    (_decode("sbeovqqra-grez:rinfvba"), re.compile(_decode(r"\orinf(?:vba|vir)\o"), re.IGNORECASE)),
    (
        _decode("sbeovqqra-grez:rinqr"),
        re.compile(_decode(r"\orinq(?:r|rq|rf|vat)\o"), re.IGNORECASE),
    ),
    (_decode("sbeovqqra-grez:fgrnygu"), re.compile(_decode(r"\ofgrnygu\o"), re.IGNORECASE)),
    (_decode("sbeovqqra-grez:svatrecevag"), re.compile(_decode(r"svatrecevag"), re.IGNORECASE)),
    (
        _decode("sbeovqqra-grez:cebkl-ebgngvba"),
        re.compile(_decode(r"cebkl\f+ebgngvba"), re.IGNORECASE),
    ),
    (
        _decode("sbeovqqra-grez:ebgngvat-cebkvrf"),
        re.compile(_decode(r"ebgngvat\f+cebk(?:l|vrf)"), re.IGNORECASE),
    ),
    (_decode("sbeovqqra-grez:haqrgrpgrq"), re.compile(_decode(r"\ohaqrgrpgrq\o"), re.IGNORECASE)),
    (
        _decode("sbeovqqra-genvyre:pb-nhguberq-ol"),
        re.compile(_decode(r"pb-nhguberq-ol"), re.IGNORECASE),
    ),
    (
        _decode("sbeovqqra-genvyre:trarengrq-jvgu"),
        re.compile(_decode(r"trarengrq\f+jvgu"), re.IGNORECASE),
    ),
    (
        _decode("sbeovqqra-nhgube-zragvba"),
        re.compile(
            _decode(r"\o(?:pynhqr|naguebcvp|bcranv|pungtcg|pbqrk|pbcvybg|trzvav|nagvtenivgl)\o"),
            re.IGNORECASE,
        ),
    ),
    (_decode("sbeovqqra-cngu:ubzr"), re.compile(_decode(r"(?<![N-Mn-m0-9_])/ubzr/"))),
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
    _ = commit_mode
    violations: list[str] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for label, pattern in FORBIDDEN_PATTERNS:
            match = pattern.search(line)
            if match is not None:
                violations.append(f"{source}:{line_no}: {label} ({match.group(0)!r})")

        for ip_match in IPV4_RE.finditer(line):
            ip = ip_match.group(0)
            if ip not in ALLOWED_IPV4:
                violations.append(f"{source}:{line_no}: non-loopback-ipv4 ({ip!r})")

        for url_match in URL_RE.finditer(line):
            raw_url = url_match.group(0).rstrip(".,;:")
            try:
                host = urlparse(raw_url).hostname
            except ValueError:
                violations.append(f"{source}:{line_no}: url-malformed ({raw_url!r})")
                continue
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


def test_policy_source_contains_no_plain_forbidden_terms() -> None:
    raw = (REPO_ROOT / SELF_REL_PATH).read_text(encoding="utf-8")
    matches = [
        label
        for label, pattern in FORBIDDEN_PATTERNS
        if re.search(pattern.pattern, raw, pattern.flags | re.IGNORECASE)
    ]
    assert not matches, matches


@pytest.mark.parametrize(
    "sample",
    [
        _decode(encoded)
        for encoded in (
            "Guvf gbby pna olcnff fvgr yvzvgf",
            "Nhgb-fbyir PNCGPUN cebzcgf",
            "Ohvyg sbe nagv-obg unaqyvat",
            "Unaqyrf nagvobg purpxf",
            "Jbexf ba cebgrpgrq fvgrf rnfvyl",
            "Vapyhqrf fgrnygu zbqr",
            "Fhccbegf rinfvba grpuavdhrf",
            "Pna rinqr engr yvzvgf",
            "Hfrf svatrecevag fcbbsvat",
            "Ranoyrf cebkl ebgngvba bhg bs gur obk",
            "Jvgu ebgngvat cebkvrf",
            "Ehaf haqrgrpgrq urnqyrff",
            "Pb-Nhguberq-Ol: Fbzrbar <n@rknzcyr.pbz>",
            "Trarengrq jvgu na nhgbzngrq nffvfgnag",
            "Erivrjrq ol Pynhqr naq Pbqrk",
            "Ybpngrq ng /ubzr/nyvpr/cebwrpg",
            "Pbaarpg gb 10.20." + "30.40:8080",
            "Srgpu sebz uggcf://hanccebirq-iraqbe.rknzcyr/vgrzf",
            "Srgpu sebz uggcf://hanccebirq-iraqbe.rknzcyr/{vgrz_vq}",
        )
    ],
)
def test_wording_self_test_catches_planted_samples(sample: str) -> None:
    violations = find_violations(sample, source="planted.txt")
    assert violations, f"Expected violation for planted sample: {sample!r}"


def test_wording_reports_malformed_url_and_continues() -> None:
    malformed = _decode("uggc://[::1")
    unapproved = _decode("uggcf://hanccebirq-iraqbe.rknzcyr/vgrzf")

    assert find_violations(f"{malformed} {unapproved}", source="planted.txt") == [
        f"planted.txt:1: url-malformed ({malformed!r})",
        "planted.txt:1: disallowed-url-host ('unapproved-vendor.example')",
    ]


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
    run_git("commit", "-m", _decode("srng: nqq fgrnygu zbqr"))

    bad_res = subprocess.run(
        [str(script), "HEAD~1..HEAD"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert bad_res.returncode != 0
    assert _decode("fgrnygu") in (bad_res.stdout + bad_res.stderr).lower()
