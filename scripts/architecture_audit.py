#!/usr/bin/env python3
"""Report local Python imports and cycles without importing production code."""
from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIRS = ("cli/opsb_core", "runtime", "scheduler")


def module_name(path: Path) -> str:
    parts = path.relative_to(ROOT).with_suffix("").parts
    if parts[0] == "cli":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def import_edges() -> dict[str, set[str]]:
    sources = {module_name(path): path for directory in SOURCE_DIRS
               for path in (ROOT / directory).rglob("*.py")
               if "tests" not in path.relative_to(ROOT).parts}
    graph: dict[str, set[str]] = {name: set() for name in sorted(sources)}
    for module, path in sources.items():
        package = module.split(".") if path.name == "__init__.py" else module.split(".")[:-1]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                references = targets = {item.name for item in node.names}
            elif isinstance(node, ast.ImportFrom):
                stem = node.module or ""
                if node.level:
                    base = package[:len(package) + 1 - node.level]
                    stem = ".".join(filter(None, [*base, stem]))
                # A from-import may name a child module or a symbol on its parent.
                children = {f"{stem}.{item.name}" for item in node.names}
                targets = (children & sources.keys()) or {stem}
                references = {stem, *children}
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                references, targets = {node.value}, set()
            else:
                continue
            if any(name == "cli.opsb_core" or name.startswith("cli.opsb_core.") for name in references):
                raise ValueError(f"{path.relative_to(ROOT)}:{node.lineno} must import opsb_core")
            graph[module].update((targets & sources.keys()) - {module})
    return graph


def reachable(graph: dict[str, set[str]], origin: str) -> set[str]:
    seen: set[str] = set()
    pending = [origin]
    while pending:
        module = pending.pop()
        if module not in seen:
            seen.add(module)
            pending.extend(graph[module] - seen)
    return seen


def cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """Strongly connected groups, including function-local import edges."""
    downstream = {name: reachable(graph, name) for name in graph}
    unchecked = set(graph)
    groups = []
    for name in graph:
        if name not in unchecked:
            continue
        connected = {other for other in downstream[name] if name in downstream[other]}
        unchecked.difference_update(connected)
        if len(connected) > 1:
            groups.append(sorted(connected))
    return sorted(groups, key=lambda group: (-len(group), group))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dot", action="store_true", help="emit the module graph in Graphviz DOT format")
    args = parser.parse_args()
    graph = import_edges()
    if args.dot:
        print("digraph imports {")
        for source, targets in graph.items():
            print(f"  {json.dumps(source)};")
            for target in sorted(targets):
                print(f"  {json.dumps(source)} -> {json.dumps(target)};")
        print("}")
        return
    groups = cycles(graph)
    print(f"{len(graph)} modules, {sum(map(len, graph.values()))} import edges, {len(groups)} cyclic groups")
    for group in groups:
        print(f"\n{len(group)} modules:")
        print("\n".join(f"  {module}" for module in group))


if __name__ == "__main__":
    main()
