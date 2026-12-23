"""Same-origin guard for routes that change local state (rules file, applied actions, overnight runs).

A request with no Origin header (curl, scripts, tests) or from this server's own UI is
accepted; any other web page is refused, so a site you visit cannot drive the local app.
"""
from __future__ import annotations

import os


def local_origin(req) -> bool:
    handler = req.handler
    origin = handler.headers.get("Origin") if handler is not None else None
    if origin is None:
        return True
    try:
        port = handler.server.server_address[1]
    except (AttributeError, IndexError, TypeError):
        port = int(os.environ.get("OPENINBOX_PORT", "8770"))
    return origin.strip().lower().rstrip("/") in (f"http://127.0.0.1:{port}", f"http://localhost:{port}")


def local_read(req) -> bool:
    """Same as local_origin, and a browser cross-site fetch is refused even when Origin is absent."""
    handler = getattr(req, "handler", None)
    if handler is not None:
        site = handler.headers.get("Sec-Fetch-Site")
        if site and site.lower() == "cross-site":
            return False
    return local_origin(req)


LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
# The UI shell and its static assets carry no mail data; a link on another page may open them.
PUBLIC_GET = ("/", "/index.html", "/manifest.webmanifest", "/sw.js", "/offline.html", "/favicon.ico")
PUBLIC_GET_PREFIX = ("/icons/", "/ui/modules/")


def _split_host(value: str) -> tuple[str, int | None]:
    from urllib.parse import urlsplit
    try:
        parts = urlsplit("//" + value.strip())
        return (parts.hostname or "").lower(), parts.port
    except ValueError:
        return "", None


def browser_allowed(handler, method: str, path: str) -> bool:
    """Gate for every request the server answers (core and feature routes).

    - Host must name this machine (127.0.0.1 / localhost / ::1), which stops DNS rebinding:
      a rebound evil.example still sends Host: evil.example.
    - Sec-Fetch-Site, when a browser sends it, must be same-origin or none (typed URL, bookmark).
    - Origin, when present, must be http://127.0.0.1|localhost on the same port as Host
      (an ssh -L forward keeps working because Host carries the forwarded port).
    Requests without these headers (curl, scripts, MCP, tests) are accepted, as before.
    Static UI files are exempt from the Sec-Fetch-Site/Origin part only.
    """
    headers = handler.headers
    host = headers.get("Host")
    host_name, host_port = _split_host(host) if host is not None else ("127.0.0.1", None)
    if host_name not in LOCAL_HOSTS:
        return False
    if method == "GET" and (path in PUBLIC_GET or path.startswith(PUBLIC_GET_PREFIX)):
        return True
    site = headers.get("Sec-Fetch-Site")
    if site and site.strip().lower() not in ("same-origin", "none"):
        return False
    origin = headers.get("Origin")
    if origin is None:
        return True
    from urllib.parse import urlsplit
    try:
        parts = urlsplit(origin.strip().rstrip("/"))
        origin_port = parts.port or 80
    except ValueError:
        return False
    if parts.scheme != "http" or (parts.hostname or "").lower() not in LOCAL_HOSTS:
        return False
    if host_port is None:
        try:
            host_port = handler.server.server_address[1]
        except (AttributeError, IndexError, TypeError):
            host_port = int(os.environ.get("OPENINBOX_PORT", "8770"))
    return origin_port == host_port


def refuse(zh: bool) -> tuple[dict, int]:
    msg = "拒絕跨來源請求：請從本機 App 介面操作" if zh else "cross-origin request refused: use this app's own UI"
    return {"error": msg}, 403
