"""Source-only checks for contest rules applied to committed C/C++ trees."""
from __future__ import annotations

from pathlib import PurePosixPath
import re

PROTECTED_FILES: frozenset[str] = frozenset({"main.asc", "judge.asc", "data_utils.h"})

_MASK = re.compile(r'''//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*' ''', re.S | re.X)
_TOKEN = re.compile(r"<<<|>>>|\w+|[^\s]")
_FUNCTION = re.compile(
    r"(?P<head>[^;{}]*?\b(?P<name>\w+)\s*\([^;{}]*?\)\s*"
    r"(?:const\s*)?(?:noexcept(?:\s*\([^;{}]*?\))?\s*)?)\{"
)
_STATIC_PTR = re.compile(
    r"\bstatic\s+(?P<ctype>(?:(?:inline|constexpr|const|volatile|__gm__)\s+)*"
    r"(?:[\w:]+\s+)*?[\w:]+)\s*(?P<pointer>\*)?\s*"
    r"(?:(?:const|volatile)\s+)*(?P<name>\w+)\s*(?P<init>=[^;]*|\{\s*(?:nullptr|NULL|0)\s*\})?\s*;"
)
_SCALAR = re.compile(r"\b(?:u?int\d*_t|int|long|short|char|float|double|half|bool)\b")
_DEVICE_MEMORY = re.compile(r"\b(?:__gm__|GM_ADDR|aclrtMalloc\w*)\b")
_BANNED = re.compile(r"\b(__cube__|SetHF32Mode|aclrtGetDeviceInfo|PIPE_M)\b")
_U32_TYPE = r"(?:std\s*::\s*)?uint32_t|unsigned(?:\s+int)?"
_U32_DECL = re.compile(rf"\b(?:{_U32_TYPE})\s+(?:const\s+)?([A-Za-z_]\w*)")
_U32_CAST = re.compile(r"\bstatic_cast\s*<\s*float\s*>\s*\(")
_U32_ARGUMENT = re.compile(rf"^\s*(?:\(\s*(?:{_U32_TYPE})\s*\)|static_cast\s*<\s*(?:{_U32_TYPE})\s*>"
                           r"|(?:0[xX][\da-fA-F]+|\d+)[uU]$)")


def mask_source(text: str) -> str:
    return _MASK.sub(lambda match: re.sub(r"[^\n]", " ", match[0]), text)


def _static_device_pointers(code):
    for match in _STATIC_PTR.finditer(code):
        ctype = match["ctype"].split()
        if "GM_ADDR" in ctype or (match["pointer"] and ("void" in ctype or "__gm__" in ctype)):
            yield match[0].strip()
        elif match["pointer"] and _SCALAR.search(match["ctype"]):
            init = (match["init"] or "").lstrip("= {").rstrip("} ").strip()
            if init in {"nullptr", "NULL", "0"} or _DEVICE_MEMORY.search(init):
                yield match[0].strip()
                continue
            name = re.escape(match["name"])
            assigns = re.findall(rf"\b{name}\s*=(?!=)([^;]*);", code)
            if any(_DEVICE_MEMORY.search(value) for value in assigns):
                yield match[0].strip()


def _functions(text):
    end = 0
    while match := _FUNCTION.search(text, end):
        start = match.end()
        depth = 1
        end = len(text)
        for brace in re.finditer(r"[{}]", text[start:]):
            depth += 1 if brace[0] == "{" else -1
            if depth == 0:
                end = start + brace.start() + 1
                break
        # Namespaces, extern blocks and classes may enclose functions.
        yield match["name"], match["head"], text[start:end - 1]


def _combine(first, second):
    out = {exit_: count for exit_, count in first.items() if exit_ != "next"}
    if "next" in first:
        for exit_, count in second.items():
            out[exit_] = max(out.get(exit_, 0), min(2, first["next"] + count))
    return out


def _merge(*branches):
    result = {}
    for branch in branches:
        for exit_, count in branch.items():
            result[exit_] = max(result.get(exit_, 0), count)
    return result


