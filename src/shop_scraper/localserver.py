"""Context manager to serve an ASGI application on a loopback port in a background thread."""

from __future__ import annotations

import ipaddress
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import uvicorn

from shop_scraper.netguard import require_loopback_bind


class _ThreadServer(uvicorn.Server):
    """Uvicorn server subclass that skips signal-handler registration off the main thread."""

    def install_signal_handlers(self) -> None:
        return


def _bind_loopback_socket(host: str, port: int) -> tuple[socket.socket, int]:
    is_ipv6 = False
    try:
        is_ipv6 = isinstance(ipaddress.ip_address(host), ipaddress.IPv6Address)
    except ValueError:
        is_ipv6 = False

    family = socket.AF_INET6 if is_ipv6 else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if port != 0:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        actual_port = int(sock.getsockname()[1])
        return sock, actual_port
    except Exception:
        sock.close()
        raise


@contextmanager
def serve_in_thread(
    app: Any,
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    startup_timeout: float = 5.0,
    shutdown_timeout: float = 5.0,
) -> Iterator[str]:
    """Serve an ASGI app on a loopback address in a daemon thread and yield its base URL."""
    safe_host = require_loopback_bind(host, allow_container=False)
    sock, actual_port = _bind_loopback_socket(safe_host, port)

    config = uvicorn.Config(
        app=app,
        host=safe_host,
        port=actual_port,
        log_level="warning",
        access_log=False,
    )
    server = _ThreadServer(config=config)
    error_holder: list[BaseException] = []

    def _run() -> None:
        try:
            server.run(sockets=[sock])
        except BaseException as exc:  # pragma: no cover - defensive
            error_holder.append(exc)

    thread = threading.Thread(target=_run, name="localserver-uvicorn", daemon=True)
    thread.start()

    waiter = threading.Event()
    deadline = time.monotonic() + startup_timeout
    try:
        while not server.started:
            if error_holder:
                raise RuntimeError("localserver failed to start") from error_holder[0]
            if not thread.is_alive():
                raise RuntimeError("localserver thread exited before startup completed")
            if time.monotonic() > deadline:
                raise TimeoutError(f"localserver did not start within {startup_timeout}s")
            waiter.wait(0.01)

        display_host = f"[{safe_host}]" if ":" in safe_host else safe_host
        yield f"http://{display_host}:{actual_port}"
    finally:
        server.should_exit = True
        thread.join(timeout=shutdown_timeout)
        sock.close()
