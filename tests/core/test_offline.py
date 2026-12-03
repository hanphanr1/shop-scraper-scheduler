"""Proof that non-loopback sockets are blocked and suite budget is enforced."""

from __future__ import annotations

import ipaddress
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from pytest_socket import SocketConnectBlockedError

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.filterwarnings("ignore:A test tried to use socket:UserWarning")
def test_non_loopback_socket_connection_is_blocked() -> None:
    # RFC 5737 TEST-NET-2 address built without an IP literal in tracked text.
    non_loopback_ip = str(ipaddress.IPv4Address(0xC6336401))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(1.0)
        with pytest.raises(SocketConnectBlockedError):
            sock.connect((non_loopback_ip, 80))


def test_loopback_socket_connection_is_allowed() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=1.0) as client:
            conn, _ = srv.accept()
            with conn:
                client.sendall(b"ping")
                assert conn.recv(4) == b"ping"


def test_suite_budget_fails_when_exceeded() -> None:
    env = dict(os.environ)
    env["SUITE_BUDGET_SECONDS"] = "0.000001"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:xdist",
            "tests/core/test_pins.py",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "exceeded budget" in (result.stdout + result.stderr)
