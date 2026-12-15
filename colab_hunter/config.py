"""Configuration loading, path expansion, and environment discovery."""

from __future__ import annotations

import json
import math
import re
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_CANDIDATES = (
    Path("config.json"),
    Path.home() / ".config" / "colab-gpu-hunter" / "config.json",
)


def expand_path(raw: str | Path | None) -> Path | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    return Path(os.path.expandvars(s)).expanduser()


def discover_colab_binaries(explicit_venv_py: str = "") -> tuple[str | None, Path | None]:
    """Locate the `colab` CLI executable and its owning venv Python interpreter."""
    colab_bin = shutil.which("colab")
    if not colab_bin:
        for cand in (
            Path.home() / ".local" / "bin" / "colab",
            Path("/opt/homebrew/bin/colab"),
            Path("/usr/local/bin/colab"),
        ):
            if cand.is_file() and os.access(cand, os.X_OK):
                colab_bin = str(cand)
                break

    venv_py: Path | None = expand_path(explicit_venv_py) if explicit_venv_py else None
    if venv_py and not venv_py.is_file():
        venv_py = None

    if venv_py is None and colab_bin:
        resolved = Path(colab_bin).resolve()
        for name in ("python3", "python"):
            cand = resolved.parent / name
            if cand.is_file():
                venv_py = cand
                break

    return colab_bin, venv_py


@dataclass
class AccountConfig:
    name: str
    label: str
    adc_path: Path
    colab_config_path: Path


@dataclass
class TunnelConfig:
    enabled: bool = False
    vps_host: str = ""
    vps_ssh_alias: str = ""
    vps_user: str = ""
    tunnel_key_path: Path | None = None
    known_hosts_path: Path | None = None
    remote_port: int = 18942
    local_port: int = 18080
    extra_forwards: list[dict[str, int]] = field(default_factory=list)
    public_probe_url: str = ""
    public_probe_header: str = ""
    public_probe_expect: str = ""


@dataclass
class DemandConfig:
    enabled: bool = False
    status_url: str = ""
    vps_ssh_alias: str = ""
    local_status_port: int = 18940
    poll_sec: int = 20
    window_path: Path | None = None
    window_scope: str = "colab-gpu-hunter"


@dataclass
class NotifyConfig:
    macos_native: bool = True
    telegram_enabled: bool = False
    telegram_env_path: Path | None = None
    telegram_action_label: str = ""
    telegram_action_url: str = ""
    telegram_vps_relay_alias: str = ""


@dataclass
class GcpConfig:
    project_id: str = ""
    billing_account_id: str = ""
    region: str = "us-central1"
    gcloud_config_dir: Path | None = None
    cloudrun_service: str = "colab-fallback-llm"
    cloudrun_gpu_type: str = "nvidia-l4"
    hourly_rate_usd: float = 0.0
    monthly_credit_usd: float = 100.0
    warn_usd: float = 15.0
    hard_stop_usd: float = 5.0
    credit_claim_day: int = 1
    guard_conf_path: Path | None = None


@dataclass
class WorkloadConfig:
    kind: str = "noop"
    session_name: str = "colab-gpu-worker"
    health_url: str = "http://127.0.0.1:18080/health"
    api_key_path: Path | None = None
    custom_script_path: Path | None = None
    llama_release_tag: str = "b13044"
    llama_model_id: str = "local-llm"
    llama_gguf_files: list[dict[str, str]] = field(default_factory=list)
    llama_gguf_entry: str = ""
    llama_mmproj: str = ""
    llama_min_vram_mib: int = 0
    sidecar_script_path: Path | None = None
    sidecar_port: int = 18081
    sidecar_min_vram_mib: int = 70000
    sidecar_pip_packages: list[str] = field(default_factory=list)
    extra_env: dict[str, str] = field(default_factory=dict)


@dataclass
class MediaConfig:
    accounts: list[str] = field(default_factory=list)
    idle_min: int = 10
    session_prefix: str = "hunter-media"

    def sessions(self) -> dict[str, str]:
        return {gpu: f"{self.session_prefix}-{gpu.lower()}" for gpu in ("T4", "L4")}


