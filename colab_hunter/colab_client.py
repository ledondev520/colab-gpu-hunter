"""Subprocess wrapper around google-colab-cli for named session management."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable

from .config import AccountConfig, HunterConfig, discover_colab_binaries


class ColabClient:
    """Thin client for multi-account google-colab-cli operations."""

    def __init__(self, cfg: HunterConfig, log_fn: Callable[[str], None] = print):
        self.cfg = cfg
        self.log = log_fn
        self.colab_bin, _ = discover_colab_binaries(cfg.colab_venv_python)

    def build_env(self, acct: AccountConfig, req_timeout: int = 40) -> dict[str, str]:
        env = os.environ.copy()
        local_bins = [
            str(Path.home() / ".local" / "bin"),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
        ]
        if env.get("PATH"):
            local_bins.append(env["PATH"])
        env["PATH"] = ":".join(local_bins)
        env["GOOGLE_APPLICATION_CREDENTIALS"] = str(acct.adc_path)
        env["COLAB_CLI_ASSIGN_RETRIES"] = "0"
        env["COLAB_CLI_REQUEST_TIMEOUT"] = str(req_timeout)
        env["TERM"] = "dumb"
        env["NO_COLOR"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        return env

    def run(
        self,
        acct_name: str,
        args: list[str],
        stdin_text: str | None = None,
        timeout: int = 60,
        req_timeout: int = 40,
    ) -> tuple[int, str]:
        acct = self.cfg.accounts[acct_name]
        exe = self.colab_bin or "colab"
        cmd = [exe, "--auth=adc", "--config", str(acct.colab_config_path), *args]
        kwargs: dict = {
            "env": self.build_env(acct, req_timeout=req_timeout),
            "capture_output": True,
            "text": True,
            "timeout": timeout,
            "close_fds": True,
        }
        if stdin_text is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = stdin_text
        try:
            res = subprocess.run(cmd, **kwargs)
        except subprocess.TimeoutExpired:
            return 124, f"ReadTimeout (local subprocess timeout={timeout}s)"
        except FileNotFoundError:
            return 127, "colab CLI not found in PATH (install google-colab-cli first)"
        lines = [
            ln
            for ln in (res.stdout + "\n" + res.stderr).splitlines()
            if "new version" not in ln and "colab update" not in ln and "silence this check" not in ln
        ]
        return res.returncode, "\n".join(lines).strip()

    def parse_usage(self, acct_name: str) -> dict:
        rc, out = self.run(acct_name, ["usage"], timeout=30)
        return parse_usage_output(rc, out)

    def named_session(self, acct_name: str, session_name: str) -> tuple[str, str] | None:
        """Return the live endpoint and hardware for an exact local session name."""
        row = self.listed_session(acct_name, session_name)
        return row if row else None

    def listed_session(self, acct_name: str, session_name: str, timeout: int = 35) -> tuple[str, str] | bool:
        """Return False only for a confirmed listing with no matching named session."""
        if not session_name.strip() or session_name == "?":
            raise ValueError("A distinct Colab session name is required")
        matches = [(endpoint, gpu) for name, endpoint, gpu in self.sessions(acct_name, timeout)
                   if name == session_name]
        if len(matches) > 1:
            raise RuntimeError(f"[{acct_name}] Ambiguous named Colab session")
        return matches[0] if matches else False

    def sessions(self, acct_name: str, timeout: int = 35) -> list[tuple[str, str, str]]:
        rc, out = self.run(acct_name, ["sessions"], timeout=timeout, req_timeout=min(12, timeout))
        if rc or "No valid default credentials" in out:
            raise RuntimeError(f"[{acct_name}] Could not verify current Colab assignments (rc={rc})")
        rows = re.findall(r"^\[([^\]\n]+)\] (\S+) \| Hardware: ([^|\s]+) \|", out, re.MULTILINE)
        empty = "[colab] No active sessions found" in out
        if len(rows) != out.count("| Hardware:") or empty == bool(rows):
            raise RuntimeError(f"[{acct_name}] Unrecognized Colab session listing")
        return [(name, endpoint, gpu.upper()) for name, endpoint, gpu in rows]

    def created_endpoint(self, acct_name: str, session_name: str) -> str:
        """The CLI writes this mapping before a successful new command returns."""
        path = self.cfg.accounts[acct_name].colab_config_path
        try:
            record = json.loads(path.read_text(encoding="utf-8"))[session_name]
            endpoint = record["endpoint"]
            if isinstance(endpoint, str) and endpoint.strip():
                return endpoint
        except (OSError, ValueError, TypeError, KeyError):
            pass
        live = self.named_session(acct_name, session_name)
        if live:
            return live[0]
        raise RuntimeError(f"[{acct_name}] Cannot identify the endpoint of {session_name!r}; check colab sessions")

    def release_endpoint(self, acct_name: str, endpoint: str) -> bool:
        if not endpoint:
            return False
        rc, _ = self.run(acct_name, ["stop", "-s", endpoint], timeout=45)
        if rc:
            self.log(f"[{acct_name}] Release of {endpoint} was not confirmed (rc={rc}); check colab sessions")
        return rc == 0


def allocation_backoff(output: str, interval: int) -> int | None:
    """Back off the entire round when Colab reports throttling or unavailability."""
    backoff_status = re.search(
        r"\b(?:HTTP(?:/\d(?:\.\d)?| ?Error)?|status(?: code)?)[ :=]+(?:429|503)\b"
        r"|\bToo Many Requests\b|\b503 (?:Server Error|Service Unavailable)\b",
        output,
        re.I,
    )
    if not backoff_status:
        return None
    delay = max(1, interval)
    retry = re.search(r"\bRetry-After\s*:\s*([^\r\n]+)", output, re.I)
    if retry:
        value = retry.group(1).strip()
        if re.fullmatch(r"[0-9]{1,12}", value):
            return max(delay, int(value))
        try:
            retry_at = parsedate_to_datetime(value)
            delay = max(delay, math.ceil((retry_at - datetime.now(timezone.utc)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            pass
    return delay


def parse_usage_output(rc: int, out: str) -> dict:
    def number(label, suffix):
        matches = re.findall(rf"^{label}:[ \t]*(\d+(?:\.\d+)?)(?:{suffix})?[ \t]*$", out, re.M)
        if len(matches) == 1:
            value = float(matches[0])
            if math.isfinite(value):
                return value
        return None

    bal = number("Current balance", " compute units")
    rate = number("Usage rate", "/hr")
    cnt = re.search(r"^Active assignments:[ \t]*(\d{1,9})[ \t]*$", out, re.M)
    return {
        "ok": rc == 0,
        "balance_cu": bal if not rc else None,
        "rate_per_hr": rate if not rc else None,
        "active_count": int(cnt.group(1)) if cnt and not rc else None,
        "raw": out,
    }
