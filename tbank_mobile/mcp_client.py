"""Thin, synchronous MCP host for the T-Bank mobile MCP server.

Each public method opens a short-lived stdio MCP session, keeping all banking
behaviour, schemas, annotations, and native fail-closed elicitation in
``src.server``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client
from mcp.types import ElicitResult


DEFAULT_MCP_TIMEOUT_SECONDS = 240
MAX_MCP_RESULT_CHARS = 60_000
APP_OWNED_AUTH_TOOLS = {"login", "confirm_otp", "confirm_password", "confirm_pin"}

# Only variables required by tbank-mcp cross the subprocess boundary so caller
# secrets (LLM keys, bot tokens, etc.) never enter the banking process.
_MCP_ENV_NAMES = {
    "TBANK_SESSION",
    "TBANK_ATTEMPTS",
    "TBANK_EVENTS",
    "TBANK_TRACE",
    "TBANK_TRACE_FILE",
    "TBANK_RECEIPTS",
    "TBANK_CHAT_FILES",
    "TBANK_EXTRA_CA",
    "TBANK_QUERY_PROFILE",
    "TBANK_ACCEPT_PROFILE",
    "PLAYWRIGHT_BROWSERS_PATH",
    "TZ",
}


class TBankMcpError(RuntimeError):
    """The MCP transport or protocol failed before a tool returned a result."""


@dataclass(frozen=True)
class McpElicitation:
    key: str
    mode: str
    message: str
    requested_schema: dict[str, Any]
    url: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "mode": self.mode,
            "message": self.message,
            "requested_schema": self.requested_schema,
            "url": self.url,
        }


def _elicitation_payload(params: object) -> dict[str, Any]:
    if hasattr(params, "model_dump"):
        value = params.model_dump(mode="json", exclude_none=True)
        if isinstance(value, dict):
            return value
    return {}


def _elicitation_from_params(params: object) -> McpElicitation:
    value = _elicitation_payload(params)
    mode = str(value.get("mode") or "form")
    message = str(value.get("message") or "Требуется подтверждение")
    schema = value.get("requestedSchema")
    if not isinstance(schema, dict):
        schema = {}
    url = str(value.get("url") or "")
    stable = json.dumps(
        {"mode": mode, "message": message, "requestedSchema": schema, "url": url},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    key = hashlib.sha256(stable.encode("utf-8")).hexdigest()[:24]
    return McpElicitation(key, mode, message, schema, url)


def _tool_kind(tool: dict[str, Any]) -> str:
    annotations = tool.get("annotations") or {}
    if annotations.get("readOnlyHint") is True:
        return "read"
    if annotations.get("destructiveHint") is True:
        return "money"
    return "write"


class TBankMcpClient:
    """Discover and call the mobile MCP server over stdio."""

    def __init__(
        self,
        *,
        command: str | None = None,
        args: list[str] | None = None,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int = DEFAULT_MCP_TIMEOUT_SECONDS,
    ):
        self.command = command or sys.executable
        self.args = list(args or ["-m", "src.server"])
        self.cwd = str(cwd) if cwd else None
        self.timeout = timeout
        self.env = self._safe_environment(env)
        # Force every monetary amount through native MCP elicitation.
        self.env["TBANK_CONFIRM_ABOVE"] = "0"
        self._catalog: list[dict[str, Any]] | None = None

    @staticmethod
    def _safe_environment(overrides: dict[str, str] | None) -> dict[str, str]:
        source = dict(os.environ if overrides is None else overrides)
        result = get_default_environment()
        for name in _MCP_ENV_NAMES:
            value = source.get(name)
            if value is not None:
                result[name] = str(value)
        for name, value in source.items():
            if name.startswith("TBANK_DEVICE_"):
                result[name] = str(value)
        return result

    def _parameters(self) -> StdioServerParameters:
        return StdioServerParameters(
            command=self.command,
            args=self.args,
            cwd=self.cwd,
            env=self.env,
        )

    @staticmethod
    def _tool_dict(tool: object) -> dict[str, Any]:
        raw = tool.model_dump(mode="json", exclude_none=True) if hasattr(tool, "model_dump") else {}
        return raw if isinstance(raw, dict) else {}

    async def _list_tools_async(self) -> list[dict[str, Any]]:
        async with stdio_client(self._parameters()) as (read_stream, write_stream):
            async with ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=timedelta(seconds=self.timeout),
            ) as session:
                await session.initialize()
                response = await session.list_tools()
                return [self._tool_dict(tool) for tool in response.tools]

    @staticmethod
    def _money_arguments(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Force the native preview/elicitation branch on money tools."""
        safe = dict(arguments)
        if name == "grocery_checkout":
            safe.pop("expected_sum", None)
            safe["dry_run"] = False
        elif name == "confirm_payment":
            safe.pop("otp", None)
        return safe

    async def _call_tool_async(
        self,
        name: str,
        arguments: dict[str, Any],
        answers: dict[str, dict[str, Any]],
        *,
        money: bool,
    ) -> dict[str, Any]:
        captured: list[McpElicitation] = []
        accepted: list[str] = []

        async def on_elicitation(_context: object, params: object) -> ElicitResult:
            prompt = _elicitation_from_params(params)
            if prompt.key in answers:
                accepted.append(prompt.key)
                return ElicitResult(action="accept", content=answers[prompt.key])
            captured.append(prompt)
            return ElicitResult(action="cancel")

        call_arguments = self._money_arguments(name, arguments) if money else dict(arguments)
        async with stdio_client(self._parameters()) as (read_stream, write_stream):
            async with ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=timedelta(seconds=self.timeout),
                elicitation_callback=on_elicitation,
            ) as session:
                await session.initialize()
                response = await session.call_tool(
                    name,
                    call_arguments,
                    read_timeout_seconds=timedelta(seconds=self.timeout),
                )

        blocks = []
        texts = []
        for block in response.content:
            raw = block.model_dump(mode="json", exclude_none=True) if hasattr(block, "model_dump") else {}
            if isinstance(raw, dict):
                blocks.append(raw)
                if raw.get("type") == "text" and isinstance(raw.get("text"), str):
                    texts.append(raw["text"])
        text = "\n".join(texts).strip()
        if len(text) > MAX_MCP_RESULT_CHARS:
            text = text[:MAX_MCP_RESULT_CHARS] + "\n… ответ MCP сокращён приложением"
        human_error = text.casefold().startswith(("api error", "ошибка:", "error:"))
        result: dict[str, Any] = {
            "ok": not bool(response.isError) and not human_error,
            "tool": name,
            "text": text,
            "is_error": bool(response.isError) or human_error,
            "content": blocks,
            "accepted_elicitations": accepted,
        }
        if captured:
            result.update(
                {
                    "ok": True,
                    "requires_user_input": True,
                    "elicitation": captured[0].as_dict(),
                    "submitted": False,
                    "text": "",
                    "content": [],
                }
            )
        elif money and not accepted:
            result = {
                "ok": False,
                "tool": name,
                "is_error": True,
                "submitted": False,
                "error": {
                    "code": "MCP_CONFIRMATION_MISSING",
                    "message": "Денежный MCP-инструмент не запросил нативное подтверждение.",
                },
            }
        return result

    @staticmethod
    def _run(coro: object, timeout: int) -> Any:
        try:
            return asyncio.run(asyncio.wait_for(coro, timeout=timeout + 15))
        except (TimeoutError, asyncio.TimeoutError) as error:
            raise TBankMcpError("MCP Т-Банка не ответил вовремя.") from error
        except TBankMcpError:
            raise
        except Exception as error:
            raise TBankMcpError(f"MCP Т-Банка недоступен: {type(error).__name__}.") from error

    def list_tools(self, *, refresh: bool = False) -> list[dict[str, Any]]:
        if self._catalog is None or refresh:
            catalog = self._run(self._list_tools_async(), self.timeout)
            if not isinstance(catalog, list) or not catalog:
                raise TBankMcpError("MCP Т-Банка вернул пустой каталог инструментов.")
            self._catalog = catalog
        return [dict(tool) for tool in self._catalog]

    def tool(self, name: str) -> dict[str, Any] | None:
        return next((tool for tool in self.list_tools() if tool.get("name") == name), None)

    def openai_tools(self) -> list[dict[str, Any]]:
        result = []
        for tool in self.list_tools():
            name = str(tool.get("name") or "")
            if not name:
                continue
            description = str(tool.get("description") or tool.get("title") or name)
            kind = _tool_kind(tool)
            safety = {
                "read": "Только чтение; можно выполнять сразу.",
                "write": "Изменяет состояние без списания денег.",
                "money": "Денежное действие: приложение само запросит подтверждение пользователя.",
            }[kind]
            if name in APP_OWNED_AUTH_TOOLS:
                safety += " Авторизацию выполняй через локальный CLI входа (tbank-mobile-login / login_cli.py)."
            schema = tool.get("inputSchema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}}
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": name,
                        "description": f"{description}\n\n{safety}",
                        "parameters": schema,
                    },
                }
            )
        return result

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        answers: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        tool = self.tool(name)
        if tool is None:
            return {"ok": False, "error": {"code": "MCP_TOOL_NOT_FOUND", "message": name}}
        money = _tool_kind(tool) == "money"
        result = self._run(
            self._call_tool_async(name, dict(arguments or {}), dict(answers or {}), money=money),
            self.timeout,
        )
        if isinstance(result, dict):
            result["kind"] = _tool_kind(tool)
            result["title"] = tool.get("title") or name
            return result
        raise TBankMcpError("MCP Т-Банка вернул непроверяемый результат.")
