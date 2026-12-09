"""Subprocess wrapper around google-colab-cli with orphan adoption and cleanup."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Callable

from .config import AccountConfig, HunterConfig, discover_colab_binaries


class ColabClient:
    """Thin client for multi-account google-colab-cli operations."""

    def __init__(self, cfg: HunterConfig, log_fn: Callable[[str], None] = print):
        self.cfg = cfg
        self.log = log_fn
        self.colab_bin, self.venv_py = discover_colab_binaries(cfg.colab_venv_python)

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

    def adopt_or_clean_orphan(
        self,
        acct_name: str,
        session_name: str,
        wanted_gpus: list[str] | None = None,
        unassign_all: bool = False,
    ) -> dict | None:
        """Inspect remote Colab assignments via colab_cli API.

        - When unassign_all=False: adopts an orphaned GPU matching wanted_gpus into session_name.
        - When unassign_all=True: unassigns all untracked server-side assignments to prevent CU burn.
        """
        if not self.venv_py or not self.venv_py.is_file():
            return None
        acct = self.cfg.accounts[acct_name]
        helper = (
            "import json, sys\n"
            "from colab_cli.auth import AuthProvider\n"
            "from colab_cli.common import state\n"
            "from colab_cli.state import SessionState\n"
            "state.auth_provider = AuthProvider.ADC\n"
            "state.config_path = sys.argv[1]\n"
            "sess_name = sys.argv[2]\n"
            "wanted = json.loads(sys.argv[3])\n"
            "unassign_all = sys.argv[4] == '1'\n"
            "local_s, assigns = state.sync_sessions()\n"
            "tracked = {s.endpoint: n for n, s in local_s.items()}\n"
            "out = {'adopted': None, 'cleaned': []}\n"
            "if unassign_all:\n"
            "    for a in assigns:\n"
            "        if a.endpoint not in tracked:\n"
            "            try:\n"
            "                state.client.unassign(a.endpoint)\n"
            "                out['cleaned'].append({'endpoint': a.endpoint, 'gpu': a.accelerator.value})\n"
            "            except Exception:\n"
            "                pass\n"
            "    print(json.dumps(out)); sys.exit(0)\n"
            "for a in assigns:\n"
            "    gpu = a.accelerator.value.upper()\n"
            "    if a.endpoint in tracked and tracked[a.endpoint] != sess_name:\n"
            "        continue\n"
            "    if wanted and gpu not in wanted:\n"
            "        continue\n"
            "    info = a.runtime_proxy_info\n"
            "    s = SessionState(\n"
            "        name=sess_name, token=info.token, url=info.url, endpoint=a.endpoint,\n"
            "        token_expires_at=info.expires_at(), variant=a.variant.name,\n"
            "        accelerator=gpu, machine_shape=a.machine_shape.name,\n"
            "    )\n"
            "    state.store.add(s)\n"
            "    out['adopted'] = {'endpoint': a.endpoint, 'gpu': gpu}\n"
            "    break\n"
            "print(json.dumps(out))\n"
        )
        try:
            r = subprocess.run(
                [
                    str(self.venv_py),
                    "-c",
                    helper,
                    str(acct.colab_config_path),
                    session_name,
                    json.dumps(wanted_gpus or []),
                    "1" if unassign_all else "0",
                ],
                env=self.build_env(acct, req_timeout=30),
                capture_output=True,
                text=True,
                timeout=40,
                stdin=subprocess.DEVNULL,
            )
            if r.returncode == 0 and r.stdout.strip():
                return json.loads(r.stdout.strip().splitlines()[-1])
        except Exception as exc:
            self.log(f"[{acct_name}] Server-side session check error: {exc}")
        return None


def parse_usage_output(rc: int, out: str) -> dict:
    bal = re.search(r"Current balance:\s*([\d.]+)", out)
    rate = re.search(r"Usage rate:\s*([\d.]+)", out)
    cnt = re.search(r"Active assignments:\s*(\d+)", out)
    return {
        "ok": rc == 0,
        "balance_cu": float(bal.group(1)) if bal else None,
        "rate_per_hr": float(rate.group(1)) if rate else None,
        "active_count": int(cnt.group(1)) if cnt else None,
        "raw": out,
    }
