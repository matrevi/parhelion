"""Real-entry CLI for the collaboration blackboard."""
from __future__ import annotations

import argparse
import json
import os
import sys

from ..agents.blackboard import BOARD_TAGS
from ..config import ConfigRepository


def run_board(args: argparse.Namespace) -> int:
    workspace = ConfigRepository.resolve_workspace(args.workspace, ConfigRepository.load())
    options = {key: value for key, value in vars(args).items()
               if key not in {"func", "cmd", "board_cmd", "workspace", "lang", "json"} and value is not None}
    try:
        if "meta" in options:
            options["meta"] = json.loads(options["meta"])
        tool = f"board_{args.board_cmd}"
        agent_id = os.environ.get("PARHELION_AGENT_ID")
        if os.environ.get("PARHELION_MCP_ROLE") == "worker" and agent_id:
            from ..worker_access import forward_worker_request

            response = forward_worker_request(workspace, agent_id, {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": options},
            })
            result = response.get("result") or {}
            if response.get("error") or result.get("isError"):
                raise ValueError(str(response.get("error") or result.get("content")))
            reply = json.loads(result["content"][0]["text"])
        else:
            from ..mcp.tools import call_tool

            reply = call_tool(tool, options, workspace)
    except (ValueError, PermissionError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(reply, ensure_ascii=False, indent=2))
    return 0


def register_board_subcommands(subparsers) -> None:
    board = subparsers.add_parser("board", help="Read, post, or wait on the shared blackboard")
    commands = board.add_subparsers(dest="board_cmd", required=True)
    for name, help_text in (("read", "Read cards"), ("post", "Post a card"), ("wait", "Wait for updates")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--workspace", "-w")
        command.add_argument("--scope")
        command.add_argument("--json", action="store_true")
        command.set_defaults(func=run_board)
        if name == "post":
            command.add_argument("tag", choices=BOARD_TAGS, type=str.upper)
            command.add_argument("body")
            command.add_argument("--mention", dest="mentions", action="append")
            command.add_argument("--meta", help="JSON object")
        else:
            command.add_argument("--since", type=int, default=0)
            command.add_argument("--tag", dest="tags", choices=BOARD_TAGS, type=str.upper, action="append")
            if name == "read":
                command.add_argument("--limit", type=int, default=30)
                command.add_argument("--seq", dest="seqs", type=int, action="append")
                command.add_argument("--include-global", action=argparse.BooleanOptionalAction, default=True)
            else:
                command.add_argument("--mentions-only", action=argparse.BooleanOptionalAction, default=True)
                command.add_argument("--timeout-sec", type=float)
