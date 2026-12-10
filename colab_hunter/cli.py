"""Command-line interface and multi-account hunting daemon for colab-gpu-hunter."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from .colab_client import ColabClient, allocation_backoff
from .config import HunterConfig, discover_colab_binaries, load_config
from .demand import (
    fetch_activity,
    fmt_age,
    is_demand_active,
    send_notify,
    send_telegram_alert,
    wait_for_demand,
)
from .gcp import evaluate_credit_guard, run_credit_reminder, run_gcp_check
from .workloads import (
    build_probe_script,
    build_remote_bootstrap_py,
    check_vps_port,
    verify_public_route,
)


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"[{now_str()}] {msg}", flush=True)


def read_running_pid(pid_path: Path) -> int | None:
    if not pid_path.is_file():
        return None
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        if pid <= 1:
            raise ValueError("Invalid daemon PID")
        os.kill(pid, 0)
        return pid
    except Exception:
        pid_path.unlink(missing_ok=True)
        return None


def probe_remote(client: ColabClient, cfg: HunterConfig, acct: str, sess: str) -> dict:
    rc, out = client.run(acct, ["exec", "-s", sess, "--timeout", "25"], stdin_text=build_probe_script(cfg), timeout=35)
    m = re.search(r"^PROBE alive=(True|False) tun=(True|False) ok=(True|False) reqs=(\d+)$", out, re.MULTILINE)
    if rc != 0 or not m:
        return {"sampled": False, "ok": False, "alive": False, "tun": False, "reqs": 0}
    return {
        "sampled": True,
        "alive": m.group(1) == "True",
        "tun": m.group(2) == "True",
        "ok": m.group(3) == "True",
        "reqs": int(m.group(4)),
    }


def cmd_doctor(cfg: HunterConfig) -> int:
    print(f"colab-gpu-hunter doctor ({now_str()})")
    print(f"  Config file : {cfg.config_path}")
    print(f"  Python      : {sys.version.split()[0]}")
    colab_bin, venv_py = discover_colab_binaries(cfg.colab_venv_python)
    print(f"  colab CLI   : {colab_bin or 'MISSING (install google-colab-cli)'}")
    print(f"  colab venv  : {venv_py or 'not detected'}")
    print(f"  gcloud CLI  : {shutil.which('gcloud') or 'MISSING (only needed for ./scripts/auth_account.sh)'}")
    ready = 0
    for name, ac in cfg.accounts.items():
        ok = ac.adc_path.is_file()
        if ok:
            ready += 1
        print(f"  Account {name:<8}: {'READY' if ok else 'MISSING ADC'} ({ac.adc_path})")
    if cfg.tunnel.enabled:
        k_ok = bool(cfg.tunnel.tunnel_key_path and cfg.tunnel.tunnel_key_path.is_file())
        print(f"  SSH tunnel  : enabled -> {cfg.tunnel.vps_user}@{cfg.tunnel.vps_host} (-R {cfg.tunnel.remote_port}->{cfg.tunnel.local_port}) | key={'OK' if k_ok else 'MISSING'}")
    else:
        print("  SSH tunnel  : disabled (local/standalone mode)")
    print(f"  Demand gate : {'enabled (' + (cfg.demand.status_url or cfg.demand.vps_ssh_alias) + ')' if cfg.demand.enabled else 'disabled'}")
    print(f"  Workload    : {cfg.workload.kind} (session={cfg.workload.session_name})")
    if not colab_bin or ready == 0:
        print("\nNext steps:")
        if not colab_bin:
            print("  1. uv tool install git+https://github.com/googlecolab/google-colab-cli.git")
        if ready == 0:
            print("  2. ./scripts/auth_account.sh acc1")
        return 1
    print("\nAll required checks passed.")
    return 0


def cmd_status(cfg: HunterConfig) -> int:
    client = ColabClient(cfg, log_fn=log)
    pid = read_running_pid(cfg.pid_path)
    print(f"colab-gpu-hunter status ({now_str()})")
    print(f"  Daemon     : {'running (PID ' + str(pid) + ')' if pid else 'stopped'}")
    for key, ac in cfg.accounts.items():
        if not ac.adc_path.is_file():
            print(f"  [{key}] {ac.label}: ADC missing (run ./scripts/auth_account.sh {key})")
            continue
        u = client.parse_usage(key)
        _, s_out = client.run(key, ["sessions"], timeout=30)
        s0 = s_out.splitlines()[0] if s_out else "none"
        print(f"  [{key}] {ac.label}: balance={u['balance_cu']} CU | rate={u['rate_per_hr']} CU/h | active={u['active_count']} | {s0}")
    if cfg.tunnel.enabled:
        vp = check_vps_port(cfg.tunnel)
        if vp.get("skipped"):
            print("  VPS tunnel : ssh alias not set (skipped port check)")
        elif "error" in vp:
            print(f"  VPS tunnel : check error ({vp['error']})")
        else:
            print(f"  VPS tunnel : port {vp['port']} {'ONLINE' if vp['open'] else 'offline'}")
    if cfg.demand.enabled:
        act = fetch_activity(cfg.demand)
        if act.get("ok"):
            print(f"  Traffic    : last call {fmt_age(act.get('idle_sec'))} ago | backend={act.get('backend') or 'idle'}")
        else:
            print(f"  Traffic    : unavailable ({act.get('error', '')})")
    if cfg.log_path.is_file():
        tail = cfg.log_path.read_text(encoding="utf-8", errors="ignore").splitlines()[-5:]
        if tail:
            print("  Recent log :")
            for ln in tail:
                print(f"    {ln}")
    return 0


def cmd_start(cfg: HunterConfig, args: argparse.Namespace) -> int:
    existing = read_running_pid(cfg.pid_path)
    if existing:
        print(f"Daemon already running (PID {existing}). Use `status` or `stop`.")
        return 0
    cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.pid_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-m", "colab_hunter", "--config", str(cfg.config_path), "hunt",
        "--accounts", args.accounts,
        "--order", args.order,
        "--interval", str(args.interval),
        "--req-timeout", str(args.req_timeout),
        "--max-wait", str(args.max_wait),
        "--max-hours", str(args.max_hours),
        "--idle-min", str(args.idle_min),
        "--demand-poll", str(args.demand_poll),
    ]
    if args.no_demand_gate:
        cmd.append("--no-demand-gate")
    if args.elapsed_min > 0:
        cmd.extend(["--elapsed-min", str(args.elapsed_min)])
    if args.keep_on_fail:
        cmd.append("--keep-on-fail")
    with open(cfg.log_path, "a", encoding="utf-8") as lf:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            close_fds=True,
            start_new_session=True,
        )
    cfg.pid_path.write_text(str(proc.pid), encoding="utf-8")
    print(f"Started background daemon (PID {proc.pid}).\nLog file: {cfg.log_path}")
    return 0


def cmd_stop(cfg: HunterConfig) -> int:
    pid = read_running_pid(cfg.pid_path)
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        else:
            log(f"Sent SIGTERM to daemon PID {pid}; it will release its endpoint")
            for _ in range(15):
                if read_running_pid(cfg.pid_path) != pid:
                    return 0
                time.sleep(0.5)
            log("Shutdown still in progress; check status before starting another daemon")
            return 1

    client = ColabClient(cfg, log_fn=log)
    failed = False
    for key in cfg.ready_accounts(list(cfg.accounts.keys())):
        try:
            session = client.named_session(key, cfg.workload.session_name)
            if session and not client.release_endpoint(key, session[0]):
                failed = True
        except RuntimeError as exc:
            log(str(exc))
            failed = True
    return int(failed)


def _hunt_cycle(cfg: HunterConfig, client: ColabClient, args: argparse.Namespace, stop_flag: dict, demand_state: dict) -> int:
    req_accounts = [a.strip() for a in args.accounts.split(",") if a.strip() in cfg.accounts]
    if not req_accounts:
        raise ValueError(f"No valid account names in --accounts={args.accounts!r}")
    if not cfg.ready_accounts(req_accounts):
        raise FileNotFoundError("No authorized ADC credentials found. Run ./scripts/auth_account.sh <account> first.")

    sess = cfg.workload.session_name
    gpu_order = [g.strip().upper() for g in args.order.split(",") if g.strip()]
    known_ready = set(cfg.ready_accounts(req_accounts))
    demand_gate = cfg.demand.enabled and args.idle_min > 0 and not args.no_demand_gate
    idle_lbl = f"{args.idle_min}m(demand-gated)" if demand_gate else (f"{args.idle_min}m" if args.idle_min > 0 else "off(full-hold)")
    log(
        f"Starting hunt cycle | accounts={','.join(req_accounts)} (ready={','.join(sorted(known_ready))}) "
        f"| order={'->'.join(gpu_order)} | interval={args.interval}s | max_hours={args.max_hours}h | idle={idle_lbl}"
    )

    hunt_t0 = time.time()
    acquired = False
    reuse_worker = False
    endpoint = ""
    bootstrap_failed = False
    idle_stopped = False
    acquired_gpu = ""
    acquired_acct = ""
    start_usage: dict = {"balance_cu": None}
    mount_t0 = time.time()
    offline_reason = "bootstrap failed"
    round_num = 0

    try:
        while not stop_flag["stop"]:
            cur_ready = cfg.ready_accounts(req_accounts)
            for newly in set(cur_ready) - known_ready:
                log(f"Hot-detected new ADC credentials for [{newly}] ({cfg.accounts[newly].label}); added to pool.")
            known_ready = set(cur_ready)

            available = []
            for acct in cur_ready:
                session = client.named_session(acct, sess)
                if session is None:
                    available.append(acct)
                elif session[1] in gpu_order:
                    endpoint, acquired_gpu = session
                    acquired_acct = acct
                    acquired = reuse_worker = True
                    log(f"[{acct}] Found named {acquired_gpu} session {sess} ({endpoint})")
                    break
                else:
                    log(f"[{acct}] {sess} already has {session[1]}; leaving it in place")
            if acquired:
                break

            if demand_gate:
                act = fetch_activity(cfg.demand)
                if is_demand_active(act, args.idle_min, min_ts=demand_state["min_ts"]) is False:
                    if args.once:
                        log(f"No recent traffic (idle {fmt_age(act.get('idle_sec'))} >= {args.idle_min}m); skipping.")
                        return 2
                    if not wait_for_demand(
                        stop_flag, cfg.demand, args.idle_min,
                        min_ts=demand_state["min_ts"], poll_sec=args.demand_poll, log_fn=log,
                    ):
                        return 0
                    demand_state["min_ts"] = 0
                    round_num = 0
                    hunt_t0 = time.time()
                    continue

            round_num += 1
            if args.max_wait > 0 and (time.time() - hunt_t0) >= args.max_wait:
                log(f"Reached max_wait={args.max_wait}s without acquiring {gpu_order}; exiting (0 CU spent).")
                return 2

            pause_seconds = None
            for acct in available:
                if demand_gate:
                    act = fetch_activity(cfg.demand)
                    if is_demand_active(act, args.idle_min, min_ts=demand_state["min_ts"]) is False:
                        break
                for gpu_try in gpu_order:
                    if stop_flag["stop"]:
                        return 0
                    t_try = time.time()
                    log(f"Round {round_num} [{acct}] requesting Colab {gpu_try} (0 CU while waiting)...")
                    rc, out = client.run(
                        acct, ["new", "-s", sess, "--gpu", gpu_try],
                        timeout=args.req_timeout + 25, req_timeout=args.req_timeout,
                    )
                    dt_s = time.time() - t_try
                    if rc == 0:
                        endpoint = client.created_endpoint(acct, sess)
                        acquired, acquired_gpu, acquired_acct = True, gpu_try, acct
                        break
                    out_lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
                    reason = " | ".join(out_lines[-3:]) if out_lines else f"exit={rc}"
                    log(f"[{acct}] {gpu_try} unavailable ({dt_s:.1f}s, rc={rc}): {reason[:220]}")
                    pause_seconds = allocation_backoff(out, args.interval)
                    if pause_seconds is not None:
                        log(f"Colab requested backoff; pausing all allocation attempts for {pause_seconds}s")
                        break
                    if rc == 124 or re.search(r"\b(?:readtimeout(?:error)?|timeout(?:error)?|timed out)\b", out, re.I):
                        session = client.named_session(acct, sess)
                        if session and session[1] in gpu_order:
                            endpoint, acquired_gpu = session
                            acquired, acquired_acct = True, acct
                            log(f"[{acct}] Confirmed named {acquired_gpu} session after timeout ({endpoint})")
                        # The server may still be finishing this allocation.
                        break
                if acquired or pause_seconds is not None:
                    break

            if acquired:
                break
            if args.once:
                return 2
            if pause_seconds is None and demand_gate:
                act = fetch_activity(cfg.demand)
                if is_demand_active(act, args.idle_min, min_ts=demand_state["min_ts"]) is False:
                    continue
            for _ in range(pause_seconds if pause_seconds is not None else args.interval):
                if stop_flag["stop"]:
                    return 0
                if args.max_wait > 0 and time.time() - hunt_t0 >= args.max_wait:
                    return 2
                time.sleep(1)

        if not acquired or stop_flag["stop"]:
            return 0

        start_usage = client.parse_usage(acquired_acct)
        rate = start_usage["rate_per_hr"]
        bal = start_usage["balance_cu"]
        acct_label = cfg.accounts[acquired_acct].label

        reattached = False
        awaiting_probe = False
        last_reqs = 0
        mount_t0 = time.time()
        if reuse_worker:
            st0 = probe_remote(client, cfg, acquired_acct, sess)
            if stop_flag["stop"]:
                return 0
            if not st0["sampled"]:
                awaiting_probe = True
                log(f"[{acquired_acct}] Existing worker could not be inspected; monitoring {sess} before taking action")
            elif st0["ok"] and st0["alive"] and st0["tun"]:
                reattached = True
                last_reqs = st0["reqs"]
                log(f"[{acct_label}] Reattached live {acquired_gpu} (reqs={last_reqs}, balance={bal} CU)")

        hw_desc = acquired_gpu
        if not reattached and not awaiting_probe:
            log(f"Acquired [{acct_label}] Colab {acquired_gpu}! balance={bal} CU, rate={rate} CU/h")
            send_notify(
                f"Colab {acquired_gpu} Acquired",
                f"Account: {acct_label}\nGPU: {acquired_gpu} | Rate: {rate} CU/h | Balance: {bal} CU\nBootstrapping workload ({cfg.workload.kind})...",
                cfg.notify,
                log_fn=log,
            )
            bootstrap_failed = True
            boot_code = build_remote_bootstrap_py(cfg)
            rc_b, out_b = client.run(
                acquired_acct, ["exec", "-s", sess, "--timeout", "900"],
                stdin_text=boot_code, timeout=960, req_timeout=900,
            )
            log(f"Remote bootstrap output:\n{out_b[-3000:]}")
            if rc_b != 0 or "BOOTSTRAP_OK" not in out_b:
                clean_out = re.sub(r"\x1b\[[0-9;]*m", "", out_b)
                err_lines = [ln.strip() for ln in clean_out.splitlines() if ln.strip()]
                err_hint = err_lines[-1][:180] if err_lines else f"rc={rc_b}"
                send_notify(
                    f"Colab {acquired_gpu} Bootstrap Failed",
                    f"Account {acct_label} failed (rc={rc_b}); releasing GPU to prevent CU waste.\nReason: {err_hint}",
                    cfg.notify,
                    log_fn=log,
                )
                raise RuntimeError(f"Bootstrap failed (rc={rc_b}): {err_hint}")

            hw_m = re.search(r"HW_GPU=(.+)", out_b)
            hw_desc = hw_m.group(1).strip() if hw_m else acquired_gpu
            bootstrap_failed = False

        route_ok = False
        if not awaiting_probe:
            route_ok, detail = verify_public_route(cfg.tunnel, cfg.workload.api_key_path)
            log(f"Route verification: ok={route_ok} detail={detail} hw={hw_desc}")
            if not route_ok:
                send_notify(
                    f"Colab {acquired_gpu} Route Unavailable",
                    f"Account: {acct_label}. Worker is running; public route verification will retry.",
                    cfg.notify,
                    log_fn=log,
                )
            elif not reattached:
                send_notify(
                    f"Colab {acquired_gpu} Online",
                    f"Account: {acct_label}\nGPU: {hw_desc}\nWorkload: {cfg.workload.kind} | Rate: {rate} CU/h\nPolicy: max {args.max_hours:g}h / idle {args.idle_min}m",
                    cfg.notify,
                    log_fn=log,
                )

        mount_t0 = time.time() - (max(0.0, args.elapsed_min) * 60.0 if reattached or awaiting_probe else 0.0)
        last_req_t = time.time()
        last_vps_ts = 0
        max_sec = args.max_hours * 3600.0
        idle_sec = args.idle_min * 60.0
        dead_strikes = 0
        offline_reason = "manual stop signal"

        while not stop_flag["stop"]:
            for _ in range(60):
                if stop_flag["stop"]:
                    break
                time.sleep(1)
            if stop_flag["stop"]:
                break

            elapsed = time.time() - mount_t0
            st = probe_remote(client, cfg, acquired_acct, sess)
            u_now = client.parse_usage(acquired_acct)
            if st["ok"] and st["alive"]:
                if st["reqs"] > last_reqs:
                    last_req_t = time.time()
                last_reqs = st["reqs"]
                if st["tun"] and not route_ok:
                    route_ok, detail = verify_public_route(cfg.tunnel, cfg.workload.api_key_path)
                    if route_ok:
                        log(f"Public route recovered: {detail}")
                        send_notify(
                            f"Colab {acquired_gpu} Online",
                            f"Account: {acct_label}. Public route verified.",
                            cfg.notify,
                            log_fn=log,
                        )
            if cfg.demand.enabled:
                vps_act = fetch_activity(cfg.demand)
                if vps_act.get("ok"):
                    if vps_act.get("last_ts"):
                        last_vps_ts = int(vps_act["last_ts"])
                    if vps_act.get("idle_sec") is not None:
                        vps_req_t = time.time() - float(vps_act["idle_sec"])
                        if vps_req_t > last_req_t:
                            last_req_t = vps_req_t
            idle_now = time.time() - last_req_t
            max_lbl = f"{args.max_hours * 60:.0f}m" if max_sec > 0 else "inf"
            log(
                f"[{acquired_acct}] running {elapsed/60:.1f}m/{max_lbl} | idle {idle_now/60:.1f}m/{args.idle_min}m "
                f"| reqs={last_reqs} | ok={st['ok']} tun={st['tun']} | balance={u_now['balance_cu']} CU ({u_now['rate_per_hr']} CU/h)"
            )

            if not st["sampled"]:
                dead_strikes = 0
                log("Worker probe unavailable; waiting for a confirmed health result.")
            elif st["ok"] and st["alive"] and st["tun"]:
                dead_strikes = 0
            else:
                dead_strikes += 1
                log(f"Worker health check failed ({dead_strikes}/3)...")
                if dead_strikes >= 3:
                    offline_reason = "3 consecutive confirmed worker health failures"
                    break

            if max_sec > 0 and elapsed >= max_sec:
                offline_reason = f"max hold duration reached ({args.max_hours:g}h)"
                log(f"Reached max_hours={args.max_hours:g}h; rotating GPU.")
                break

            if idle_sec > 0 and elapsed >= min(600.0, idle_sec) and idle_now >= idle_sec:
                offline_reason = f"idle cutoff ({args.idle_min}m without traffic)"
                idle_stopped = True
                demand_state["min_ts"] = last_vps_ts or int(time.time())
                log(f"Idle for {args.idle_min}m; releasing GPU and entering 0-CU standby.")
                break

        return 10 if idle_stopped else 0
    finally:
        if acquired and acquired_acct:
            if args.keep_on_fail and bootstrap_failed and not stop_flag["stop"]:
                log(f"[{acquired_acct}] Keeping {acquired_gpu} session {sess} alive per --keep-on-fail.")
            else:
                log(f"Releasing [{acquired_acct}] Colab session {sess}...")
                if not client.release_endpoint(acquired_acct, endpoint):
                    raise RuntimeError(f"Could not confirm release of {endpoint}")
                end_u = client.parse_usage(acquired_acct)
                spent = (
                    round(start_usage["balance_cu"] - end_u["balance_cu"], 2)
                    if start_usage["balance_cu"] is not None and end_u["balance_cu"] is not None
                    else None
                )
                run_min = max(0.0, (time.time() - mount_t0) / 60.0)
                log(
                    f"[{acquired_acct}] Released {sess} | reason={offline_reason} | uptime={run_min:.0f}m "
                    f"| spent={spent} CU | remaining={end_u['balance_cu']} CU | active={end_u['active_count']}"
                )
                send_notify(
                    f"Colab {acquired_gpu} Offline",
                    f"Account: {cfg.accounts[acquired_acct].label}\nReason: {offline_reason} ({run_min:.0f}m)\nSpent: {spent} CU | Remaining: {end_u['balance_cu']} CU",
                    cfg.notify,
                    log_fn=log,
                )


def cmd_hunt(cfg: HunterConfig, args: argparse.Namespace) -> int:
    stop_flag = {"stop": False}

    def on_sig(_sig, _frame):
        stop_flag["stop"] = True
        log("Received stop signal; releasing active Colab GPU and exiting cleanly...")

    signal.signal(signal.SIGINT, on_sig)
    signal.signal(signal.SIGTERM, on_sig)

    cfg.pid_path.parent.mkdir(parents=True, exist_ok=True)
    other = read_running_pid(cfg.pid_path)
    while other and other != os.getpid() and not stop_flag["stop"]:
        time.sleep(5)
        other = read_running_pid(cfg.pid_path)
    if stop_flag["stop"]:
        return 0

    cfg.pid_path.write_text(str(os.getpid()), encoding="utf-8")
    client = ColabClient(cfg, log_fn=log)
    demand_state = {"min_ts": 0}
    try:
        while not stop_flag["stop"]:
            try:
                rc = _hunt_cycle(cfg, client, args, stop_flag, demand_state)
            except Exception as exc:
                log(f"Hunt cycle error: {type(exc).__name__}: {exc}")
                rc = 1
            if args.once or rc == 2 or stop_flag["stop"]:
                return rc
            args.elapsed_min = 0.0
            if rc == 10:
                continue
            log("Session ended; waiting 15s before next cycle...")
            for _ in range(15):
                if stop_flag["stop"]:
                    return 0
                time.sleep(1)
        return 0
    finally:
        if cfg.pid_path.is_file() and cfg.pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
            cfg.pid_path.unlink(missing_ok=True)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="colab-gpu-hunter",
        description="Multi-account Google Colab GPU hunter with named session recovery, SSH tunnel, and 0-CU demand standby.",
    )
    ap.add_argument("--config", "-c", default=None, help="Path to config.json (default: ./config.json or ~/.config/colab-gpu-hunter/config.json)")
    sub = ap.add_subparsers(dest="cmd")

    for name, help_txt in [
        ("hunt", "Run foreground multi-account GPU hunting & lifecycle loop"),
        ("start", "Launch detached background daemon (PID-tracked)"),
    ]:
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("--accounts", default=None, help="Comma-separated account keys from config.json")
        p.add_argument("--order", "--gpu", dest="order", default=None, help="GPU priority list, e.g. G4,A100,L4")
        p.add_argument("--interval", type=int, default=None, help="Seconds between hunt rounds")
        p.add_argument("--req-timeout", type=int, default=None, help="Per-request Colab assign timeout seconds")
        p.add_argument("--max-wait", type=int, default=None, help="Max total hunt seconds (0 = unlimited)")
        p.add_argument("--max-hours", type=float, default=None, help="Max hold hours before rotating (0 = unlimited)")
        p.add_argument("--idle-min", type=int, default=None, help="Idle cutoff minutes (0 = disable idle cutoff)")
        p.add_argument("--demand-poll", type=int, default=None, help="Standby status polling interval seconds")
        p.add_argument("--no-demand-gate", action="store_true", help="Ignore demand gate and hunt unconditionally")
        p.add_argument("--elapsed-min", type=float, default=0.0, help="Pre-elapsed minutes when hot-reattaching")
        p.add_argument("--keep-on-fail", action="store_true", help="Do not release GPU if bootstrap fails")
        if name == "hunt":
            p.add_argument("--once", action="store_true", help="Run a single hunt attempt and exit")

    sub.add_parser("status", help="Show daemon status, account CU balances, and tunnel/traffic state")
    sub.add_parser("stop", help="Stop the background daemon and release its named Colab session")
    sub.add_parser("doctor", help="Check dependencies, account ADC files, and config validity")
    sub.add_parser("test-notify", help="Send a test notification via configured channels")

    p_gcp = sub.add_parser("gcp-check", help="Inspect gcloud CLI, billing links, and Cloud Run GPU fallback spend")
    p_gcp.add_argument("--hours", type=float, default=24.0, help="Lookback window in hours (default: 24)")
    p_gcp.add_argument("--json", dest="as_json", action="store_true", help="Output JSON")

    p_rem = sub.add_parser("credit-remind", help="Send monthly Google Developer Program GCP credit claim reminder")
    p_rem.add_argument("--force", action="store_true", help="Send immediately regardless of date or monthly dedup")
    p_rem.add_argument("--dry-run", action="store_true", help="Preview message without sending")

    p_grd = sub.add_parser("credit-guard", help="Check monthly GCP credit budget and trip/resume Cloud Run fallback")
    p_grd.add_argument("--dry-run", action="store_true", help="Read-only check without modifying Nginx or sending alerts")
    p_grd.add_argument("--daily", action="store_true", help="Send daily budget summary notification")
    p_grd.add_argument("--trip", action="store_true", help="Manually pause Cloud Run fallback (Colab tunnel unaffected)")
    p_grd.add_argument("--resume", action="store_true", help="Resume Cloud Run fallback after monthly credit renewal")
    return ap


def _apply_defaults(cfg: HunterConfig, args: argparse.Namespace) -> None:
    if getattr(args, "accounts", None) is None:
        args.accounts = ",".join(cfg.default_accounts)
    if getattr(args, "order", None) is None:
        args.order = ",".join(cfg.default_gpu_order)
    if getattr(args, "interval", None) is None:
        args.interval = cfg.interval_sec
    if getattr(args, "req_timeout", None) is None:
        args.req_timeout = cfg.req_timeout_sec
    if getattr(args, "max_wait", None) is None:
        args.max_wait = cfg.max_wait_sec
    if getattr(args, "max_hours", None) is None:
        args.max_hours = cfg.max_hours
    if getattr(args, "idle_min", None) is None:
        args.idle_min = cfg.idle_min
    if getattr(args, "demand_poll", None) is None:
        args.demand_poll = cfg.demand.poll_sec


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        return 0
    cfg = load_config(args.config)
    if args.cmd == "doctor":
        return cmd_doctor(cfg)
    if args.cmd == "status":
        return cmd_status(cfg)
    if args.cmd == "stop":
        return cmd_stop(cfg)
    if args.cmd == "test-notify":
        send_notify("colab-gpu-hunter test", "Notification channel check succeeded.", cfg.notify, log_fn=log)
        if cfg.notify.telegram_enabled:
            ok = send_telegram_alert("[colab-gpu-hunter] Telegram alert channel check succeeded.", cfg.notify, log_fn=log)
            return 0 if ok else 1
        return 0
    if args.cmd == "gcp-check":
        return run_gcp_check(cfg, hours=args.hours, as_json=args.as_json)
    if args.cmd == "credit-remind":
        res = run_credit_reminder(cfg, force=args.force, dry_run=args.dry_run, log_fn=log)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "credit-guard":
        res = evaluate_credit_guard(
            cfg, dry_run=args.dry_run, daily=args.daily,
            force_trip=args.trip, force_resume=args.resume, log_fn=log,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    _apply_defaults(cfg, args)
    if args.cmd == "start":
        return cmd_start(cfg, args)
    if args.cmd == "hunt":
        return cmd_hunt(cfg, args)
    ap.print_help()
    return 0
