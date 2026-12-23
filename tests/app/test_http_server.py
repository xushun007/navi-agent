import json
from http.client import HTTPConnection
from threading import Event, Thread
from unittest.mock import Mock

from navi_agent.app.http_server import create_server


def test_http_turn_submission_runs_after_request_closes():
    application = Mock()
    entered, release = Event(), Event()

    def handle(request):
        entered.set()
        assert release.wait(5)

    application.handle.side_effect = handle
    application.is_session_active.return_value = False

    with create_server(application, token="test-token", port=0) as server:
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
        finally:
            release.set()
            server.shutdown()
            listener.join()
