"""Publish a sandboxed seat's Git bundle through its controller-owned problem checkout."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable


def _git(repo: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null", "-c", "fetch.fsckObjects=true",
         "-C", str(repo), *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    if result.returncode:
        # The configured remote can contain credentials. Keep Git transport diagnostics host-side.
        raise ValueError(f"Git {args[0]} failed (exit {result.returncode})")
    return result.stdout


PROTECTED_BRANCHES = frozenset({"main", "master", "head", "develop", "release", "origin"})
SEAT_BRANCH_PREFIXES = ("sprint-", "exp/", "codex-", "antigravity-", "deepseek-", "claude-", "pi-")


def is_dedicated_seat_branch(branch: str, *, assigned_branch: str = "") -> bool:
    """True for any dedicated non-default worker branch bound to an isolated seat worktree."""
    name = str(branch or "").strip()
    if not name or name.lower() in PROTECTED_BRANCHES or name.startswith(("refs/", "-", "/")):
        return False
    if assigned_branch and name == str(assigned_branch).strip():
        return True
    return name.startswith(SEAT_BRANCH_PREFIXES)


def publish_candidate(repo: Path, bundle: Path, *, branch: str, base_sha: str, candidate_sha: str,
                      editable: Callable[[str], bool], assigned_branch: str = "") -> dict:
    """Use a controller-selected repo, experiment branch, base and path policy.

    The seat supplies a bundle and candidate identity. Inspect every commit in a temporary bare
    repository. The registered origin receives the exact reviewed SHA via a fast-forward push.
    This checkout's HEAD, index and working files are untouched.
    """
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (base_sha, candidate_sha)):
        raise ValueError("Expected full commit IDs")
    if not is_dedicated_seat_branch(branch, assigned_branch=assigned_branch):
        raise ValueError("Expected a dedicated seat branch")
    ref = "refs/heads/" + branch
    _git(repo, "check-ref-format", ref)
    if _git(repo, "cat-file", "-t", base_sha).strip() != b"commit" or candidate_sha == base_sha:
        raise ValueError("Expected a candidate descended from the seat base")

    with TemporaryDirectory(prefix="parhelion-candidate-") as scratch:
        review = Path(scratch) / "review.git"
        _git(repo, "clone", "--bare", "--shared", "--no-tags", str(repo.resolve()), str(review))
        bundle_path = str(bundle.resolve(strict=True))
        heads = _git(review, "bundle", "list-heads", bundle_path).decode().splitlines()
        if heads != [f"{candidate_sha} {ref}"]:
            raise ValueError("Bundle does not advertise the assigned branch and exact candidate")
        _git(review, "bundle", "verify", bundle_path)
        reviewed_ref = "refs/parhelion/review/" + candidate_sha
        _git(review, "fetch", "--no-tags", bundle_path, f"{ref}:{reviewed_ref}")
        if _git(review, "rev-parse", reviewed_ref).decode().strip() != candidate_sha:
            raise ValueError("Fetched ref differs from the advertised candidate")
        parent = base_sha
        changed_paths = set()
        commits = _git(review, "rev-list", "--reverse", "--parents", f"{base_sha}..{candidate_sha}")
        for line in commits.decode().splitlines():
            commit, *parents = line.split()
            if parents != [parent]:
                raise ValueError("Candidate history must continue the registered base on one seat branch")
            records = _git(review, "diff-tree", "-r", "--no-renames", "--no-commit-id", "--raw", "-z",
                           parent, commit).split(b"\0")[:-1]
            for metadata, name in zip(records[::2], records[1::2], strict=True):
                old_mode, new_mode = metadata.removeprefix(b":").split()[:2]
                path = name.decode("utf-8")
                if any(mode not in {b"000000", b"100644"} for mode in (old_mode, new_mode)) or not editable(path):
                    raise ValueError(f"Candidate changes a path or file mode outside the template: {path!r}")
                changed_paths.add(path)
            parent = commit
        if parent != candidate_sha:
            raise ValueError("Candidate does not advance the registered base")
        local_ref = "refs/parhelion/candidates/" + candidate_sha
        _git(repo, "fetch", "--no-tags", "--no-write-fetch-head", str(review), f"{reviewed_ref}:{local_ref}")

    _git(repo, "push", "origin", f"{candidate_sha}:{ref}")
    advertised = _git(repo, "ls-remote", "--refs", "origin", ref).decode().splitlines()
    if advertised != [f"{candidate_sha}\t{ref}"]:
        raise ValueError("The remote branch changed before publication could be confirmed")
    _git(repo, "update-ref", "refs/parhelion/published/" + candidate_sha, candidate_sha)
    return {"branch": branch, "base_sha": base_sha, "sha": candidate_sha, "paths": sorted(changed_paths)}


def publication_pending(repo: Path, sha: str) -> bool:
    imported = "refs/parhelion/candidates/" + sha
    confirmed = "refs/parhelion/published/" + sha
    refs = _git(repo, "for-each-ref", "--format=%(refname)", imported, confirmed).decode().splitlines()
    return imported in refs and confirmed not in refs
