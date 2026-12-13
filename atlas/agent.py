"""Generic LangChain tool-calling agent, driven entirely by the active backend."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import wrap_tool_call
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphBubbleUp

from .config import Config
from .llm import build_llm
from .backends.base import Backend, BackendClient

# History bounds; sessions are LRU-capped too since the UI opens one per page load.
MAX_HISTORY_MESSAGES = 20
MAX_SESSIONS = 100

logger = logging.getLogger("atlas.agent")


@wrap_tool_call(name="ToolErrorMiddleware")
async def tool_errors_as_results(request, handler):  # noqa: ANN001 - langchain hook signature
    """Hand a tool's unexpected exception to the model as an error result.

    create_agent re-raises any tool exception except bad arguments, which would
    abort the whole turn; the model can instead explain the failure.
    """
    try:
        return await handler(request)
    except GraphBubbleUp:
        raise  # LangGraph control flow (interrupts), not a failure
    except Exception as exc:  # noqa: BLE001, pylint: disable=broad-exception-caught
        name = request.tool_call.get("name") or "tool"
        logger.exception("Tool %s failed", name)
        error = f"Tool {name} failed: {type(exc).__name__}: {exc}"
        return ToolMessage(
            content=json.dumps({"error": error}),
            tool_call_id=request.tool_call["id"],
            name=name,
            status="error",
        )


def content_text(content: Any) -> str:
    """Flatten a message's content (string or content blocks) to plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "".join(parts)
    return str(content)


class Assistant:
    def __init__(self, config: Config, backend: Backend, client: BackendClient):
        llm = build_llm(config)
        tools = backend.build_tools(client)
        self.agent = create_agent(
            llm,
            tools,
            system_prompt=backend.system_prompt,
            middleware=[tool_errors_as_results, *backend.build_middleware()],
        )
        # session_id -> list[BaseMessage] (rolling conversation history), LRU order.
        self._histories: OrderedDict[str, list] = OrderedDict()
        # session_id -> [lock, users]: serialises a session's turns; freed with its last user.
        self._locks: dict[str, list] = {}

    async def chat(self, message: str, session_id: str = "default") -> str:
        entry = self._locks.setdefault(session_id, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                return await self._turn(message, session_id)
        finally:
            entry[1] -= 1
            if entry[1] == 0:
                del self._locks[session_id]

    async def _turn(self, message: str, session_id: str) -> str:
        history = self._histories.setdefault(session_id, [])
        self._histories.move_to_end(session_id)
        while len(self._histories) > MAX_SESSIONS:
            self._histories.popitem(last=False)
        messages = history + [HumanMessage(content=message)]
        result = await self.agent.ainvoke({"messages": messages})

        out_messages = result.get("messages", [])
        reply = content_text(getattr(out_messages[-1], "content", "")) if out_messages else ""

        history.append(HumanMessage(content=message))
        history.append(AIMessage(content=reply))
        # Keep the rolling history bounded.
        if len(history) > MAX_HISTORY_MESSAGES:
            del history[: len(history) - MAX_HISTORY_MESSAGES]
        return reply
