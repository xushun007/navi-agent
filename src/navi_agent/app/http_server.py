from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from navi_agent.events import CallableEventSubscriber
from navi_agent.paths import get_state_db_path
from navi_agent.runtime import RunCancellationToken, SQLiteSessionStore

from .http_submissions import SubmissionStore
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
    state_path: Path | None = None,
) -> ThreadingHTTPServer:
    if not token or not token.isascii() or any(not 33 <= ord(char) <= 126 for char in token):
        raise ValueError("A non-empty printable ASCII server token is required.")
    expected_auth = f"Bearer {token}".encode("ascii")
    active_sessions: set[str] = set()
    active_submissions: dict[str, RunCancellationToken] = {}
    lock = Lock()
    max_workers = 4
    stopping = Event()

    def execute(request: AppRequest, session_id: str, submission_id: str) -> None:
        try:
            submissions.update(submission_id, "running")
            subscriber = CallableEventSubscriber(
                lambda event: submissions.record_event(submission_id, event)
            )
            result = application.handle(request, event_subscribers=[subscriber])
            submissions.update(submission_id, "finished", result)
        except Exception:
            _LOG.exception("HTTP submission %s failed", submission_id)
            submissions.update(submission_id, "failed")
        finally:
            with lock:
                active_sessions.remove(session_id)
                del active_submissions[submission_id]

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def do_POST(self) -> None:
            if not self._authorize():
                return
            parts = self.path.split("/")
            if len(parts) == 4 and parts[1] == "turns" and parts[3] == "cancel":
                self._cancel(parts[2])
                return
            if self.path != "/turns":
                self._respond(HTTPStatus.NOT_FOUND, {"error": "not_found"})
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
            cancellation = RunCancellationToken()
            request = AppRequest(
                user_id=_USER_ID,
                message=message,
                session_id=target_session,
                source="http",
                cancellation_token=cancellation,
            )
            with lock:
                if target_session in active_sessions or application.is_session_active(target_session):
                    status, body = HTTPStatus.CONFLICT, {"error": "session_busy"}
                elif session_id is not None and not application.has_session(session_id, _USER_ID):
                    status, body = HTTPStatus.NOT_FOUND, {"error": "session_not_found"}
                elif len(active_sessions) >= max_workers:
                    status, body = HTTPStatus.SERVICE_UNAVAILABLE, {"error": "server_busy"}
                else:
                    submissions.create(submission_id, target_session)
                    active_sessions.add(target_session)
                    active_submissions[submission_id] = cancellation
                    server.executor.submit(execute, request, target_session, submission_id)
                    status, body = HTTPStatus.ACCEPTED, {
                        "submission_id": submission_id,
                        "session_id": target_session,
                    }
            self._respond(status, body)

        def _cancel(self, submission_id: str) -> None:
            with lock:
                cancellation = active_submissions.get(submission_id)
                record = submissions.get(submission_id)
                if record is None:
                    status, body = HTTPStatus.NOT_FOUND, {"error": "not_found"}
                elif cancellation is None or record["status"] not in {"accepted", "running"}:
                    status, body = HTTPStatus.CONFLICT, {"error": "turn_finished"}
                else:
                    cancellation.cancel()
                    status, body = HTTPStatus.ACCEPTED, {"cancellation_requested": True}
            self._respond(status, body)

        def do_GET(self) -> None:
            if not self._authorize():
                return
            url = urlsplit(self.path)
            parts = url.path.split("/")
            if len(parts) == 4 and parts[1] == "sessions" and parts[3] == "messages":
                self._history(unquote(parts[2]), parse_qs(url.query, keep_blank_values=True))
                return
            if len(parts) == 4 and parts[1] == "turns" and parts[3] == "events":
                self._events(parts[2])
                return
            if len(parts) == 3 and parts[1] == "turns":
                record = submissions.get(parts[2])
                if record is not None:
                    self._respond(HTTPStatus.OK, record)
                    return
            self._respond(HTTPStatus.NOT_FOUND, {"error": "not_found"})

        def _history(self, session_id: str, params: dict[str, list[str]]) -> None:
            try:
                limit = int(params.get("limit", ["40"])[0])
                cursor = int(params.get("after_message_id", ["0"])[0])
                if not 1 <= limit <= 100 or not 0 <= cursor <= 2**63 - 1:
                    raise ValueError
            except ValueError:
                self._respond(HTTPStatus.BAD_REQUEST, {"error": "invalid_history_page"})
                return
            view = history.read_session(
                session_id=session_id, user_id=_USER_ID, limit=limit, after_message_id=cursor,
            )
            if view is None:
                self._respond(HTTPStatus.NOT_FOUND, {"error": "session_not_found"})
                return
            self._respond(HTTPStatus.OK, {
                "session_id": session_id,
                "messages": [
                    {"id": item.id, "role": item.role, "content": item.content}
                    for item in view.messages
                ],
                "next_after_message_id": (
                    view.messages[-1].id if view.messages and view.messages_after else None
                ),
            })

        def _events(self, submission_id: str) -> None:
            if submissions.get(submission_id) is None:
                self._respond(HTTPStatus.NOT_FOUND, {"error": "not_found"})
                return
            try:
                cursor = int(self.headers.get("Last-Event-ID", "0"))
                if not 0 <= cursor <= 2**63 - 1:
                    raise ValueError
            except ValueError:
                self._respond(HTTPStatus.BAD_REQUEST, {"error": "invalid_event_cursor"})
                return

            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.end_headers()
            heartbeat = monotonic() + 5
            try:
                while not stopping.is_set():
                    record = submissions.get(submission_id)
                    rows = submissions.events_after(submission_id, cursor)
                    for row in rows:
                        cursor = row["id"]
                        self.wfile.write(
                            f"id: {cursor}\nevent: runtime\ndata: {row['payload']}\n\n".encode()
                        )
                    if rows:
                        continue
                    if record["status"] not in {"accepted", "running"}:
                        self.wfile.write(f"event: terminal\ndata: {json.dumps(record)}\n\n".encode())
                        return
                    if monotonic() >= heartbeat:
                        self.wfile.write(b": keep-alive\n\n")
                        heartbeat = monotonic() + 5
                    stopping.wait(0.2)
            except (ConnectionError, TimeoutError):
                return

        def _authorize(self) -> bool:
            auth = self.headers.get("Authorization", "").encode("latin-1")
            if compare_digest(auth, expected_auth):
                return True
            self._respond(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
            return False

        def _respond(self, status: HTTPStatus, body: dict) -> None:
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
            stopping.set()
            super().server_close()
            try:
                self.executor.shutdown()
            finally:
                if self.state_lock is not None:
                    self.state_lock.close()

    server = Server(("127.0.0.1", port), Handler)
    server.executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="navi-turn")
    server.state_lock = None
    try:
        path = state_path if state_path is not None else get_state_db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.resolve().with_suffix(".http-lock.db")
        server.state_lock = sqlite3.connect(lock_path, timeout=0, check_same_thread=False)
        try:
            server.state_lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise RuntimeError("An Agent Server is already using this state database.") from error
            raise
        submissions = SubmissionStore(path)
        history = SQLiteSessionStore(path)
    except Exception:
        server.server_close()
        raise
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
