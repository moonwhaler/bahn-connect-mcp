"""Per-user tool permissions, quota charging and activity logging for MCP requests.

The activity log never contains what people typed: tools describe a call with city names once the
places are resolved, and failures are recorded as a category.
"""

from __future__ import annotations

import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError

from .users import User, UserStore

log = logging.getLogger(__name__)

QUOTA_CATEGORY = "quota"


@dataclass
class CallNote:
    """What the running tool reports about itself for the activity log."""

    summary: str = ""
    failure: str = "invalid request"


_note: ContextVar[CallNote] = ContextVar("call_note")


def _denied(text: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": True}


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


class AccessControl:
    """Resolves the calling user from the request's access token."""

    def __init__(self, users: UserStore) -> None:
        self.users = users

    def current_user(self) -> User | None:
        token = get_access_token()
        if token is None or token.subject is None:
            return None
        try:
            user = self.users.get(int(token.subject))
        except (TypeError, ValueError):
            return None
        return user if user and user.can_sign_in() else None

    # -- used inside tools ---------------------------------------------------

    def require_user(self) -> User:
        user = self.current_user()
        if user is None:
            raise ToolError("Not signed in or access was revoked.")
        return user

    def charge(self, amount: int) -> None:
        """Charge `amount` requests against the caller's daily quota (fail closed)."""
        user = self.require_user()
        if amount <= 0:
            return
        allowed, used, quota = self.users.try_charge(user.id, amount)
        if not allowed:
            self.failed(QUOTA_CATEGORY)
            raise ToolError(
                f"Daily limit reached: this needs {amount} of your requests, {max(0, quota - used)} of {quota} "
                "are left today. The limit resets at midnight."
            )

    def remaining(self) -> int:
        """Requests the caller has left today."""
        user = self.require_user()
        return max(0, user.daily_quota - self.users.usage_today(user.id))

    @staticmethod
    def describe(summary: str) -> None:
        """Set the log text of the running call. Must not contain addresses or other typed text."""
        _note.get().summary = summary

    @staticmethod
    def failed(category: str) -> None:
        _note.get().failure = category

    # -- ServerMiddleware ------------------------------------------------------

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        method = getattr(ctx, "method", None)
        if method == "tools/list":
            result = await call_next(ctx)
            user = self.current_user()
            allowed = user.tools if user else set()
            tools = _get(result, "tools")
            if isinstance(result, dict) and isinstance(tools, list):
                return {**result, "tools": [t for t in tools if _get(t, "name") in allowed]}
            if tools is not None and hasattr(result, "model_copy"):
                return result.model_copy(update={"tools": [t for t in tools if _get(t, "name") in allowed]})
            return result

        if method != "tools/call":
            return await call_next(ctx)

        params = getattr(ctx, "params", None) or {}
        name = str(_get(params, "name", ""))
        user = self.current_user()

        if user is None:
            return _denied("Not signed in or access was revoked.")
        if name not in user.tools:
            self.users.log(actor=user.username, kind="tool", status="denied", user=user, tool=name)
            return _denied(f"You don't have access to the tool “{name}”. Ask the administrator to enable it.")

        note = CallNote()
        reset = _note.set(note)
        started = time.monotonic()
        status, error = "error", "cancelled"
        try:
            result = await call_next(ctx)
            if _get(result, "isError") or _get(result, "is_error"):
                error = note.failure
                status = "quota" if error == QUOTA_CATEGORY else "error"
            else:
                status, error = "ok", ""
            return result
        except Exception as exc:
            error = type(exc).__name__
            raise
        finally:
            _note.reset(reset)
            self.users.log(
                actor=user.username, kind="tool", status=status, user=user, tool=name,
                summary=" · ".join(filter(None, (note.summary, error))),
                duration_ms=int((time.monotonic() - started) * 1000),
            )