def _slots(items, allowed, field_name):
    if isinstance(items, str):
        items = [slot.strip() for slot in items.split(",")]
    if (not isinstance(items, list) or any(not isinstance(key, str) or key not in allowed for key in items)
            or len(items) != len(set(items))):
        raise ValueError(f"Invalid or duplicate slot in {field_name}")
    return items


@dataclass
class HunterConfig:
    config_path: Path
    state_dir: Path
    pid_path: Path
    log_path: Path
    accounts: dict[str, AccountConfig]
    default_accounts: list[str]
    default_gpu_order: list[str]
    interval_sec: int
    req_timeout_sec: int
    max_wait_sec: int
    max_hours: float
    idle_min: int
    colab_venv_python: str
    tunnel: TunnelConfig
    demand: DemandConfig
    notify: NotifyConfig
    workload: WorkloadConfig
    gcp: GcpConfig = field(default_factory=GcpConfig)
    jitter_ratio: float = 0.15
    min_cu: float = 0
    allowed_gpus: list[str] = field(default_factory=lambda: ["G4", "T4", "L4"])
    media: MediaConfig = field(default_factory=MediaConfig)

    def ready_accounts(self, names: list[str] | None = None) -> list[str]:
        pool = names if names is not None else self.default_accounts
        return [a for a in pool if a in self.accounts and self.accounts[a].adc_path.is_file()]


def resolve_config_path(raw: str | None = None) -> Path:
    if raw:
        p = expand_path(raw)
        assert p is not None
        return p
    env_p = os.environ.get("COLAB_HUNTER_CONFIG", "").strip()
    if env_p:
        p = expand_path(env_p)
        assert p is not None
        return p
    for cand in DEFAULT_CONFIG_CANDIDATES:
        if cand.is_file():
            return cand.resolve()
    return DEFAULT_CONFIG_CANDIDATES[0].resolve()


