"""GCP CLI integration: monthly Developer credit reminders, Cloud Run cost checks, and credit circuit-breaker."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from .config import GcpConfig, HunterConfig
from .demand import send_notify, send_telegram_alert

_SAFE_LABEL = re.compile(r"[^A-Za-z0-9._-]")

# Reference Cloud Run GPU hourly rates (us-central1, no zonal redundancy)
GPU_HOURLY_RATES_USD = {
    "nvidia-l4": 0.96,            # ~1x L4 + 4 vCPU + 16 GiB
    "nvidia-rtx-pro-6000": 3.19,  # ~1x RTX PRO 6000 (no ZR) + 20 vCPU + 80 GiB
}

DEVELOPER_PORTAL_URL = "https://developers.google.com/profile"
BILLING_CONSOLE_URL = "https://console.cloud.google.com/billing"

ENABLED_GUARD_CONF = "# Cloud Run fallback ENABLED (managed by colab-gpu-hunter credit-guard)\n"
TRIPPED_GUARD_CONF = (
    "# Cloud Run fallback PAUSED by colab-gpu-hunter credit-guard (Colab tunnel unaffected)\n"
    "default_type application/json;\n"
    'add_header X-Backend "credit-guard-paused" always;\n'
    'return 503 \'{"error":{"message":"Cloud Run fallback paused by GCP credit guard; waiting for Colab GPU.","type":"credit_guard"}}\';\n'
)


def _gcloud_env(gcp_cfg: GcpConfig) -> dict[str, str]:
    env = os.environ.copy()
    if gcp_cfg.gcloud_config_dir:
        env["CLOUDSDK_CONFIG"] = str(gcp_cfg.gcloud_config_dir)
    return env


def run_gcloud(args: list[str], gcp_cfg: GcpConfig, timeout: int = 25) -> tuple[int, str]:
    exe = shutil.which("gcloud")
    if not exe:
        return 127, "gcloud CLI not found in PATH"
    try:
        r = subprocess.run(
            [exe, *args],
            env=_gcloud_env(gcp_cfg),
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        out = (r.stdout or "").strip() or (r.stderr or "").strip()
        return r.returncode, out
    except subprocess.TimeoutExpired:
        return 124, f"gcloud timed out after {timeout}s"


def get_access_token(gcp_cfg: GcpConfig) -> str:
    rc, out = run_gcloud(["auth", "print-access-token"], gcp_cfg, timeout=20)
    if rc != 0 or not out:
        raise RuntimeError(f"Failed to obtain gcloud access token (rc={rc}): {out[:200]}")
    return out.splitlines()[-1].strip()


def query_billing_account_id(token: str, project_id: str) -> str:
    if not project_id:
        return ""
    url = f"https://cloudbilling.googleapis.com/v1/projects/{project_id}/billingInfo"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read().decode("utf-8"))
    name = str(data.get("billingAccountName") or "")
    return name.split("/")[-1] if name else ""


def query_cloudrun_billable_seconds(
    token: str,
    project_id: str,
    start_dt: dt.datetime,
    end_dt: dt.datetime,
    service_name: str = "",
) -> dict[str, float]:
    """Query Cloud Monitoring for zero-lag Cloud Run billable instance seconds."""
    if not project_id or end_dt <= start_dt:
        return {}
    start_utc = start_dt.astimezone(dt.timezone.utc)
    end_utc = end_dt.astimezone(dt.timezone.utc)
    span = max(60, int((end_utc - start_utc).total_seconds()))
    period = 300 if span <= 7 * 86400 else 3600
    filt = 'metric.type="run.googleapis.com/container/billable_instance_time"'
    clean_svc = _SAFE_LABEL.sub("", service_name or "")
    if clean_svc:
        filt += f' AND resource.labels.service_name="{clean_svc}"'
    params = urllib.parse.urlencode(
        {
            "filter": filt,
            "interval.startTime": start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "interval.endTime": end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "aggregation.alignmentPeriod": f"{period}s",
            "aggregation.perSeriesAligner": "ALIGN_SUM",
        }
    )
    url = f"https://monitoring.googleapis.com/v3/projects/{project_id}/timeSeries?{params}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    totals: dict[str, float] = {}
    for series in data.get("timeSeries", []):
        rl = series.get("resource", {}).get("labels", {})
        svc = f"{rl.get('service_name', 'unknown')} ({rl.get('location', 'unknown')})"
        sec = 0.0
        for pt in series.get("points", []):
            val = pt.get("value", {})
            sec += float(val.get("doubleValue", val.get("int64Value", 0)))
        totals[svc] = totals.get(svc, 0.0) + sec
    return totals


def query_cloudrun_live_instances(token: str, project_id: str, service_name: str = "") -> dict[str, dict[str, int]]:
    if not project_id:
        return {}
    now = dt.datetime.now(dt.timezone.utc)
    start = now - dt.timedelta(minutes=20)
    filt = 'metric.type="run.googleapis.com/container/instance_count"'
    clean_svc = _SAFE_LABEL.sub("", service_name or "")
    if clean_svc:
        filt += f' AND resource.labels.service_name="{clean_svc}"'
    params = urllib.parse.urlencode(
        {
            "filter": filt,
            "interval.startTime": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "interval.endTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "aggregation.alignmentPeriod": "60s",
            "aggregation.perSeriesAligner": "ALIGN_MAX",
        }
    )
    url = f"https://monitoring.googleapis.com/v3/projects/{project_id}/timeSeries?{params}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    live: dict[str, dict[str, int]] = {}
    for series in data.get("timeSeries", []):
        rl = series.get("resource", {}).get("labels", {})
        svc = f"{rl.get('service_name', 'unknown')} ({rl.get('location', 'unknown')})"
        state = series.get("metric", {}).get("labels", {}).get("state", "unknown")
        pts = series.get("points", [])
        if pts and state in ("active", "idle"):
            live.setdefault(svc, {"active": 0, "idle": 0})[state] = int(pts[0].get("value", {}).get("int64Value", 0))
    return live


def resolve_hourly_rate(gcp_cfg: GcpConfig) -> float:
    if gcp_cfg.hourly_rate_usd > 0:
        return gcp_cfg.hourly_rate_usd
    return GPU_HOURLY_RATES_USD.get(gcp_cfg.cloudrun_gpu_type.lower(), 1.0)


def estimate_cost_usd(billable_sec: float, hourly_rate_usd: float) -> float:
    return round(max(0.0, float(billable_sec)) * (float(hourly_rate_usd) / 3600.0), 2)


def is_guard_tripped(conf_path: Path | None) -> bool:
    if not conf_path or not conf_path.is_file():
        return False
    return "return 503" in conf_path.read_text(encoding="utf-8", errors="ignore")


def apply_guard_conf(conf_path: Path, trip: bool, reload_nginx: bool = True, dry_run: bool = False) -> bool:
    target = TRIPPED_GUARD_CONF if trip else ENABLED_GUARD_CONF
    cur = conf_path.read_text(encoding="utf-8", errors="ignore") if conf_path.is_file() else ""
    if cur == target:
        return False
    if dry_run:
        return True
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = conf_path.with_suffix(".conf.tmp")
    tmp.write_text(target, encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, conf_path)
    if reload_nginx and shutil.which("nginx"):
        chk = subprocess.run(["nginx", "-t"], capture_output=True, text=True, timeout=15)
        if chk.returncode != 0:
            conf_path.write_text(cur, encoding="utf-8")
            raise RuntimeError(f"nginx -t failed, rolled back guard file: {chk.stderr.strip()[:200]}")
        if shutil.which("systemctl"):
            subprocess.run(["systemctl", "reload", "nginx"], check=True, timeout=15)
        else:
            subprocess.run(["nginx", "-s", "reload"], check=True, timeout=15)
    return True


def _load_state(path: Path) -> dict:
    if path.is_file():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_state(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def billing_links(billing_id: str, project_id: str) -> dict[str, str]:
    base = f"{BILLING_CONSOLE_URL}/{billing_id}" if billing_id else BILLING_CONSOLE_URL
    return {
        "developer_credits": DEVELOPER_PORTAL_URL,
        "billing_credits": f"{base}/credits/all" if billing_id else BILLING_CONSOLE_URL,
        "sku_reports": f"{base}/reports?project={project_id}" if (billing_id and project_id) else BILLING_CONSOLE_URL,
    }


def run_gcp_check(cfg: HunterConfig, hours: float = 24.0, as_json: bool = False) -> int:
    gcp = cfg.gcp
    rc_v, ver = run_gcloud(["--version"], gcp, timeout=15)
    first_ver = ver.splitlines()[0] if ver else "not installed"
    project_id = gcp.project_id
    if not project_id and rc_v == 0:
        rc_p, p_out = run_gcloud(["config", "get-value", "project"], gcp, timeout=15)
        if rc_p == 0 and p_out and p_out != "(unset)":
            project_id = p_out.splitlines()[-1].strip()

    rate_h = resolve_hourly_rate(gcp)
    report: dict = {
        "gcloud": first_ver,
        "project_id": project_id,
        "region": gcp.region,
        "cloudrun_service": gcp.cloudrun_service,
        "cloudrun_gpu_type": gcp.cloudrun_gpu_type,
        "est_hourly_rate_usd": rate_h,
        "monthly_credit_usd": gcp.monthly_credit_usd,
        "billing_account_id": gcp.billing_account_id,
        "guard_tripped": is_guard_tripped(gcp.guard_conf_path),
        "window_hours": hours,
        "services": {},
        "live_instances": {},
        "window_est_usd": 0.0,
    }

    if rc_v == 0 and project_id:
        try:
            tok = get_access_token(gcp)
            live_bid = query_billing_account_id(tok, project_id)
            if live_bid:
                report["billing_account_id"] = live_bid
            now = dt.datetime.now(dt.timezone.utc)
            billable = query_cloudrun_billable_seconds(
                tok, project_id, now - dt.timedelta(hours=hours), now, service_name=gcp.cloudrun_service
            )
            live = query_cloudrun_live_instances(tok, project_id, service_name=gcp.cloudrun_service)
            total_sec = sum(billable.values())
            report["services"] = {
                k: {"minutes": round(v / 60.0, 1), "est_usd": estimate_cost_usd(v, rate_h)}
                for k, v in billable.items()
            }
            report["live_instances"] = live
            report["window_est_usd"] = estimate_cost_usd(total_sec, rate_h)
        except Exception as exc:
            report["monitoring_error"] = str(exc)

    report["links"] = billing_links(report["billing_account_id"], project_id)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print("GCP & Cloud Run Fallback Status")
    print(f"  gcloud CLI      : {report['gcloud']}")
    print(f"  Project         : {project_id or '(unset - run ./scripts/gcp_setup.sh)'}")
    print(f"  Billing Account : {report['billing_account_id'] or '(unknown)'}")
    print(f"  Cloud Run       : {gcp.cloudrun_service or '(not set)'} @ {gcp.region} ({gcp.cloudrun_gpu_type}, ~${rate_h:.2f}/h)")
    print(f"  Guard Status    : {'PAUSED (503)' if report['guard_tripped'] else 'ENABLED'}")
    if "monitoring_error" in report:
        print(f"  Monitoring      : unavailable ({report['monitoring_error'][:140]})")
    else:
        print(f"  Last {hours:g}h Cost : ${report['window_est_usd']:.2f} (monthly credit budget: ${gcp.monthly_credit_usd:.2f})")
        if report["live_instances"]:
            for svc, st in report["live_instances"].items():
                print(f"  Live Instance   : {svc} active={st['active']} idle={st['idle']}")
        else:
            print("  Live Instance   : 0 active / 0 idle (scaled to zero, $0/h)")
    print("  Useful Links:")
    print(f"    - Developer Credits Portal : {report['links']['developer_credits']}")
    print(f"    - Billing Credits Balance  : {report['links']['billing_credits']}")
    print(f"    - Cloud Run SKU Reports    : {report['links']['sku_reports']}")
    return 0


def evaluate_credit_guard(
    cfg: HunterConfig,
    dry_run: bool = False,
    daily: bool = False,
    force_trip: bool = False,
    force_resume: bool = False,
    log_fn: Callable[[str], None] = print,
) -> dict:
    """Evaluate month-to-date Cloud Run GPU spend against monthly credit and trip/resume Nginx guard."""
    gcp = cfg.gcp
    state_path = cfg.state_dir / "gcp_credit_state.json"
    st = _load_state(state_path)
    now = dt.datetime.now().astimezone()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    if force_resume and gcp.guard_conf_path:
        changed = apply_guard_conf(gcp.guard_conf_path, trip=False, dry_run=dry_run)
        if not dry_run:
            st["last_action"] = "manual_resume"
            st["updated_at"] = now.isoformat(timespec="seconds")
            _save_state(state_path, st)
        return {"ok": True, "action": "resumed" if changed else "already_enabled", "tripped": is_guard_tripped(gcp.guard_conf_path)}

    if force_trip and gcp.guard_conf_path:
        changed = apply_guard_conf(gcp.guard_conf_path, trip=True, dry_run=dry_run)
        if not dry_run:
            st["last_action"] = "manual_trip"
            st["updated_at"] = now.isoformat(timespec="seconds")
            _save_state(state_path, st)
        return {"ok": True, "action": "tripped" if changed else "already_tripped", "tripped": is_guard_tripped(gcp.guard_conf_path)}

    rate_h = resolve_hourly_rate(gcp)
    mtd_sec = 0.0
    today_sec = 0.0
    live_bid = gcp.billing_account_id
    if gcp.project_id:
        tok = get_access_token(gcp)
        live_bid = query_billing_account_id(tok, gcp.project_id) or live_bid
        mtd_map = query_cloudrun_billable_seconds(tok, gcp.project_id, month_start, now, service_name=gcp.cloudrun_service)
        day_map = query_cloudrun_billable_seconds(tok, gcp.project_id, today_start, now, service_name=gcp.cloudrun_service)
        mtd_sec = sum(mtd_map.values())
        today_sec = sum(day_map.values())

    mtd_usd = estimate_cost_usd(mtd_sec, rate_h)
    today_usd = estimate_cost_usd(today_sec, rate_h)
    est_remaining = round(max(0.0, gcp.monthly_credit_usd - mtd_usd), 2)
    tripped_now = is_guard_tripped(gcp.guard_conf_path)
    action = "none"

    if gcp.monthly_credit_usd > 0 and est_remaining <= gcp.hard_stop_usd and not tripped_now:
        if gcp.guard_conf_path:
            apply_guard_conf(gcp.guard_conf_path, trip=True, dry_run=dry_run)
        action = "tripped"
        if not dry_run:
            send_notify(
                "GCP Credit Guard Tripped",
                (
                    f"Estimated remaining monthly credit ${est_remaining:.2f} <= hard stop ${gcp.hard_stop_usd:.2f}.\n"
                    f"Month-to-date Cloud Run spend: ${mtd_usd:.2f} ({mtd_sec / 60:.1f}m).\n"
                    "Cloud Run fallback has been paused; Colab GPU tunnel remains unaffected."
                ),
                cfg.notify,
                log_fn=log_fn,
            )
    elif gcp.monthly_credit_usd > 0 and est_remaining <= gcp.warn_usd and not tripped_now:
        today_key = now.strftime("%Y-%m-%d")
        if st.get("last_warn_day") != today_key:
            action = "warned"
            if not dry_run:
                st["last_warn_day"] = today_key
                send_notify(
                    "GCP Monthly Credit Low",
                    (
                        f"Estimated remaining credit: ${est_remaining:.2f} (warn <= ${gcp.warn_usd:.2f}, stop <= ${gcp.hard_stop_usd:.2f}).\n"
                        f"Today Cloud Run fallback: {today_sec / 60:.1f}m (~${today_usd:.2f})."
                    ),
                    cfg.notify,
                    log_fn=log_fn,
                )

    sent_daily = False
    today_key = now.strftime("%Y-%m-%d")
    if daily and (dry_run or st.get("last_daily_day") != today_key):
        links = billing_links(live_bid, gcp.project_id)
        summary_msg = (
            f"[GCP Credit Daily Check · {today_key}]\n"
            f"- Project: {gcp.project_id or 'unset'} | Billing: {live_bid or 'unknown'}\n"
            f"- Month-to-date Cloud Run: {mtd_sec / 60:.1f}m (~${mtd_usd:.2f}) | Today: {today_sec / 60:.1f}m (~${today_usd:.2f})\n"
            f"- Est. remaining credit: ${est_remaining:.2f} / ${gcp.monthly_credit_usd:.2f}\n"
            f"- Guard state: {'PAUSED' if (tripped_now or action == 'tripped') else 'ENABLED'}\n"
            f"- Credits page: {links['billing_credits']}"
        )
        if not dry_run:
            send_notify("GCP Credit Daily Check", summary_msg, cfg.notify, log_fn=log_fn)
            st["last_daily_day"] = today_key
            sent_daily = True

    if not dry_run:
        st["last_check"] = now.isoformat(timespec="seconds")
        st["mtd_usd"] = mtd_usd
        st["est_remaining_usd"] = est_remaining
        _save_state(state_path, st)

    return {
        "ok": True,
        "checked_at": now.isoformat(timespec="seconds"),
        "project_id": gcp.project_id,
        "billing_account_id": live_bid,
        "mtd_minutes": round(mtd_sec / 60.0, 1),
        "mtd_usd": mtd_usd,
        "today_minutes": round(today_sec / 60.0, 1),
        "today_usd": today_usd,
        "monthly_credit_usd": gcp.monthly_credit_usd,
        "est_remaining_usd": est_remaining,
        "tripped": is_guard_tripped(gcp.guard_conf_path) if not dry_run else (tripped_now or action == "tripped"),
        "action": action,
        "sent_daily": sent_daily,
    }


def run_credit_reminder(
    cfg: HunterConfig,
    force: bool = False,
    dry_run: bool = False,
    now_override: dt.datetime | None = None,
    log_fn: Callable[[str], None] = print,
) -> dict:
    """Send a deduplicated monthly reminder to claim Google Developer Program GCP credits."""
    gcp = cfg.gcp
    state_path = cfg.state_dir / "credit_remind_state.json"
    st = _load_state(state_path)
    now = now_override or dt.datetime.now().astimezone()
    ym = now.strftime("%Y-%m")
    claim_day = max(1, min(28, int(gcp.credit_claim_day)))

    if not force:
        if st.get("last_sent_ym") == ym:
            return {"sent": False, "reason": f"already_sent_for_{ym}", "ym": ym}
        if now.day < claim_day:
            return {"sent": False, "reason": f"before_claim_day_{claim_day}", "ym": ym}

    links = billing_links(gcp.billing_account_id, gcp.project_id)
    title = f"GCP Developer 每月赠金领取提醒 ({ym})"
    body = (
        f"本月 ({ym}) 的 Google Developer Program / AI Ultra 每月 GCP 赠金已到领取窗口（设定日：每月 {claim_day} 日）。\n"
        f"1. 打开开发者权益页领取/核对本月赠金：{links['developer_credits']}\n"
        f"2. 核对结算账号赠金余额：{links['billing_credits']}\n"
        f"3. 若上月触发了 Cloud Run 赠金熔断，确认新赠金到账后执行：\n"
        "   python3 -m colab_hunter credit-guard --resume"
    )
    if dry_run:
        return {"sent": False, "dry_run": True, "ym": ym, "title": title, "message": body}

    send_notify(title, body, cfg.notify, log_fn=log_fn)
    st["last_sent_ym"] = ym
    st["sent_at"] = now.isoformat(timespec="seconds")
    _save_state(state_path, st)
    log_fn(f"Monthly Developer credit reminder sent for {ym}.")
    return {"sent": True, "ym": ym, "title": title}
