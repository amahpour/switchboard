"""A stand-in for Anthropic's routine fire endpoint, for the routine wake tests (#1060, DESIGN.md §49.17).

An HTTPS server on 127.0.0.1 with a self-signed certificate for ``api.anthropic.com``, so the broker's client
verifies the name it would verify for the real one, after ``resolve`` sends the name to the loopback. The real
endpoint is never called. It records every request (method, path, headers, body) and answers with the status
the test sets (``answers``, one a request, then ``status``), and for a 429 the ``Retry-After`` the test sets;
a 3xx sends a ``Location`` on this same server, so a test can see it was never requested. ``hold`` keeps each
request open until the test lets it go, or past the client's deadline (a timeout). ``context`` trusts the
certificate, for the broker's client side."""

from __future__ import annotations

import datetime
import json
import ssl
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from fakes.serving import STOP_POLL_S

HOST = "api.anthropic.com"
ROUTINE = "trig_01TestRoutine42"
URL = f"https://{HOST}/v1/claude_code/routines/{ROUTINE}/fire"
TOKEN = "sk-ant-oat01-standin-" + "x" * 40  # a made-up token of the real shape


class FireEndpoint:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []  # {"method", "path", "headers", "body"} for each request
        self.status = 200
        self.answers: list[int] = []  # statuses for the next requests, in order, before ``status``
        self.retry_after: str | None = None
        self.hold = False  # keep each request open until ``release`` (or the client gives up)
        self.release = threading.Event()
        self.arrived = threading.Event()
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)])
        now = datetime.datetime.now(datetime.UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
            .sign(key, hashes.SHA256())
        )
        self._dir = tempfile.TemporaryDirectory()
        d = Path(self._dir.name)
        (d / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        (d / "k.pem").write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(d / "c.pem", d / "k.pem")
        self.context = ssl.create_default_context(cafile=str(d / "c.pem"))
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _record(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                outer.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw) if raw else None,
                    }
                )

            def do_POST(self) -> None:
                self._record()
                outer.arrived.set()
                if outer.hold:
                    outer.release.wait(30)
                    self.close_connection = True
                    return
                status = outer.answers.pop(0) if outer.answers else outer.status
                body = b'{"type": "routine_fire", "claude_code_session_id": "session_01Standin"}'
                if status >= 400:
                    body = (
                        b'{"type": "error", "error": {"type": "standin", "message": "'
                        + TOKEN.encode()
                        + b'"}}'
                    )
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", "/followed")
                if status == 429 and outer.retry_after is not None:
                    self.send_header("Retry-After", outer.retry_after)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._record()
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a: Any) -> None:  # silent
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.socket = server_ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        self._t = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": STOP_POLL_S}, daemon=True
        )
        self._t.start()

    def resolve(self, host: str, port: int) -> list[str]:
        return ["127.0.0.1"] if host == HOST else []

    def fires(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] == "POST"]

    def stop(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self._dir.cleanup()
