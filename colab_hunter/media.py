"""One shared, demand-only T4/L4 slot for explicitly selected Python jobs."""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import subprocess
import sys
import time

from . import admission
from .colab_client import ColabClient

PROBE = """import subprocess
print(subprocess.check_output(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], text=True).strip())
"""
HARDWARE = {"T4": {"Tesla T4", "NVIDIA T4"}, "L4": {"NVIDIA L4"}}


def fingerprint(endpoint):
    return hashlib.sha256(endpoint.encode()).hexdigest()


def watch(cfg):
    """One-shot idle cleanup. The watcher never runs a job or requests hardware."""
    subprocess.Popen(
        [sys.executable, "-m", "colab_hunter", "-c", str(cfg.config_path.resolve()), "media", "reap", "--wait"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


class MediaPool:
    def __init__(self, cfg):
        self.cfg = cfg
        self.client = ColabClient(cfg, log_fn=lambda _: None)
        self.sessions = cfg.media.sessions()
        self.path = cfg.state_dir / "media.json"
        self.lock = cfg.state_dir / "media.lock"

    def save(self, state, phase, **fields):
        state.update(phase=phase, checked_at=time.time(), **fields)
        admission.write_state(self.path, state)

    def inventory(self, accounts):
        matches = []
        for key in accounts:
            for name, endpoint, gpu in self.client.sessions(key):
                if name in self.sessions.values():
                    if self.sessions.get(gpu) != name:
                        raise RuntimeError("Media session has incompatible hardware")
                    matches.append((key, gpu, endpoint))
                elif name == "?" and gpu in self.sessions:
                    raise RuntimeError("Unidentified media assignment")
        if len(matches) > 1:
            raise RuntimeError("Ambiguous media assignments")
        return matches[0] if matches else None

    def matches(self, state, account, gpu, endpoint):
        return (state.get("account") == account and state.get("gpu") == gpu
                and state.get("binding") == fingerprint(endpoint))

    def idle_remaining(self, state):
        return state["last_use"] + self.cfg.media.idle_min * 60 - time.time()

    def reap_locked(self, state, confirm=False):
        if state.get("phase") in ("running", "uncertain"):
            if not confirm:
                return 1
            if state.get("owned") and self.idle_remaining(state) > 0:
                print("Idle grace is still active. Recheck after it expires.", file=sys.stderr)
                return 2
            self.save(state, "idle")
        if not state.get("owned"):
            return 0
        if self.idle_remaining(state) > 0:
            return 0
        acct, gpu = state["account"], state["gpu"]
        if acct not in self.cfg.media.accounts or acct not in self.cfg.ready_accounts([acct]):
            return 1
        session = self.sessions[gpu]
        live = self.client.named_session(acct, session)
        if not live or live[1] != gpu or not self.matches(state, acct, gpu, live[0]):
            self.save({"last_account": acct}, "detached")
            return 0
        if not admission.release(self.cfg, self.client, acct, session, gpu, live[0]):
            self.save(state, "release_unconfirmed")
            return 1
        self.save({"last_account": acct}, "released")
        return 0

    def reap(self, wait, confirm):
        with admission.exclusive(self.cfg.state_dir / "media-reaper.lock") as leader:
            if not leader and wait:
                return 0
            retries = 0
            while True:
                with admission.exclusive(self.lock, wait=wait) as locked:
                    if not locked:
                        return 2
                    state = admission.read_state(self.path)
                    if not state.get("owned"):
                        return self.reap_locked(state, confirm)
                    delay = self.idle_remaining(state)
                    if state["phase"] in ("running", "uncertain"):
                        return self.reap_locked(state, confirm)
                    if not wait or delay <= 0:
                        try:
                            result = self.reap_locked(state, confirm)
                        except RuntimeError:
                            self.save(state, "release_unconfirmed")
                            result = 1
                        if result != 1 or not wait or retries >= 2:
                            return result
                        retries += 1
                        delay = 30 * retries
                time.sleep(delay)

    def acquire(self, state, gpu, pinned, fallback_gpu=None):
        accounts = self.cfg.ready_accounts(self.cfg.media.accounts)
        if not accounts or (state.get("owned") and state["account"] not in accounts):
            return "missing_credentials"
        if state.get("phase") in ("running", "uncertain"):
            return "uncertain"
        gpu_order = [gpu] + ([fallback_gpu] if fallback_gpu and fallback_gpu != gpu else [])
        live = self.inventory(accounts)
        if state.get("owned") and (not live or not self.matches(state, *live)):
            self.save({"last_account": state["account"]}, "detached")
            return "detached"
        if live:
            key, card, endpoint = live
            if card not in gpu_order or pinned and key != pinned:
                self.reap_locked(state)
                return "occupied"
            if not admission.candidates(self.client, [key], self.cfg.min_cu):
                return "no_cu"
            gpu, owned = card, bool(state.get("owned"))
        else:
            pending = admission.cooldown(self.cfg)
            if pending:
                return pending.reason
            keys = [a for a in accounts if not pinned or a == pinned]
            eligible = admission.candidates(self.client, keys, self.cfg.min_cu, state.get("last_account"))
            if not eligible:
                self.save(state, "no_cu")
                return "no_cu"
            key = endpoint = ""
            owned = False
            last_reason = "unavailable"
            acct_candidates = eligible if len(gpu_order) > 1 else eligible[:1]
            for card in gpu_order:
                stop_round = False
                for cand in acct_candidates:
                    self.save(state, "requesting", last_account=cand)
                    attempt = admission.request(self.cfg, self.client, cand, self.sessions[card], card,
                                                self.cfg.req_timeout_sec, self.cfg.interval_sec)
                    if attempt.endpoint:
                        key, gpu, endpoint = cand, card, attempt.endpoint
                        owned = attempt.reason == "created"
                        stop_round = True
                        break
                    last_reason = attempt.reason
                    if attempt.reason != "unavailable" or attempt.delay:
                        self.save(state, attempt.reason)
                        return attempt.reason
                if stop_round:
                    break
            if not endpoint:
                self.save(state, last_reason)
                return last_reason
        self.save(state, "checking", account=key, gpu=gpu, binding=fingerprint(endpoint),
                  owned=owned, last_use=time.time())
        if owned and self.cfg.media.idle_min:
            try:
                watch(self.cfg)
            except OSError:
                self.save(state, "cleanup_failed")
                if not live and admission.release(self.cfg, self.client, key, self.sessions[gpu], gpu, endpoint):
                    self.save({"last_account": key}, "released")
                return "cleanup_failed"
        rc, out = self.client.run(key, ["exec", "-s", self.sessions[gpu], "--timeout", "25"],
                                  stdin_text=PROBE, timeout=45)
        if (rc or not HARDWARE[gpu].intersection(out.splitlines())
                or self.inventory(accounts) != (key, gpu, endpoint)):
            self.save(state, "not_ready")
            return "not_ready"
        return None

    def execute(self, state, code, timeout):
        acct, gpu = state["account"], state["gpu"]
        self.save(state, "running", last_use=time.time())
        rc, out = self.client.run(acct, ["exec", "-s", self.sessions[gpu], "--timeout", str(timeout)],
                                  stdin_text=code, timeout=timeout + 15, req_timeout=timeout)
        live = self.client.named_session(acct, self.sessions[gpu])
        if rc or not live or live[1] != gpu or not self.matches(state, acct, gpu, live[0]):
            # A disconnected kernel can still be executing. Never replay or kill that job automatically.
            self.save(state, "uncertain", last_use=time.time())
            print("Media execution unconfirmed. Check the session before another job or cleanup.", file=sys.stderr)
            return 1
        self.save(state, "idle", last_use=time.time())
        print(out)
        return 0

    def run(self, args, code):
        deadline = time.monotonic() + args.max_wait if args.max_wait else None
        while True:
            reason = "busy"
            with admission.exclusive(self.lock) as locked:
                if locked:
                    state = admission.read_state(self.path)
                    try:
                        reason = self.acquire(state, args.gpu, args.account, args.fallback_gpu)
                    except RuntimeError:
                        reason = "unverified"
                    if not reason:
                        rc = self.execute(state, code, args.timeout)
                        if not rc and not self.cfg.media.idle_min:
                            return self.reap_locked(state)
                        return rc
                    if not self.cfg.media.idle_min and state.get("owned"):
                        self.reap_locked(state)
            print(f"Media pending ({reason}). No job was submitted.", file=sys.stderr)
            if args.once or reason in ("uncertain", "cleanup_failed"):
                return 2
            pending = admission.cooldown(self.cfg)
            wait = 1 if reason == "busy" else max(1, self.cfg.interval_sec, pending.delay if pending else 0)
            if deadline is not None:
                wait = min(wait, max(0, deadline - time.monotonic()))
            time.sleep(wait)
            if deadline is not None and time.monotonic() >= deadline:
                return 2


def add_commands(parser):
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="Execute one approved Python file remotely on the shared media slot")
    run.add_argument("script", type=Path)
    run.add_argument("--gpu", type=str.upper, default="T4", choices=list(HARDWARE))
    run.add_argument("--fallback-gpu", type=str.upper, default=None, choices=list(HARDWARE),
                     help="Optional secondary GPU tried only after all eligible slots report primary unavailable")
    run.add_argument("--account", help="Pin to a configured media slot")
    run.add_argument("--once", action="store_true", help="Return 2 if not ready after one check")
    run.add_argument("--max-wait", type=int, default=0, help="Seconds to wait for admission (0: unlimited)")
    run.add_argument("--timeout", type=int, default=900, help="Remote job timeout in seconds")
    reap = sub.add_parser("reap", help="Verify and release an expired, owned media assignment")
    reap.add_argument("--wait", action="store_true", help=argparse.SUPPRESS)
    reap.add_argument("--confirm-idle", action="store_true", help="After manual verification of an interrupted job")


def command(cfg, args, parser):
    if not cfg.media.accounts:
        parser.error("Set media.accounts to the eligible account slots first.")
    pool = MediaPool(cfg)
    if args.action == "reap":
        return pool.reap(args.wait, args.confirm_idle)
    if args.account is not None and args.account not in cfg.media.accounts:
        parser.error("--account must be an eligible media slot.")
    if args.fallback_gpu is not None and args.fallback_gpu == args.gpu:
        parser.error("--fallback-gpu must differ from --gpu.")
    if args.timeout < 1 or args.max_wait < 0 or args.script.suffix != ".py":
        parser.error("Provide a Python file, a positive timeout and a nonnegative max wait.")
    code = args.script.read_text(encoding="utf-8")
    if not code.strip():
        parser.error("Empty media script.")
    compile(code, "<media>", "exec")
    return pool.run(args, code)
