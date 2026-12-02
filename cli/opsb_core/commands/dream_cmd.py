"""Offline memory maintenance and prompt card inspection."""

from __future__ import annotations

import argparse
import json
import sys

from ..config import ConfigRepository
from ..memory_v6 import dreamer, redlines, war_room


def _run(args: argparse.Namespace) -> int:
    try:
        ws = ConfigRepository.resolve_workspace(args.workspace, ConfigRepository.load())
        if args.cmd == "dream":
            result = dreamer.run_dream(ws, args.problem, reason=args.reason)
            text = result["summary"]
        else:
            rules = redlines.read_redlines(ws)
            room = war_room.read_war_room(ws, args.problem)
            latest = dreamer.last_dream_meta(ws, args.problem) or {}
            pareto = war_room.build_pareto_envelope(ws, args.problem)
            result = {"ok": True, "problem": pareto["problem"], "redlines": rules, "war_room": room,
                      "redlines_lines": len(rules.splitlines()), "war_room_lines": len(room.splitlines()),
                      "pareto": pareto, "last_dream_at": latest.get("ts", "")}
            text = rules.rstrip() + "\n\n" + room.rstrip()
    except (ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False) if args.json else text)
    return 0


def register_dream_subcommands(sub: argparse._SubParsersAction) -> None:
    for name, help_text in (("dream", "Reconcile problem memory with settled evidence"),
                            ("war-room", "Show the cache-pinned problem memory")):
        parser = sub.add_parser(name, help=help_text, description=help_text)
        parser.add_argument("--problem", required=True, help="Contest problem title")
        parser.add_argument("-w", "--workspace", help="Contest workspace")
        parser.add_argument("--json", action="store_true", help="Print JSON")
        if name == "dream":
            parser.add_argument("--reason", default="manual", help="Reason recorded in the Dreamer journal")
        parser.set_defaults(func=_run)
