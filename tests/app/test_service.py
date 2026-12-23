import threading
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

from navi_agent.app import AppRequest, ApplicationService
from navi_agent.events import RuntimeEvent
from navi_agent.evolution import (
    DefaultSkillAdmissionValidator,
    EvolutionCandidate,
    EvalCase,
    NudgeReviewTriggerPolicy,
    FileSkillStore,
    SkillGovernanceService,
    SkillPromotionGate,
)
from navi_agent.runtime import (
    JsonPendingInteractionStore,
    Message,
    RuntimeMode,
    RuntimeResult,
    SessionGoal,
    SessionGoalStatus,
)
from navi_agent.telemetry import RuntimeTrace, ToolExecutionTrace


class FakeRuntime:
    def __init__(self) -> None:
        self.calls = []
        self.latest_trace = None
        self.session_traces = []
        self.result_messages = []
        self.goals = {}
        self.next_result = None

    def run_conversation(
        self,
        session_id,
        user_id,
        user_message,
        system_prompt=None,
        source="console",
        mode=RuntimeMode.ONLINE,
        event_subscribers=None,
        cancellation_token=None,
        resume_interaction=None,
        task_spec=None,
    ):
        self.calls.append(
            {
                "session_id": session_id,
                "user_id": user_id,
                "user_message": user_message,
                "system_prompt": system_prompt,
                "source": source,
                "mode": mode,
                "event_subscribers": event_subscribers,
                "cancellation_token": cancellation_token,
                "resume_interaction": resume_interaction,
                "task_spec": task_spec,
            }
        )
        return self.next_result or RuntimeResult(
            session_id=session_id,
            status="success",
            final_response="done",
            messages=list(self.result_messages),
        )

    def get_goal(self, session_id, user_id):
        return self.goals.get((session_id, user_id))

    def update_goal_status(self, session_id, user_id, status):
        goal = self.get_goal(session_id, user_id)
        if goal is None:
            return None
        updated = SessionGoal(
            session_id=goal.session_id,
            user_id=goal.user_id,
            objective=goal.objective,
            status=status,
            created_at=goal.created_at,
            updated_at=goal.updated_at,
        )
        self.goals[(session_id, user_id)] = updated
        return updated

    def get_latest_trace(self, session_id=None, user_id=None):
        return self.latest_trace

    def get_session_traces(self, session_id, user_id=None):
        return self.session_traces

    def get_user_traces(self, user_id):
        return [
            trace
            for trace in self.session_traces
            if trace.user_id == user_id
        ]


class FakeCandidateStore:
    def __init__(self) -> None:
        self.items = []

    def add(self, candidate) -> None:
        self.items.append(candidate)

    def save(self, candidate) -> None:
        for index, existing in enumerate(self.items):
            if existing.candidate_id == candidate.candidate_id:
                self.items[index] = candidate
                return
        raise ValueError(f"candidate not found: {candidate.candidate_id}")

    def list_recent(self, limit=None):
        items = list(reversed(self.items))
        if limit is None:
            return items
        return items[:limit]

    def get(self, candidate_id):
        for candidate in self.items:
            if candidate.candidate_id == candidate_id:
                return candidate
        return None

    def update_status(self, candidate_id, status, review_note=None):
        candidate = self.get(candidate_id)
        if candidate is None:
            return None
        candidate.status = status
        candidate.review_note = review_note
        return candidate


class FakeEvalCaseStore:
    def __init__(self) -> None:
        self.items = []

    def add(self, eval_case) -> None:
        self.items.append(eval_case)

    def list_recent(self, limit=None):
        items = list(reversed(self.items))
        if limit is None:
            return items
        return items[:limit]


class FakePromptOverlayStore:
    def __init__(self) -> None:
        self.text = None
        self.rollback_calls = []

    def get(self):
        return self.text

    def append_candidate(self, candidate):
        self.text = f"overlay for {candidate.candidate_id}"
        return self.text

    def rollback_candidate(self, candidate_id):
        self.rollback_calls.append(candidate_id)
        self.text = None
        return True


class FakeSkillStore:
    def __init__(self) -> None:
        self.items = {}

    def create(self, *, name, content):
        self.items[name] = content
        return type(
            "FakeSkillRecord",
            (),
            {
                "name": name,
                "content": content,
            },
        )()

    def get(self, name):
        content = self.items.get(name)
        if content is None:
            return None
        return type(
            "FakeSkillRecord",
            (),
            {
                "name": name,
                "content": content,
            },
        )()

    def update(self, *, name, content):
        if name not in self.items:
            return None
        self.items[name] = content
        return type(
            "FakeSkillRecord",
            (),
            {
                "name": name,
                "content": content,
            },
        )()

    def append_to_section(self, *, name, section, content):
        if name not in self.items:
            return None
        current = self.items[name].rstrip()
        self.items[name] = f"{current}\n\n{section}\n\n{content}\n"
        return type(
            "FakeSkillRecord",
            (),
            {
                "name": name,
                "content": self.items[name],
            },
        )()

    def remove(self, name):
        return self.items.pop(name, None) is not None


