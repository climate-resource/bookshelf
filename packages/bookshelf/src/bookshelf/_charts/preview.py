"""A local page that draws a chart bundle with the vendored renderer, and redraws it when the file changes.

The page is the renderer bundle with a small script that polls ``/payload``,
which answers the chart and its values as JSON, so the browser needs nothing but this server.
It listens on the loopback interface only, under a path secret to each run,
and answers only requests addressed to it by name,
so neither another site nor another user of the machine can read a chart's values.
"""

import hashlib
import json
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from bookshelf._charts.bundle import load_chart
from bookshelf._charts.renderer import bundle, choose_renderer, registry
from bookshelf._charts.values import values_rows

POLL_MS = 500
# A failed build is tried again this often, this many times, before it waits for an edit.
RETRY_SECONDS = 5.0
RETRIES = 12

_SCRIPT = """
<script>
(() => {
  const status = document.createElement("pre");
  status.style.cssText = "position:fixed;left:0;right:0;bottom:0;margin:0;padding:8px 12px;" +
    "background:#fff4f4;color:#8a1c1c;font:12px/1.4 monospace;white-space:pre-wrap;display:none";
  document.body.appendChild(status);
  const show = (text) => { status.textContent = text; status.style.display = text ? "block" : "none"; };
  let etag = null;
  let latest = null;
  let stopped = false;
  async function draw() {
    if (!latest) return;
    if (latest.error) { show(latest.error); return; }
    // The page carries one renderer, so a chart that needs another reloads into it.
    if (latest.renderer !== RENDERER) { location.reload(); return; }
    const width = Math.max(320, Math.min(window.innerWidth - 32, 1600));
    const result = await window.drawChart({ resource: latest.resource, rows: latest.rows, width, scale: 1 });
    show(result.ok ? "" : [result.reason, ...result.errors].filter(Boolean).join("\\n"));
  }
  async function poll() {
    try {
      const response = await fetch("payload", { cache: "no-store", headers: etag ? { "If-None-Match": etag } : {} });
      if (response.status === 200) {
        etag = response.headers.get("ETag");
        latest = await response.json();
        stopped = false;
        await draw();
      } else if (stopped) {
        // The server answers again, so the drawing's own message replaces the outage.
        stopped = false;
        show("");
        await draw();
      }
    } catch (error) {
      stopped = true;
      show("The preview server stopped: " + error);
    }
    setTimeout(poll, POLL_MS);
  }
  window.addEventListener("resize", () => { draw(); });
  poll();
})();
</script>
""".replace("POLL_MS", str(POLL_MS))
# A local process can address the loopback interface too, so the page lives under a path only this run knows.
TOKEN_BYTES = 16

# The bundle carries its script, styles and fonts inline, and its schema validator compiles with eval.
# The page fetches nothing but its own payload.
CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'unsafe-inline' 'unsafe-eval'; style-src 'unsafe-inline'; "
    "font-src data:; img-src data: blob:; connect-src 'self'"
)


def preview_page(html: bytes, renderer: str) -> bytes:
    """The renderer bundle with the polling script added before its closing body tag."""
    script = _SCRIPT.replace("RENDERER", json.dumps(renderer), 1).encode()
    at = html.rfind(b"</body>")
    return html + script if at < 0 else html[:at] + script + html[at:]


@dataclass
class ChartPayload:
    """The chart file, read again whenever it changes when *watch* is set, and its values."""

    path: Path
    values: Callable[[Mapping[str, Any]], Any]
    watch: bool = True
    _stamp: tuple[int, int] | None = None
    _body: bytes = b""
    renderer: str | None = None
    _failed_at: float | None = None
    _retries: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def current(self) -> tuple[str, bytes]:
        """The payload's ETag and JSON body, rebuilt only when the file has changed."""
        with self._lock:
            try:
                stat = self.path.stat()
                stamp = (stat.st_mtime_ns, stat.st_size)
            except OSError:
                stamp = (0, 0)
            changed = self._stamp is None or (self.watch and stamp != self._stamp)
            if changed:
                self._retries = 0
            if changed or self._retry_due():
                self._body = self._build()
                self._stamp = stamp
            return f'"{hashlib.sha256(self._body).hexdigest()}"', self._body

    def _retry_due(self) -> bool:
        """Whether a failed build is due another try, since a source may have recovered."""
        if not self.watch or self._failed_at is None or self._retries >= RETRIES:
            return False
        if time.monotonic() - self._failed_at < RETRY_SECONDS:
            return False
        self._retries += 1
        return True

    def _build(self) -> bytes:
        try:
            master = load_chart(self.path)
            renderer = choose_renderer(master)
            rows = values_rows(self.values(master))
            body = json.dumps(
                {"resource": master, "rows": rows, "renderer": renderer}, allow_nan=False
            ).encode()
        except Exception as exc:
            self._failed_at = time.monotonic()
            return json.dumps({"error": f"{self.path.name}: {exc}"}).encode()
        self._failed_at = None
        self.renderer = renderer
        return body


def newest_renderer() -> str:
    """The newest renderer the registry names, which the preview page loads."""
    return str(registry()["renderers"][-1]["id"])


class PreviewServer(ThreadingHTTPServer):
    """The preview's server, which answers only under its own secret path."""

    token: str

    @property
    def url(self) -> str:
        """The page's address, which carries the secret path."""
        return f"http://127.0.0.1:{self.server_address[1]}/{self.token}/"


def serve(payload: ChartPayload, *, port: int = 0) -> PreviewServer:
    """A server on the loopback interface answering the page and its payload. The caller runs it.

    The page draws with the renderer the chart needs, or the newest one while the chart cannot be read.
    """
    token = secrets.token_urlsafe(TOKEN_BYTES)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            port = self.server.server_address[1]  # type: ignore[index]
            allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if self.headers.get("Host") not in allowed:
                self.send_error(HTTPStatus.FORBIDDEN, "The preview answers only on its own address")
                return
            if self.path == f"/{token}/":
                payload.current()
                renderer = payload.renderer or newest_renderer()
                self._answer(
                    preview_page(bundle(renderer), renderer),
                    "text/html; charset=utf-8",
                    {"Content-Security-Policy": CONTENT_SECURITY_POLICY},
                )
            elif self.path == f"/{token}/payload":
                etag, body = payload.current()
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(HTTPStatus.NOT_MODIFIED)
                    self.send_header("ETag", etag)
                    self.end_headers()
                    return
                self._answer(body, "application/json", {"ETag": etag})
            else:
                self.send_error(HTTPStatus.NOT_FOUND)

        def _answer(self, body: bytes, content_type: str, headers: Mapping[str, str]) -> None:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            del format, args

    server = PreviewServer(("127.0.0.1", port), Handler)
    server.token = token
    return server


__all__ = ["ChartPayload", "PreviewServer", "newest_renderer", "preview_page", "serve"]
