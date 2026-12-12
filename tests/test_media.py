"""Run the public entry points with simulated sessions, timers and subcommands."""
from unittest.mock import patch

from colab_hunter import cli
import test_routing


class MediaTests(test_routing.SimulatedColab):
    def setUp(self):
        super().setUp()
        self.script = self.root / "task.py"
        self.script.write_text('print("task")')
        self.tasks = []
        self.probe = None
        self.task_rc = 0
        self.new_result = (0, "allocated")
        watch = patch("colab_hunter.media.watch")
        self.watch = watch.start()
        self.addCleanup(watch.stop)

    def fake(self, account, command, **kw):
        if command[0] == "new" and self.new_result[0] == 0:
            self.devices[account].append((command[2], "private-"+account, command[-1]))
        if command[0] in ("stop", "exec"):
            self.calls.append((account, command))
            rows = self.devices[account]
            if command[0] == "stop":
                self.assertTrue(any(ep == command[2] for _, ep, _ in rows))
                self.devices[account] = [row for row in rows if row[1] != command[2]]
                return 0, "stopped"
            gpu = next(g for name,_,g in rows if name == command[2])
            if "nvidia-smi" in kw["stdin_text"]:
                return 0, self.probe or ("Tesla T4" if gpu == "T4" else "NVIDIA L4")
            self.assertEqual(kw["stdin_text"], self.script.read_text())
            self.tasks.append((account, gpu))
            return self.task_rc, "done"
        return super().fake(account, command, **kw)

    def job(self, *extra):
        return cli.main(["-c", str(self.path), "media", "run", "--once", *extra, str(self.script)])

    def reap(self, *extra):
        return cli.main(["-c", str(self.path), "media", "reap", *extra])

    def test_both_cards_rotate_and_reuse_across_calls(self):
        for gpu in ("T4", "L4"):
            for account in ("one", "two"):
                for _ in range(2):
                    self.assertEqual(self.job("--gpu", gpu), 0)
                    self.assertEqual(self.tasks[-1], (account, gpu))
                self.clock += 599
                self.assertEqual(self.reap(), 0)
                self.assertTrue(self.devices[account])
                self.clock += 1
                self.assertEqual(self.reap(), 0)
                self.assertFalse(self.devices[account])
        self.assertEqual(self.news(), [("one","T4"), ("two","T4"), ("one","L4"), ("two","L4")])
        self.assertTrue(self.watch.called)
        self.assertNotIn("private-", (self.root / "media.json").read_text())

    def test_limits_and_incompatible_assignments(self):
        self.balances.update(one="0", two="2")
        self.assertEqual(self.job(), 2)
        self.assertFalse(self.news())
        self.balances["two"] = "6"
        self.assertEqual(self.job(), 0)
        self.assertEqual(self.job("--gpu", "L4"), 2)
        self.assertEqual(self.job("--account", "one"), 2)
        self.assertEqual(self.news(), [("two", "T4")])
        with self.assertRaises(SystemExit):
            self.job("--gpu", "A100")
        with self.assertRaises(SystemExit):
            self.job("--account", "reserved")
        self.assertFalse(any(a == "reserved" for a, _ in self.calls))

    def test_wrong_hardware_never_runs_script(self):
        self.probe = "NVIDIA A100"
        self.assertEqual(self.job(), 2)
        self.assertEqual(self.tasks, [])
        self.clock += 601
        self.assertEqual(self.reap(), 0)
        self.assertFalse(self.devices["one"])

    def test_unknown_inventory_or_ambiguous_ownership_blocks_allocation(self):
        self.devices["one"] = None
        self.assertEqual(self.job(), 2)
        self.devices["one"] = [("?", "x", "L4")]
        self.assertEqual(self.job(), 2)
        for acct in ("one", "two"):
            self.devices[acct] = [("hunter-media-t4", "preexisting-"+acct, "T4")]
        self.assertEqual(self.job(), 2)
        self.assertEqual(self.tasks, [])
        self.assertEqual(self.news(), [])

    def test_manual_or_replaced_binding_never_released(self):
        self.devices["two"] = [("hunter-media-t4", "manual", "T4")]
        self.assertEqual(self.job(), 0)
        self.clock += 700
        self.assertEqual(self.reap(), 0)
        self.assertFalse(self.news())
        self.devices["two"] = []
        self.assertEqual(self.job(), 0)
        acct = self.news()[0][0]
        self.devices[acct] = [("hunter-media-t4", "replacement", "T4")]
        self.clock += 700
        self.reap()
        self.assertFalse(any(cmd[0] == "stop" for _, cmd in self.calls))

    def test_timeout_does_not_replay_a_submitted_job(self):
        self.task_rc = 124
        self.assertEqual(self.job(), 1)
        self.clock += 700
        self.assertEqual(self.job(), 2)
        self.reap()
        self.assertEqual(len(self.tasks), 1)
        self.assertTrue(self.devices["one"])
        self.assertEqual(self.reap("--confirm-idle"), 0)
        self.assertFalse(self.devices["one"])

    def test_throttling_holds_all_slots_and_late_success_is_reused(self):
        self.new_result = (1, "HTTP 429\nRetry-After: 220")
        self.assertEqual(self.job(), 2)
        self.clock += 219
        self.assertEqual(self.job(), 2)
        self.assertEqual(self.news(), [("one","T4")])
        self.clock += 2
        self.new_result = (124, "timeout")
        self.assertEqual(self.job(), 2)
        self.assertEqual(self.news(), [("one","T4"), ("two","T4")])
        self.devices["two"] = [("hunter-media-t4","late","T4")]
        self.assertEqual(self.job(), 0)
        self.clock += 701
        self.assertEqual(self.reap(), 0)
        self.assertEqual(len(self.news()), 2)
        self.assertTrue(self.devices["two"])

    def test_no_automatic_replay_on_interrupted_manual_assignment(self):
        self.devices["two"] = [("hunter-media-t4", "manual", "T4")]
        self.task_rc = 124
        self.assertEqual(self.job(), 1)
        self.clock += 701
        self.assertEqual(self.job(), 2)
        self.assertEqual(len(self.tasks), 1)
        self.assertEqual(self.reap("--confirm-idle"), 0)
        self.assertTrue(self.devices["two"])

    def test_reuse_checks_balance_before_sending_more_work(self):
        self.devices["two"] = [("hunter-media-t4", "manual", "T4")]
        self.balances["two"] = "0"
        self.assertEqual(self.job(), 2)
        self.assertFalse(self.tasks)

    def test_watcher_failure_does_not_leave_a_new_unused_gpu_running(self):
        self.watch.side_effect = OSError("cannot spawn")
        self.assertEqual(self.job(), 2)
        self.assertEqual(self.tasks, [])
        self.assertFalse(self.devices["one"])

    def test_reaper_rechecks_after_transient_listing_failure(self):
        from colab_hunter import media
        self.assertEqual(self.job(), 0)
        pool = media.MediaPool(self.cfg)
        self.clock += 600
        real = pool.client.named_session
        attempts = []
        def transient(*args):
            attempts.append(args)
            if len(attempts) == 1:
                raise RuntimeError("offline")
            return real(*args)
        with patch.object(pool.client, "named_session", side_effect=transient):
            self.assertEqual(pool.reap(True, False), 0)
        self.assertFalse(self.devices["one"])
        self.assertEqual(sum(cmd[0]=="stop" for _,cmd in self.calls), 1)
