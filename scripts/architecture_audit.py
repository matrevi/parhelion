#!/usr/bin/env python3
"""Check tracked directory names and report local Python import cycles."""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIRS = ("cli/opsb_core", "runtime", "scheduler")
SWIFT_ROOTS = {"sources": "Sources", "tests": "Tests"}


def directory_naming_issues(paths: list[str]) -> list[str]:
    """Check Git directory spellings, including paths a case-insensitive checkout could merge."""
    directories = sorted({parent for path in paths for parent in PurePosixPath(path).parents if parent.parts})
    folded: dict[str, PurePosixPath] = {}
    issues = []
    for directory in directories:
        parts = directory.parts
        swift_root = SWIFT_ROOTS.get(parts[0].casefold())
        earlier = folded.setdefault(directory.as_posix().casefold(), directory)
        if earlier != directory:
            issues.append(f"{directory} conflicts with {earlier} on a case-insensitive filesystem")
        if ("tests", "fixtures") in zip(parts[:-1], parts[1:-1]) or (
            swift_root == "Tests" and "Fixtures" in parts[:-1]
        ):
            continue
        name = directory.name
        if swift_root:
            if len(parts) == 1 and name != swift_root:
                issues.append(f"{directory} must use the SwiftPM root {swift_root}")
            elif not re.fullmatch(r"[A-Z][A-Za-z0-9]*", name):
                issues.append(f"{directory} must use PascalCase")
        elif parts[0] in ("cli", "runtime", "scheduler"):
            if not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", name):
                issues.append(f"{directory} must use lowercase snake_case")
        elif name != name.lower():
            issues.append(f"{directory} must be lowercase")
    return issues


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
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dot", action="store_true", help="emit the module graph in Graphviz DOT format")
    mode.add_argument("--check-directory-names", action="store_true", help="check tracked directory names")
    args = parser.parse_args()
    if args.check_directory_names:
        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
        issues = directory_naming_issues(tracked.decode("utf-8", errors="surrogateescape").split("\0"))
        if issues:
            raise SystemExit("\n".join(issues))
        print("Tracked directory names pass")
        return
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
