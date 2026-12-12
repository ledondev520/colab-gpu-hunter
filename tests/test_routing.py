"""Exercise allocation and recovery without credentials or Colab subprocesses."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from colab_hunter import cli
from colab_hunter.colab_client import ColabClient, parse_usage_output
from colab_hunter.config import load_config


class SimulatedColab(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.settings = {
            "state_dir": str(self.root),
            "accounts": {name: {"adc_path": str(self.root / name),
                                "colab_config_path": str(self.root / (name + ".json"))}
                         for name in ("one", "two", "reserved")},
            "defaults": {"accounts": ["one", "two", "reserved"], "gpu_order": ["G4"],
                         "min_cu": 2, "interval_sec": 10, "jitter_ratio": 0},
            "media": {"accounts": ["one", "two"], "idle_min": 10},
            "workload": {"kind": "noop", "session_name": "primary"},
            "notify": {"macos_native": False},
        }
        for name in self.settings["accounts"]:
            (self.root / name).touch()
        self.path = self.root / "config.json"
        self.save()
        self.args = cli.build_parser().parse_args(["hunt", "--once"])
        cli._apply_defaults(self.cfg, self.args)
        self.clock = 1800000000
        self.calls = []
        self.balances = {"one": "20", "two": "30", "reserved": "40"}
        self.devices = {name: [] for name in self.balances}
        self.new_result = (124, "read timeout")
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        stack.enter_context(patch("time.time", side_effect=lambda: self.clock))
        stack.enter_context(patch("time.monotonic", side_effect=lambda: self.clock))
        stack.enter_context(patch("time.sleep", side_effect=self.advance))
        stack.enter_context(patch.object(ColabClient, "run", side_effect=self.fake))
        stack.enter_context(patch.object(subprocess, "Popen", side_effect=AssertionError("unexpected process")))
        stack.enter_context(patch.object(cli, "send_notify"))
        self.client = ColabClient(self.cfg)

    def save(self):
        self.path.write_text(json.dumps(self.settings))
        self.cfg = load_config(str(self.path))

    def advance(self, seconds):
        self.clock += seconds

    def fake(self, account, command, **kw):
        self.calls.append((account, command))
        rows = self.devices[account]
        if command[0] == "usage":
            return 0, (f"Current balance: {self.balances[account]} compute units\nUsage rate: 0.00/hr\n"
                       f"Active assignments: {len(rows)}")
        if command[0] == "sessions":
            if rows is None:
                return 1, "cannot connect"
            return 0, "\n".join(f"[{s}] {e} | Hardware: {g} | Variant: GPU" for s,e,g in rows) or (
                "[colab] No active sessions found on server.")
        if command[0] == "new":
            return self.new_result
        self.fail(f"unexpected {account} {command[0]}")

    def news(self):
        return [(key, args[-1]) for key, args in self.calls if args[0] == "new"]

    def hunt(self):
        return cli._hunt_cycle(self.cfg, self.client, self.args, {"stop": False}, {"min_ts": 0})


class RoutingTests(SimulatedColab):
    def test_timeout_stops_the_entire_round(self):
        self.assertEqual(self.hunt(), 2)
        self.assertEqual(self.news(), [("one", "G4")])

    def test_unknown_or_reserved_cu_never_reaches_new(self):
        self.balances.update(one="2", two="no balance", reserved="0")
        self.assertEqual(self.hunt(), 2)
        self.assertEqual(self.news(), [])

    def test_inactive_account_wins_over_busy_account(self):
        self.devices["one"] = [("other", "busy", "G4")]
        self.new_result = (1, "HTTP 429")
        self.assertEqual(self.hunt(), 2)
        self.assertEqual(self.news(), [("two", "G4")])

    def test_invalid_and_partial_numbers_are_unknown(self):
        for number in ("1..2", "1e2", "9,876", "-10", "unknown"):
            with self.subTest(number=number):
                self.assertIsNone(parse_usage_output(0, "Current balance: "+number)["balance_cu"])

    def test_primary_selection_rejects_unsupported_targets(self):
        for flag, value in [("--order", "A100"), ("--order", "G4,A100"),
                            ("--accounts", "one,typo"), ("--accounts", "one,one")]:
            with self.subTest(value=value), self.assertRaises(SystemExit):
                cli.main(["-c", str(self.path), "hunt", "--once", flag, value])
        self.assertEqual(self.calls, [])

    def test_unconfirmed_allocation_keeps_cooldown_across_once_calls(self):
        self.assertEqual(self.hunt(), 2)
        self.assertEqual(self.hunt(), 2)
        self.assertEqual(self.news(), [("one", "G4")])
        self.clock += 61
        self.assertEqual(self.hunt(), 2)
        self.assertEqual(len(self.news()), 2)

    def test_clashing_names_or_unknown_device_block_main(self):
        for name in ("?", "primary"):
            with self.subTest(name=name):
                for key in ("one", "two"):
                    self.devices[key] = [(name, "instance-"+key, "G4")]
                with self.assertRaises(RuntimeError):
                    self.hunt()
        self.assertFalse(any(args[0] in ("new", "exec", "stop") for _,args in self.calls))

    def test_unverified_release_cannot_count_as_success(self):
        from colab_hunter import admission
        self.devices["one"] = [("primary", "live", "G4")]
        with patch.object(self.client, "release_endpoint", return_value=True) as release:
            for gpu, ep in [("T4", "live"), ("G4", "changed")]:
                self.assertFalse(admission.release(self.cfg, self.client, "one", "primary", gpu, ep))
            release.assert_not_called()
            self.assertFalse(admission.release(self.cfg, self.client, "one", "primary", "G4", "live"))
            release.assert_called_once_with("one", "live")

    def test_json_status_is_read_only_sanitized_and_marks_unknown(self):
        self.devices["one"] = [("primary", "private-endpoint", "G4")]
        self.devices["two"] = [("hunter-media-l4", "hidden-endpoint", "L4")]
        self.settings["accounts"]["one"]["label"] = "private-label"
        self.settings["accounts"]["reserved"]["adc_path"] = str(self.root / "missing")
        self.save()
        (self.root / "hunter.log").write_text("SECRET-LOG")
        self.assertEqual(cli.main(["-c", str(self.path), "status", "--json"]), 0)
        raw = self.output.getvalue()
        report = json.loads(raw)
        self.assertEqual(report["primary"]["account"], "one")
        self.assertEqual(report["media"]["account"], "two")
        self.assertEqual(report["media"]["gpu"], "L4")
        self.assertFalse(report["media"]["owned"])
        self.assertEqual(report["accounts"]["one"]["balance_cu"], 20.0)
        self.assertEqual(report["accounts"]["reserved"]["state"], "missing_credentials")
        self.assertTrue(all(cmd[0] in ("sessions", "usage") for _,cmd in self.calls))
        for value in ("private-", "hidden-", "SECRET-LOG", "raw", str(self.root), "endpoint"):
            self.assertNotIn(value, raw)

    def test_shared_request_boundary_enforces_the_correct_pool(self):
        from colab_hunter import admission
        for account, session, gpu in [
            ("reserved", "hunter-media-t4", "T4"), ("one", "hunter-media-t4", "L4"),
            ("two", "hunter-media-l4", "G4"), ("one", "primary", "A100"),
            ("two", "unrelated", "T4"),
        ]:
            with self.subTest(account=account, session=session, gpu=gpu), self.assertRaises(ValueError):
                admission.request(self.cfg, self.client, account, session, gpu, 30, 10)
        self.assertFalse(self.calls)

    def test_config_rejects_aliased_credentials_and_invalid_reserves(self):
        for value in (-0.5, True, float("nan"), "0"):
            self.settings["defaults"]["min_cu"] = value
            with self.assertRaises(ValueError):
                self.save()
        self.settings["defaults"]["min_cu"] = 0
        self.settings["accounts"]["two"]["adc_path"] = self.settings["accounts"]["reserved"]["adc_path"]
        with self.assertRaises(ValueError):
            self.save()

    def test_narrower_primary_selection_cannot_duplicate_another_slot(self):
        self.args.accounts = "one"
        self.devices["two"] = [("primary", "already-online", "G4")]
        with self.assertRaises(RuntimeError):
            self.hunt()
        self.assertFalse(self.news())

    def test_second_daemon_cannot_allocate_during_startup(self):
        from colab_hunter import admission
        with admission.exclusive(self.cfg.state_dir / "hunter.lock") as held:
            self.assertTrue(held)
            with patch.object(cli.signal, "signal"):
                self.assertEqual(cli.cmd_hunt(self.cfg, self.args), 2)
        self.assertFalse(self.calls)
