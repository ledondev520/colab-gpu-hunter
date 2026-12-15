"""Demand-driven 0-CU standby gating and optional notification helpers."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Callable

from .config import DemandConfig, NotifyConfig

MAX_PRODUCTION_WINDOW_SECONDS = 20 * 3600


def is_production_window_active(
    window_path: Path | None,
    *,
    scope: str = "colab-gpu-hunter",
    now: float | None = None,
) -> bool:
    """Validate an operator-bounded hold window (hard cap <= 20h, 0600 regular file)."""
    if not window_path:
        return False
    try:
        info = window_path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or (info.st_mode & 0o077)
            or info.st_size > 4096
        ):
            return False
        grant = json.loads(window_path.read_bytes().decode("utf-8"))
        if not isinstance(grant, dict):
            return False
        start, end = grant.get("from_epoch"), grant.get("until_epoch")
        current = time.time() if now is None else now
        return (
            grant.get("enabled") is True
            and grant.get("scope") == scope
            and type(start) is int
            and type(end) is int
            and start <= current < end
            and 0 < end - start <= MAX_PRODUCTION_WINDOW_SECONDS
        )
    except (OSError, ValueError, TypeError):
        return False


def fmt_age(sec: int | float | None) -> str:
    if sec is None:
        return "none"
    val = max(0, int(sec))
    if val < 60:
        return f"{val}s"
    if val < 3600:
        return f"{val // 60}m{val % 60:02d}s"
    return f"{val // 3600}h{(val % 3600) // 60:02d}m"


def load_telegram_creds(env_path: Path | None) -> tuple[str, str]:
    if not env_path or not env_path.is_file():
        return "", ""
    vals: dict[str, str] = {}
    for ln in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        vals[k.strip()] = v.strip().strip('"').strip("'")
    return vals.get("TG_BOT_TOKEN", ""), vals.get("TG_CHAT_ID", "")


def send_telegram_alert(
    text: str,
    notify_cfg: NotifyConfig,
    force_vps_relay: bool = False,
    log_fn: Callable[[str], None] = print,
) -> bool:
    if not notify_cfg.telegram_enabled:
        return False
    tok, cid = load_telegram_creds(notify_cfg.telegram_env_path)
    if not tok or not cid:
        return False

    body: dict = {"chat_id": cid, "text": text, "disable_web_page_preview": True}
    if notify_cfg.telegram_action_label and notify_cfg.telegram_action_url:
        body["reply_markup"] = {
            "inline_keyboard": [[{
                "text": notify_cfg.telegram_action_label,
                "url": notify_cfg.telegram_action_url,
            }]]
        }

    payload = json.dumps(body).encode("utf-8")
    last_err = ""
    for attempt in ([] if force_vps_relay else range(2)):
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{tok}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                res = json.loads(resp.read().decode("utf-8"))
                if res.get("ok"):
                    return True
                last_err = f"api_not_ok:{str(res)[:120]}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        if attempt == 0:
            time.sleep(2)

    relay_alias = notify_cfg.telegram_vps_relay_alias
    if not relay_alias:
        log_fn(f"Telegram notification failed: {last_err[:200]}")
        return False

    relay_py = (
        "import json,sys,urllib.request\n"
        "d=json.loads(sys.stdin.read())\n"
        "req=urllib.request.Request(f\"https://api.telegram.org/bot{d['tok']}/sendMessage\","
        "data=json.dumps(d['body']).encode(),headers={'Content-Type':'application/json'},method='POST')\n"
        "with urllib.request.urlopen(req,timeout=12) as r:print(r.read().decode())\n"
    )
    relay_b64 = base64.b64encode(relay_py.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c 'import base64;exec(base64.b64decode(\"{relay_b64}\"))'"
    for v_try in range(2):
        try:
            r = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", relay_alias, remote_cmd],
                input=json.dumps({"tok": tok, "body": body}),
                capture_output=True,
                text=True,
                timeout=20,
            )
            if r.returncode == 0 and '"ok":true' in r.stdout.replace(" ", ""):
                log_fn("Telegram alert delivered via SSH relay.")
                return True
            last_err += f" | relay_rc={r.returncode}:{r.stderr.strip()[:120]}"
        except Exception as exc:
            last_err += f" | relay_{type(exc).__name__}:{exc}"
        if v_try == 0:
            time.sleep(2)
    log_fn(f"Telegram notification failed: {last_err[:240]}")
    return False


def send_notify(
    title: str,
    message: str,
    notify_cfg: NotifyConfig,
    log_fn: Callable[[str], None] = print,
) -> None:
    if notify_cfg.macos_native and sys.platform == "darwin":
        subprocess.run(
            [
                "osascript",
                "-e", "on run argv",
                "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
                "-e", "end run",
                "--",
                str(title),
                str(message),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
        )
    if notify_cfg.telegram_enabled:
        send_telegram_alert(f"[{title}]\n{message}", notify_cfg, log_fn=log_fn)


def parse_activity_json(raw: str) -> dict:
    """Parse status JSON containing activity.{lastTs, idleSec}."""
    data = json.loads(raw)
    act = data.get("activity") or {}
    return {
        "ok": True,
        "ts": data.get("ts"),
        "last_ts": act.get("lastTs"),
        "idle_sec": act.get("idleSec"),
        "backend": str(act.get("backend") or data.get("backend") or ""),
    }


def fetch_activity(demand_cfg: DemandConfig) -> dict:
    if not demand_cfg.enabled:
        return {"ok": False, "last_ts": None, "idle_sec": None, "backend": "", "error": "disabled"}

    err = ""
    if demand_cfg.status_url:
        try:
            req = urllib.request.Request(demand_cfg.status_url, headers={"Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=6) as r:
                if r.status == 200:
                    return parse_activity_json(r.read().decode("utf-8", errors="ignore"))
                err = f"http_{r.status}"
        except Exception as exc:
            err = f"{type(exc).__name__}:{exc}"

    if demand_cfg.vps_ssh_alias and demand_cfg.local_status_port > 0:
        try:
            r = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=6",
                    demand_cfg.vps_ssh_alias,
                    f"curl -sf --max-time 4 http://127.0.0.1:{demand_cfg.local_status_port}/status",
                ],
                capture_output=True,
                text=True,
                timeout=12,
                stdin=subprocess.DEVNULL,
            )
            if r.returncode == 0 and r.stdout.strip():
                return parse_activity_json(r.stdout.strip())
            err += f" | ssh_rc={r.returncode}"
        except Exception as exc:
            err += f" | ssh_{type(exc).__name__}:{exc}"

    return {"ok": False, "last_ts": None, "idle_sec": None, "backend": "", "error": err[:160]}


def is_demand_active(act: dict | None, idle_min: int, min_ts: int = 0) -> bool | None:
    if idle_min <= 0:
        return True
    if not act or not act.get("ok"):
        return None
    last_ts = act.get("last_ts")
    idle_sec = act.get("idle_sec")
    if last_ts is None or idle_sec is None:
        return False
    return int(last_ts) > int(min_ts) and int(idle_sec) < int(idle_min) * 60


def wait_for_demand(
    stop_flag: dict,
    demand_cfg: DemandConfig,
    idle_min: int,
    min_ts: int = 0,
    poll_sec: int | None = None,
    log_fn: Callable[[str], None] = print,
    window_active: Callable[[], bool] | None = None,
) -> bool:
    if idle_min <= 0 or not demand_cfg.enabled or (window_active and window_active()):
        return True
    act = fetch_activity(demand_cfg)
    if is_demand_active(act, idle_min, min_ts=min_ts) is True:
        return True

    age_s = fmt_age(act.get("idle_sec")) if act.get("ok") else f"query_err({act.get('error', '')[:40]})"
    log_fn(
        f"Entering 0-CU demand standby (idle cutoff={idle_min}m, last activity={age_s}). "
        "Will wake automatically when new traffic arrives."
    )
    step = max(5, int(poll_sec if poll_sec is not None else demand_cfg.poll_sec))
    while not stop_flag["stop"]:
        for _ in range(step):
            if stop_flag["stop"]:
                return False
            time.sleep(1)
        if window_active and window_active():
            log_fn("Production hold window is active. Waking GPU hunter.")
            return True
        act = fetch_activity(demand_cfg)
        if is_demand_active(act, idle_min, min_ts=min_ts) is True:
            log_fn(f"New traffic detected (last activity {fmt_age(act.get('idle_sec'))} ago). Waking GPU hunter.")
            return True
    return False
