from navi_agent.runtime import ContextCompactionCheckpoint, Message, SQLiteSessionStore, SessionMetadata
from navi_agent.tooling import ToolContext
from navi_agent.tools.session_search_tool import SessionSearchTool


def _append(store, session, *contents: str) -> None:
    for index, content in enumerate(contents):
        role = "user" if index % 2 == 0 else "assistant"
        store.append(session, Message(role=role, content=content))


def test_discovery_returns_session_shape_with_actual_message_windows(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    session = store.load(
        "prior",
        "u1",
        metadata=SessionMetadata(source="weixin", model="model-1"),
    )
    _append(
        store,
        session,
        "Start database work",
        "Inspect the schema",
        "Use WAL for concurrent writes",
        "Add bounded lock retries",
        "Run the focused tests",
        "All tests passed",
    )
    tool = SessionSearchTool(store)

    result = tool.invoke(
        context=ToolContext(session_id="current", user_id="u1", iteration=1),
        query="concurrent writes",
        window=1,
    )
    recalled = result.structured_content["sessions"][0]

    assert result.status == "success"
    assert result.structured_content["mode"] == "discovery"
    assert recalled["session_id"] == "prior"
    assert recalled["lineage_id"] == "prior"
    assert recalled["title"] == "Start database work"
    assert recalled["source"] == "weixin"
    assert recalled["model"] == "model-1"
    assert recalled["matched_message"]["content"] == "Use WAL for concurrent writes"
    anchor = recalled["matched_message"]["id"]
    assert f"message_id={anchor}" in result.content
    assert "role=user" in result.content
    around = tool.invoke(
        context=ToolContext(session_id="current", user_id="u1", iteration=1),
        session_id="prior", around_message_id=anchor, window=1,
    )
    assert "Inspect the schema" in around.content
    assert "Add bounded lock retries" in around.content
    assert "[[concurrent]]" in recalled["highlighted_snippet"]
    assert [item["content"] for item in recalled["beginning"]] == [
        "Start database work",
        "Inspect the schema",
    ]
    assert [item["content"] for item in recalled["window"]] == [
        "Inspect the schema",
        "Use WAL for concurrent writes",
        "Add bounded lock retries",
    ]
    assert [item["content"] for item in recalled["ending"]] == [
        "Run the focused tests",
        "All tests passed",
    ]
    assert recalled["messages_before"] == 1
    assert recalled["messages_after"] == 2


def test_discovery_supports_chinese_and_deduplicates_session_lineage(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    parent = store.load("parent", "u1")
    child = store.load(
        "child",
        "u1",
        metadata=SessionMetadata(parent_session_id="parent"),
    )
    other = store.load("other", "u1")
    _append(store, parent, "讨论微信网关重连策略")
    _append(store, child, "微信网关需要指数退避")
    _append(store, other, "另一个微信网关部署记录")
    tool = SessionSearchTool(store)

    result = tool.invoke(
        context=ToolContext(session_id="current", user_id="u1", iteration=1),
        query="微信网关",
        limit=10,
    )

    sessions = result.structured_content["sessions"]
    assert len(sessions) == 2
    assert {item["lineage_id"] for item in sessions} == {"parent", "other"}


def test_discovery_relaxes_only_when_no_eligible_strict_match(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    current = store.load("current", "u1")
    prior = store.load("prior", "u1")
    unrelated = store.load("unrelated", "u1")
    private = store.load("private", "u2")
    _append(store, current, "graduated degree university")
    _append(store, prior, "I graduated with a degree in business")
    _append(store, unrelated, "university campus")
    _append(store, private, "graduated degree university secret")
    tool = SessionSearchTool(store)
    context = ToolContext(session_id="current", user_id="u1", iteration=1)

    relaxed = tool.invoke(context=context, query="graduated degree university")
    assert relaxed.structured_content["sessions"][0]["session_id"] == "prior"
    assert "private" not in {item["session_id"] for item in relaxed.structured_content["sessions"]}
    strict = tool.invoke(context=context, query="graduated degree")
    assert [item["session_id"] for item in strict.structured_content["sessions"]] == ["prior"]
    quoted = tool.invoke(context=context, query='"graduated degree university"')
    assert quoted.structured_content["sessions"] == []


def test_search_bounds_snippets_and_relaxed_results(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    for index in range(8):
        session = store.load(f"prior-{index}", "u1")
        _append(store, session, "start " + "filler " * 200 + "needle " + "filler " * 200)
    tool = SessionSearchTool(store)
    result = tool.invoke(
        context=ToolContext(session_id="current", user_id="u1", iteration=1),
        query="needle absent", limit=20,
    )
    assert len(result.structured_content["sessions"]) == 5
    assert len(result.content) < 3000
    assert "[[needle]]" in result.content


def test_discovery_excludes_current_lineage_subagents_and_other_users(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    current = store.load("current", "u1")
    current_child = store.load(
        "current-child",
        "u1",
        metadata=SessionMetadata(parent_session_id=current.session_id),
    )
    subagent = store.load(
        "worker",
        "u1",
        metadata=SessionMetadata(
            source="subagent",
            agent_role="subagent",
            parent_session_id=current.session_id,
        ),
    )
    prior = store.load("prior", "u1")
    other_user = store.load("other-user", "u2")
    _append(store, current, "private recall marker")
    _append(store, current_child, "private recall marker")
    _append(store, subagent, "private recall marker")
    _append(store, prior, "private recall marker")
    _append(store, other_user, "private recall marker")
    tool = SessionSearchTool(store)

    result = tool.invoke(
        context=ToolContext(session_id="current-child", user_id="u1", iteration=1),
        query="private recall marker",
        limit=10,
    )

    assert [
        item["session_id"] for item in result.structured_content["sessions"]
    ] == ["prior"]


def test_read_and_around_are_bounded_with_truncation_metadata(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    session = store.load("prior", "u1")
    _append(store, session, *(f"message {index}" for index in range(8)))
    tool = SessionSearchTool(store)
    context = ToolContext(session_id="current", user_id="u1", iteration=1)

    read = tool.invoke(context=context, session_id="prior", limit=3)
    anchor_id = read.structured_content["messages"][1]["id"]
    around = tool.invoke(
        context=context,
        session_id="prior",
        around_message_id=anchor_id,
        window=1,
    )

    assert read.structured_content["mode"] == "read"
    assert read.structured_content["total_message_count"] == 8
    assert read.structured_content["messages_after"] == 5
    assert read.structured_content["truncated"] is True
    assert [item["content"] for item in around.structured_content["messages"]] == [
        "message 0",
        "message 1",
        "message 2",
    ]
    assert around.structured_content["messages_before"] == 0
    assert around.structured_content["messages_after"] == 5
    assert around.structured_content["messages"][1]["anchor"] is True


def test_long_assistant_context_can_be_read_in_full_by_anchor(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    session = store.load("prior", "u1")
    long_assistant = "assistant start " + "padding " * 300 + "assistant ending"
    long_user = "user start " + "detail " * 300 + "user ending"
    _append(store, session, long_user, long_assistant, "target fact")
    tool = SessionSearchTool(store)
    context = ToolContext(session_id="current", user_id="u1", iteration=1)
    hit = tool.invoke(context=context, query="target fact")
    anchor = hit.structured_content["sessions"][0]["matched_message"]["id"]
    view = tool.invoke(context=context, session_id="prior", around_message_id=anchor, window=2)
    assistant = view.structured_content["messages"][1]
    assert long_user in view.content
    assert "assistant ending" not in view.content
    assert f"Read message {assistant['id']}" in view.content
    assert assistant["content"] == long_assistant
    full = tool.invoke(context=context, session_id="prior", around_message_id=assistant["id"], window=0)
    assert long_assistant in full.content


def test_read_and_around_enforce_user_and_current_lineage_isolation(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    current = store.load("current", "u1")
    _append(store, current, "current content")
    other_user = store.load("private", "u2")
    _append(store, other_user, "other user content")
    private_message = store.discover_sessions(
        query="other user",
        user_id="u2",
    )[0].matched_message
    tool = SessionSearchTool(store)
    context = ToolContext(session_id="current", user_id="u1", iteration=1)

    current_read = tool.invoke(context=context, session_id="current")
    private_read = tool.invoke(context=context, session_id="private")
    private_around = tool.invoke(
        context=context,
        session_id="private",
        around_message_id=private_message.id,
    )

    assert current_read.structured_content["found"] is True
    assert tool.invoke(context=context, scope="prior", session_id="current").structured_content["found"] is False
    assert private_read.structured_content["found"] is False
    assert private_around.structured_content["found"] is False


def test_current_scope_recalls_original_history_and_preserves_user_isolation(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    current = store.load("current", "u1")
    _append(store, current, "Keep the public API stable", "Implemented the change", "Tests passed")
    store.save_compaction_checkpoint(current, ContextCompactionCheckpoint(
        session_id="current", covered_message_count=2, protected_head_count=0,
        source_hash="historical-prefix", summary="[Context Summary]\nWork was implemented.",
    ))
    other = store.load("other", "u2")
    _append(store, other, "Keep the public API stable secret")
    tool = SessionSearchTool(store)
    context = ToolContext(session_id="current", user_id="u1", iteration=1)

    result = tool.invoke(context=context, scope="current", query="public API", window=1)
    hits = result.structured_content["sessions"]
    assert [hit["session_id"] for hit in hits] == ["current"]
    assert hits[0]["matched_message"]["content"] == "Keep the public API stable"
    anchor = hits[0]["matched_message"]["id"]
    around = tool.invoke(context=context, scope="current", around_message_id=anchor)
    assert around.structured_content["messages"][0]["content"] == "Keep the public API stable"
    inferred = tool.invoke(context=context, session_id="current", around_message_id=anchor)
    assert inferred.structured_content["found"] is True
    assert inferred.structured_content["messages"][0]["content"] == "Keep the public API stable"
    explicit_prior = tool.invoke(context=context, scope="prior", session_id="current", around_message_id=anchor)
    assert explicit_prior.structured_content["found"] is False
    denied = tool.invoke(context=context, scope="current", session_id="other")
    assert denied.status == "error"


def test_current_search_returns_prior_evidence_instead_of_active_question(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    session = store.load("current", "u1")
    _append(store, session, "Let's discuss the fictional project.", "Sure.",
            "The Finch service retry delay is 47 seconds.", "Understood.",
            "What retry delay did we set for the Finch service?")
    store.append(session, Message(role="assistant", content="Searching Finch service retry delay."))
    tool = SessionSearchTool(store)
    context = ToolContext(session_id="current", user_id="u1", iteration=1)
    found = tool.invoke(context=context, scope="current", query="Finch service retry delay")
    hit = found.structured_content["sessions"][0]
    assert hit["matched_message"]["content"] == "The Finch service retry delay is 47 seconds."
    assert "47" in found.content
    around = tool.invoke(context=context, session_id="current", around_message_id=hit["matched_message"]["id"])
    assert "47 seconds" in around.content


def test_current_search_without_earlier_messages_does_not_return_question(tmp_path) -> None:
    store = SQLiteSessionStore(tmp_path / "state.db")
    session = store.load("current", "u1")
    _append(store, session, "What is the Finch retry delay?")
    result = SessionSearchTool(store).invoke(
        context=ToolContext(session_id="current", user_id="u1", iteration=1),
        scope="current", query="Finch retry delay",
    )
    assert result.structured_content["session_count"] == 0


def test_session_history_pages_survive_reopening_store(tmp_path):
    path = tmp_path / "state.db"
    store = SQLiteSessionStore(path)
    session = store.load("prior", "u1")
    _append(store, session, "one", "two", "three")
    other = store.load("other", "u1")
    _append(store, other, "unrelated")
    _append(store, session, "four", "five")
    context = ToolContext(session_id="current", user_id="u1", iteration=1)

    first = SessionSearchTool(store).invoke(context=context, session_id="prior", limit=3)
    cursor = first.structured_content["next_after_message_id"]
    assert [message["content"] for message in first.structured_content["messages"]] == [
        "one", "two", "three",
    ]

    tool = SessionSearchTool(SQLiteSessionStore(path))
    second = tool.invoke(context=context, session_id="prior", limit=3, after_message_id=cursor)
    page = second.structured_content
    assert [message["content"] for message in page["messages"]] == ["four", "five"]
    assert page["messages_before"] == 3
    assert page["messages_after"] == 0
    assert "next_after_message_id" not in page

    outsider = ToolContext(session_id="current", user_id="u2", iteration=1)
    denied = tool.invoke(context=outsider, session_id="prior", after_message_id=cursor)
    assert denied.structured_content["found"] is False
