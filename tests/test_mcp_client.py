"""Tests for the synchronous MCP client wrapper and real server tool catalog."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from tbank_mobile.mcp_client import TBankMcpClient  # noqa: E402


FAKE_MCP_SERVER = r'''
from pathlib import Path
from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel

mcp = FastMCP("fake-bank")

class Confirm(BaseModel):
    pass

@mcp.tool(annotations=ToolAnnotations(
    title="Balance", readOnlyHint=True, destructiveHint=False, idempotentHint=True,
))
def balance() -> str:
    return "100 RUB"

@mcp.tool(annotations=ToolAnnotations(
    title="Pay", readOnlyHint=False, destructiveHint=True, idempotentHint=False,
))
async def pay(amount: float, marker: str, ctx: Context = None) -> str:
    result = await ctx.elicit(message=f"Pay {amount} RUB?", schema=Confirm)
    if result.action != "accept":
        return "cancelled"
    Path(marker).write_text("paid", encoding="utf-8")
    return f"paid {amount} RUB"

if __name__ == "__main__":
    mcp.run()
'''


def _make_client(tmp_path: Path) -> TBankMcpClient:
    script = tmp_path / "fake_mcp.py"
    script.write_text(FAKE_MCP_SERVER, encoding="utf-8")
    return TBankMcpClient(
        command=sys.executable,
        args=[str(script)],
        cwd=tmp_path,
        env={"TZ": "Europe/Moscow", "OPENROUTER_API_KEY": "must-not-leak"},
        timeout=15,
    )


def test_catalog_is_discovered_through_mcp_and_env_is_isolated():
    with tempfile.TemporaryDirectory() as tmp:
        client = _make_client(Path(tmp))

        catalog = client.list_tools()
        tools = client.openai_tools()

        assert [tool["name"] for tool in catalog] == ["balance", "pay"]
        assert [tool["function"]["name"] for tool in tools] == ["balance", "pay"]
        assert "Денежное действие" in tools[1]["function"]["description"]
        assert "OPENROUTER_API_KEY" not in client.env


def test_native_mcp_elicitation_blocks_money_until_exact_answer():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        client = _make_client(tmp_path)
        marker = tmp_path / "paid.txt"

        preview = client.call_tool("pay", {"amount": 10, "marker": str(marker)})

        assert preview["requires_user_input"] is True
        assert preview["elicitation"]["message"] == "Pay 10.0 RUB?"
        assert preview["submitted"] is False
        assert preview["text"] == ""
        assert preview["content"] == []
        assert not marker.exists()

        confirmed = client.call_tool(
            "pay",
            {"amount": 10, "marker": str(marker)},
            answers={preview["elicitation"]["key"]: {}},
        )

        assert confirmed["ok"] is True
        assert confirmed["text"] == "paid 10.0 RUB"
        assert marker.read_text(encoding="utf-8") == "paid"


def test_changed_native_prompt_is_not_auto_accepted():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        client = _make_client(tmp_path)
        marker = tmp_path / "paid.txt"
        first = client.call_tool("pay", {"amount": 10, "marker": str(marker)})

        changed = client.call_tool(
            "pay",
            {"amount": 11, "marker": str(marker)},
            answers={first["elicitation"]["key"]: {}},
        )

        assert changed["requires_user_input"] is True
        assert changed["elicitation"]["key"] != first["elicitation"]["key"]
        assert not marker.exists()


def test_server_exposes_full_catalog_and_all_money_annotations():
    with tempfile.TemporaryDirectory() as tmp:
        client = TBankMcpClient(
            command=sys.executable,
            args=["-m", "src.server"],
            cwd=Path(ROOT),
            env={"TBANK_SESSION": str(Path(tmp) / "session.json")},
            timeout=20,
        )

        catalog = client.list_tools()
        money = {
            tool["name"]
            for tool in catalog
            if (tool.get("annotations") or {}).get("destructiveHint") is True
        }

        assert len(catalog) == 78
        assert money == {
            "transfer",
            "transfer_requisites",
            "pay_bill",
            "grocery_checkout",
            "ticket_pay",
            "confirm_payment",
        }


def main() -> int:
    tests = [
        test_catalog_is_discovered_through_mcp_and_env_is_isolated,
        test_native_mcp_elicitation_blocks_money_until_exact_answer,
        test_changed_native_prompt_is_not_auto_accepted,
        test_server_exposes_full_catalog_and_all_money_annotations,
    ]
    for fn in tests:
        fn()
        print(f"  {fn.__name__}: ok")
    print("\nOK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
