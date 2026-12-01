"""CLI subcommands for multi-account CANNLab management, card-hours quota, tunnels, and polling start."""
from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from ..services import cannlab_login, cannlab_poll, cannlab_service


def _emit(payload: dict[str, Any], as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        if payload.get("ok") is False:
            msg = (payload.get("error") or {}).get("message") if isinstance(payload.get("error"), dict) else payload.get("error")
            print(f"Error: {msg or 'failed'}", file=sys.stderr)
            if payload.get("hint"):
                print(f"Hint: {payload['hint']}", file=sys.stderr)
        else:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload.get("ok", True) else 1


def _print_status_text(status: dict[str, Any]) -> int:
    print(f"Primary Host: {status.get('active_host')}  |  Pool: {', '.join(status.get('pool') or [])}")
    for acct in status.get("accounts") or []:
        who = acct.get("username") or ("logged-in" if acct.get("authenticated") else "not logged in")
        print(f"\n[{acct['id']}] {acct['label']} ({who})")
        quota = acct.get("quota") or {}
        if quota.get("quota_status") == "ok":
            pts = quota.get("points")
            pts_txt = f"  points={pts}" if pts is not None else ""
            print(f"  Quota:{pts_txt}")
            for it in quota.get("items") or []:
                print(f"    - {it['label']} ({it['type']}): {it['remaining']}/{it['total']} {it['unit_label']} ({it['status']})")
        else:
            obs = acct.get("observed_usage") or {}
            print(f"  Quota: {quota.get('quota_status')} (observed card-h={obs.get('observed_card_hours', 0):.2f})")
        for env in acct.get("environments") or []:
            fw = env.get("tunnel")
            tun = f"127.0.0.1:{fw['local_port']} ({env.get('ssh_alias') or 'unbound'})" if fw else "no-tunnel"
            print(f"  - {env['name']} [{env['id'][:8]}] {env['compute_type']} {env['status']} | {env['desc']} | {tun}")
            if env.get("error_message"):
                print(f"      ERROR: {env['error_message']}")
    polls = [p for p in (status.get("polls") or []) if p.get("state") == "polling"]
    if polls:
        print("\nActive Polls:")
        for p in polls:
            print(f"  - {p['id']} [{p['account_id']}/{p['env_name']}] attempt={p['attempt']} err={p.get('last_error')}")
    return 0


def run_cannlab(args: argparse.Namespace) -> int:
    cmd = getattr(args, "cannlab_cmd", "status")
    as_json = bool(getattr(args, "json", False))

    if cmd == "status":
        res = cannlab_service.get_status(account_id=args.account, include_quota=not args.no_quota)
        if as_json:
            print(json.dumps(res, ensure_ascii=False))
            return 0
        return _print_status_text(res)

    if cmd == "quota":
        status = cannlab_service.get_status(account_id=args.account, include_quota=True)
        out = {
            "ok": True,
            "accounts": [
                {"id": a["id"], "label": a["label"], "username": a.get("username"), "quota": a.get("quota"), "observed_usage": a.get("observed_usage")}
                for a in status["accounts"]
            ],
        }
        return _emit(out, as_json)

    if cmd == "account":
        sub = args.account_cmd
        if sub == "list":
            st = cannlab_service.get_status(include_quota=False)
            return _emit({"ok": True, "accounts": st["accounts"]}, as_json)
        if sub == "add":
            res = cannlab_service.add_account(account_id=args.id or "", label=args.label or "", use_system_home=args.system_home, port_base=args.port_base)
            return _emit(res, as_json)
        if sub == "remove":
            return _emit(cannlab_service.remove_account(args.account_id), as_json)
        if sub == "logout":
            return _emit(cannlab_login.logout_account(args.account_id), as_json)
        if sub == "web-token":
            tok = sys.stdin.read().strip() if args.stdin else (args.token or "").strip()
            return _emit(cannlab_service.set_web_token(args.account_id, tok), as_json)
        if sub == "import-zip":
            return _emit(cannlab_login.import_credentials_zip(args.account_id, args.zip_path), as_json)
        if sub == "login":
            if args.callback_url:
                return _emit(cannlab_login.complete_manual_login(args.account_id, args.callback_url), as_json)
            if args.status_only:
                return _emit({"ok": True, **cannlab_login.get_login_session_state(args.account_id)}, as_json)
            res = cannlab_login.start_login_session(args.account_id, manual=args.manual, no_browser=args.no_browser, port=args.port)
            return _emit(res, as_json)

    if cmd == "env":
        sub = args.env_cmd
        if sub == "list":
            if args.account:
                return _emit(cannlab_service.list_environments(args.account), as_json)
            st = cannlab_service.get_status(include_quota=False)
            return _emit({"ok": True, "accounts": st["accounts"]}, as_json)
        if sub == "start":
            if args.poll:
                results = [
                    cannlab_poll.start_poll(
                        args.account,
                        eid,
                        interval_sec=args.interval,
                        max_attempts=args.max_attempts,
                        timeout_sec=args.timeout,
                        auto_connect=args.connect,
                        alias=args.alias or "",
                        local_port=args.local_port,
                        activate=args.activate,
                        pool=args.pool,
                        recover_on_exception=args.recover_on_exception,
                        background=args.background,
                    )
                    for eid in args.env_ids
                ]
                return _emit({"ok": all(r.get("ok") for r in results), "results": results}, as_json)
            return _emit(cannlab_service.start_environments(args.account, args.env_ids, wait=not args.no_wait), as_json)
        if sub == "stop":
            return _emit(cannlab_service.stop_environments(args.account, args.env_ids, wait=not args.no_wait, disconnect=not args.keep_tunnel), as_json)
        if sub == "recover":
            return _emit(cannlab_service.recover_environment(args.account, args.env_id), as_json)
        if sub == "inspect":
            return _emit(cannlab_service.inspect_environment(args.account, args.env_id), as_json)

    if cmd == "connect":
        res = cannlab_service.connect_environment(
            args.account,
            args.env_id,
            alias=args.alias or "",
            local_port=args.local_port,
            activate=args.activate,
            pool=args.pool,
            start_if_stopped=args.start,
        )
        return _emit(res, as_json)

    if cmd == "disconnect":
        return _emit(cannlab_service.disconnect_environment(args.account, args.env_id), as_json)

    if cmd == "poll":
        sub = args.poll_cmd
        if sub == "list":
            return _emit({"ok": True, "polls": cannlab_poll.list_polls()}, as_json)
        if sub == "start":
            res = cannlab_poll.start_poll(
                args.account,
                args.env_id,
                env_name=args.env_name or "",
                interval_sec=args.interval,
                max_attempts=args.max_attempts,
                timeout_sec=args.timeout,
                auto_connect=not args.no_connect,
                alias=args.alias or "",
                local_port=args.local_port,
                activate=args.activate,
                pool=args.pool,
                recover_on_exception=args.recover_on_exception,
                background=args.background,
            )
            return _emit(res, as_json)
        if sub == "stop":
            return _emit(cannlab_poll.stop_poll(args.job_id), as_json)

    if cmd == "_poll-worker":
        return cannlab_poll.run_poll_loop(args.job_id)

    if cmd == "_login-worker":
        return cannlab_login.run_login_worker(args.account_id, mode=args.mode, port=args.port)

    return 1


def register_cannlab_subcommands(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("cannlab", help="Multi-account CANNLab servers, card-hours quota, tunnels, and polling start")
    c_sub = p.add_subparsers(dest="cannlab_cmd", required=True)

    st = c_sub.add_parser("status", help="Show all accounts, card-hours, environments, tunnels, and polls")
    st.add_argument("--account", default=None)
    st.add_argument("--no-quota", action="store_true")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=run_cannlab)

    qt = c_sub.add_parser("quota", help="Show CANNLab card-hours quota")
    qt.add_argument("--account", default=None)
    qt.add_argument("--json", action="store_true")
    qt.set_defaults(func=run_cannlab)

    ac = c_sub.add_parser("account", help="Manage multiple CANNLab accounts")
    ac_sub = ac.add_subparsers(dest="account_cmd", required=True)
    ac_ls = ac_sub.add_parser("list")
    ac_ls.add_argument("--json", action="store_true")
    ac_ls.set_defaults(func=run_cannlab)

    ac_add = ac_sub.add_parser("add")
    ac_add.add_argument("--id", default="")
    ac_add.add_argument("--label", default="")
    ac_add.add_argument("--system-home", action="store_true")
    ac_add.add_argument("--port-base", type=int, default=0)
    ac_add.add_argument("--json", action="store_true")
    ac_add.set_defaults(func=run_cannlab)

    ac_rm = ac_sub.add_parser("remove")
    ac_rm.add_argument("account_id")
    ac_rm.add_argument("--json", action="store_true")
    ac_rm.set_defaults(func=run_cannlab)

    ac_lo = ac_sub.add_parser("logout")
    ac_lo.add_argument("account_id")
    ac_lo.add_argument("--json", action="store_true")
    ac_lo.set_defaults(func=run_cannlab)

    ac_wt = ac_sub.add_parser("web-token")
    ac_wt.add_argument("account_id")
    ac_wt.add_argument("--token", default="")
    ac_wt.add_argument("--stdin", action="store_true")
    ac_wt.add_argument("--json", action="store_true")
    ac_wt.set_defaults(func=run_cannlab)

    ac_zip = ac_sub.add_parser("import-zip")
    ac_zip.add_argument("account_id")
    ac_zip.add_argument("zip_path")
    ac_zip.add_argument("--json", action="store_true")
    ac_zip.set_defaults(func=run_cannlab)

    ac_li = ac_sub.add_parser("login")
    ac_li.add_argument("account_id")
    ac_li.add_argument("--manual", action="store_true")
    ac_li.add_argument("--no-browser", action="store_true")
    ac_li.add_argument("--port", type=int, default=3000)
    ac_li.add_argument("--callback-url", default="")
    ac_li.add_argument("--status-only", action="store_true")
    ac_li.add_argument("--json", action="store_true")
    ac_li.set_defaults(func=run_cannlab)

    ev = c_sub.add_parser("env", help="Start, stop, list, recover, or inspect CANNLab servers")
    ev_sub = ev.add_subparsers(dest="env_cmd", required=True)
    ev_ls = ev_sub.add_parser("list")
    ev_ls.add_argument("--account", default=None)
    ev_ls.add_argument("--json", action="store_true")
    ev_ls.set_defaults(func=run_cannlab)

    ev_st = ev_sub.add_parser("start")
    ev_st.add_argument("env_ids", nargs="+")
    ev_st.add_argument("--account", required=True)
    ev_st.add_argument("--no-wait", action="store_true")
    ev_st.add_argument("--poll", action="store_true")
    ev_st.add_argument("--interval", type=int, default=15)
    ev_st.add_argument("--max-attempts", type=int, default=0)
    ev_st.add_argument("--timeout", type=int, default=3600)
    ev_st.add_argument("--connect", action="store_true")
    ev_st.add_argument("--alias", default="")
    ev_st.add_argument("--local-port", type=int, default=0)
    ev_st.add_argument("--activate", action="store_true")
    ev_st.add_argument("--pool", action="store_true")
    ev_st.add_argument("--recover-on-exception", action="store_true")
    ev_st.add_argument("--background", action="store_true")
    ev_st.add_argument("--json", action="store_true")
    ev_st.set_defaults(func=run_cannlab)

    ev_sp = ev_sub.add_parser("stop")
    ev_sp.add_argument("env_ids", nargs="+")
    ev_sp.add_argument("--account", required=True)
    ev_sp.add_argument("--no-wait", action="store_true")
    ev_sp.add_argument("--keep-tunnel", action="store_true")
    ev_sp.add_argument("--json", action="store_true")
    ev_sp.set_defaults(func=run_cannlab)

    ev_rc = ev_sub.add_parser("recover")
    ev_rc.add_argument("env_id")
    ev_rc.add_argument("--account", required=True)
    ev_rc.add_argument("--json", action="store_true")
    ev_rc.set_defaults(func=run_cannlab)

    ev_in = ev_sub.add_parser("inspect")
    ev_in.add_argument("env_id")
    ev_in.add_argument("--account", required=True)
    ev_in.add_argument("--json", action="store_true")
    ev_in.set_defaults(func=run_cannlab)

    cn = c_sub.add_parser("connect", help="Open CANNLab port-forward tunnel and bind SSH host")
    cn.add_argument("env_id")
    cn.add_argument("--account", required=True)
    cn.add_argument("--alias", default="")
    cn.add_argument("--local-port", type=int, default=0)
    cn.add_argument("--activate", action="store_true")
    cn.add_argument("--pool", action="store_true")
    cn.add_argument("--start", action="store_true")
    cn.add_argument("--json", action="store_true")
    cn.set_defaults(func=run_cannlab)

    dc = c_sub.add_parser("disconnect", help="Cancel CANNLab port-forward tunnel")
    dc.add_argument("env_id")
    dc.add_argument("--account", required=True)
    dc.add_argument("--json", action="store_true")
    dc.set_defaults(func=run_cannlab)

    pl = c_sub.add_parser("poll", help="Polling-start jobs for grabbing scarce CANNLab machines")
    pl_sub = pl.add_subparsers(dest="poll_cmd", required=True)
    pl_ls = pl_sub.add_parser("list")
    pl_ls.add_argument("--json", action="store_true")
    pl_ls.set_defaults(func=run_cannlab)

    pl_st = pl_sub.add_parser("start")
    pl_st.add_argument("env_id")
    pl_st.add_argument("--account", required=True)
    pl_st.add_argument("--env-name", default="")
    pl_st.add_argument("--interval", type=int, default=15)
    pl_st.add_argument("--max-attempts", type=int, default=0)
    pl_st.add_argument("--timeout", type=int, default=3600)
    pl_st.add_argument("--no-connect", action="store_true")
    pl_st.add_argument("--alias", default="")
    pl_st.add_argument("--local-port", type=int, default=0)
    pl_st.add_argument("--activate", action="store_true")
    pl_st.add_argument("--pool", action="store_true")
    pl_st.add_argument("--recover-on-exception", action="store_true")
    pl_st.add_argument("--background", action="store_true")
    pl_st.add_argument("--json", action="store_true")
    pl_st.set_defaults(func=run_cannlab)

    pl_sp = pl_sub.add_parser("stop")
    pl_sp.add_argument("job_id")
    pl_sp.add_argument("--json", action="store_true")
    pl_sp.set_defaults(func=run_cannlab)

    pw = c_sub.add_parser("_poll-worker")
    pw.add_argument("job_id")
    pw.set_defaults(func=run_cannlab)

    lw = c_sub.add_parser("_login-worker")
    lw.add_argument("account_id")
    lw.add_argument("--mode", default="manual")
    lw.add_argument("--port", type=int, default=3000)
    lw.set_defaults(func=run_cannlab)
