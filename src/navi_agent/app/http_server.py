from __future__ import annotations

import argparse
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock
from uuid import uuid4

from .conversation_service import AppRequest
from .service import ApplicationService

_USER_ID = "http-server"
_MAX_BODY_BYTES = 64 * 1024
_LOG = logging.getLogger(__name__)


def create_server(
    application: ApplicationService,
    *,
    token: str,
    port: int = 8766,
) -> ThreadingHTTPServer:
    if not token or not token.isascii() or any(not 33 <= ord(char) <= 126 for char in token):
        raise ValueError("A non-empty printable ASCII server token is required.")
    expected_auth = f"Bearer {token}".encode("ascii")
    active_sessions: set[str] = set()
    lock = Lock()
    max_workers = 4

    def execute(request: AppRequest, session_id: str, submission_id: str) -> None:
        try:
            result = application.handle(request)
            _LOG.info("HTTP submission %s finished as run %s", submission_id, result.run_id)
        except Exception:
            _LOG.exception("HTTP submission %s failed", submission_id)
        finally:
            with lock:
                active_sessions.remove(session_id)

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_POST(self) -> None:
            if self.path != "/turns":
                self._respond(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            auth = self.headers.get("Authorization", "").encode("latin-1")
            if not compare_digest(auth, expected_auth):
                self._respond(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
                return
            if self.headers.get_content_type() != "application/json":
                self._respond(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "expected_json"})
                return
            try:
                size = int(self.headers.get("Content-Length", ""))
                if not 0 < size <= _MAX_BODY_BYTES:
                    raise ValueError
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError
                message = payload.get("message")
                session_id = payload.get("session_id")
                if not isinstance(message, str) or not message.strip():
                    raise ValueError
                if session_id is not None and (not isinstance(session_id, str) or not session_id):
                    raise ValueError
            except (ValueError, RecursionError):
                self._respond(HTTPStatus.BAD_REQUEST, {"error": "invalid_turn"})
                return

            submission_id = uuid4().hex
            target_session = session_id or uuid4().hex
            request = AppRequest(
                user_id=_USER_ID,
                message=message,
                session_id=target_session,
                source="http",
            )
            with lock:
                if target_session in active_sessions or application.is_session_active(target_session):
                    status, body = HTTPStatus.CONFLICT, {"error": "session_busy"}
                elif session_id is not None and not application.has_session(session_id, _USER_ID):
                    status, body = HTTPStatus.NOT_FOUND, {"error": "session_not_found"}
                elif len(active_sessions) >= max_workers:
                    status, body = HTTPStatus.SERVICE_UNAVAILABLE, {"error": "server_busy"}
                else:
                    active_sessions.add(target_session)
                    server.executor.submit(execute, request, target_session, submission_id)
                    status, body = HTTPStatus.ACCEPTED, {
                        "submission_id": submission_id,
                        "session_id": target_session,
                    }
            self._respond(status, body)

        def _respond(self, status: HTTPStatus, body: dict[str, str]) -> None:
            encoded = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(encoded)

    class Server(ThreadingHTTPServer):
        daemon_threads = False

        def server_close(self) -> None:
            super().server_close()
            self.executor.shutdown()

    server = Server(("127.0.0.1", port), Handler)
    server.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="navi-turn")
    return server


def main() -> None:
    from .bootstrap import build_application

    parser = argparse.ArgumentParser(description="Serve Navi-Agent turns over loopback HTTP.")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    token = os.environ.get("NAVI_HTTP_TOKEN")
    if not token:
        parser.error("Set NAVI_HTTP_TOKEN before starting the server.")
    with create_server(build_application(), token=token, port=args.port) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
