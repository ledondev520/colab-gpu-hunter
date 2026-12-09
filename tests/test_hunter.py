"""Unit tests for colab-gpu-hunter."""

from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path

from colab_hunter.cli import build_parser
from colab_hunter.colab_client import parse_usage_output
from colab_hunter.config import load_config
from colab_hunter.demand import fmt_age, is_demand_active, load_telegram_creds, parse_activity_json
from colab_hunter.workloads import build_probe_script, build_remote_bootstrap_py

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestConfigAndParsing(unittest.TestCase):
    def test_load_example_config(self):
        cfg = load_config(str(REPO_ROOT / "config.example.json"))
        self.assertEqual(sorted(cfg.accounts.keys()), ["acc1", "acc2", "acc3"])
        self.assertEqual(cfg.default_gpu_order, ["G4", "A100", "L4"])
        self.assertEqual(cfg.workload.kind, "noop")
        self.assertFalse(cfg.tunnel.enabled)
        self.assertFalse(cfg.demand.enabled)

    def test_parse_usage_output(self):
        sample = "Current balance: 142.50\nUsage rate: 5.25\nActive assignments: 1\n"
        parsed = parse_usage_output(0, sample)
        self.assertTrue(parsed["ok"])
        self.assertAlmostEqual(parsed["balance_cu"], 142.5)
        self.assertAlmostEqual(parsed["rate_per_hr"], 5.25)
        self.assertEqual(parsed["active_count"], 1)

    def test_demand_activity_gating(self):
        act = parse_activity_json(json.dumps({"ts": 2000, "activity": {"lastTs": 1900, "idleSec": 100}}))
        self.assertTrue(act["ok"])
        self.assertTrue(is_demand_active(act, idle_min=45, min_ts=0))
        self.assertFalse(is_demand_active(act, idle_min=45, min_ts=1900))
        self.assertFalse(is_demand_active({"ok": True, "last_ts": 1900, "idle_sec": 3000}, idle_min=45))
        self.assertTrue(is_demand_active({"ok": False}, idle_min=0))
        self.assertIsNone(is_demand_active({"ok": False}, idle_min=45))
        self.assertEqual(fmt_age(45), "45s")
        self.assertEqual(fmt_age(125), "2m05s")
        self.assertEqual(fmt_age(3720), "1h02m")

    def test_load_telegram_creds(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tg.env"
            p.write_text("# comment\nTG_BOT_TOKEN='tok_123'\nTG_CHAT_ID=\"999\"\n", encoding="utf-8")
            self.assertEqual(load_telegram_creds(p), ("tok_123", "999"))


class TestWorkloadsAndCli(unittest.TestCase):
    def test_bootstrap_and_probe_valid_python_all_kinds(self):
        cfg = load_config(str(REPO_ROOT / "config.example.json"))
        # 1. noop without tunnel
        code_noop = build_remote_bootstrap_py(cfg)
        ast.parse(code_noop)
        ast.parse(build_probe_script(cfg))

        # 2. custom_script with tunnel
        with tempfile.TemporaryDirectory() as td:
            key_p = Path(td) / "tun_key"
            key_p.write_text("DUMMY_KEY_FOR_TEST\n", encoding="utf-8")
            cfg.workload.kind = "custom_script"
            cfg.workload.custom_script_path = REPO_ROOT / "examples" / "custom_workload.sh"
            cfg.tunnel.enabled = True
            cfg.tunnel.vps_host = "198.51.100.10"
            cfg.tunnel.vps_user = "tunneluser"
            cfg.tunnel.tunnel_key_path = key_p
            code_custom = build_remote_bootstrap_py(cfg)
            ast.parse(code_custom)
            ast.parse(build_probe_script(cfg))

            # 3. llama_cpp
            cfg.workload.kind = "llama_cpp"
            cfg.workload.llama_gguf_entry = "model.gguf"
            cfg.workload.llama_gguf_files = [{"url": "https://example.com/model.gguf", "filename": "model.gguf"}]
            code_llama = build_remote_bootstrap_py(cfg)
            ast.parse(code_llama)
            ast.parse(build_probe_script(cfg))

    def test_cli_parser_commands(self):
        parser = build_parser()
        for argv in (
            ["doctor"],
            ["status"],
            ["stop"],
            ["test-notify"],
            ["hunt", "--order", "G4,A100", "--once", "--idle-min", "45"],
            ["start", "--accounts", "acc1,acc2", "--max-hours", "6"],
        ):
            ns = parser.parse_args(argv)
            self.assertEqual(ns.cmd, argv[0])


if __name__ == "__main__":
    unittest.main()
