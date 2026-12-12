import contextlib
import hashlib
import io
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from colab_hunter import cli, qwen4
from colab_hunter.config import load_config
from colab_hunter.workloads import build_probe_script, build_remote_bootstrap_py


class Qwen4Tests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.tmp = Path(self.tmpdir.name).resolve()

    def profile(self, variant, telegram=False):
        path = self.tmp / variant / "config.json"
        with contextlib.redirect_stdout(io.StringIO()):
            qwen4.init_profile(variant, path, ["acc1"], self.tmp / "tg.env" if telegram else None)
        return load_config(str(path))

    def cloud_args(self, variant, *extra):
        return cli.build_parser().parse_args([
            "qwen4", "cloudrun", variant, "--project", "demo-project",
            "--bucket", "demo-weights", "--service-account", "runtime@demo-project.iam.gserviceaccount.com",
            *extra,
        ])

    def test_profiles_use_both_pinned_shards_and_distinct_keys(self):
        for variant in qwen4.PRESETS:
            cfg = self.profile(variant, telegram=True)
            self.assertEqual(cfg.workload.kind, "llama_cpp")
            self.assertTrue(cfg.notify.telegram_enabled)
            self.assertEqual(cfg.notify.telegram_env_path, self.tmp / "tg.env")
            self.assertEqual(cfg.default_gpu_order, ["G4"])
            self.assertEqual(cfg.idle_min, 45)
            self.assertEqual(cfg.jitter_ratio, 0.15)
            self.assertEqual(stat.S_IMODE(cfg.workload.api_key_path.stat().st_mode), 0o600)
            self.assertEqual(cfg.workload.llama_min_vram_mib, 65536)
            files = cfg.workload.llama_gguf_files
            self.assertTrue(files[0]["filename"].endswith("-00001-of-00002.gguf"))
            self.assertTrue(files[1]["filename"].endswith("-00002-of-00002.gguf"))
            self.assertEqual(cfg.workload.llama_mmproj, files[2]["filename"])
            self.assertTrue(all(qwen4.PRESETS[variant][2] in f["url"] for f in files))
            compile(build_remote_bootstrap_py(cfg), "<colab bootstrap>", "exec")
            compile(build_probe_script(cfg), "<colab probe>", "exec")
            with self.assertRaisesRegex(ValueError, "already exists"):
                qwen4.init_profile(variant, cfg.config_path, ["acc1"])
        keys = list(self.tmp.rglob("openai.key"))
        self.assertEqual(len({key.read_bytes() for key in keys}), 2)

    def test_media_profile_never_expands_the_primary_gpu_or_account_pool(self):
        path = self.tmp / "config.json"
        init = ["-c", str(path), "qwen4", "init", "stock", "--accounts", "acc1,acc2,acc3", "--media-accounts"]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main([*init, "acc1,missing"]), 1)
            self.assertFalse(path.exists())
            self.assertEqual(cli.main([*init, "acc1,acc2"]), 0)
            cfg = load_config(str(path))
            self.assertEqual(cfg.media.accounts, ["acc1", "acc2"])
            self.assertEqual(cfg.default_accounts, ["acc1", "acc2", "acc3"])
            self.assertEqual(cfg.allowed_gpus, ["G4"])
            for command in ("start", "hunt"):
                for card in ("A100", "T4", "L4", "G4,L4"):
                    with self.subTest(card=card), self.assertRaises(SystemExit):
                        cli.main(["-c", str(path), command, "--order", card])

    def test_connect_uses_existing_session_and_binds_loopback(self):
        cfg = self.profile("stock")
        (cfg.state_dir / "colab-ssh").touch()
        with patch.object(qwen4, "ColabClient") as factory, patch.object(qwen4.subprocess, "run") as runner:
            client = factory.return_value
            client.named_session.return_value = ("gpu-g4-stable", "G4")
            client.colab_bin = "/usr/local/bin/colab"
            runner.return_value.returncode = 0
            with patch.object(type(cfg), "ready_accounts", return_value=["acc1"]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(qwen4.connect(cfg, 8123, None), 0)
            command = runner.call_args.args[0]
            self.assertIn("127.0.0.1:8123:127.0.0.1:18080", command)
            self.assertIn("HostKeyAlias=gpu-g4-stable", command)
            bridge = next(arg for arg in command if arg.startswith("ProxyCommand="))
            self.assertIn("--colab-internal-mode cmd", bridge)
            self.assertIn("-s qwen4-35b-a3b", bridge)
            self.assertNotIn("--rm", bridge)

    def test_cloudrun_plan_is_read_only_for_both_variants(self):
        for variant in qwen4.PRESETS:
            output = io.StringIO()
            with contextlib.redirect_stdout(output), patch.object(qwen4.subprocess, "run") as runner, \
                 patch.object(qwen4.subprocess, "check_output") as capture:
                qwen4.deploy_cloudrun(self.cloud_args(variant, "--stage-weights"))
            runner.assert_not_called()
            capture.assert_not_called()
            plan = output.getvalue()
            self.assertIn("--no-allow-unauthenticated", plan)
            self.assertIn("--min-instances=0", plan)
            self.assertIn("--timeout=3600s", plan)
            self.assertIn("--gpu-type=nvidia-rtx-pro-6000", plan)
            for f in qwen4.model_files(variant):
                self.assertIn(f["filename"], plan)

    def test_telegram_test_command_notifies_once(self):
        cfg = self.profile("stock", telegram=True)
        with patch.object(cli, "send_notify") as native, \
             patch.object(cli, "send_telegram_alert", return_value=True) as telegram:
            self.assertEqual(cli.main(["--config", str(cfg.config_path), "test-notify"]), 0)
        self.assertFalse(native.call_args.args[2].telegram_enabled)
        telegram.assert_called_once()
        self.assertEqual(telegram.call_args.args[1].telegram_env_path, self.tmp / "tg.env")

    def test_apply_pins_image_digest_and_reads_endpoint(self):
        args = self.cloud_args("heretic", "--apply", "--bearer-secret", "openai-api:2")
        with contextlib.redirect_stdout(io.StringIO()) as output, patch.object(qwen4.shutil, "which", return_value="/gcloud"), \
             patch.object(qwen4, "stage_files") as stage, patch.object(qwen4.subprocess, "run") as runner, \
             patch.object(qwen4.subprocess, "check_output", side_effect=["sha256:" + "a" * 64, "https://example.run.app"]):
            self.assertEqual(qwen4.deploy_cloudrun(args), 0)
        self.assertEqual(stage.call_args.args[2], qwen4.model_files("heretic"))
        command = runner.call_args.args[0]
        self.assertIn("--allow-unauthenticated", command)
        self.assertIn("API_KEY=openai-api:2", command)
        self.assertTrue(command[command.index("--image") + 1].endswith("@" + "sha256:" + "a" * 64))
        self.assertIn("https://example.run.app/v1", output.getvalue())

    def test_stage_uploads_verified_bytes_once_and_refuses_mismatch(self):
        body = b"model-fixture"
        f = dict(filename="model.gguf", size=len(body), sha256=hashlib.sha256(body).hexdigest(), url="https://example.org/file")
        calls = []

        def command(argv, **_):
            calls.append(argv)
            if argv[:4] == ["gcloud", "storage", "objects", "describe"]:
                return subprocess.CompletedProcess(argv, 1, "", "404 not found")
            if argv[0] == "curl":
                Path(argv[argv.index("-o") + 1]).write_bytes(body)
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(qwen4.subprocess, "run", side_effect=command):
            qwen4.stage_files("bucket", "prefix", [f], "project", True, self.tmp)
            self.assertIn("--if-generation-match=0", calls[-1])
            self.assertIn("--custom-metadata=sha256=" + f["sha256"], calls[-1])
            with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                qwen4.stage_files("bucket", "prefix", [dict(f, sha256="0" * 64)], "project", True, self.tmp)
            self.assertEqual(calls[-1][0], "curl")
        info = json.dumps({"size": len(body), "metadata": {"sha256": f["sha256"]}})
        with patch.object(qwen4.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, info)) as present:
            qwen4.stage_files("bucket", "prefix", [f], "project", True, self.tmp)
        self.assertEqual(present.call_count, 1)

    def test_jitter_bounds_and_throttle_floor(self):
        with patch.object(cli.random, "uniform", return_value=0.85) as rng:
            self.assertEqual(cli.jittered_interval(180, 0.15), 153)
            rng.assert_called_with(0.85, 1.15)
            self.assertEqual(cli.jittered_interval(180, 0.15, minimum=300), 300)
        with patch.object(cli.random, "uniform", return_value=1.15):
            self.assertEqual(cli.jittered_interval(180, 0.15), 207)
        with patch.object(cli.random, "uniform", return_value=1):
            self.assertEqual(cli.jittered_interval(180, 0), 180)


if __name__ == "__main__":
    unittest.main()
