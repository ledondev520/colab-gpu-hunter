"""Unit tests for colab-gpu-hunter."""

from __future__ import annotations

import ast
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from colab_hunter.cli import build_parser
from colab_hunter.colab_client import parse_usage_output
from colab_hunter.config import load_config
from colab_hunter.demand import fmt_age, is_demand_active, load_telegram_creds, parse_activity_json
from colab_hunter.gcp import (
    apply_guard_conf,
    billing_links,
    estimate_cost_usd,
    evaluate_credit_guard,
    is_guard_tripped,
    resolve_hourly_rate,
    run_credit_reminder,
)
from colab_hunter.workloads import build_probe_script, build_remote_bootstrap_py

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestConfigAndParsing(unittest.TestCase):
    def test_load_example_config(self):
        cfg = load_config(str(REPO_ROOT / "config.example.json"))
        self.assertEqual(sorted(cfg.accounts.keys()), ["acc1", "acc2", "acc3"])
        self.assertEqual(cfg.default_gpu_order, ["G4"])
        self.assertEqual(cfg.media.accounts, ["acc1", "acc2"])
        self.assertEqual(cfg.allowed_gpus, ["G4"])
        self.assertEqual(cfg.workload.kind, "noop")
        self.assertFalse(cfg.tunnel.enabled)
        self.assertFalse(cfg.demand.enabled)
        self.assertEqual(cfg.gcp.region, "us-central1")
        self.assertEqual(cfg.gcp.credit_claim_day, 1)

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


class TestGcpCreditGuardAndReminder(unittest.TestCase):
    def test_rates_and_links(self):
        cfg = load_config(str(REPO_ROOT / "config.example.json"))
        self.assertAlmostEqual(resolve_hourly_rate(cfg.gcp), 0.96)
        self.assertAlmostEqual(estimate_cost_usd(3600, 3.19), 3.19)
        links = billing_links("012345-ABCDEF-678901", "demo-proj")
        self.assertIn("developers.google.com/profile", links["developer_credits"])
        self.assertIn("012345-ABCDEF-678901/credits/all", links["billing_credits"])

    def test_guard_conf_trip_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            conf = Path(td) / "cr_guard.conf"
            self.assertFalse(is_guard_tripped(conf))
            self.assertTrue(apply_guard_conf(conf, trip=True, reload_nginx=False))
            self.assertTrue(is_guard_tripped(conf))
            self.assertFalse(apply_guard_conf(conf, trip=True, reload_nginx=False))
            self.assertTrue(apply_guard_conf(conf, trip=False, reload_nginx=False))
            self.assertFalse(is_guard_tripped(conf))

    def test_credit_reminder_day_gate_and_dedup(self):
        cfg = load_config(str(REPO_ROOT / "config.example.json"))
        with tempfile.TemporaryDirectory() as td:
            cfg.state_dir = Path(td)
            cfg.notify.macos_native = False
            cfg.notify.telegram_enabled = False
            cfg.gcp.credit_claim_day = 5
            early = dt.datetime(2026, 6, 3, 9, 30, tzinfo=dt.timezone.utc)
            r0 = run_credit_reminder(cfg, now_override=early)
            self.assertFalse(r0["sent"])
            self.assertEqual(r0["reason"], "before_claim_day_5")

            on_day = dt.datetime(2026, 6, 5, 9, 30, tzinfo=dt.timezone.utc)
            r1 = run_credit_reminder(cfg, now_override=on_day)
            self.assertTrue(r1["sent"])
            self.assertEqual(r1["ym"], "2026-06")

            r2 = run_credit_reminder(cfg, now_override=on_day)
            self.assertFalse(r2["sent"])
            self.assertEqual(r2["reason"], "already_sent_for_2026-06")

            r3 = run_credit_reminder(cfg, force=True, dry_run=True, now_override=on_day)
            self.assertTrue(r3["dry_run"])
            self.assertIn("developers.google.com/profile", r3["message"])

    def test_credit_guard_manual_trip_resume(self):
        cfg = load_config(str(REPO_ROOT / "config.example.json"))
        with tempfile.TemporaryDirectory() as td:
            cfg.state_dir = Path(td)
            cfg.gcp.project_id = ""
            cfg.gcp.guard_conf_path = Path(td) / "cr_guard.conf"
            cfg.notify.macos_native = False
            res_trip = evaluate_credit_guard(cfg, force_trip=True, dry_run=True)
            self.assertEqual(res_trip["action"], "tripped")
            res_eval = evaluate_credit_guard(cfg, dry_run=True)
            self.assertTrue(res_eval["ok"])
            self.assertAlmostEqual(res_eval["est_remaining_usd"], 100.0)


class TestWorkloadsAndCli(unittest.TestCase):
    def test_bootstrap_and_probe_valid_python_all_kinds(self):
        cfg = load_config(str(REPO_ROOT / "config.example.json"))
        ast.parse(build_remote_bootstrap_py(cfg))
        ast.parse(build_probe_script(cfg))

        with tempfile.TemporaryDirectory() as td:
            key_p = Path(td) / "tun_key"
            key_p.write_text("DUMMY_KEY_FOR_TEST\n", encoding="utf-8")
            cfg.workload.kind = "custom_script"
            cfg.workload.custom_script_path = REPO_ROOT / "examples" / "custom_workload.sh"
            cfg.tunnel.enabled = True
            cfg.tunnel.vps_host = "198.51.100.10"
            cfg.tunnel.vps_user = "tunneluser"
            cfg.tunnel.tunnel_key_path = key_p
            ast.parse(build_remote_bootstrap_py(cfg))
            ast.parse(build_probe_script(cfg))

            cfg.workload.kind = "llama_cpp"
            cfg.workload.llama_gguf_entry = "model.gguf"
            cfg.workload.llama_gguf_files = [{"url": "https://example.com/model.gguf", "filename": "model.gguf"}]
            ast.parse(build_remote_bootstrap_py(cfg))
            ast.parse(build_probe_script(cfg))

            # Reject shell metacharacters in tunnel host/user
            cfg.tunnel.vps_host = "198.51.100.10; rm -rf /"
            with self.assertRaises(ValueError):
                build_remote_bootstrap_py(cfg)

    def test_cli_parser_commands(self):
        parser = build_parser()
        for argv in (
            ["doctor"],
            ["status"],
            ["stop"],
            ["test-notify"],
            ["gcp-check", "--hours", "12", "--json"],
            ["credit-remind", "--force", "--dry-run"],
            ["credit-guard", "--dry-run", "--daily"],
            ["hunt", "--order", "G4", "--once", "--idle-min", "45"],
            ["start", "--accounts", "acc1,acc2", "--max-hours", "6"],
        ):
            ns = parser.parse_args(argv)
            self.assertEqual(ns.cmd, argv[0])


if __name__ == "__main__":
    unittest.main()
