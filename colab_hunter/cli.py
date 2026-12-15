"""Command-line interface and multi-account hunting daemon for colab-gpu-hunter."""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from dataclasses import replace
from pathlib import Path

from .colab_client import ColabClient
from .config import HunterConfig, discover_colab_binaries, load_config
from .demand import (
    fetch_activity,
    fmt_age,
    is_demand_active,
    is_production_window_active,
    send_notify,
    send_telegram_alert,
    wait_for_demand,
)
from .gcp import evaluate_credit_guard, run_credit_reminder, run_gcp_check
from . import admission, media, qwen4, status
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


def read_running_pid(pid_path: Path, *, cleanup=True) -> int | None:
    if not pid_path.is_file():
        return None
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip())
        if pid <= 1:
            raise ValueError("Invalid daemon PID")
        os.kill(pid, 0)
        return pid
    except Exception:
        if cleanup:
            pid_path.unlink(missing_ok=True)
        return None


def probe_remote(client: ColabClient, cfg: HunterConfig, acct: str, sess: str) -> dict:
    rc, out = client.run(acct, ["exec", "-s", sess, "--timeout", "25"], stdin_text=build_probe_script(cfg), timeout=35)
    m = re.search(r"^PROBE alive=(True|False) tun=(True|False) ok=(True|False) reqs=(\d+)(?: inflight=(\d+|unknown))?$", out, re.MULTILINE)
    if rc != 0 or not m:
        return {"sampled": False, "ok": False, "alive": False, "tun": False, "reqs": 0}
    return {
        "sampled": True,
        "alive": m.group(1) == "True",
        "tun": m.group(2) == "True",
        "ok": m.group(3) == "True",
        "reqs": int(m.group(4)),
        "inflight": int(m.group(5)) if m.group(5) and m.group(5) != "unknown" else None,
    }


def jittered_interval(seconds, ratio, minimum=0):
    return max(minimum, 1, round(seconds * random.uniform(1 - ratio, 1 + ratio)))


def idle_sample(st, require_metrics):
    if not require_metrics:
        return st["sampled"]
    return st["sampled"] and st["ok"] and st["alive"] and st["tun"] and st.get("inflight") == 0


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
    print(f"  Primary GPUs: {', '.join(cfg.allowed_gpus)} | CU reserve: {cfg.min_cu:g}")
    if cfg.media.accounts:
        print(f"  Media GPUs  : T4, L4 | slots: {', '.join(cfg.media.accounts)} | idle: {cfg.media.idle_min}m")
    if not cfg.default_gpu_order or not set(cfg.default_gpu_order).issubset(cfg.allowed_gpus):
        print("  Invalid GPU order. Set defaults.gpu_order to allowed primary GPUs.")
        return 1
    if cfg.workload.llama_min_vram_mib:
        try:
            build_remote_bootstrap_py(cfg)
        except (OSError, ValueError) as exc:
            print(f"  Qwen4 setup : {exc}")
            return 1
    if not colab_bin or ready == 0:
        print("\nNext steps:")
        if not colab_bin:
            print("  1. uv tool install git+https://github.com/googlecolab/google-colab-cli.git")
        if ready == 0:
            print("  2. ./scripts/auth_account.sh acc1")
        return 1
    print("\nAll required checks passed.")
    return 0


def cmd_status(cfg: HunterConfig, as_json=False) -> int:
    client = ColabClient(cfg, log_fn=log)
    pid = read_running_pid(cfg.pid_path, cleanup=False)
    if as_json:
        print(json.dumps(status.snapshot(cfg, client, bool(pid)), allow_nan=False))
        return 0
    print(f"colab-gpu-hunter status ({now_str()})")
    print(f"  Daemon     : {'running (PID ' + str(pid) + ')' if pid else 'stopped'}")
    for key, ac in cfg.accounts.items():
        if not ac.adc_path.is_file():
            print(f"  [{key}] {ac.label}: ADC missing (run ./scripts/auth_account.sh {key})")
            continue
        u = client.parse_usage(key)
        try:
            s0 = ", ".join(f"{name} ({gpu})" for name, _, gpu in client.sessions(key)) or "none"
        except RuntimeError:
            s0 = "unknown"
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
    with admission.exclusive(cfg.state_dir / "start.lock", wait=True):
        return _start(cfg, args)


