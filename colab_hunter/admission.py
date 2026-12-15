"""Shared Colab allocation checks. No credentials or endpoint names in state files."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time

from .colab_client import allocation_backoff

MAX_EVENTS_LINES = 500


@contextmanager
def exclusive(path: Path, *, wait=False):
    import fcntl

    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        yield True


def read_state(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Invalid {path.name}")
    return data


def write_state(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temp:
        json.dump(data, temp, allow_nan=False)
    os.replace(temp.name, path)


def candidates(client, accounts, min_cu, last=None):
    """Rotate between otherwise equal slots. Do not count unreadable balances as credit."""
    ordered = list(accounts)
    if last in ordered:
        offset = ordered.index(last) + 1
        ordered = ordered[offset:] + ordered[:offset]
    idle, busy = [], []
    for name in ordered:
        usage = client.parse_usage(name)
        balance = usage["balance_cu"]
        if usage.get("ok", True) and balance is not None and math.isfinite(balance) and balance > min_cu:
            (idle if usage["active_count"] == 0 else busy).append(name)
    return idle + busy


@dataclass(frozen=True)
class Attempt:
    reason: str
    endpoint: str = ""
    delay: int = 0


def cooldown(cfg):
    state = read_state(cfg.state_dir / "admission.json")
    left = math.ceil(state.get("retry_at", 0) - time.time())
    return Attempt(state.get("reason", "backoff"), delay=left) if left > 0 else None


def permitted(cfg, account, session, gpu):
    if session == cfg.workload.session_name:
        return account in cfg.default_accounts and gpu in cfg.allowed_gpus
    return account in cfg.media.accounts and cfg.media.sessions().get(gpu) == session


def request(cfg, client, account, session, gpu, timeout, interval):
    """Allow only one assign in flight per state directory, including across CLI invocations."""
    if not permitted(cfg, account, session, gpu):
        raise ValueError("The requested account, session and GPU are not an allowed combination.")
    path = cfg.state_dir / "admission.json"

    def pause(reason, delay):
        write_state(path, {"reason": reason, "retry_at": time.time() + delay})
        return Attempt(reason, delay=delay)

    with exclusive(cfg.state_dir / "admission.lock") as locked:
        if not locked:
            return Attempt("busy", delay=max(1, interval))
        pending = cooldown(cfg)
        if pending:
            return pending
        # A killed CLI can still leave a live allocation on the server.
        pause("unconfirmed", timeout + 25 + max(60, interval))
        rc, out = client.run(account, ["new", "-s", session, "--gpu", gpu],
                             timeout=timeout + 25, req_timeout=timeout)
        delay = allocation_backoff(out, interval)
        if delay:
            return pause("backoff", delay)
        try:
            live = client.named_session(account, session)
        except RuntimeError:
            return pause("unverified", max(60, interval))
        if live:
            if live[1] != gpu:
                return pause("mismatch", max(60, interval))
            write_state(path, {})
            return Attempt("created" if rc == 0 else "recovered", live[0])
        if rc in (0, 124) or re.search(r"timeout|timed out|connection (?:reset|aborted)|broken pipe|\b50[024]\b", out, re.I):
            return pause("unconfirmed", max(60, interval))
        if re.search(r"\b(?:40[13]|412)\b|unauthorized|precondition failed|too many active", out, re.I):
            return pause("restricted", max(1800, interval))
        write_state(path, {})
        return Attempt("unavailable")


def record_event(state_dir: Path, event: str, **fields) -> None:
    """Append a bounded, sanitized JSONL lifecycle record (never store endpoints or secrets)."""
    allowed = {"account", "gpu", "reason", "uptime_min", "balance_cu", "spent_cu", "detail", "workload"}
    entry = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "event": str(event),
    }
    for key, val in fields.items():
        if key in allowed and val is not None:
            entry[key] = val
    path = state_dir / "events.jsonl"
    try:
        with exclusive(state_dir / "events.lock", wait=True) as locked:
            if not locked:
                return
            lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            lines.append(json.dumps(entry, ensure_ascii=False, allow_nan=False))
            lines = lines[-MAX_EVENTS_LINES:]
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=state_dir, delete=False) as temp:
                temp.write("\n".join(lines) + "\n")
            os.replace(temp.name, path)
    except OSError:
        pass


def release(cfg, client, account, session, gpu, endpoint):
    """Never follow a reused alias. A successful stop alone is not a release receipt."""
    if not permitted(cfg, account, session, gpu):
        return False
    rows = client.sessions(account)
    live = [(ep, card) for name, ep, card in rows if name == session]
    # The CLI interprets a name before an endpoint. Refuse an ambiguous stop target.
    if live != [(endpoint, gpu)] or any(name == endpoint and ep != endpoint for name, ep, _ in rows):
        return False
    if not client.release_endpoint(account, endpoint):
        return False
    return not any(ep == endpoint for _, ep, _ in client.sessions(account))