class FakeSkillProvenanceStore:
    def __init__(self) -> None:
        self.records = []
        self.removed = []

    def mark_agent_created(self, *, skill_name, candidate):
        self.records.append((skill_name, candidate.candidate_id))

    def remove(self, skill_name):
        self.removed.append(skill_name)
        return True


class FakeSkillUsageStore:
    def __init__(self) -> None:
        self.created = []
        self.updated = []
        self.archived = []

    def record_create(self, skill_name):
        self.created.append(skill_name)

    def record_update(self, skill_name):
        self.updated.append(skill_name)

    def record_archive(self, skill_name):
        self.archived.append(skill_name)


class FakeReviewRunStore:
    def __init__(self) -> None:
        self.records = []

    def add(self, record) -> None:
        self.records.append(record)


class FakeReviewAgentService:
    def __init__(
        self,
        unblock_event: threading.Event | None = None,
        tool_results: list | None = None,
    ) -> None:
        self.unblock_event = unblock_event
        self.reviewed_calls = []
        self.tool_results = tool_results

    def review_and_write(
        self,
        evidence,
        *,
        review_memory,
        review_skill,
        review_run_id,
    ):
        self.reviewed_calls.append(
            {
                "evidence": evidence,
                "review_memory": review_memory,
                "review_skill": review_skill,
                "review_run_id": review_run_id,
            }
        )
        if self.unblock_event is not None:
            self.unblock_event.wait(timeout=2)
        return RuntimeResult(
            session_id="review:s1",
            status="success",
            final_response="done",
            tool_results=self.tool_results or [
                type(
                    "FakeToolResult",
                    (),
                    {
                        "name": "memory",
                        "status": "success",
                        "structured_content": {
                            "action": "add",
                            "target": "user",
                            "kind": "preference",
                            "content": "用户喜欢简洁直接。",
                        },
                    },
                )()
            ],
        )


class FailingReviewAgentService:
    def review_and_write(
        self,
        evidence,
        *,
        review_memory,
        review_skill,
        review_run_id,
    ):
        raise RuntimeError("review failed")


class RejectingBackgroundReviewWorker:
    def submit(self, *args, **kwargs):
        return False


