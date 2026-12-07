import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from threading import Event, Thread

from navi_agent.runtime import BackgroundTaskManager, ToolContext
from navi_agent.tools import BashTool


class BashToolTests(unittest.TestCase):
    def test_does_not_inherit_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir), default_timeout_seconds=5)
            with patch.dict(
                "os.environ",
                {"NAVI_API_KEY": "private", "NAVI_SAFE_VALUE": "visible"},
            ):
                result = tool.invoke(
                    command=(
                        "python -c 'import os; "
                        'print(os.getenv("NAVI_API_KEY", "missing")); '
                        'print(os.getenv("NAVI_SAFE_VALUE", "missing"))\''
                    )
                )

        self.assertEqual(result.status, "success")
        self.assertEqual(result.structured_content["stdout"], "missing\nvisible")

    def test_cancels_foreground_command(self) -> None:
        cancelled = Event()
        results = []
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir), default_timeout_seconds=10)
            started = time.monotonic()
            worker = Thread(
                target=lambda: results.append(
                    tool.invoke(
                        context=ToolContext(
                            session_id="s1",
                            user_id="u1",
                            iteration=1,
                            cancellation_requested=cancelled.is_set,
                        ),
                        command="python -c 'import time; time.sleep(10)'",
                    )
                )
            )

            worker.start()
            time.sleep(0.1)
            cancelled.set()
            worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(results[0].status, "error")
        self.assertEqual(results[0].content, "Command cancelled")
        self.assertTrue(results[0].structured_content["cancelled"])
        self.assertFalse(results[0].structured_content["timed_out"])

    def test_rejects_empty_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir))
            result = tool.invoke(command="   ")

        self.assertEqual(result.status, "error")
        self.assertIn("must not be empty", result.content)

    def test_executes_command_in_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir), default_timeout_seconds=5)
            result = tool.invoke(command="printf 'hello'")

        self.assertIn("exit_code: 0", result.content)
        self.assertIn("hello", result.content)
        self.assertEqual(result.structured_content["exit_code"], 0)

    def test_rejects_paths_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir))
            parent_dir = str(Path(tmpdir).parent)
            result = tool.invoke(command="pwd", cwd=parent_dir)

        self.assertIn("outside workspace", result.content)
        self.assertEqual(result.status, "error")

    def test_returns_timeout_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir), default_timeout_seconds=1, max_timeout_seconds=1)
            result = tool.invoke(command="python -c 'import time; time.sleep(2)'")

        self.assertEqual(result.status, "error")
        self.assertIn("timed out", result.content)
        self.assertTrue(result.structured_content["timed_out"])

    def test_yields_long_foreground_command_to_background(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = BackgroundTaskManager()
            tool = BashTool(root=Path(tmpdir), background_task_manager=manager)
            started = time.monotonic()
            result = tool.invoke(
                context=ToolContext(session_id="s1", user_id="u1", iteration=1),
                command=(
                    "python -c 'import time; "
                    'print("start", flush=True); time.sleep(0.3); print("done")\''
                ),
                yield_time_ms=50,
            )

            self.assertLess(time.monotonic() - started, 0.25)
            self.assertEqual(result.status, "success")
            self.assertTrue(result.structured_content["yielded"])
            self.assertFalse(result.structured_content["timed_out"])
            task_id = result.structured_content["task_id"]
            deadline = time.monotonic() + 2
            while manager.get(task_id, session_id="s1", user_id="u1").status not in {
                "succeeded",
                "failed",
            }:
                if time.monotonic() >= deadline:
                    self.fail("yielded command did not finish")
                time.sleep(0.01)
            task = manager.get(task_id, session_id="s1", user_id="u1")

        self.assertEqual(task.status, "succeeded")
        self.assertIn("start", task.result.content)
        self.assertIn("done", task.result.content)

    def test_explicit_timeout_applies_after_yield(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = BackgroundTaskManager()
            tool = BashTool(
                root=Path(tmpdir),
                max_timeout_seconds=1,
                background_task_manager=manager,
            )
            result = tool.invoke(
                context=ToolContext(session_id="s1", user_id="u1", iteration=1),
                command="python -c 'import time; time.sleep(2)'",
                timeout_seconds=1,
                yield_time_ms=50,
            )

            task_id = result.structured_content["task_id"]
            deadline = time.monotonic() + 2
            while manager.get(task_id, session_id="s1", user_id="u1").status not in {
                "succeeded",
                "failed",
            }:
                if time.monotonic() >= deadline:
                    self.fail("timed command did not finish")
                time.sleep(0.01)
            task = manager.get(task_id, session_id="s1", user_id="u1")

        self.assertEqual(task.status, "failed")
        self.assertTrue(task.result.structured_content["timed_out"])

    def test_cancels_yielded_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = BackgroundTaskManager()
            tool = BashTool(
                root=Path(tmpdir),
                default_timeout_seconds=10,
                background_task_manager=manager,
            )
            result = tool.invoke(
                context=ToolContext(session_id="s1", user_id="u1", iteration=1),
                command="python -c 'import time; time.sleep(10)'",
                yield_time_ms=50,
            )
            task_id = result.structured_content["task_id"]
            started = time.monotonic()

            self.assertTrue(manager.cancel(task_id, session_id="s1", user_id="u1"))
            deadline = time.monotonic() + 2
            while manager.get(task_id, session_id="s1", user_id="u1").status not in {
                "succeeded",
                "failed",
            }:
                if time.monotonic() >= deadline:
                    self.fail("cancelled command did not finish")
                time.sleep(0.01)
            task = manager.get(task_id, session_id="s1", user_id="u1")

        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(task.status, "failed")
        self.assertTrue(task.cancel_requested)
        self.assertTrue(task.result.structured_content["cancelled"])

    def test_retains_only_bounded_output_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(
                root=Path(tmpdir),
                default_timeout_seconds=5,
                max_output_chars=100,
            )
            result = tool.invoke(
                command="python -c 'print(\"x\" * 1000); print(\"END\")'",
            )

        stdout = result.structured_content["stdout"]
        self.assertEqual(result.status, "success")
        self.assertTrue(result.structured_content["truncated"])
        self.assertTrue(stdout.startswith("...<truncated>\n"))
        self.assertTrue(stdout.endswith("END"))
        self.assertLessEqual(len(stdout), 115)

    def test_streams_output_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            events = []
            tool = BashTool(root=Path(tmpdir), default_timeout_seconds=5)
            result = tool.invoke(
                context=ToolContext(
                    session_id="s1",
                    user_id="u1",
                    iteration=1,
                    emit_output=events.append,
                ),
                command="printf 'hello\\nworld\\n'",
            )

        self.assertEqual(result.status, "success")
        self.assertTrue(result.structured_content["streaming"])
        self.assertEqual([event["chunk"] for event in events], ["hello\n", "world\n"])

    def test_rejects_background_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir))
            result = tool.invoke(command="sleep 1 &")

        self.assertEqual(result.status, "error")
        self.assertIn("Background commands", result.content)

    def test_submits_background_command_without_blocking(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = BackgroundTaskManager()
            tool = BashTool(
                root=Path(tmpdir),
                default_timeout_seconds=5,
                background_task_manager=manager,
            )
            started = time.monotonic()
            result = tool.invoke(
                context=ToolContext(session_id="s1", user_id="u1", iteration=1),
                command="python -c 'import time; time.sleep(0.5); print(42)'",
                background=True,
            )

            self.assertLess(time.monotonic() - started, 0.25)
            self.assertEqual(result.status, "success")
            task_id = result.structured_content["task_id"]
            deadline = time.monotonic() + 2
            while manager.get(task_id, session_id="s1", user_id="u1").status not in {
                "succeeded",
                "failed",
            }:
                if time.monotonic() >= deadline:
                    self.fail("background command did not finish")
                time.sleep(0.01)
            task = manager.get(task_id, session_id="s1", user_id="u1")

        self.assertEqual(task.status, "succeeded")
        self.assertIn("42", task.result.content)

    def test_rejects_dangerous_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir))
            result = tool.invoke(command="sudo ls")

        self.assertEqual(result.status, "error")
        self.assertIn("not allowed", result.content)

    def test_rejects_read_only_command_path_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir))
            result = tool.invoke(command="find .. -type f | wc -l")

        self.assertEqual(result.status, "error")
        self.assertIn("outside workspace", result.content)

    def test_rejects_sort_input_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir))
            result = tool.invoke(command="sort /etc/passwd")

        self.assertEqual(result.status, "error")
        self.assertIn("outside workspace", result.content)

    def test_rejects_git_path_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir))
            result = tool.invoke(command="git diff --no-index /dev/null /etc/passwd")

        self.assertEqual(result.status, "error")
        self.assertIn("outside workspace", result.content)

    def test_allows_static_directory_change_within_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            child = root / "src"
            child.mkdir()
            tool = BashTool(root=root)

            result = tool.invoke(command="cd src && pwd")

        self.assertEqual(result.status, "success")
        self.assertEqual(
            Path(result.structured_content["stdout"]).resolve(),
            child.resolve(),
        )

    def test_rejects_directory_change_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tool = BashTool(root=Path(tmpdir))

            result = tool.invoke(command="cd .. && pwd")

        self.assertEqual(result.status, "error")
        self.assertIn("outside workspace", result.content)

    def test_validates_later_paths_from_effective_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            child = root / "a" / "b"
            child.mkdir(parents=True)
            tool = BashTool(root=root)

            result = tool.invoke(
                command="cd .. && cat ../../outside.txt",
                cwd=str(child),
            )

        self.assertEqual(result.status, "error")
        self.assertIn("outside workspace", result.content)

    def test_rejects_command_paths_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            tool = BashTool(root=root)
            result = tool.invoke(command="cat ../secret.txt")

        self.assertEqual(result.status, "error")
        self.assertIn("outside workspace", result.content)

    def test_rejects_commands_that_read_sensitive_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / ".env").write_text("TOKEN=private\n", encoding="utf-8")
            tool = BashTool(root=root)

            for command in ("cat .env", "head .env | wc -l"):
                with self.subTest(command=command):
                    result = tool.invoke(command=command)
                    self.assertEqual(result.status, "error")
                    self.assertEqual(
                        result.structured_content["reason"],
                        "sensitive_path",
                    )

    def test_rejects_sensitive_paths_in_long_option_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / ".env").write_text("TOKEN=private\n", encoding="utf-8")

            result = BashTool(root=root).invoke(
                command="grep --exclude-from=.env TOKEN README.md"
            )

        self.assertEqual(result.status, "error")
        self.assertEqual(result.structured_content["reason"], "sensitive_path")

    def test_allows_commands_that_read_environment_examples(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            (root / ".env.example").write_text("TOKEN=\n", encoding="utf-8")

            result = BashTool(root=root).invoke(command="cat .env.example")

        self.assertEqual(result.status, "success")


def test_streams_output_from_injected_shell_executor(tmp_path):
    from io import StringIO
    from unittest.mock import Mock

    executor = Mock()
    process = executor.start.return_value
    process.stdout = StringIO("from executor\n")
    process.stderr = StringIO("")
    process.poll.return_value = process.returncode = 0

    result = BashTool(root=tmp_path, executor=executor).invoke(command="echo demo")

    executor.start.assert_called_once_with("echo demo", tmp_path)
    executor.terminate.assert_not_called()
    assert result.structured_content["stdout"] == "from executor"
