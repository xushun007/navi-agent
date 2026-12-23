import json
from http.client import HTTPConnection
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import Mock

from navi_agent.events import RuntimeEvent
from navi_agent.app.http_server import create_server
from navi_agent.app.http_submissions import SubmissionStore
from navi_agent.runtime import RuntimeResult


def test_http_turn_submission_runs_after_request_closes(tmp_path):
    application = Mock()
    entered, release = Event(), Event()

    def handle(request, *, event_subscribers):
        entered.set()
        assert release.wait(5)
        return RuntimeResult(request.session_id, "success", "done", "run-1")

    application.handle.side_effect = handle
    application.is_session_active.return_value = False

    with create_server(application, token="test-token", port=0, state_path=tmp_path / "state.db") as server:
        listener = Thread(target=server.serve_forever)
        listener.start()

        def submit(payload, token="test-token"):
            with_connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                with_connection.request(
                    "POST", "/turns", json.dumps(payload),
                    {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                response = with_connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                with_connection.close()

        try:
            assert submit({"message": "hello"}, token="invalid")[0] == 401
            application.handle.assert_not_called()
            status, accepted = submit({"message": "hello"})
            assert status == 202
            assert accepted["submission_id"]
            assert entered.wait(5)
            assert submit({"message": "again", "session_id": accepted["session_id"]})[0] == 409
            request = application.handle.call_args.args[0]
            assert request.session_id == accepted["session_id"]
            assert request.message == "hello"
            assert application.handle.call_count == 1

            def get_status():
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request("GET", f"/turns/{accepted['submission_id']}", headers={
                        "Authorization": "Bearer test-token",
                    })
                    response = conn.getresponse()
                    assert response.status == 200
                    return json.loads(response.read())
                finally:
                    conn.close()

            assert get_status()["status"] == "running"
            release.set()
            deadline = monotonic() + 5
            record = get_status()
            while record["status"] == "running" and monotonic() < deadline:
                sleep(0.01)
                record = get_status()
            assert record["status"] == "finished"
            assert record["run_id"] == "run-1"
            assert record["final_response"] == "done"
        finally:
            release.set()
            server.shutdown()
            listener.join()



def test_restart_marks_inflight_submissions_interrupted(tmp_path):
    path = tmp_path / "state.db"
    store = SubmissionStore(path)
    store.create("accepted", "session")
    store.create("running", "session")
    store.update("running", "running")
    store.create("finished", "session")
    store.update("finished", "finished", RuntimeResult("session", "success", "done", "run"))

    reopened = SubmissionStore(path)
    assert reopened.get("accepted")["status"] == "interrupted"
    assert reopened.get("running")["status"] == "interrupted"
    assert reopened.get("finished")["final_response"] == "done"



def test_server_refuses_to_recover_state_owned_by_a_running_server(tmp_path):
    import pytest

    path = tmp_path / "state.db"
    with create_server(Mock(), token="test-token", port=0, state_path=path):
        with pytest.raises(RuntimeError, match="already using"):
            create_server(Mock(), token="test-token", port=0, state_path=path)


def test_cancel_routes_to_the_submission_token(tmp_path):
    application = Mock()
    application.is_session_active.return_value = False
    cancelled = Event()
    stop = Event()

    def handle(request, *, event_subscribers):
        while not stop.is_set() and not request.cancellation_token.is_cancelled:
            sleep(0.01)
        if request.cancellation_token.is_cancelled:
            cancelled.set()
        return RuntimeResult(request.session_id, "cancelled", "")

    application.handle.side_effect = handle
    with create_server(application, token="test-token", port=0, state_path=tmp_path / "state.db") as server:
        listener = Thread(target=server.serve_forever)
        listener.start()
        try:
            headers = {"Authorization": "Bearer test-token", "Content-Type": "application/json"}
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("POST", "/turns", '{"message":"hello"}', headers)
                response = conn.getresponse()
                assert response.status == 202
                submission_id = json.loads(response.read())["submission_id"]
                conn.request("POST", f"/turns/{submission_id}/cancel", headers=headers)
                response = conn.getresponse()
                assert response.status == 202
                assert json.loads(response.read()) == {"cancellation_requested": True}
                assert cancelled.wait(5)
            finally:
                conn.close()
        finally:
            stop.set()
            server.shutdown()
            listener.join()



def test_event_stream_replays_after_last_event_id(tmp_path):
    application = Mock()
    application.is_session_active.return_value = False
    release = Event()

    def handle(request, *, event_subscribers):
        subscriber, = event_subscribers
        for sequence in (1, 2):
            subscriber.handle(RuntimeEvent(
                request.session_id, request.user_id, "run-1", sequence,
                "observation", "runtime", f"event-{sequence}",
            ))
            if sequence == 1:
                assert release.wait(5)
        return RuntimeResult(request.session_id, "success", "done", "run-1")

    application.handle.side_effect = handle
    with create_server(application, token="test-token", port=0, state_path=tmp_path / "state.db") as server:
        listener = Thread(target=server.serve_forever)
        listener.start()
        headers = {"Authorization": "Bearer test-token", "Content-Type": "application/json"}
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("POST", "/turns", '{"message":"hello"}', headers)
            response = conn.getresponse()
            assert response.status == 202
            submission_id = json.loads(response.read())["submission_id"]
            path = f"/turns/{submission_id}/events"
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as stream:
                assert stream.getheader("Content-Type") == "text/event-stream"
                cursor = stream.readline().decode().split(": ", 1)[1].strip()
                assert stream.readline() == b"event: runtime\n"
                assert json.loads(stream.readline().decode().removeprefix("data: "))["name"] == "event-1"
            conn.close()

            release.set()
            conn.request("GET", path, headers={**headers, "Last-Event-ID": cursor})
            with conn.getresponse() as stream:
                replay = stream.read().decode()
                assert "event-1" not in replay
                assert "event-2" in replay
                assert "event: terminal" in replay
                assert '"final_response": "done"' in replay
        finally:
            conn.close()
            release.set()
            server.shutdown()
            listener.join()


def test_session_history_is_paginated_and_owner_scoped_after_restart(tmp_path):
    from navi_agent.runtime import Message, SQLiteSessionStore

    path = tmp_path / "state.db"
    with create_server(Mock(), token="test-token", port=0, state_path=path):
        store = SQLiteSessionStore(path)
        session = store.load("public", "http-server")
        store.append(session, Message(role="user", content="first"))
        store.append(session, Message(role="assistant", content="second"))
        other = store.load("private", "another-user")
        store.append(other, Message(role="user", content="secret"))

    with create_server(Mock(), token="test-token", port=0, state_path=path) as server:
        listener = Thread(target=server.serve_forever)
        listener.start()
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def get(url):
            conn.request("GET", url, headers={"Authorization": "Bearer test-token"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())

        try:
            status, first = get("/sessions/public/messages?limit=1")
            assert status == 200
            assert first["messages"][0]["content"] == "first"
            cursor = first["next_after_message_id"]
            status, second = get(f"/sessions/public/messages?limit=1&after_message_id={cursor}")
            assert status == 200
            assert second["messages"][0]["content"] == "second"
            assert second["next_after_message_id"] is None
            assert get("/sessions/private/messages")[0] == 404
        finally:
            conn.close()
            server.shutdown()
            listener.join()
