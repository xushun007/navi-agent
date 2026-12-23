from __future__ import annotations

from typing import Any, Protocol

from navi_agent.runtime import (
    SessionRecallMessage,
    SessionRecallResult,
    SessionRecallView,
)
from navi_agent.tooling import ToolContext, ToolResult

from .base import BaseTool

_CONTEXT_ASSISTANT_CHAR_LIMIT = 1200


class SessionRecallStore(Protocol):
    def discover_sessions(
        self,
        *,
        query: str,
        user_id: str,
        limit: int = 5,
        exclude_session_id: str | None = None,
        window: int = 2,
        session_id: str | None = None,
        exclude_current_turn: bool = False,
    ) -> list[SessionRecallResult]: ...

    def recall_around(
        self,
        *,
        session_id: str,
        message_id: int,
        user_id: str,
        window: int = 3,
        exclude_session_id: str | None = None,
    ) -> SessionRecallView | None: ...

    def read_session(
        self,
        *,
        session_id: str,
        user_id: str,
        limit: int = 40,
        after_message_id: int | None = None,
        exclude_session_id: str | None = None,
    ) -> SessionRecallView | None: ...


class SessionSearchTool(BaseTool):
    def __init__(self, store: SessionRecallStore) -> None:
        self._store = store

    @property
    def name(self) -> str:
        return "session_search"

    @property
    def description(self) -> str:
        return ("Search prior sessions or current session history. Use a search result's session "
                "and message_id with around_message_id to inspect its context. "
                "Pass next_after_message_id as after_message_id to read the next page.")

    def schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "scope": {
                    "type": "string",
                    "enum": ["prior", "current"],
                    "description": "Search prior sessions by default; use current for earlier messages in this session, including compacted history.",
                },
                "session_id": {"type": "string"},
                "after_message_id": {"type": "integer", "minimum": 1},
                "around_message_id": {"type": "integer", "minimum": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "window": {"type": "integer", "minimum": 0, "maximum": 10},
            },
            "anyOf": [
                {"required": ["query"]},
                {"required": ["session_id", "around_message_id"]},
                {"required": ["session_id"]},
                {"properties": {"scope": {"const": "current"}}, "required": ["scope"]},
            ],
        }

    def invoke(self, context: ToolContext | None = None, **kwargs: Any) -> ToolResult:
        if context is None:
            return ToolResult.error(name=self.name, content="session_search requires tool context")
        query = str(kwargs.get("query") or "").strip()
        requested_session = str(kwargs.get("session_id") or "").strip()
        scope = str(kwargs.get("scope") or ("current" if requested_session == context.session_id else "prior"))
        if scope not in {"prior", "current"}:
            return ToolResult.error(name=self.name, content="scope must be prior or current")
        cursor = kwargs.get("after_message_id")
        if cursor is not None:
            if type(cursor) is not int or not 1 <= cursor <= 2**63 - 1:
                return ToolResult.error(name=self.name, content="after_message_id must be a positive message ID")
            if query or kwargs.get("around_message_id") is not None:
                return ToolResult.error(name=self.name, content="after_message_id requires session read mode")
        if query:
            options = {}
            if scope == "current":
                options["session_id"] = context.session_id
                options["exclude_current_turn"] = True
            results = self._store.discover_sessions(
                query=query,
                user_id=context.user_id,
                limit=int(kwargs.get("limit", 5)),
                exclude_session_id=context.session_id if scope == "prior" else None,
                window=int(kwargs.get("window", 2)),
                **options,
            )
            items = [self._serialize_result(result) for result in results]
            content = ("No current session history matched." if scope == "current" else "No prior conversation matched.") if not items else "\n".join(
                f"- {item['title']} · session={item['session_id']} · "
                f"message_id={item['matched_message']['id']} · role={item['matched_message']['role']} · "
                f"{item['highlighted_snippet']}"
                for item in items
            )
            return ToolResult.ok(
                name=self.name,
                content=content,
                structured_content={
                    "mode": "discovery",
                    "scope": scope,
                    "query": query,
                    "sessions": items,
                    "session_count": len(items),
                },
            )

        session_id = str(kwargs.get("session_id") or "").strip()
        if scope == "current":
            if session_id and session_id != context.session_id:
                return ToolResult.error(name=self.name, content="current scope only permits the current session")
            session_id = context.session_id
        message_id = kwargs.get("around_message_id")
        if not session_id:
            return ToolResult.error(
                name=self.name,
                content="provide query or session_id",
            )
        if isinstance(message_id, int):
            view = self._store.recall_around(
                session_id=session_id,
                message_id=message_id,
                user_id=context.user_id,
                window=int(kwargs.get("window", 3)),
                exclude_session_id=context.session_id if scope == "prior" else None,
            )
            mode = "around"
        else:
            view = self._store.read_session(
                session_id=session_id,
                user_id=context.user_id,
                limit=int(kwargs.get("limit", 40)),
                **({"after_message_id": cursor} if cursor is not None else {}),
                exclude_session_id=context.session_id if scope == "prior" else None,
            )
            mode = "read"
        next_cursor = (
            view.messages[-1].id
            if mode == "read" and view is not None and view.messages_after and view.messages
            else None
        )
        content = "Session or message anchor not found." if view is None else "\n".join(
            self._render_message(item)
            for item in view.messages
        )
        return ToolResult.ok(
            name=self.name,
            content=content,
            structured_content={
                "mode": mode,
                "session_id": session_id,
                **({"around_message_id": message_id} if isinstance(message_id, int) else {}),
                **({"next_after_message_id": next_cursor} if next_cursor is not None else {}),
                **(self._serialize_view(view) if view is not None else {"found": False}),
            },
        )

    @classmethod
    def _serialize_result(cls, result: SessionRecallResult) -> dict[str, object]:
        return {
            "session_id": result.session_id,
            "lineage_id": result.lineage_id,
            "title": result.title,
            "source": result.source,
            "model": result.model,
            "timestamp": result.timestamp,
            "matched_message": cls._serialize_message(result.matched_message),
            "highlighted_snippet": result.highlighted_snippet,
            "beginning": [cls._serialize_message(item) for item in result.beginning],
            "window": [cls._serialize_message(item) for item in result.window],
            "ending": [cls._serialize_message(item) for item in result.ending],
            "messages_before": result.messages_before,
            "messages_after": result.messages_after,
        }

    @classmethod
    def _serialize_view(cls, view: SessionRecallView) -> dict[str, object]:
        return {
            "found": True,
            "title": view.title,
            "source": view.source,
            "model": view.model,
            "timestamp": view.timestamp,
            "messages": [cls._serialize_message(item) for item in view.messages],
            "total_message_count": view.total_message_count,
            "messages_before": view.messages_before,
            "messages_after": view.messages_after,
            "truncated": view.truncated,
        }

    @staticmethod
    def _render_message(message: SessionRecallMessage) -> str:
        content = message.content
        if message.role == "assistant" and not message.anchor and len(content) > _CONTEXT_ASSISTANT_CHAR_LIMIT:
            content = (
                content[:_CONTEXT_ASSISTANT_CHAR_LIMIT]
                + f"\n[Truncated. Read message {message.id} with around_message_id and window=0 for the full text.]"
            )
        return f"{'>' if message.anchor else '-'} {message.id} {message.role}: {content}"

    @staticmethod
    def _serialize_message(message: SessionRecallMessage) -> dict[str, object]:
        return {
            "id": message.id,
            "role": message.role,
            "content": message.content,
            "created_at": message.created_at,
            "anchor": message.anchor,
        }
