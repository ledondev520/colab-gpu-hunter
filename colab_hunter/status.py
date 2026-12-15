"""Machine-readable inventory for a local dashboard. Never return raw CLI output."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import re

from . import admission
from .demand import is_production_window_active
from .media import fingerprint


def _busy(path):
    import fcntl

    try:
        with path.open("r") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def snapshot(cfg, client, daemon_running):
    def sample(key):
        if not cfg.accounts[key].adc_path.is_file():
            return {"state": "missing_credentials"}, None
        usage = client.parse_usage(key)
        try:
            rows = client.sessions(key)
        except RuntimeError:
            rows = None
        report = {k: usage[k] for k in ("balance_cu", "rate_per_hr", "active_count")}
        report["state"] = "known" if rows is not None and usage["balance_cu"] is not None else "unknown"
        return report, rows

    with ThreadPoolExecutor(max_workers=min(4, len(cfg.accounts))) as pool:
        samples = dict(zip(cfg.accounts, pool.map(sample, cfg.accounts)))
    alias = {key: key if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", key) else f"slot.{n}"
             for n, key in enumerate(cfg.accounts, 1)}

    def inventory(accounts, sessions):
        device = {"eligible_accounts": [alias[a] for a in accounts], "eligible_gpus": list(sessions),
                  "account": None, "gpu": None, "state": "disabled" if not accounts else "offline"}
        hits = []
        for key in accounts:
            rows = samples[key][1]
            if rows is None:
                device["state"] = "unknown"
                continue
            for name, ep, gpu in rows:
                if name in sessions.values():
                    if sessions.get(gpu) == name:
                        hits.append((key, gpu, ep))
                    else:
                        device["state"] = "unverified"
                elif name == "?" and gpu in sessions:
                    device["state"] = "unverified"
        if len(hits) > 1:
            device["state"] = "ambiguous"
        if len(hits) == 1 and device["state"] not in ("unverified", "ambiguous"):
            key, gpu, ep = hits[0]
            device.update(state="online", account=alias[key], gpu=gpu)
            return device, (key, gpu, fingerprint(ep))
        return device, None

    main, _ = inventory(cfg.default_accounts, {g: cfg.workload.session_name for g in cfg.allowed_gpus})
    media, binding = inventory(cfg.media.accounts, cfg.media.sessions())
    last = admission.read_state(cfg.state_dir / "media.json")
    owned = bool(binding and last.get("owned") is True and
                 binding == (last.get("account"), last.get("gpu"), last.get("binding")))
    phases = {"requesting", "checking", "running", "idle", "uncertain", "detached", "released", "not_ready",
              "no_cu", "unavailable", "backoff", "restricted", "unverified", "release_unconfirmed",
              "busy", "mismatch", "unconfirmed", "cleanup_failed"}
    phase = last.get("phase")
    media.update(owned=owned, busy=_busy(cfg.state_dir / "media.lock"), idle_min=cfg.media.idle_min,
                 last_phase=phase if phase in phases else None)
    pause = admission.cooldown(cfg)
    window_active = is_production_window_active(cfg.demand.window_path, scope=cfg.demand.window_scope)
    return {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "daemon_running": daemon_running,
            "min_cu": cfg.min_cu, "retry_in_sec": pause.delay if pause else 0,
            "production_window_active": window_active,
            "accounts": {alias[k]: s[0] for k, s in samples.items()}, "primary": main, "media": media}
