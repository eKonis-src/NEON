"""NEON over MCP from a non-Claude client (NEON-102): the official MCP Python SDK talking to `neon mcp`.

This is what any MCP host (an IDE agent, a local-model runner, your own agent loop) does under the hood:
start `neon mcp`, fetch the triage instructions from NEON itself and the tools that carry them out. Hand
the instructions to your model as its system prompt and the tools as its tool list.

    python3 -m venv ~/.venvs/mcp && ~/.venvs/mcp/bin/pip install mcp     # the SDK, not a NEON dependency
    NEON_PROJECT=myapp ~/.venvs/mcp/bin/python docs/examples/neon_mcp_client.py [--feedback "text"]

`neon mcp` reads the same NEON_URL / NEON_TOKEN / NEON_PROJECT / ~/.config/neon/config.json as the CLI.
Tested with the SDK's 2.3 release (tests/test_neon102.py runs it when NEON_TEST_MCP_PYTHON names a Python
that has the SDK). `attr()` also accepts the camelCase attribute names of older SDK releases.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import shutil

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def attr(obj, snake: str, camel: str):
    return getattr(obj, snake, None) if hasattr(obj, snake) else getattr(obj, camel)


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--neon", default=shutil.which("neon") or "neon", help="path to the neon executable")
    p.add_argument("--feedback", help="feedback to put into the triage prompt")
    args = p.parse_args()

    server = StdioServerParameters(command=args.neon, args=["mcp"], env=dict(os.environ))
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        info = attr(init, "server_info", "serverInfo")
        print(f"connected to {info.name} {info.version}")

        # 1. The triage instructions, from NEON itself. Prompt-capable clients use the prompt; tools-only
        #    clients can call the `workflow` tool instead (same text); resources carry it too.
        prompt = await session.get_prompt("triage_feedback", {"feedback": args.feedback} if args.feedback else {})
        instructions = prompt.messages[0].content.text
        print(f"triage instructions: {len(instructions)} characters, first line: {instructions.splitlines()[0]!r}")

        # 2. The tools the instructions refer to.
        tools = (await session.list_tools()).tools
        print("tools:", ", ".join(t.name for t in tools))

        # 3. A first read-only call, as the workflow's step 1 says.
        summary = await session.call_tool("summary", {})
        print("summary:", "error" if attr(summary, "is_error", "isError") else "ok")

        # Your agent loop goes here: send `instructions` to the model, expose `tools` to it, and forward
        # each tool call it makes to session.call_tool(name, arguments).


if __name__ == "__main__":
    asyncio.run(main())
