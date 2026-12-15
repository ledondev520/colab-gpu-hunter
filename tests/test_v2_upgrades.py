"""Tests for production windows, G4 sidecar, media GPU fallback, HTTP 412 backoff, and JSONL events."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from colab_hunter import admission, cli, demand, qwen4, status
from colab_hunter.config import load_config
from colab_hunter.workloads import build_remote_bootstrap_py
import test_media


class ProductionWindowAndEventsTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.tmp = Path(self.tmpdir.name).resolve()

    def _write_window(self, path: Path, payload: dict, mode: int = 0o600):
        path.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(path, mode)

    def test_production_window_validates_bounds_scope_and_permissions(self):
        win = self.tmp / "production-window.json"
        now = 1_800_000_000
        self._write_window(win, {
            "enabled": True, "scope": "colab-gpu-hunter",
            "from_epoch": now - 60, "until_epoch": now + 3600,
        })
        self.assertTrue(demand.is_production_window_active(win, now=now))
        self.assertFalse(demand.is_production_window_active(win, now=now + 3600))
        self.assertFalse(demand.is_production_window_active(win, scope="other", now=now))

        # World/group readable file must be rejected.
        os.chmod(win, 0o644)
        self.assertFalse(demand.is_production_window_active(win, now=now))

        # Symlink must be rejected.
        os.chmod(win, 0o600)
        link = self.tmp / "link.json"
        link.symlink_to(win)
        self.assertFalse(demand.is_production_window_active(link, now=now))

        # Window exceeding 20h hard cap must be rejected.
        self._write_window(win, {
            "enabled": True, "scope": "colab-gpu-hunter",
            "from_epoch": now - 60, "until_epoch": now + 20 * 3600 + 1,
        })
        self.assertFalse(demand.is_production_window_active(win, now=now))

    def test_wait_for_demand_short_circuits_when_production_window_active(self):
        cfg = demand.DemandConfig(enabled=True, status_url="https://example.invalid/status")
        with patch.object(demand, "fetch_activity") as fetch:
            ok = demand.wait_for_demand(
                {"stop": False}, cfg, idle_min=45, window_active=lambda: True, log_fn=lambda _: None,
            )
        self.assertTrue(ok)
        fetch.assert_not_called()

    def test_record_event_sanitizes_and_bounds_jsonl(self):
        admission.record_event(
            self.tmp, "acquired", account="acc1", gpu="G4", balance_cu=120.5,
            endpoint="secret-endpoint-never-written", api_key="secret-key",
        )
        raw = (self.tmp / "events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("secret-endpoint", raw)
        self.assertNotIn("secret-key", raw)
        entry = json.loads(raw.strip())
        self.assertEqual(entry["event"], "acquired")
        self.assertEqual(entry["account"], "acc1")
        self.assertEqual(entry["gpu"], "G4")


class SidecarAndQwen4Tests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.tmp = Path(self.tmpdir.name).resolve()

    def test_qwen4_init_with_sidecar_and_connect_forwarding(self):
        path = self.tmp / "heretic" / "config.json"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc = cli.main([
                "-c", str(path), "qwen4", "init", "heretic",
                "--accounts", "acc1,acc2", "--with-sidecar",
            ])
        self.assertEqual(rc, 0)
        self.assertIn("Z-Image-Turbo", out.getvalue())
        cfg = load_config(str(path))
        self.assertIsNotNone(cfg.workload.sidecar_script_path)
        self.assertTrue(cfg.workload.sidecar_script_path.is_file())
        self.assertEqual(cfg.workload.sidecar_port, 18081)
        self.assertEqual(cfg.workload.sidecar_min_vram_mib, 70000)

        # Ensure both bootstrap script and sidecar script are valid Python syntax.
        boot_py = build_remote_bootstrap_py(cfg)
        compile(boot_py, "<colab bootstrap sidecar>", "exec")
        self.assertIn("cgh_sidecar.py", boot_py)
        compile(cfg.workload.sidecar_script_path.read_text(encoding="utf-8"), "<g4 sidecar>", "exec")

        (cfg.state_dir / "colab-ssh").touch()
        with patch.object(qwen4, "ColabClient") as factory, patch.object(qwen4.subprocess, "run") as runner:
            client = factory.return_value
            client.named_session.return_value = ("gpu-g4-sidecar", "G4")
            client.colab_bin = "/usr/local/bin/colab"
            runner.return_value.returncode = 0
            with patch.object(type(cfg), "ready_accounts", return_value=["acc1"]), \
                 contextlib.redirect_stdout(io.StringIO()) as conn_out:
                self.assertEqual(qwen4.connect(cfg, 8080, None, sidecar_port=8081), 0)
            command = runner.call_args.args[0]
            self.assertIn("127.0.0.1:8080:127.0.0.1:18080", command)
            self.assertIn("127.0.0.1:8081:127.0.0.1:18081", command)
            self.assertIn("http://127.0.0.1:8081/v1", conn_out.getvalue())

        with self.assertRaisesRegex(ValueError, "differ from --port"):
            qwen4.connect(cfg, 8080, None, sidecar_port=8080)


class MediaFallbackAnd412Tests(test_media.test_routing.SimulatedColab):
    def setUp(self):
        super().setUp()
        self.script = self.root / "task.py"
        self.script.write_text('print("task")', encoding="utf-8")
        self.tasks = []
        self.new_result = (0, "allocated")
        self.sold_out_gpus = set()
        watch = patch("colab_hunter.media.watch")
        self.watch = watch.start()
        self.addCleanup(watch.stop)

    def fake(self, account, command, **kw):
        if command[0] == "new" and command[-1] in self.sold_out_gpus:
            self.calls.append((account, command))
            return 1, f"No {command[-1]} capacity right now"
        if command[0] == "new" and self.new_result[0] == 0:
            self.devices[account].append((command[2], "private-" + account, command[-1]))
        if command[0] in ("stop", "exec"):
            self.calls.append((account, command))
            rows = self.devices[account]
            if command[0] == "stop":
                self.devices[account] = [row for row in rows if row[1] != command[2]]
                return 0, "stopped"
            gpu = next(g for name, _, g in rows if name == command[2])
            if "nvidia-smi" in kw["stdin_text"]:
                return 0, "Tesla T4" if gpu == "T4" else "NVIDIA L4"
            self.tasks.append((account, gpu))
            return 0, "done"
        return super().fake(account, command, **kw)

    def job(self, *extra):
        return cli.main(["-c", str(self.path), "media", "run", "--once", *extra, str(self.script)])

    def test_media_fallback_tries_all_primary_slots_then_secondary_gpu(self):
        self.sold_out_gpus = {"T4"}
        self.assertEqual(self.job("--gpu", "T4", "--fallback-gpu", "L4"), 0)
        self.assertEqual(self.news(), [("one", "T4"), ("two", "T4"), ("one", "L4")])
        self.assertEqual(self.tasks, [("one", "L4")])

        # Subsequent dual-card job reuses the already live compatible L4 without new allocations.
        self.assertEqual(self.job("--gpu", "T4", "--fallback-gpu", "L4"), 0)
        self.assertEqual(self.news(), [("one", "T4"), ("two", "T4"), ("one", "L4")])
        self.assertEqual(self.tasks, [("one", "L4"), ("one", "L4")])

    def test_http_412_triggers_restricted_backoff_without_bypassing_to_fallback(self):
        self.new_result = (1, "HTTP 412 error while allocating runtime")
        self.assertEqual(self.job("--gpu", "T4", "--fallback-gpu", "L4"), 2)
        self.assertEqual(self.news(), [("one", "T4")])
        pause = admission.cooldown(self.cfg)
        self.assertIsNotNone(pause)
        self.assertEqual(pause.reason, "restricted")
        self.assertGreaterEqual(pause.delay, 1800)

    def test_status_snapshot_reports_production_window_flag(self):
        win = self.cfg.demand.window_path
        now = int(self.clock)
        win.write_text(json.dumps({
            "enabled": True, "scope": self.cfg.demand.window_scope,
            "from_epoch": now - 10, "until_epoch": now + 600,
        }), encoding="utf-8")
        os.chmod(win, 0o600)
        from colab_hunter.colab_client import ColabClient
        snap = status.snapshot(self.cfg, ColabClient(self.cfg), daemon_running=False)
        self.assertTrue(snap["production_window_active"])


if __name__ == "__main__":
    unittest.main()