class _LaunchPaths:
    """Summarize each statement by the most launches reaching each kind of exit."""

    def __init__(self, body):
        self.tokens = _TOKEN.findall(body)
        self.pos = 0

    def peek(self):
        return self.tokens[self.pos] if self.pos < len(self.tokens) else ""

    def take(self):
        token = self.peek()
        self.pos += 1
        return token

    def accept(self, token):
        if self.peek() == token:
            self.take()
            return True
        return False

    def until(self, stops):
        count, closers = 0, []
        while token := self.peek():
            if not closers and token in stops:
                break
            self.take()
            if token in {"(", "[", "{"}:
                closers.append({"(": ")", "[": "]", "{": "}"}[token])
            elif closers and token == closers[-1]:
                closers.pop()
            count += token == "<<<"
        return min(2, count)

    def condition(self):
        if not self.accept("("):
            return 0
        count = self.until({")"})
        self.accept(")")
        return count

    def block(self, stops):
        paths = {"next": 0}
        while self.peek() and self.peek() not in stops:
            paths = _combine(paths, self.statement())
        return paths

    def switch(self):
        if not self.accept("{"):
            return self.statement()
        groups, has_default = [], False
        self.block({"case", "default", "}"})
        while self.peek() and self.peek() != "}":
            has_default |= self.take() == "default"
            self.until({":", "}"})
            self.accept(":")
            groups.append(self.block({"case", "default", "}"}))
        self.accept("}")
        entries, suffix = [], {"next": 0}
        for group in reversed(groups):
            suffix = _combine(group, suffix)
            entries.append(suffix)
        paths = _merge(*entries, *([] if has_default else [{"next": 0}]))
        if "break" in paths:
            paths = _merge(paths, {"next": paths.pop("break")})
        return paths

    def statement(self):
        token = self.peek()
        if self.accept("{"):
            paths = self.block({"}"})
            self.accept("}")
            return paths
        if token in {"if", "switch", "for", "while", "do"}:
            self.take()
            if token == "if":
                self.accept("constexpr")
            count = 0 if token == "do" else self.condition()
            if token == "if":
                yes = self.statement()
                paths = _merge(yes, self.statement() if self.accept("else") else {"next": 0})
            elif token == "switch":
                paths = self.switch()
            else:
                body = self.statement()
                if token == "do" and self.accept("while"):
                    count = self.condition()
                    self.accept(";")
                repeat = max(body.pop("next", 0), body.pop("continue", 0))
                paths = _merge(body, {"next": max(body.pop("break", 0), min(2, repeat * 2))})
            return _combine({"next": count}, paths)
        if token in {"return", "throw", "break", "continue", "goto"}:
            self.take()
            exit_ = token
        else:
            exit_ = "next"
        count = self.until({";", "}"})
        if not self.accept(";") and self.peek() == "}":
            # A stray closing brace outside a parsed block must still advance.
            self.take()
        return {exit_: count}


def _call_arguments(text, start):
    depth, args, arg_start = 0, [], start
    for match in re.finditer(r"[(),\[\]{}]", text[start:]):
        token = match[0]
        if token in "([{":
            depth += 1
        elif token in ")]}":
            if depth == 0:
                return [*args, text[arg_start:start + match.start()]]
            depth -= 1
        elif depth == 0:
            args.append(text[arg_start:start + match.start()])
            arg_start = start + match.end()
    return []


def _unsigned_casts(text, head):
    names = set(_U32_DECL.findall(head + " " + text))
    for match in _U32_CAST.finditer(text):
        args = _call_arguments(text, match.end())
        if not args:
            continue
        arg = args[0].strip()
        if arg.strip("() ").strip() in names or _U32_ARGUMENT.match(arg):
            yield "device-side uint32_t-to-float cast"


def builtin_checks(files_map):
    """Return blocking evidence with stable IDs and committed source paths."""
    findings = []

    def add(rule, file, details, maximum=0):
        findings.append({"code": "KERNEL_PREFLIGHT_BLOCK", "rule_id": rule, "file": file,
                         "severity": "block", "matches": len(details), "max_matches": maximum,
                         "reason": f"[{rule}] " + ", ".join(dict.fromkeys(details)),
                         "next_step": f"Resolve {rule} in {file} and validate a new commit."})

    mixes = []
    for path, source in files_map.items():
        if PurePosixPath(str(path).replace("\\", "/")).name in PROTECTED_FILES:
            continue
        code = mask_source(source)
        static = list(_static_device_pointers(code))
        if static:
            add("STATIC_DEVICE_PTR", path, static)
        launches = 0
        banned = _BANNED.findall(code)
        mixes.extend([path] * len(re.findall(r"\b__mix__\b", code)))
        for name, head, body in _functions(code):
            if name == "run_kernel":
                launches = max(launches, *(_LaunchPaths(body).block(set()).values() or [0]))
            if re.search(r"\b(?:__global__|__aicore__|__device__|__cube__|__mix__)\b", head):
                banned.extend(_unsigned_casts(body, head))
        for match in re.finditer(r"\bSelect\s*(?:<[^;()]*?>\s*)?\(", code):
            args = _call_arguments(code, match.end())
            if len(args) >= 3 and re.sub(r"\s", "", args[0]) == re.sub(r"\s", "", args[2]):
                banned.append("in-place Select with dst == src1")
        if launches >= 2:
            add("RULE12_MULTI_LAUNCH", path, ["multiple sequential launches in run_kernel"] * launches, 1)
        if banned:
            add("CANN9_BANNED_OPS", path, banned)
    if len(mixes) > 1:
        add("CANN9_BANNED_OPS", ", ".join(dict.fromkeys(mixes)), ["multiple __mix__ qualifiers"] * len(mixes), 1)
    return findings