def _start(cfg: HunterConfig, args: argparse.Namespace) -> int:
    existing = read_running_pid(cfg.pid_path)
    if existing:
        print(f"Daemon already running (PID {existing}). Use `status` or `stop`.")
        return 0
    if cfg.workload.llama_min_vram_mib:
        try:
            build_remote_bootstrap_py(cfg)
        except (OSError, ValueError) as exc:
            log(f"Qwen4 setup failed: {exc}")
            return 1
    cfg.log_path.parent.mkdir(parents=True, exist_ok=True)
    cfg.pid_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable, "-m", "colab_hunter", "--config", str(cfg.config_path), "hunt",
        "--accounts", args.accounts,
        "--order", args.order,
        "--interval", str(args.interval),
        "--jitter", str(args.jitter),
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
            log(f"Sent SIGTERM to daemon PID {pid}; the stop command will verify and release its named endpoint")
            for _ in range(15):
                current = read_running_pid(cfg.pid_path)
                if not current:
                    break
                if current != pid:
                    log("A new daemon has taken over. Stop it before releasing its session.")
                    return 1
                time.sleep(0.5)
            else:
                log("Shutdown still in progress; check status before starting another daemon")
                return 1

    client = ColabClient(cfg, log_fn=log)
    owned = []
    for key in cfg.ready_accounts():
        try:
            session = client.named_session(key, cfg.workload.session_name)
            if session:
                if session[1] not in cfg.allowed_gpus:
                    log("This session has hardware outside the configured policy.")
                    return 1
                owned.append((key, cfg.workload.session_name, session[1], session[0]))
        except RuntimeError as exc:
            log(str(exc))
            return 1
    if len(owned) > 1:
        log("Multiple accounts have this session name. Verify the intended endpoint before stopping it.")
        return 1
    return int(bool(owned) and not admission.release(cfg, client, *owned[0]))


STARTUP_BUDGET_SECONDS = 45 * 60


def recover_bootstrap(client, cfg, account, session, endpoint, cell, deadline, stopped):
    def left():
        return int(deadline - time.monotonic())

    def boot(timeout):
        idle = min(900, max(1, timeout - 15))
        result = client.run(account, ["exec", "-s", session, "--timeout", str(idle)],
                            stdin_text=cell, timeout=timeout, req_timeout=idle)
        log(f"Bootstrap command completed (exit={result[0]})")
        return result

    if stopped() or left() < 1:
        return None
    rc, output = boot(min(960, left()))
    if rc == 0 and "BOOTSTRAP_OK" in output.splitlines():
        return output

    log("Bootstrap failed; retaining the original assignment for up to 45 minutes from acquisition.")
    send_notify(
        "Colab bootstrap pending",
        f"Account: {cfg.accounts[account].label}\nSession: {session}\n"
        "Startup has not passed yet. Hunter is checking the same assignment and can retry once.",
        cfg.notify,
        log_fn=log,
    )
    retried = False
    while left() > 0 and not stopped():
        try:
            assigned = client.listed_session(account, session, timeout=min(12, left()))
        except RuntimeError:
            assigned = None
        if assigned is False:
            break
        if assigned and endpoint and assigned[0] == endpoint and left() > 0 and not stopped():
            healthy, detail = verify_public_route(
                cfg.tunnel, cfg.workload.api_key_path, attempts=1, timeout=min(8, left()),
            )
            if healthy and detail != "probe_disabled":
                return output
            if not retried and left() > 20 and not stopped():
                retried = True
                log("Retrying bootstrap once on the original assignment.")
                rc, output = boot(left() - 12)
                if rc == 0 and "BOOTSTRAP_OK" in output.splitlines():
                    return output
                continue
        if left() > 0:
            time.sleep(min(8, left()))
    return None


