from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import sys
from urllib.parse import urlsplit

prefix = f"/{sys.argv[2]}/ledger/"


class Relay(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def forward(self):
        path = urlsplit(self.path).path
        if path.startswith(prefix):
            route = path[len(prefix):]
            allowed = (
                self.command == "POST" and route in {"safari/sample", "safari/capture"}
                or self.command == "GET" and re.fullmatch(r"jobs/[a-f0-9]{32}(?:/photo/vehicle-[0-9]+\.jpg)?", route)
            )
            if not allowed:
                self.send_error(404)
                return
            port, upstream_path = 8765, "/api/" + route
        elif path.endswith("/export"):
            self.send_error(404)
            return
        else:
            port, upstream_path = 18765, self.path
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_error(400)
            return
        if not 0 <= size <= 4096 or (size and (port != 8765 or self.command != "POST")):
            self.send_error(413)
            return
        body = self.rfile.read(size) if size else None
        headers = {"User-Agent": self.headers.get("User-Agent", "")}
        if size:
            headers["Content-Type"] = self.headers.get("Content-Type", "application/json")
        upstream = HTTPConnection("127.0.0.1", port, timeout=18)
        try:
            upstream.request(self.command, upstream_path, body=body, headers=headers)
            response = upstream.getresponse()
            result = response.read()
            self.send_response(response.status)
            self.send_header("Content-Type", response.getheader("Content-Type") or "application/octet-stream")
            self.send_header("Content-Length", str(len(result)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(result)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except OSError:
            self.send_error(502, "Capture or analysis service unavailable")
        finally:
            upstream.close()

    do_GET = forward
    do_POST = forward


with ThreadingHTTPServer((sys.argv[1], 8780), Relay) as server:
    server.serve_forever()
