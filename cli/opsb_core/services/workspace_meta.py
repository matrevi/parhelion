"""Read clean and legacy contest workspace metadata from local JSON."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import DEFAULT_DIFFICULTIES, read_json
from ..device_env import device_text


#: Fallback contest title when the deployment does not name its organisation/track.
DEFAULT_CONTEST_TITLE = "算子开发赛道"


def default_contest_title() -> str:
    """Legacy contest title; the org and track names are deployment facts, not source facts."""
    org = device_text("contest_org")
    track = device_text("contest_track")
    if org and track:
        return f"第十一届{org}ICT大赛｜{track}AI算子开发赛道（决赛）"
    return DEFAULT_CONTEST_TITLE


def resolve_workspace_meta(workspace: Path) -> dict[str, Any]:
    workspace = workspace.expanduser().resolve()
    clean_manifest = read_json(workspace / "opsb.workspace.json")
    if isinstance(clean_manifest, dict):
        cid = clean_manifest.get("contest_id", "")
        owner = clean_manifest.get("git_owner", "winbeau")
        g_slug = clean_manifest.get("group_slug") or "public"
        c_slug = clean_manifest.get("contest_slug") or ""
        c_url = clean_manifest.get("contest_url") or (
            f"{device_text('judge_base')}/{g_slug}/{c_slug}" if c_slug else device_text("judge_base")
        )
        return {
            "workspace": str(workspace),
            "layout": clean_manifest.get("layout", "clean-agents-first"),
            "contest_id": cid,
            "title": clean_manifest.get("title", workspace.name),
            "team_name": clean_manifest.get("team_name") or "",
            "git_owner": owner,
            "repo_prefix": clean_manifest.get("repo_prefix", ""),
            "npu_ssh_host": clean_manifest.get("npu_ssh_host", "npu"),
            "contest_url": c_url,
            "gitcode_url": f"https://gitcode.com/{owner}",
            "problems": clean_manifest.get("problems", []),
        }

    contest_detail = read_json(workspace / "results" / "scoring-evidence" / "contest-detail.json", {})
    problems_all = read_json(workspace / "results" / "scoring-evidence" / "problems-all.json", {})
    legacy_prefix = device_text("work_prefix")
    legacy_problems = read_json(workspace / legacy_prefix / "problems.json", [])

    normalized = []
    for p in legacy_problems:
        title = p["title"]
        slug = p.get("slug", title.lower())
        p_meta = problems_all.get(title, {}) if isinstance(problems_all, dict) else {}
        diff = int(p_meta.get("difficulty") or DEFAULT_DIFFICULTIES.get(title, 2))
        normalized.append(
            {
                "title": title,
                "slug": slug,
                "repo_slug": f"{legacy_prefix}-{slug}",
                "problem_id": p.get("problem_id", ""),
                "numeric_id": p.get("ID"),
                "difficulty": diff,
                "sdk_version": p.get("sdk_version", "9.1.0"),
                "path": p.get("path", f"{legacy_prefix}/{title}"),
            }
        )

    cid = contest_detail.get("id") or contest_detail.get("_id") or contest_detail.get("name") or ""
    g_slug = str(contest_detail.get("group_name") or "public").strip("/")
    c_slug = str(contest_detail.get("name") or cid).strip("/")
    contest_url = f"{device_text('judge_base')}/{g_slug}/{c_slug}"
    for item in normalized:
        item["problem_url"] = f"{contest_url}/{item['slug']}"
    return {
        "workspace": str(workspace),
        "layout": "legacy-multi-repo" if legacy_problems else "uninitialized",
        "contest_id": cid,
        "title": contest_detail.get("title") or default_contest_title(),
        "team_name": (contest_detail.get("signup_status") or {}).get("team_name") or "",
        "git_owner": "winbeau",
        "repo_prefix": legacy_prefix,
        "npu_ssh_host": "npu",
        "contest_url": contest_url,
        "gitcode_url": "https://gitcode.com/winbeau",
        "problems": normalized,
    }


def resolve_problem_repo(workspace: Path, problem: str) -> tuple[str, Path, dict[str, Any] | None]:
    """Resolve the canonical title, repository path and optional manifest entry."""
    ws = workspace.expanduser().resolve()
    meta = resolve_workspace_meta(ws)
    probs = meta.get("problems") or []
    matched = next((p for p in probs if str(p.get("title", "")).lower() == problem.lower()), None)
    if matched:
        title = str(matched["title"])
        rel = str(matched.get("path") or title)
        return title, (ws / rel).resolve(), matched
    for cand in (ws / problem, ws / device_text("work_prefix") / problem):
        if cand.is_dir():
            return cand.name, cand.resolve(), None
    return problem, (ws / problem).resolve(), None


def is_official_template(repo: Path) -> bool:
    """Official judge template: CMake project + run.sh, no legacy build.sh."""
    try:
        return (
            (repo / "CMakeLists.txt").is_file()
            and (repo / "run.sh").is_file()
            and not (repo / "build.sh").is_file()
        )
    except OSError:
        return False
