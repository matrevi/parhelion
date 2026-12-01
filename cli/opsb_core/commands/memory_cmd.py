"""Inspect and maintain the Collective Thought & Memory Mesh from opsb."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

from ..config import ConfigRepository


def run_memory(args: argparse.Namespace) -> int:
    from ..memory import api, async_distiller

    ws = ConfigRepository.resolve_workspace(args.workspace, {} if args.workspace else ConfigRepository.load())
    action = args.memory_action
    try:
        if action == "distill":
            result = async_distiller.drain_distill_queue(ws, max_jobs=args.max_jobs)
        elif action == "decay":
            result = api.decay(ws)
        else:
            overview = api.build_memory_overview(ws, limit=args.limit)
            result = overview[{"status": "summary", "list": "crystals", "graph": "edges", "roi": "roi"}[action]]
    except (OSError, sqlite3.Error, ValueError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"memory {action} failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif action == "list":
        for crystal in result:
            print(f"{crystal['crystal_id']}  {crystal['kind']}  {crystal['title']}")
        if not result:
            print("No thought crystals.")
    elif action == "graph":
        for edge in result:
            invalid = f" → {edge['invalid_at']}" if edge["invalid_at"] else ""
            print(f"{edge['src_id']} --{edge['edge_type']}--> {edge['dst_id']}  {edge['valid_at']}{invalid}")
        if not result:
            print("No crystal edges.")
    else:
        for key, value in result.items():
            print(f"{key.replace('_', ' ').capitalize()}: {value}")
    return 1 if isinstance(result, dict) and result.get("ok") is False else 0


def register_memory_subcommands(sub) -> None:
    memory = sub.add_parser("memory", help="Inspect and maintain Collective Thought & Memory Mesh")
    memory.add_argument("--workspace", "-w")
    memory.add_argument("--json", action="store_true")
    actions = memory.add_subparsers(dest="memory_action", required=True)
    for name, help_text in (
        ("status", "Show memory counts and crystal status"),
        ("list", "List recent ThoughtCrystals"),
        ("graph", "List temporal crystal relations"),
        ("roi", "Show delivery outcomes and routing arms"),
        ("distill", "Drain pending distillation jobs"),
        ("decay", "Apply pheromone decay"),
    ):
        parser = actions.add_parser(name, help=help_text)
        parser.add_argument("--workspace", "-w", default=argparse.SUPPRESS)
        parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        parser.add_argument("--limit", type=int, default=30, help="Maximum rows to display")
        if name == "distill":
            parser.add_argument("--max-jobs", type=int, default=4)
        parser.set_defaults(func=run_memory)