class ApplicationServiceTests(unittest.TestCase):
    def test_run_state_is_queryable_while_request_is_active(self) -> None:
        started = Event()
        release = Event()

        class LifecycleRuntime(FakeRuntime):
            def run_conversation(self, session_id, user_id, user_message, **kwargs):
                subscribers = kwargs["event_subscribers"]
                run_id = uuid4().hex
                event = RuntimeEvent(
                    session_id=session_id,
                    user_id=user_id,
                    run_id=run_id,
                    sequence=1,
                    kind="observation",
                    source="runtime",
                    name="runtime.started",
                )
                for subscriber in subscribers:
                    subscriber.handle(event)
                started.set()
                release.wait(1)
                completed = RuntimeEvent(
                    session_id=session_id,
                    user_id=user_id,
                    run_id=run_id,
                    sequence=2,
                    kind="observation",
                    source="runtime",
                    name="runtime.completed",
                    metadata={"status": "success"},
                )
                for subscriber in subscribers:
                    subscriber.handle(completed)
                return RuntimeResult(
                    session_id=session_id,
                    status="success",
                    final_response="done",
                )

        service = ApplicationService(runtime=LifecycleRuntime())
        worker = Thread(
            target=lambda: service.handle(
                AppRequest(session_id="s1", user_id="u1", message="hello")
            )
        )

        worker.start()
        self.assertTrue(started.wait(1))
        self.assertEqual(service.get_run_state("s1").status, "running")
        release.set()
        worker.join(1)

        self.assertFalse(worker.is_alive())
        self.assertEqual(service.get_run_state("s1").status, "completed")

    def test_expired_interaction_is_published_and_queryable(self) -> None:
        class Subscriber:
            def __init__(self) -> None:
                self.events = []

            def handle(self, event) -> None:
                self.events.append(event)

        with tempfile.TemporaryDirectory() as tmpdir:
            interaction_store = JsonPendingInteractionStore(
                Path(tmpdir) / "pending.json",
                ttl=timedelta(seconds=-1),
            )
            interaction_store.create(
                session_id="s1",
                user_id="u1",
                kind="approval",
                prompt="Approve?",
                run_id="origin-run",
            )
            subscriber = Subscriber()
            service = ApplicationService(
                runtime=FakeRuntime(),
                interaction_store=interaction_store,
            )

            service.handle(
                AppRequest(session_id="s1", user_id="u1", message="hello"),
                event_subscribers=[subscriber],
            )

        expired = next(
            event for event in subscriber.events if event.name == "runtime.interaction_expired"
        )
        self.assertEqual(expired.metadata["origin_run_id"], "origin-run")
        self.assertEqual(service.get_run_state("s1").status, "expired")

    def test_user_reply_resolves_pending_clarification_before_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            interaction_store = JsonPendingInteractionStore(Path(tmpdir) / "pending.json")
            interaction_store.create(
                session_id="s1",
                user_id="u1",
                kind="clarification",
                prompt="Which environment?",
            )
            service = ApplicationService(
                runtime=FakeRuntime(),
                interaction_store=interaction_store,
            )

            service.handle(AppRequest(session_id="s1", user_id="u1", message="staging"))

            self.assertIsNone(interaction_store.get_pending("s1"))

    def test_cancelled_run_does_not_generate_evolution_candidates(self) -> None:
        class CancelledRuntime(FakeRuntime):
            def run_conversation(self, *args, **kwargs):
                result = super().run_conversation(*args, **kwargs)
                result.status = "cancelled"
                return result

        runtime = CancelledRuntime()
        candidate_store = FakeCandidateStore()
        service = ApplicationService(runtime=runtime, candidate_store=candidate_store)

        service.handle(AppRequest(session_id="s1", user_id="u1", message="stop"))

        self.assertEqual(candidate_store.items, [])

    def test_handle_uses_existing_session_id(self) -> None:
        runtime = FakeRuntime()
        service = ApplicationService(runtime=runtime)

        result = service.handle(
            AppRequest(
                session_id="s1",
                user_id="u1",
                message="hello",
            )
        )

        self.assertEqual(result.session_id, "s1")
        self.assertEqual(runtime.calls[0]["source"], "console")
        self.assertIs(runtime.calls[0]["mode"], RuntimeMode.ONLINE)
        self.assertEqual(runtime.calls[0]["session_id"], "s1")

    def test_active_goal_becomes_the_turn_objective_and_verified_result_completes_it(self) -> None:
        runtime = FakeRuntime()
        runtime.goals[("s1", "u1")] = SessionGoal(
            session_id="s1",
            user_id="u1",
            objective="Ship the feature",
            status=SessionGoalStatus.ACTIVE,
            created_at=0,
            updated_at=0,
        )
        runtime.next_result = RuntimeResult(
            session_id="s1",
            status="success",
            final_response="done",
            completion_verified=True,
        )
        service = ApplicationService(runtime=runtime)

        service.handle(AppRequest(session_id="s1", user_id="u1", message="Run focused tests"))

        task_spec = runtime.calls[0]["task_spec"]
        self.assertEqual(task_spec.objective, "Ship the feature")
        self.assertEqual(task_spec.constraints, ("Current turn request: Run focused tests",))
        self.assertEqual(
            runtime.get_goal("s1", "u1").status,
            SessionGoalStatus.COMPLETE,
        )

    def test_unverified_success_does_not_complete_an_active_goal(self) -> None:
        runtime = FakeRuntime()
        runtime.goals[("s1", "u1")] = SessionGoal(
            session_id="s1",
            user_id="u1",
            objective="Ship the feature",
            status=SessionGoalStatus.ACTIVE,
            created_at=0,
            updated_at=0,
        )
        runtime.next_result = RuntimeResult(
            session_id="s1",
            status="success",
            final_response="Everything is complete.",
            completion_verified=False,
        )
        service = ApplicationService(runtime=runtime)

        service.handle(AppRequest(session_id="s1", user_id="u1", message="Summarize progress"))

        self.assertEqual(
            runtime.get_goal("s1", "u1").status,
            SessionGoalStatus.ACTIVE,
        )

    def test_handle_generates_session_id_when_missing(self) -> None:
        runtime = FakeRuntime()
        service = ApplicationService(runtime=runtime)

        result = service.handle(AppRequest(user_id="u1", message="hello"))

        self.assertTrue(result.session_id)
        self.assertEqual(runtime.calls[0]["session_id"], result.session_id)

    def test_handle_uses_default_system_prompt(self) -> None:
        runtime = FakeRuntime()
        service = ApplicationService(
            runtime=runtime,
            default_system_prompt="system",
        )

        service.handle(AppRequest(user_id="u1", message="hello"))

        self.assertEqual(runtime.calls[0]["system_prompt"], "system")

    def test_handle_forwards_request_event_subscribers(self) -> None:
        runtime = FakeRuntime()
        service = ApplicationService(runtime=runtime)
        subscriber = object()

        service.handle(
            AppRequest(user_id="u1", message="hello"),
            event_subscribers=[subscriber],
        )

        self.assertIs(runtime.calls[0]["event_subscribers"][-1], subscriber)

    def test_get_latest_trace_delegates_to_runtime(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="hello",
            final_response="done",
            status="success",
            trace_id="trace-1",
        )
        service = ApplicationService(runtime=runtime)

        trace = service.get_latest_trace(session_id="s1", user_id="u1")

        self.assertEqual(trace.trace_id, "trace-1")

    def test_get_session_traces_delegates_to_runtime(self) -> None:
        runtime = FakeRuntime()
        runtime.session_traces = [
            RuntimeTrace(
                session_id="s1",
                user_id="u1",
                user_message="hello",
                final_response="done",
                status="success",
                trace_id="trace-1",
            )
        ]
        service = ApplicationService(runtime=runtime)

        traces = service.get_session_traces("s1", user_id="u1")

        self.assertEqual(len(traces), 1)
        self.assertEqual(traces[0].trace_id, "trace-1")

    def test_handle_auto_adds_eval_case_candidate_from_trace(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="hello",
            final_response="",
            status="failed",
            trace_id="trace-1",
            error_count=1,
        )
        candidate_store = FakeCandidateStore()
        service = ApplicationService(
            runtime=runtime,
            candidate_store=candidate_store,
        )

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))

        self.assertEqual(len(candidate_store.items), 1)
        candidate = candidate_store.items[0]
        self.assertEqual(candidate.target, "eval_case")
        self.assertEqual(candidate.metadata["trace_id"], "trace-1")
        self.assertEqual(candidate.metadata["session_id"], "s1")

    def test_eval_mode_does_not_generate_learning_candidates(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="hello",
            final_response="",
            status="failed",
            trace_id="trace-1",
            error_count=1,
        )
        candidate_store = FakeCandidateStore()
        service = ApplicationService(runtime=runtime, candidate_store=candidate_store)

        service.handle(
            AppRequest(
                user_id="u1",
                message="hello",
                session_id="s1",
                mode=RuntimeMode.EVAL,
            )
        )

        self.assertEqual(candidate_store.items, [])
        self.assertIs(runtime.calls[0]["mode"], RuntimeMode.EVAL)

    def test_handle_does_not_use_legacy_skill_candidate_fallback(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="Summarize README and run tests",
            final_response="done",
            status="success",
            trace_id="trace-1",
            tool_executions=[
                ToolExecutionTrace(
                    iteration=1,
                    tool_call_id="call-1",
                    tool_name="read_file",
                    status="success",
                )
            ],
        )
        candidate_store = FakeCandidateStore()
        service = ApplicationService(
            runtime=runtime,
            candidate_store=candidate_store,
        )

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))

        skill_candidates = [
            candidate for candidate in candidate_store.items if candidate.target == "skill"
        ]
        self.assertEqual(skill_candidates, [])

    def test_handle_skips_skill_candidate_when_skill_exists(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="Summarize README and run tests",
            final_response="done",
            status="success",
            trace_id="trace-1",
            tool_executions=[
                ToolExecutionTrace(
                    iteration=1,
                    tool_call_id="call-1",
                    tool_name="read_file",
                    status="success",
                )
            ],
        )
        candidate_store = FakeCandidateStore()
        skill_store = FakeSkillStore()
        skill_store.create(
            name="learned-summarize-readme-and-run-tests",
            content="# Existing Skill\n",
        )
        service = ApplicationService(
            runtime=runtime,
            candidate_store=candidate_store,
            skill_store=skill_store,
        )

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))

        self.assertEqual(
            [candidate.target for candidate in candidate_store.items],
            [],
        )

    def test_handle_runs_memory_review_agent_in_background(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="记住：我喜欢简洁直接",
            final_response="已记住。",
            status="success",
            trace_id="trace-1",
        )
        unblock_review = threading.Event()
        review_agent_service = FakeReviewAgentService(unblock_event=unblock_review)
        review_run_store = FakeReviewRunStore()
        runtime.result_messages = [
            Message(role="user", content="记住：我喜欢简洁直接"),
            Message(role="assistant", content="已记住。"),
        ]
        service = ApplicationService(
            runtime=runtime,
            candidate_store=FakeCandidateStore(),
            review_agent_service=review_agent_service,
            review_run_store=review_run_store,
            review_trigger_policy=NudgeReviewTriggerPolicy(
                memory_turn_interval=1,
                skill_tool_interval=0,
            ),
        )

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))

        status = service.get_background_review_status()
        self.assertIsNotNone(status)
        self.assertEqual(status.submitted_count, 1)
        unblock_review.set()
        service.wait_for_background_reviews()
        self.assertEqual(len(review_agent_service.reviewed_calls), 1)
        call = review_agent_service.reviewed_calls[0]
        self.assertTrue(call["review_memory"])
        self.assertFalse(call["review_skill"])
        self.assertEqual(call["evidence"].messages_snapshot, runtime.result_messages)
        self.assertEqual(len(review_run_store.records), 1)
        review_run = review_run_store.records[0]
        self.assertEqual(review_run.session_id, "s1")
        self.assertEqual(review_run.trace_id, "trace-1")
        self.assertTrue(review_run.review_memory)
        self.assertFalse(review_run.review_skill)
        self.assertEqual(review_run.review_session_id, "review:s1")
        self.assertEqual(review_run.memory_writes[0]["target"], "user")
        self.assertEqual(review_run.tool_results[0].name, "memory")
        self.assertEqual(review_run.review_run_id, call["review_run_id"])

    def test_successful_review_enqueue_acknowledges_skill_watermark(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="Inspect README",
            final_response="done",
            status="success",
            trace_id="trace-1",
            tool_executions=[
                ToolExecutionTrace(
                    iteration=1,
                    tool_call_id="call-1",
                    tool_name="skill_view",
                    status="success",
                )
            ],
        )
        runtime.result_messages = [
            Message(role="user", content="Inspect README"),
            Message(role="assistant", content="done"),
        ]
        unblock_review = threading.Event()
        policy = NudgeReviewTriggerPolicy(
            memory_turn_interval=0,
            skill_tool_interval=1,
        )
        service = ApplicationService(
            runtime=runtime,
            candidate_store=FakeCandidateStore(),
            review_agent_service=FakeReviewAgentService(unblock_event=unblock_review),
            review_trigger_policy=policy,
        )

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))

        self.assertEqual(policy.tool_executions_since_skill, 0)
        unblock_review.set()
        service.wait_for_background_reviews()

    def test_failed_review_enqueue_preserves_skill_watermark(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="Inspect README",
            final_response="done",
            status="success",
            trace_id="trace-1",
            tool_executions=[
                ToolExecutionTrace(
                    iteration=1,
                    tool_call_id="call-1",
                    tool_name="skill_view",
                    status="success",
                )
            ],
        )
        policy = NudgeReviewTriggerPolicy(
            memory_turn_interval=0,
            skill_tool_interval=1,
        )
        service = ApplicationService(
            runtime=runtime,
            candidate_store=FakeCandidateStore(),
            review_agent_service=FakeReviewAgentService(),
            review_trigger_policy=policy,
        )
        service._background_skill_review = RejectingBackgroundReviewWorker()

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))

        self.assertEqual(policy.tool_executions_since_skill, 1)

    def test_background_review_records_admitted_skill_draft(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="Summarize README",
            final_response="done",
            status="success",
            trace_id="trace-1",
            tool_executions=[
                ToolExecutionTrace(
                    iteration=1,
                    tool_call_id="call-1",
                    tool_name="read_file",
                    status="success",
                )
            ],
        )
        runtime.result_messages = [
            Message(role="user", content="Summarize README"),
            Message(role="assistant", content="done"),
        ]
        tool_result = type(
            "FakeToolResult",
            (),
            {
                "name": "skill_manage",
                "status": "success",
                "structured_content": {
                    "action": "draft_create",
                    "draft_id": "draft-1",
                    "skill_name": "readme-summary",
                    "admission_status": "candidate",
                },
            },
        )()
        review_agent = FakeReviewAgentService(tool_results=[tool_result])
        review_run_store = FakeReviewRunStore()
        provenance_store = FakeSkillProvenanceStore()
        usage_store = FakeSkillUsageStore()
        service = ApplicationService(
            runtime=runtime,
            candidate_store=FakeCandidateStore(),
            review_agent_service=review_agent,
            review_run_store=review_run_store,
            skill_provenance_store=provenance_store,
            skill_usage_store=usage_store,
            review_trigger_policy=NudgeReviewTriggerPolicy(skill_tool_interval=1),
        )

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))
        service.wait_for_background_reviews()

        self.assertEqual(usage_store.created, [])
        self.assertEqual(provenance_store.records, [])
        self.assertEqual(
            review_run_store.records[0].skill_writes[0]["admission_status"],
            "candidate",
        )

    def test_handle_hydrates_memory_trigger_from_user_traces(self) -> None:
        runtime = FakeRuntime()
        runtime.session_traces = [
            RuntimeTrace(
                session_id="previous-session",
                user_id="u1",
                user_message="previous",
                final_response="done",
                status="success",
                trace_id="trace-0",
            )
        ]
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="current",
            final_response="done",
            status="success",
            trace_id="trace-1",
        )
        review_agent_service = FakeReviewAgentService()
        runtime.result_messages = [
            Message(role="user", content="current"),
            Message(role="assistant", content="done"),
        ]
        service = ApplicationService(
            runtime=runtime,
            candidate_store=FakeCandidateStore(),
            review_agent_service=review_agent_service,
            review_trigger_policy=NudgeReviewTriggerPolicy(
                memory_turn_interval=2,
                skill_tool_interval=0,
            ),
        )

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))
        service.wait_for_background_reviews()

        self.assertEqual(len(review_agent_service.reviewed_calls), 1)
        self.assertTrue(review_agent_service.reviewed_calls[0]["review_memory"])

    def test_background_review_records_failed_run(self) -> None:
        runtime = FakeRuntime()
        runtime.latest_trace = RuntimeTrace(
            session_id="s1",
            user_id="u1",
            user_message="current",
            final_response="done",
            status="success",
            trace_id="trace-1",
        )
        runtime.result_messages = [
            Message(role="user", content="current"),
            Message(role="assistant", content="done"),
        ]
        review_run_store = FakeReviewRunStore()
        service = ApplicationService(
            runtime=runtime,
            candidate_store=FakeCandidateStore(),
            review_agent_service=FailingReviewAgentService(),
            review_run_store=review_run_store,
            review_trigger_policy=NudgeReviewTriggerPolicy(
                memory_turn_interval=1,
                skill_tool_interval=0,
            ),
        )

        service.handle(AppRequest(user_id="u1", message="hello", session_id="s1"))
        service.wait_for_background_reviews()

        self.assertEqual(len(review_run_store.records), 1)
        self.assertEqual(review_run_store.records[0].status, "error")
        self.assertEqual(review_run_store.records[0].error, "review failed")
        status = service.get_background_review_status()
        self.assertIsNotNone(status)
        self.assertEqual(status.failed_count, 1)

    def test_add_and_list_candidates_use_store(self) -> None:
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=FakeCandidateStore(),
        )
        candidate = EvolutionCandidate(
            target="prompt",
            summary="Review prompt",
            rationale="Need better final answer",
            status="accepted",
        )

        service.add_candidate(candidate)

        items = service.list_candidates(limit=10)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].summary, "Review prompt")

    def test_add_candidate_supersedes_older_candidate_in_same_scope(self) -> None:
        store = FakeCandidateStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=store,
        )
        older = EvolutionCandidate(
            target="prompt",
            summary="Old prompt candidate",
            rationale="Need better answer",
            metadata={
                "workflow_name": "agent-healthcheck",
                "task_name": "runtime-trace-check",
            },
        )
        newer = EvolutionCandidate(
            target="prompt",
            summary="New prompt candidate",
            rationale="Need even better answer",
            metadata={
                "workflow_name": "agent-healthcheck",
                "task_name": "runtime-trace-check",
            },
        )

        service.add_candidate(older)
        service.add_candidate(newer)

        updated_older = service.get_candidate(older.candidate_id)
        updated_newer = service.get_candidate(newer.candidate_id)
        self.assertIsNotNone(updated_older)
        self.assertIsNotNone(updated_newer)
        self.assertEqual(updated_older.status, "superseded")
        self.assertEqual(updated_older.review_note, f"superseded by {newer.candidate_id}")
        self.assertEqual(updated_newer.status, "pending")

    def test_add_candidate_does_not_supersede_different_scope(self) -> None:
        store = FakeCandidateStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=store,
        )
        older = EvolutionCandidate(
            target="prompt",
            summary="Old prompt candidate",
            rationale="Need better answer",
            metadata={
                "workflow_name": "agent-healthcheck",
                "task_name": "runtime-trace-check",
            },
        )
        newer = EvolutionCandidate(
            target="prompt",
            summary="Different step candidate",
            rationale="Need better search",
            metadata={
                "workflow_name": "agent-healthcheck",
                "task_name": "workspace-search",
            },
        )

        service.add_candidate(older)
        service.add_candidate(newer)

        updated_older = service.get_candidate(older.candidate_id)
        self.assertIsNotNone(updated_older)
        self.assertEqual(updated_older.status, "pending")

    def test_add_candidate_supersedes_older_skill_candidate_with_same_name(self) -> None:
        store = FakeCandidateStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=store,
        )
        older = EvolutionCandidate(
            target="skill",
            summary="Old skill",
            rationale="Reusable procedure",
            metadata={"skill_name": "readme-summary"},
        )
        newer = EvolutionCandidate(
            target="skill",
            summary="New skill",
            rationale="Reusable procedure",
            metadata={"skill_name": "readme-summary"},
        )

        service.add_candidate(older)
        service.add_candidate(newer)

        updated_older = service.get_candidate(older.candidate_id)
        updated_newer = service.get_candidate(newer.candidate_id)
        self.assertIsNotNone(updated_older)
        self.assertIsNotNone(updated_newer)
        self.assertEqual(updated_older.status, "superseded")
        self.assertEqual(updated_newer.status, "pending")

    def test_add_candidate_archives_validated_candidate_in_same_scope(self) -> None:
        store = FakeCandidateStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=store,
        )
        validated = EvolutionCandidate(
            target="prompt",
            summary="Validated prompt candidate",
            rationale="Worked before",
            status="verified",
            metadata={
                "workflow_name": "agent-healthcheck",
                "task_name": "runtime-trace-check",
            },
        )
        newer = EvolutionCandidate(
            target="prompt",
            summary="New prompt candidate",
            rationale="Need new attempt",
            metadata={
                "workflow_name": "agent-healthcheck",
                "task_name": "runtime-trace-check",
            },
        )

        service.add_candidate(validated)
        service.add_candidate(newer)

        archived = service.get_candidate(validated.candidate_id)
        current = service.get_candidate(newer.candidate_id)
        self.assertIsNotNone(archived)
        self.assertIsNotNone(current)
        self.assertEqual(archived.status, "archived")
        self.assertEqual(
            archived.review_note,
            f"archived when new candidate {newer.candidate_id} entered scope",
        )
        self.assertEqual(current.status, "pending")

    def test_validated_candidate_archives_older_validated_candidate_in_same_scope(self) -> None:
        store = FakeCandidateStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=store,
        )
        older = EvolutionCandidate(
            target="prompt",
            summary="Older validated prompt candidate",
            rationale="Old result",
            status="no_improvement",
            metadata={
                "workflow_name": "agent-healthcheck",
                "task_name": "runtime-trace-check",
            },
        )
        newer = EvolutionCandidate(
            target="prompt",
            summary="Newer prompt candidate",
            rationale="New result",
            metadata={
                "workflow_name": "agent-healthcheck",
                "task_name": "runtime-trace-check",
            },
        )

        service.add_candidate(older)
        service.add_candidate(newer)
        updated = service.update_candidate_status(newer.candidate_id, "verified", review_note="validated")

        self.assertIsNotNone(updated)
        archived = service.get_candidate(older.candidate_id)
        current = service.get_candidate(newer.candidate_id)
        self.assertIsNotNone(archived)
        self.assertIsNotNone(current)
        self.assertEqual(archived.status, "archived")
        self.assertEqual(
            archived.review_note,
            f"archived when new candidate {newer.candidate_id} entered scope",
        )
        self.assertEqual(current.status, "verified")

    def test_update_candidate_status_uses_store(self) -> None:
        store = FakeCandidateStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=store,
        )
        candidate = EvolutionCandidate(
            target="prompt",
            summary="Review prompt",
            rationale="Need better final answer",
        )
        service.add_candidate(candidate)

        updated = service.update_candidate_status(candidate.candidate_id, "accepted", review_note="good")

        self.assertIsNotNone(updated)
        self.assertEqual(updated.status, "accepted")
        self.assertEqual(updated.review_note, "good")

    def test_apply_prompt_candidate_stays_staged(self) -> None:
        overlay_store = FakePromptOverlayStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=FakeCandidateStore(),
            prompt_overlay_store=overlay_store,
        )
        candidate = EvolutionCandidate(
            target="prompt",
            summary="Review prompt",
            rationale="Need better final answer",
            status="accepted",
        )
        service.add_candidate(candidate)

        updated = service.apply_candidate(candidate.candidate_id, review_note="applied")

        self.assertIsNotNone(updated)
        self.assertEqual(updated.status, "staged")
        self.assertEqual(updated.review_note, "applied")
        self.assertIsNone(overlay_store.text)

    def test_apply_skill_candidate_uses_skill_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            skill_store = FileSkillStore(Path(tmpdir))
            governance = SkillGovernanceService(
                skill_store,
                gate=SkillPromotionGate(
                    required_suites=("draft_validation", "content_regression"),
                ),
            )
            provenance_store = FakeSkillProvenanceStore()
            usage_store = FakeSkillUsageStore()
            service = ApplicationService(
                runtime=FakeRuntime(),
                candidate_store=FakeCandidateStore(),
                skill_store=skill_store,
                skill_governance=governance,
                skill_admission_validator=DefaultSkillAdmissionValidator(),
                skill_provenance_store=provenance_store,
                skill_usage_store=usage_store,
            )
            candidate = EvolutionCandidate(
                target="skill",
                summary="Create skill",
                rationale="Reusable procedure",
                status="accepted",
                metadata={
                    "skill_name": "readme-summary",
                    "skill_content": (
                        "---\nname: readme-summary\n"
                        "description: Summarize README files.\n"
                        "category: coding\n---\n\n"
                        "# README Summary\n\n"
                        "## When To Use\n\nUse for README tasks.\n\n"
                        "## Procedure\n\n- Read README.\n"
                    ),
                },
            )
            service.add_candidate(candidate)

            updated = service.apply_candidate(candidate.candidate_id)

            self.assertIsNotNone(updated)
            self.assertEqual(updated.status, "staged")
            self.assertIn("admitted skill draft", updated.review_note)
            self.assertIsNone(skill_store.get("readme-summary"))
            self.assertTrue(candidate.metadata["draft_id"])
            self.assertEqual(provenance_store.records, [])
            self.assertEqual(usage_store.created, [])

    def test_apply_unsupported_candidate_is_rejected(self) -> None:
        overlay_store = FakePromptOverlayStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=FakeCandidateStore(),
            prompt_overlay_store=overlay_store,
        )
        candidate = EvolutionCandidate(
            target="tooling",
            summary="Review tooling",
            rationale="Need better tool selection",
            status="accepted",
        )
        service.add_candidate(candidate)

        updated = service.apply_candidate(candidate.candidate_id)

        self.assertIsNone(updated)
        self.assertIsNone(overlay_store.text)

    def test_rollback_staged_skill_candidate_discards_only_draft(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            skill_store = FileSkillStore(Path(tmpdir))
            governance = SkillGovernanceService(
                skill_store,
                gate=SkillPromotionGate(
                    required_suites=("draft_validation", "content_regression"),
                ),
            )
            provenance_store = FakeSkillProvenanceStore()
            usage_store = FakeSkillUsageStore()
            service = ApplicationService(
                runtime=FakeRuntime(),
                candidate_store=FakeCandidateStore(),
                skill_store=skill_store,
                skill_governance=governance,
                skill_admission_validator=DefaultSkillAdmissionValidator(),
                skill_provenance_store=provenance_store,
                skill_usage_store=usage_store,
            )
            candidate = EvolutionCandidate(
                target="skill",
                summary="Create skill",
                rationale="Reusable procedure",
                status="accepted",
                metadata={
                    "skill_name": "readme-summary",
                    "skill_content": (
                        "---\nname: readme-summary\n"
                        "description: Summarize README files.\n"
                        "category: coding\n---\n\n"
                        "# README Summary\n\n"
                        "## When To Use\n\nUse for README tasks.\n\n"
                        "## Procedure\n\n- Read README.\n"
                    ),
                },
            )
            service.add_candidate(candidate)
            service.apply_candidate(candidate.candidate_id)

            updated = service.rollback_candidate(
                candidate.candidate_id,
                review_note="gate failed",
            )

            self.assertIsNotNone(updated)
            self.assertEqual(updated.status, "regressed_after_apply")
            self.assertEqual(updated.review_note, "gate failed")
            self.assertIsNone(skill_store.get("readme-summary"))
            self.assertEqual(provenance_store.removed, [])
            self.assertEqual(usage_store.archived, [])

    def test_apply_candidate_requires_human_acceptance(self) -> None:
        overlay_store = FakePromptOverlayStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=FakeCandidateStore(),
            prompt_overlay_store=overlay_store,
        )
        candidate = EvolutionCandidate(
            target="prompt",
            summary="Review prompt",
            rationale="Need better final answer",
        )
        service.add_candidate(candidate)

        updated = service.apply_candidate(candidate.candidate_id)

        self.assertIsNone(updated)
        self.assertIsNone(overlay_store.text)
        self.assertEqual(service.get_candidate(candidate.candidate_id).status, "pending")

    def test_rollback_prompt_candidate_deactivates_overlay(self) -> None:
        overlay_store = FakePromptOverlayStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=FakeCandidateStore(),
            prompt_overlay_store=overlay_store,
        )
        candidate = EvolutionCandidate(
            target="prompt",
            summary="Review prompt",
            rationale="Need better final answer",
            status="accepted",
        )
        service.add_candidate(candidate)
        service.apply_candidate(candidate.candidate_id)

        updated = service.rollback_candidate(
            candidate.candidate_id,
            status="no_improvement",
        )

        self.assertIsNotNone(updated)
        self.assertEqual(updated.status, "no_improvement")
        self.assertIsNone(overlay_store.text)
        self.assertEqual(overlay_store.rollback_calls, [])
        self.assertEqual(updated.rollback.previous_status, "staged")

    def test_candidate_evaluation_verifies_improvement_and_keeps_gate_result(self) -> None:
        service, candidate, overlay_store = self._applied_prompt_candidate()
        eval_case = self._candidate_eval_case(baseline=0.7, candidate=0.9)

        updated = service.finalize_candidate_evaluation(
            candidate.candidate_id,
            eval_case,
            report_path="reports/gate-1",
        )

        self.assertIsNotNone(updated)
        self.assertEqual(updated.status, "verified")
        self.assertEqual(updated.gate_result.case_fingerprint, "sha256:cases")
        self.assertEqual(updated.gate_result.report_path, "reports/gate-1")
        self.assertIsNone(updated.rollback)
        self.assertIsNotNone(overlay_store.text)

    def test_candidate_evaluation_rolls_back_regression_with_evidence(self) -> None:
        service, candidate, overlay_store = self._applied_prompt_candidate()
        eval_case = self._candidate_eval_case(baseline=0.9, candidate=0.7)

        updated = service.finalize_candidate_evaluation(
            candidate.candidate_id,
            eval_case,
            report_path="reports/gate-2",
        )

        self.assertIsNotNone(updated)
        self.assertEqual(updated.status, "regressed_after_apply")
        self.assertEqual(updated.gate_result.score_delta, -0.2)
        self.assertIn("reports/gate-2", updated.rollback.reason)
        self.assertIsNone(overlay_store.text)
        self.assertEqual(overlay_store.rollback_calls, [])

    @staticmethod
    def _applied_prompt_candidate():
        overlay_store = FakePromptOverlayStore()
        service = ApplicationService(
            runtime=FakeRuntime(),
            candidate_store=FakeCandidateStore(),
            prompt_overlay_store=overlay_store,
        )
        candidate = EvolutionCandidate(
            target="prompt",
            summary="Review prompt",
            rationale="Need better final answer",
            status="accepted",
            metadata={"workflow_name": "agent-healthcheck"},
        )
        service.add_candidate(candidate)
        service.apply_candidate(candidate.candidate_id)
        return service, candidate, overlay_store

    @staticmethod
    def _candidate_eval_case(*, baseline: float, candidate: float) -> EvalCase:
        return EvalCase(
            workflow_name="agent-healthcheck",
            source_session_id="baseline-run",
            replay_session_id="candidate-run",
            source_average_score=baseline,
            replay_average_score=candidate,
            score_delta=round(candidate - baseline, 3),
            status="comparison",
            summary="comparison",
            metadata={
                "case_fingerprint": "sha256:cases",
                "correctness_passed": True,
            },
        )

    def test_add_and_list_eval_cases_use_store(self) -> None:
        service = ApplicationService(
            runtime=FakeRuntime(),
            eval_case_store=FakeEvalCaseStore(),
        )
        eval_case = EvalCase(
            workflow_name="agent-healthcheck",
            source_session_id="wf-1",
            replay_session_id="wf-2",
            source_average_score=1.0,
            replay_average_score=0.8,
            score_delta=-0.2,
            status="regressed",
            summary="Workflow replay regressed compared with the source run",
        )

        service.add_eval_case(eval_case)

        items = service.list_eval_cases(limit=10)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].workflow_name, "agent-healthcheck")


if __name__ == "__main__":
    unittest.main()


def test_duplicate_run_is_rejected_before_online_callbacks():
    import pytest

    from navi_agent.app.conversation_service import ConversationService

    before_calls = []
    request = AppRequest(user_id="user", session_id="session", message="hello")

    def before_run(session_id, user_id):
        before_calls.append((session_id, user_id))
        if len(before_calls) == 1:
            with pytest.raises(RuntimeError, match="already has an active run"):
                service.handle(request)

    runtime = FakeRuntime()
    service = ConversationService(runtime, before_online_run=before_run)
    service.handle(request)

    assert before_calls == [("session", "user")]
    assert len(runtime.calls) == 1
    assert not service.is_session_active("session")
