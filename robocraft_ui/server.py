"""Local visual preview server for Batch 4B.1. Standard library only; static files; no application actions.

Run:  .venv\\Scripts\\python -I robocraft_ui\\server.py  [--port 8765]
      (-I keeps the current directory off sys.path, so `python -I -m robocraft_ui.server` cannot find the package.)
Then open the printed http://127.0.0.1:<port>/ address in a browser on the same machine.

This is a competition-MVP local preview, not a production server. It binds to the loopback interface only,
accepts GET and HEAD only, serves a fixed allowlist of files from robocraft_ui/static, rejects other Host
headers (DNS-rebinding guard), and sends a strict Content-Security-Policy. It has no endpoint that reaches
the application, the planner, Gemini, Google services or any credential.
"""
import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATIC = Path(__file__).resolve().parent / "static"
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
         ".js": "text/javascript; charset=utf-8", ".json": "application/json; charset=utf-8",
         ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8", ".svg": "image/svg+xml"}
HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
                                "connect-src 'self'; img-src 'self'; base-uri 'none'; form-action 'none'; "
                                "frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Cache-Control": "no-store",
}


def allowlist():
    """Fixed map of URL path to file, built once at start. Nothing outside it is ever opened."""
    files = {"/" + p.relative_to(STATIC).as_posix(): p for p in STATIC.rglob("*")
             if p.is_file() and p.suffix in TYPES}
    files["/"] = STATIC / "index.html"
    return files


class Handler(BaseHTTPRequestHandler):
    server_version = "RoboCraftPreview"
    sys_version = ""
    files: dict = {}
    hosts: frozenset = frozenset()

    def log_message(self, fmt, *args):  # no request logging: paths and headers stay local and unrecorded
        pass

    def _send(self, status, body=b"", ctype="text/plain; charset=utf-8", head=False):
        self.send_response(status)
        for k, v in HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _get(self, head):
        if self.headers.get("Host") not in self.hosts:
            return self._send(HTTPStatus.FORBIDDEN, b"host not allowed", head=head)
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        target = self.files.get(path)
        if target is None:
            return self._send(HTTPStatus.NOT_FOUND, b"not found", head=head)
        self._send(HTTPStatus.OK, target.read_bytes(), TYPES[target.suffix], head=head)

    def do_GET(self):
        self._get(False)

    def do_HEAD(self):
        self._get(True)

    def _deny(self):
        self._send(HTTPStatus.METHOD_NOT_ALLOWED, b"read-only preview")

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _deny


def make_server(port=0):
    """Each server gets its own handler class, so two servers never share an allowlist or Host set."""
    handler = type("PreviewHandler", (Handler,), {"files": allowlist(), "hosts": frozenset()})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    actual = server.server_address[1]
    handler.hosts = frozenset({f"127.0.0.1:{actual}", f"localhost:{actual}"})
    return server


def main():
    cli = argparse.ArgumentParser(description="RoboCraft Batch 4B.1 local visual preview (read-only).")
    cli.add_argument("--port", type=int, default=8765)
    args = cli.parse_args()
    server = make_server(args.port)
    print(f"RoboCraft preview (read-only): http://127.0.0.1:{server.server_address[1]}/   Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