def selection(cfg, args):
    accounts = [name.strip() for name in args.accounts.split(",")]
    order = [gpu.strip().upper() for gpu in args.order.split(",")]
    if len(set(accounts)) != len(accounts) or any(a not in cfg.default_accounts for a in accounts):
        raise ValueError("Choose distinct slots from defaults.accounts.")
    if len(set(order)) != len(order) or any(g not in cfg.allowed_gpus for g in order):
        raise ValueError("Choose distinct GPUs from the allowed list: " + ", ".join(cfg.allowed_gpus))
    return accounts, order


def _hunt_cycle(cfg: HunterConfig, client: ColabClient, args: argparse.Namespace, stop_flag: dict, demand_state: dict) -> int:
    req_accounts, gpu_order = selection(cfg, args)
    if not cfg.ready_accounts(req_accounts):
        raise FileNotFoundError("No authorized ADC credentials found. Run ./scripts/auth_account.sh <account> first.")
    boot_code = build_remote_bootstrap_py(cfg) if cfg.workload.llama_min_vram_mib else None

    sess = cfg.workload.session_name
    known_ready = set(cfg.ready_accounts(req_accounts))
    demand_gate = cfg.demand.enabled and args.idle_min > 0 and not args.no_demand_gate
    hold_window = lambda: (
        not args.once
        and is_production_window_active(cfg.demand.window_path, scope=cfg.demand.window_scope)
    )
    idle_lbl = f"{args.idle_min}m(demand-gated)" if demand_gate else (f"{args.idle_min}m" if args.idle_min > 0 else "off(full-hold)")
    log(
        f"Starting hunt cycle | accounts={','.join(req_accounts)} (ready={','.join(sorted(known_ready))}) "
        f"| order={'->'.join(gpu_order)} | interval={args.interval}s +/- {args.jitter:.0%} "
        f"| max_hours={args.max_hours}h | idle={idle_lbl}"
    )

    hunt_t0 = time.time()
    acquired = False
    reuse_worker = False
    endpoint = ""
    bootstrap_failed = False
    release_reason = None
    acquired_at = None
    idle_stopped = False
    acquired_gpu = ""
    acquired_acct = ""
    start_usage: dict = {"balance_cu": None}
    mount_t0 = time.time()
    round_num = 0

    try:
        while not stop_flag["stop"]:
            cur_ready = cfg.ready_accounts(req_accounts)
            for newly in set(cur_ready) - known_ready:
                log(f"Hot-detected new ADC credentials for [{newly}] ({cfg.accounts[newly].label}); added to pool.")
            known_ready = set(cur_ready)

            matches = []
            # --accounts narrows new assignments, not the inventory of existing ones.
            for acct in cfg.ready_accounts():
                rows = client.sessions(acct)
                if any(name == "?" and gpu in gpu_order for name, _, gpu in rows):
                    raise RuntimeError("Unidentified GPU assignment. Check Colab sessions before retrying.")
                matches.extend((acct, ep, gpu) for name, ep, gpu in rows if name == sess)
            if matches:
                if len(matches) != 1 or matches[0][2] not in gpu_order or matches[0][0] not in req_accounts:
                    raise RuntimeError("Ambiguous or incompatible named session. Leaving assignments unchanged.")
                acquired_acct, endpoint, acquired_gpu = matches[0]
                acquired = reuse_worker = True
                acquired_at = time.monotonic()
                log(f"[{acquired_acct}] Found named {acquired_gpu} session {sess}")
                break

            if demand_gate and not hold_window():
                act = fetch_activity(cfg.demand)
                if is_demand_active(act, args.idle_min, min_ts=demand_state["min_ts"]) is False:
                    if args.once:
                        log(f"No recent traffic (idle {fmt_age(act.get('idle_sec'))} >= {args.idle_min}m); skipping.")
                        return 2
                    if not wait_for_demand(
                        stop_flag, cfg.demand, args.idle_min,
                        min_ts=demand_state["min_ts"], poll_sec=args.demand_poll, log_fn=log,
                        window_active=hold_window,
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

            pending = admission.cooldown(cfg)
            pause_seconds = pending.delay if pending else None
            available = [] if pending else admission.candidates(client, cur_ready, cfg.min_cu)
            if not available and not pending:
                log("No account has verified CU above the reserve. Leaving the request pending.")
            for acct in available:
                if demand_gate and not hold_window():
                    act = fetch_activity(cfg.demand)
                    if is_demand_active(act, args.idle_min, min_ts=demand_state["min_ts"]) is False:
                        break
                for gpu_try in gpu_order:
                    if stop_flag["stop"]:
                        return 0
                    log(f"Round {round_num} [{acct}] requesting Colab {gpu_try}...")
                    attempt = admission.request(cfg, client, acct, sess, gpu_try, args.req_timeout, args.interval)
                    if attempt.endpoint:
                        endpoint = attempt.endpoint
                        acquired, acquired_gpu, acquired_acct = True, gpu_try, acct
                        acquired_at = time.monotonic()
                        break
                    log(f"[{acct}] {gpu_try}: {attempt.reason}")
                    if attempt.delay:
                        pause_seconds = jittered_interval(args.interval, args.jitter, minimum=attempt.delay)
                        log(f"Pausing all allocation attempts for {pause_seconds}s")
                        break
                if acquired or pause_seconds is not None:
                    break

            if acquired:
                break
            if args.once:
                return 2
            if pause_seconds is None and demand_gate and not hold_window():
                act = fetch_activity(cfg.demand)
                if is_demand_active(act, args.idle_min, min_ts=demand_state["min_ts"]) is False:
                    continue
            wait = pause_seconds if pause_seconds is not None else jittered_interval(args.interval, args.jitter)
            for _ in range(wait):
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
            admission.record_event(
                cfg.state_dir, "acquired", account=acquired_acct, gpu=acquired_gpu,
                balance_cu=bal, workload=cfg.workload.kind,
            )
            send_notify(
                f"Colab {acquired_gpu} Acquired",
                f"Account: {acct_label}\nGPU: {acquired_gpu} | Rate: {rate} CU/h | Balance: {bal} CU\nBootstrapping workload ({cfg.workload.kind})...",
                cfg.notify,
                log_fn=log,
            )
            bootstrap_failed = True
            out_b = recover_bootstrap(
                client, cfg, acquired_acct, sess, endpoint, boot_code or build_remote_bootstrap_py(cfg),
                acquired_at + STARTUP_BUDGET_SECONDS, lambda: stop_flag["stop"],
            )
            if stop_flag["stop"]:
                return 0
            if out_b is None:
                release_reason = "bootstrap failed after recovery window or assignment ended"
                raise RuntimeError("Bootstrap failed after recovery window or assignment ended")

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
                admission.record_event(
                    cfg.state_dir, "online", account=acquired_acct, gpu=acquired_gpu,
                    workload=cfg.workload.kind, detail=detail,
                )
                send_notify(
                    f"Colab {acquired_gpu} Online",
                    f"Account: {acct_label}\nGPU: {hw_desc}\nWorkload: {cfg.workload.kind} | Rate: {rate} CU/h\nPolicy: max {args.max_hours:g}h / idle {args.idle_min}m",
                    cfg.notify,
                    log_fn=log,
                )

        mount_t0 = time.time() - (max(0.0, args.elapsed_min) * 60.0 if reattached or awaiting_probe else 0.0)
        last_req_t = time.monotonic()
        require_metrics = cfg.workload.kind == "llama_cpp"
        previously_idle = not require_metrics
        last_vps_ts = 0
        max_sec = args.max_hours * 3600.0
        idle_sec = args.idle_min * 60.0

        while not stop_flag["stop"]:
            for _ in range(60):
                if stop_flag["stop"]:
                    break
                time.sleep(1)
            if stop_flag["stop"]:
                break

            elapsed = time.time() - mount_t0
            if client.named_session(acquired_acct, sess) != (endpoint, acquired_gpu):
                log("Named session ended or changed. Rechecking before taking any further action.")
                return 1
            st = probe_remote(client, cfg, acquired_acct, sess)
            u_now = client.parse_usage(acquired_acct)
            if st["sampled"] and st["reqs"] != last_reqs:
                last_req_t = time.monotonic()
                last_reqs = st["reqs"]
            if st["ok"] and st["alive"]:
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
            vps_act = fetch_activity(cfg.demand) if cfg.demand.enabled else {}
            if cfg.demand.enabled:
                if vps_act.get("ok"):
                    if vps_act.get("last_ts"):
                        last_vps_ts = int(vps_act["last_ts"])
                    if vps_act.get("idle_sec") is not None:
                        vps_req_t = time.monotonic() - max(0.0, float(vps_act["idle_sec"]))
                        if vps_req_t > last_req_t:
                            last_req_t = vps_req_t
            confirmed_idle = idle_sample(st, require_metrics)
            if not confirmed_idle or not previously_idle or (cfg.demand.enabled and (not vps_act.get("ok") or vps_act.get("idle_sec") is None)):
                last_req_t = time.monotonic()
            previously_idle = confirmed_idle if require_metrics else True
            idle_now = time.monotonic() - last_req_t
            max_lbl = f"{args.max_hours * 60:.0f}m" if max_sec > 0 else "inf"
            log(
                f"[{acquired_acct}] running {elapsed/60:.1f}m/{max_lbl} | idle {idle_now/60:.1f}m/{args.idle_min}m "
                f"| reqs={last_reqs} inflight={st.get('inflight')} | ok={st['ok']} tun={st['tun']} "
                f"| balance={u_now['balance_cu']} CU ({u_now['rate_per_hr']} CU/h)"
            )

            if not (st["ok"] and st["alive"] and st["tun"]):
                log("Worker probe unhealthy or unavailable; retaining the original assignment.")

            if max_sec > 0 and elapsed >= max_sec:
                release_reason = f"max hold duration reached ({args.max_hours:g}h)"
                log(f"Reached max_hours={args.max_hours:g}h; rotating GPU.")
                break

            if idle_sec > 0 and elapsed >= min(600.0, idle_sec) and idle_now >= idle_sec and not hold_window():
                if require_metrics:
                    final = probe_remote(client, cfg, acquired_acct, sess)
                    if not idle_sample(final, True) or final["reqs"] != last_reqs:
                        last_req_t = time.monotonic()
                        previously_idle = False
                        continue
                release_reason = f"idle cutoff ({args.idle_min}m without traffic)"
                idle_stopped = True
                demand_state["min_ts"] = last_vps_ts or int(time.time())
                log(f"Idle for {args.idle_min}m; releasing GPU and entering 0-CU standby.")
                break

        return 10 if idle_stopped else 0
    finally:
        if acquired and acquired_acct:
            if release_reason is None or stop_flag["stop"] or (args.keep_on_fail and bootstrap_failed):
                log(f"[{acquired_acct}] Retaining {acquired_gpu} session {sess} for takeover or explicit release.")
            else:
                log(f"Releasing [{acquired_acct}] Colab session {sess}...")
                if not admission.release(cfg, client, acquired_acct, sess, acquired_gpu, endpoint):
                    raise RuntimeError("Could not confirm release of the original endpoint")
                end_u = client.parse_usage(acquired_acct)
                spent = (
                    round(start_usage["balance_cu"] - end_u["balance_cu"], 2)
                    if start_usage["balance_cu"] is not None and end_u["balance_cu"] is not None
                    else None
                )
                run_min = max(0.0, (time.time() - mount_t0) / 60.0)
                log(
                    f"[{acquired_acct}] Released {sess} | reason={release_reason} | uptime={run_min:.0f}m "
                    f"| account balance change={spent} CU | remaining={end_u['balance_cu']} CU | active={end_u['active_count']}"
                )
                admission.record_event(
                    cfg.state_dir, "released", account=acquired_acct, gpu=acquired_gpu,
                    reason=release_reason, uptime_min=round(run_min, 1),
                    spent_cu=spent, balance_cu=end_u["balance_cu"],
                )
                send_notify(
                    f"Colab {acquired_gpu} Offline",
                    f"Account: {cfg.accounts[acquired_acct].label}\nReason: {release_reason} ({run_min:.0f}m)\nAccount balance change: {spent} CU | Remaining: {end_u['balance_cu']} CU",
                    cfg.notify,
                    log_fn=log,
                )


def cmd_hunt(cfg: HunterConfig, args: argparse.Namespace) -> int:
    with admission.exclusive(cfg.state_dir / "hunter.lock") as locked:
        if not locked:
            log("A primary hunter already holds this state directory.")
            return 2
        return _run_hunter(cfg, args)


def _run_hunter(cfg: HunterConfig, args: argparse.Namespace) -> int:
    stop_flag = {"stop": False}

    def on_sig(_sig, _frame):
        stop_flag["stop"] = True
        log("Received stop signal; retaining the named assignment for takeover or explicit stop.")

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
    media.add_commands(sub.add_parser("media", help="Run a job on a shared T4 or L4"))
    qwen4.add_commands(sub.add_parser("qwen4", help="Set up Qwen4 on Colab and Cloud Run"))

    for name, help_txt in [
        ("hunt", "Run foreground multi-account GPU hunting & lifecycle loop"),
        ("start", "Launch detached background daemon (PID-tracked)"),
    ]:
        p = sub.add_parser(name, help=help_txt)
        p.add_argument("--accounts", default=None, help="Comma-separated account keys from config.json")
        p.add_argument("--order", "--gpu", dest="order", default=None, help="GPU priority list within defaults.allowed_gpus, e.g. G4")
        p.add_argument("--interval", type=int, default=None, help="Seconds between hunt rounds")
        p.add_argument("--jitter", type=float, default=None, help="Relative round interval jitter (default 0.15, 0 disables)")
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

    p_status = sub.add_parser("status", help="Show daemon status, account CU balances, and tunnel/traffic state")
    p_status.add_argument("--json", dest="as_json", action="store_true", help="Read-only, filtered slot inventory")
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
    selection(cfg, args)
    if getattr(args, "interval", None) is None:
        args.interval = cfg.interval_sec
    if getattr(args, "jitter", None) is None:
        args.jitter = cfg.jitter_ratio
    if not 0 <= args.jitter <= 0.5:
        raise ValueError("--jitter must be between 0 and 0.5.")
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
    if args.cmd == "qwen4":
        try:
            return qwen4.run(args)
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
            print(f"Qwen4 setup failed: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        ap.error(str(exc))
    if args.cmd == "media":
        try:
            return media.command(cfg, args, ap)
        except (OSError, ValueError, SyntaxError, RuntimeError) as exc:
            print(f"Media operation failed: {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
    if args.cmd == "doctor":
        return cmd_doctor(cfg)
    if args.cmd == "status":
        return cmd_status(cfg, args.as_json)
    if args.cmd == "stop":
        try:
            return cmd_stop(cfg)
        except RuntimeError as exc:
            log(f"Could not verify release: {exc}")
            return 1
    if args.cmd == "test-notify":
        send_notify("colab-gpu-hunter test", "Notification channel check succeeded.",
                    replace(cfg.notify, telegram_enabled=False), log_fn=log)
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
    try:
        _apply_defaults(cfg, args)
    except ValueError as exc:
        ap.error(str(exc))
    if args.cmd == "start":
        return cmd_start(cfg, args)
    if args.cmd == "hunt":
        return cmd_hunt(cfg, args)
    ap.print_help()
    return 0