def load_config(raw_path: str | None = None) -> HunterConfig:
    cfg_path = resolve_config_path(raw_path)
    if not cfg_path.is_file():
        raise FileNotFoundError(
            f"Config file not found: {cfg_path}\n"
            "Copy config.example.json to config.json and customize your account slots."
        )
    data: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))

    state_dir = expand_path(data.get("state_dir") or "~/.config/colab-gpu-hunter")
    assert state_dir is not None
    pid_path = expand_path(data.get("pid_path")) or (state_dir / "hunter.pid")
    log_path = expand_path(data.get("log_path")) or (state_dir / "hunter.log")

    raw_accounts = data.get("accounts") or {}
    if not isinstance(raw_accounts, dict) or not raw_accounts:
        raise ValueError("Config must define at least one entry under 'accounts'.")

    accounts: dict[str, AccountConfig] = {}
    for name, item in raw_accounts.items():
        if not isinstance(item, dict):
            continue
        adc = expand_path(item.get("adc_path") or f"~/.config/gcloud-{name}/application_default_credentials.json")
        ccfg = expand_path(item.get("colab_config_path") or f"~/.config/colab-cli/{name}.json")
        assert adc is not None and ccfg is not None
        accounts[name] = AccountConfig(
            name=name,
            label=str(item.get("label") or name),
            adc_path=adc,
            colab_config_path=ccfg,
        )

    defaults = data.get("defaults") or {}
    default_accounts = _slots(defaults.get("accounts", list(accounts)), accounts, "defaults.accounts")
    if not default_accounts:
        raise ValueError("defaults.accounts must include a configured slot")
    raw_order = defaults.get("gpu_order", ["G4"])
    if isinstance(raw_order, str):
        raw_order = raw_order.split(",")
    if not isinstance(raw_order, list) or not raw_order:
        raise ValueError("defaults.gpu_order must list at least one GPU")
    default_gpu_order = [str(x).strip().upper() for x in raw_order]
    allowed_gpus = defaults.get("allowed_gpus", ["G4"] if data.get("media") else ["G4", "T4", "L4"])
    if (not isinstance(allowed_gpus, list) or not allowed_gpus
            or any(not isinstance(g, str) or not re.fullmatch(r"[A-Z0-9_-]+", g) for g in allowed_gpus)):
        raise ValueError("defaults.allowed_gpus must contain uppercase GPU names")
    min_cu = defaults.get("min_cu", 0)
    if type(min_cu) not in (int, float) or not math.isfinite(min_cu) or min_cu < 0:
        raise ValueError("defaults.min_cu must be a finite non-negative number")

    m_raw = data.get("media", {})
    if not isinstance(m_raw, dict):
        raise ValueError("media must be an object")
    media = MediaConfig(
        accounts=_slots(m_raw.get("accounts", []), accounts, "media.accounts"),
        idle_min=m_raw.get("idle_min", 10),
        session_prefix=m_raw.get("session_prefix", "hunter-media"),
    )
    if type(media.idle_min) is not int or media.idle_min < 0:
        raise ValueError("media.idle_min must be a non-negative integer")
    if not isinstance(media.session_prefix, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,47}", media.session_prefix):
        raise ValueError("Invalid media.session_prefix")
    if media.accounts:
        for attr in ("adc_path", "colab_config_path"):
            paths = [getattr(a, attr).resolve() for a in accounts.values()]
            if len(paths) != len(set(paths)):
                raise ValueError(f"Media routing requires a separate {attr} per account")

    t_raw = data.get("tunnel") or {}
    tunnel = TunnelConfig(
        enabled=bool(t_raw.get("enabled", False)),
        vps_host=str(t_raw.get("vps_host") or "").strip(),
        vps_ssh_alias=str(t_raw.get("vps_ssh_alias") or "").strip(),
        vps_user=str(t_raw.get("vps_user") or "").strip(),
        tunnel_key_path=expand_path(t_raw.get("tunnel_key_path")),
        known_hosts_path=expand_path(t_raw.get("known_hosts_path")),
        remote_port=int(t_raw.get("remote_port", 18942)),
        local_port=int(t_raw.get("local_port", 18080)),
        extra_forwards=list(t_raw.get("extra_forwards") or []),
        public_probe_url=str(t_raw.get("public_probe_url") or "").strip(),
        public_probe_header=str(t_raw.get("public_probe_header") or "").strip(),
        public_probe_expect=str(t_raw.get("public_probe_expect") or "").strip(),
    )

    d_raw = data.get("demand") or {}
    window_p = expand_path(d_raw.get("window_path")) or (state_dir / "production-window.json")
    demand = DemandConfig(
        enabled=bool(d_raw.get("enabled", False)),
        status_url=str(d_raw.get("status_url") or "").strip(),
        vps_ssh_alias=str(d_raw.get("vps_ssh_alias") or tunnel.vps_ssh_alias).strip(),
        local_status_port=int(d_raw.get("local_status_port", 18940)),
        poll_sec=int(d_raw.get("poll_sec", 20)),
        window_path=window_p,
        window_scope=str(d_raw.get("window_scope") or "colab-gpu-hunter").strip(),
    )

    n_raw = data.get("notify") or {}
    notify = NotifyConfig(
        macos_native=bool(n_raw.get("macos_native", True)),
        telegram_enabled=bool(n_raw.get("telegram_enabled", False)),
        telegram_env_path=expand_path(n_raw.get("telegram_env_path")),
        telegram_action_label=str(n_raw.get("telegram_action_label") or "").strip(),
        telegram_action_url=str(n_raw.get("telegram_action_url") or "").strip(),
        telegram_vps_relay_alias=str(n_raw.get("telegram_vps_relay_alias") or "").strip(),
    )

    w_raw = data.get("workload") or {}
    custom_p = expand_path(w_raw.get("custom_script_path"))
    if custom_p and not custom_p.is_absolute():
        custom_p = (cfg_path.parent / custom_p).resolve()
    sidecar_p = expand_path(w_raw.get("sidecar_script_path"))
    if sidecar_p and not sidecar_p.is_absolute():
        sidecar_p = (cfg_path.parent / sidecar_p).resolve()
    sidecar_port = int(w_raw.get("sidecar_port", 18081))
    if not 1 <= sidecar_port <= 65535:
        raise ValueError("workload.sidecar_port must be between 1 and 65535")
    sidecar_min_vram = int(w_raw.get("sidecar_min_vram_mib", 70000))
    if sidecar_min_vram < 0:
        raise ValueError("workload.sidecar_min_vram_mib must be non-negative")
    raw_pkgs = w_raw.get("sidecar_pip_packages") or []
    if not isinstance(raw_pkgs, list) or any(
        not isinstance(pkg, str) or not re.fullmatch(r"[A-Za-z0-9._=<>\[\]-]{1,80}", pkg)
        for pkg in raw_pkgs
    ):
        raise ValueError("workload.sidecar_pip_packages must contain valid package specs")
    workload = WorkloadConfig(
        kind=str(w_raw.get("kind") or "noop").strip().lower(),
        session_name=str(w_raw.get("session_name") or "colab-gpu-worker").strip(),
        health_url=str(w_raw.get("health_url") or f"http://127.0.0.1:{tunnel.local_port}/health").strip(),
        api_key_path=expand_path(w_raw.get("api_key_path")),
        custom_script_path=custom_p,
        llama_release_tag=str(w_raw.get("llama_release_tag") or "b13044").strip(),
        llama_model_id=str(w_raw.get("llama_model_id") or "local-llm").strip(),
        llama_gguf_files=list(w_raw.get("llama_gguf_files") or []),
        llama_gguf_entry=str(w_raw.get("llama_gguf_entry") or "").strip(),
        llama_mmproj=str(w_raw.get("llama_mmproj") or "").strip(),
        llama_min_vram_mib=int(w_raw.get("llama_min_vram_mib") or 0),
        sidecar_script_path=sidecar_p,
        sidecar_port=sidecar_port,
        sidecar_min_vram_mib=sidecar_min_vram,
        sidecar_pip_packages=list(raw_pkgs),
        extra_env={str(k): str(v) for k, v in (w_raw.get("extra_env") or {}).items()},
    )

    if media.accounts and workload.session_name in media.sessions().values():
        raise ValueError("Primary and media session names must be distinct")
    if workload.kind == "llama_cpp" and workload.llama_model_id.startswith("qwen4-35b-a3b"):
        allowed_gpus = ["G4"]

    g_raw = data.get("gcp") or {}
    gcp = GcpConfig(
        project_id=str(g_raw.get("project_id") or "").strip(),
        billing_account_id=str(g_raw.get("billing_account_id") or "").strip(),
        region=str(g_raw.get("region") or "us-central1").strip(),
        gcloud_config_dir=expand_path(g_raw.get("gcloud_config_dir")),
        cloudrun_service=str(g_raw.get("cloudrun_service") or "colab-fallback-llm").strip(),
        cloudrun_gpu_type=str(g_raw.get("cloudrun_gpu_type") or "nvidia-l4").strip(),
        hourly_rate_usd=float(g_raw.get("hourly_rate_usd") or 0.0),
        monthly_credit_usd=float(g_raw.get("monthly_credit_usd", 100.0)),
        warn_usd=float(g_raw.get("warn_usd", 15.0)),
        hard_stop_usd=float(g_raw.get("hard_stop_usd", 5.0)),
        credit_claim_day=int(g_raw.get("credit_claim_day", 1)),
        guard_conf_path=expand_path(g_raw.get("guard_conf_path")),
    )

    return HunterConfig(
        config_path=cfg_path,
        state_dir=state_dir,
        pid_path=pid_path,
        log_path=log_path,
        accounts=accounts,
        default_accounts=default_accounts,
        default_gpu_order=default_gpu_order,
        allowed_gpus=allowed_gpus,
        min_cu=min_cu,
        media=media,
        interval_sec=int(defaults.get("interval_sec", 180)),
        jitter_ratio=float(defaults.get("jitter_ratio", 0.15)),
        req_timeout_sec=int(defaults.get("req_timeout_sec", 150)),
        max_wait_sec=int(defaults.get("max_wait_sec", 0)),
        max_hours=float(defaults.get("max_hours", 8.0)),
        idle_min=int(defaults.get("idle_min", 0)),
        colab_venv_python=str(data.get("colab_venv_python") or "").strip(),
        tunnel=tunnel,
        demand=demand,
        notify=notify,
        workload=workload,
        gcp=gcp,
    )
