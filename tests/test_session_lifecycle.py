import json
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

from colab_hunter import cli
from colab_hunter.colab_client import ColabClient, allocation_backoff
from colab_hunter.config import load_config


ROOT = Path(__file__).resolve().parents[1]


class SessionLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.resources = ExitStack()
        self.addCleanup(self.resources.close)
        self.tmp = Path(self.resources.enter_context(tempfile.TemporaryDirectory()))
        self.cfg = load_config(str(ROOT / "config.example.json"))
        self.cfg.state_dir = self.tmp
        self.cfg.pid_path = self.tmp / "daemon.pid"
        self.cfg.demand.enabled = False
        for key, acct in self.cfg.accounts.items():
            acct.adc_path = self.tmp / (key + ".adc")
            acct.adc_path.touch()
            acct.colab_config_path = self.tmp / (key + ".json")
        self.client = ColabClient(self.cfg, log_fn=lambda _: None)
        self.run_cli = self.resources.enter_context(patch.object(self.client, "run"))
        self.resources.enter_context(patch.object(self.client, "parse_usage", return_value={
            "balance_cu": 10, "rate_per_hr": 1, "active_count": 0,
        }))
        self.resources.enter_context(patch.object(cli, "log"))
        self.notify = self.resources.enter_context(patch.object(cli, "send_notify"))
        self.args = cli.build_parser().parse_args(["hunt", "--once", "--accounts", "acc1,acc2",
            "--order", "G4", "--interval", "5", "--req-timeout", "90", "--max-wait", "0",
            "--max-hours", "2", "--idle-min", "3"])
        cli._apply_defaults(self.cfg, self.args)
        self.stopped = set()
        self.clock = 1000
        self.resources.enter_context(patch.object(cli.time, "time", side_effect=lambda: self.clock))
        self.resources.enter_context(patch.object(cli.time, "monotonic", side_effect=lambda: self.clock))
        self.resources.enter_context(patch.object(cli.time, "sleep", side_effect=self.advance))

    def advance(self, seconds):
        self.clock += seconds

    def hunt(self):
        return cli._hunt_cycle(self.cfg, self.client, self.args, {"stop": False}, {"min_ts": 0})

    def named_row(self, endpoint="owned", gpu="G4"):
        return f"[{self.cfg.workload.session_name}] {endpoint} | Hardware: {gpu} | Shape: DEFAULT | Variant: GPU"

    def existing(self, acct, args, **_):
        if args == ["sessions"]:
            if acct == "acc1" and acct not in self.stopped:
                return 0, self.named_row()
            return 0, "[colab] No active sessions found on server."
        self.assertEqual((acct, args), ("acc1", ["stop", "-s", "owned"]))
        self.stopped.add(acct)
        return 0, "terminated"

    def assert_released(self, account, endpoint):
        stops = [c.args for c in self.run_cli.call_args_list if c.args[1][0] == "stop"]
        self.assertEqual(stops, [(account, ["stop", "-s", endpoint])])
        self.assertEqual(self.run_cli.call_args_list[-1].args, (account, ["sessions"]))

    def test_cli_environment_preserves_account_and_request_timeout(self):
        acct = self.cfg.accounts["acc1"]
        env = self.client.build_env(acct, req_timeout=95)
        self.assertEqual(env["GOOGLE_APPLICATION_CREDENTIALS"], str(acct.adc_path))
        self.assertEqual(env["COLAB_CLI_REQUEST_TIMEOUT"], "95")
        self.assertEqual(env["COLAB_CLI_ASSIGN_RETRIES"], "0")

    def test_stop_only_releases_configured_session(self):
        other = "[?] notebook | Hardware: G4 | Shape: DEFAULT | Variant: GPU"
        def run(acct, args, **_):
            if args == ["sessions"]:
                return 0, other + ("\n" + self.named_row() if acct == "acc2" and acct not in self.stopped else "")
            self.assertEqual((acct, args), ("acc2", ["stop", "-s", "owned"]))
            self.stopped.add(acct)
            return 0, "terminated"
        self.run_cli.side_effect = run
        with patch.object(cli, "ColabClient", return_value=self.client):
            self.assertEqual(cli.cmd_stop(self.cfg), 0)
        stops = [c.args for c in self.run_cli.call_args_list if c.args[1][0] == "stop"]
        self.assertEqual(stops, [("acc2", ["stop", "-s", "owned"])])

    def test_listing_errors_never_look_like_an_empty_account(self):
        for result in [(1, "network error"), (0, "unexpected layout")]:
            with self.subTest(result=result):
                self.run_cli.return_value = result
                with self.assertRaises(RuntimeError):
                    self.client.named_session("acc1", "worker")

    def test_throttle_ends_whole_round_and_wait_honours_deadline(self):
        self.args.once = False
        self.args.max_wait = 12
        def run(_, args, **kwargs):
            if args == ["sessions"]:
                return 0, "[colab] No active sessions found on server."
            return 1, "Backend returned HTTP 429\nRetry-After: 30"
        self.run_cli.side_effect = run
        self.assertEqual(self.hunt(), 2)
        new_calls = [c.args for c in self.run_cli.call_args_list if c.args[1][0] == "new"]
        self.assertEqual(len(new_calls), 1)
        self.assertEqual(self.clock, 1012)

    def test_backoff_uses_server_and_configured_delays(self):
        self.assertEqual(allocation_backoff("HTTP 503\nRetry-After: 1", 7), 7)
        self.assertEqual(allocation_backoff("Too Many Requests\nRetry-After: 24", 7), 24)
        future = format_datetime(datetime.now(timezone.utc) + timedelta(hours=1), usegmt=True)
        self.assertGreater(allocation_backoff(f"HTTP 429\nRetry-After: {future}", 2), 3500)
        self.assertIsNone(allocation_backoff("allocation timed out", 7))

    def test_timeout_checks_named_session_before_any_more_allocations(self):
        queried = 0
        def run(acct, args, **_):
            nonlocal queried
            if args == ["sessions"]:
                if acct == "acc1":
                    queried += 1
                    if queried >= 2 and acct not in self.stopped:
                        return 0, self.named_row()
                return 0, "[colab] No active sessions found on server."
            if args[0] == "new":
                return 1, "Allocation request for G4 timed out."
            if args[0] == "exec":
                return 1, "bootstrap failed"
            return self.existing(acct, args)
        self.run_cli.side_effect = run
        with patch.object(cli, "build_remote_bootstrap_py", return_value="test"), \
             patch.object(cli, "verify_public_route", return_value=(False, "unavailable")), \
             self.assertRaisesRegex(RuntimeError, "Bootstrap failed"):
            self.hunt()
        self.assertGreaterEqual(queried, 3)
        self.assertEqual(self.clock, 3700)
        self.assertEqual(sum(c.args[1][0] == "exec" for c in self.run_cli.call_args_list), 2)
        self.assertEqual(sum(c.args[1][0] == "new" for c in self.run_cli.call_args_list), 1)
        self.assert_released("acc1", "owned")

    def test_unreadable_existing_worker_is_monitored_until_a_confirmed_sample(self):
        def run(acct, args, **_kwargs):
            if args[0] == "exec":
                self.assertIn("PROBE alive=", _kwargs["stdin_text"])
                if self.clock == 1000:
                    return 124, "read timeout"
                return 0, "PROBE alive=True tun=True ok=True reqs=3"
            return self.existing(acct, args)
        self.run_cli.side_effect = run
        with patch.object(cli, "build_remote_bootstrap_py") as boot, \
             patch.object(cli, "verify_public_route", return_value=(True, "colab")):
            self.assertEqual(self.hunt(), 10)
        boot.assert_not_called()
        self.assertEqual(self.clock, 1240)
        self.assertEqual([c.args[0] for c in self.notify.call_args_list], ["Colab G4 Online", "Colab G4 Offline"])

    def test_stop_does_not_drop_pid_or_race_a_daemon_that_is_still_exiting(self):
        self.cfg.pid_path.write_text("4242")
        with patch.object(cli.os, "kill"), patch.object(cli, "ColabClient") as client_factory:
            self.assertEqual(cli.cmd_stop(self.cfg), 1)
            self.assertEqual(self.cfg.pid_path.read_text(), "4242")
            client_factory.assert_not_called()

    def test_bad_probes_do_not_release_before_confirmed_idle_window(self):
        self.run_cli.side_effect = self.existing
        healthy = dict(sampled=True, ok=True, alive=True, tun=True, reqs=0)
        dead = {**healthy, "alive": False}
        unknown = {**dead, "sampled": False}
        self.args.idle_min = 45

        def probe(*_):
            if self.clock == 1000:
                return healthy
            if self.clock == 1120:
                return unknown
            self.assertFalse(any(c.args[1][0] == "stop" for c in self.run_cli.call_args_list))
            return dead

        with patch.object(cli, "probe_remote", side_effect=probe), \
             patch.object(cli, "verify_public_route", return_value=(True, "ok")):
            self.assertEqual(self.hunt(), 10)
        self.assertEqual(self.clock, 3820)
        self.assert_released("acc1", "owned")

    def test_unexpected_probe_exception_leaves_owned_worker_in_place(self):
        self.run_cli.side_effect = self.existing
        healthy = dict(sampled=True, ok=True, alive=True, tun=True, reqs=0)
        with patch.object(cli, "probe_remote", side_effect=[healthy, RuntimeError("probe interrupted")]), \
             patch.object(cli, "verify_public_route", return_value=(True, "ok")), \
             self.assertRaisesRegex(RuntimeError, "probe interrupted"):
            self.hunt()
        self.assertFalse(any(c.args[1][0] == "stop" for c in self.run_cli.call_args_list))

    def test_llama_idle_clock_starts_after_active_and_waiting_requests_drain(self):
        self.cfg.workload.kind = "llama_cpp"
        self.run_cli.side_effect = self.existing
        samples = []

        def probe(*_):
            samples.append(self.clock)
            return dict(sampled=True, ok=True, alive=True, tun=True, reqs=8, inflight=int(self.clock < 1180))

        with patch.object(cli, "probe_remote", side_effect=probe), \
             patch.object(cli, "verify_public_route", return_value=(True, "colab")):
            self.assertEqual(self.hunt(), 10)
        self.assertEqual(self.clock, 1360)
        self.assertEqual(samples[-2:], [1360, 1360])
        self.assert_released("acc1", "owned")

    def test_route_recovers_without_rebootstrap_and_counter_rotation_preserves_active_work(self):
        session = self.cfg.workload.session_name
        store = self.cfg.accounts["acc1"].colab_config_path
        def run(acct, args, **_):
            if args == ["sessions"]:
                if acct == "acc1" and store.exists() and acct not in self.stopped:
                    return 0, self.named_row("captured")
                return 0, "[colab] No active sessions found on server."
            if args[0] == "new":
                store.write_text(json.dumps({session: {"endpoint": "captured"}}))
                return 0, "ready"
            if args[0] == "exec":
                store.write_text(json.dumps({session: {"endpoint": "replacement"}}))
                return 0, "BOOTSTRAP_OK"
            self.assertEqual(args, ["stop", "-s", "captured"])
            self.stopped.add(acct)
            return 0, ""
        self.run_cli.side_effect = run
        samples = [dict(sampled=True, ok=True, alive=True, tun=True, reqs=n) for n in (25, 0, 1, 1, 1, 1)]
        with patch.object(cli, "build_remote_bootstrap_py", return_value="test"), \
             patch.object(cli, "probe_remote", side_effect=samples), \
             patch.object(cli, "verify_public_route", side_effect=[(False, "wrong backend"), (True, "colab")]):
            self.assertEqual(self.hunt(), 10)
        self.assertEqual(self.clock, 1360)
        self.assertEqual([c.args[0] for c in self.notify.call_args_list], [
            "Colab G4 Acquired", "Colab G4 Route Unavailable", "Colab G4 Online", "Colab G4 Offline",
        ])
        self.assertEqual(sum(c.args[1][0] == "exec" for c in self.run_cli.call_args_list), 1)
