"""End-to-end CLI test with a private fake Colab executable and isolated HOME."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
FAKE = """from pathlib import Path
import sys, os
d = Path.home()
key = Path(os.environ["GOOGLE_APPLICATION_CREDENTIALS"]).name
assert key in ("one","two")
args = sys.argv[4:]
assert sys.argv[1:3] == ["--auth=adc", "--config"]
assert Path(sys.argv[3]) == d / (key + ".json")
session = d / (key + ".live")
with (d / "calls").open("a") as stream:
    print(key, args[0], file=stream)
if args[0] == "usage":
    print("Current balance: 15.50 compute units")
    print("Usage rate: 0.00/hr")
    print("Active assignments: 0")
elif args[0] == "sessions":
    print(session.read_text() if session.exists() else "[colab] No active sessions found on server.")
elif args[0] == "new":
    assert key == "one" and args[1:] == ["-s","hunter-media-t4","--gpu","T4"]
    session.write_text("[hunter-media-t4] test-endpoint | Hardware: T4 | Shape: DEFAULT | Variant: GPU")
elif args[0] == "exec":
    assert session.exists() and args[1:3] == ["-s","hunter-media-t4"]
    script = sys.stdin.read()
    if "nvidia-smi" in script:
        print("Tesla T4")
    else:
        assert script == 'print(7)'
        (d / "entered").touch()
        import time
        for _ in range(500):
            if (d / "finish").exists():
                break
            time.sleep(.02)
        print(7)
elif args[0] == "stop":
    assert args[1:] == ["-s","test-endpoint"]
    session.unlink()
else:
    raise AssertionError(args[0])
"""


def prepare(home, idle):
    fake = home / "colab"
    fake.write_text("#!" + sys.executable + "\n" + FAKE)
    fake.chmod(0o700)
    cfg = {"state_dir": str(home / "state"), "media": {"accounts": ["one","two"], "idle_min": idle},
           "accounts": {}}
    for key in ("one", "two"):
        (home / key).touch()
        cfg["accounts"][key] = {"adc_path": str(home / key), "colab_config_path": str(home / (key+".json"))}
    path = home / "config.json"
    path.write_text(json.dumps(cfg))
    script = home / "job.py"
    script.write_text("print(7)")
    env = {"PATH": str(home) + os.pathsep + os.defpath, "HOME": str(home)}
    command = [sys.executable, "-m", "colab_hunter", "-c", str(path)]
    return command, ["media", "run", "--once", str(script)], dict(env=env, cwd=ROOT, text=True)


class ProcessTests(unittest.TestCase):
    def test_concurrent_jobs_hold_one_slot_through_execution_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            command, job, options = prepare(home, 0)
            with subprocess.Popen(command + job, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as worker:
                try:
                    deadline = time.monotonic() + 10
                    while worker.poll() is None and not (home/"entered").exists() and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue((home/"entered").exists())
                    result = subprocess.run(command + job, capture_output=True, timeout=10, **options)
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("busy", result.stderr)
                    self.assertEqual(subprocess.run(command+["media","reap"], timeout=10, **options).returncode, 2)
                    self.assertTrue((home/"one.live").exists())
                finally:
                    (home/"finish").touch()
                    out, err = worker.communicate(timeout=15)
            self.assertEqual((worker.returncode, out, err), (0, "7\n", ""))
            self.assertFalse((home/"one.live").exists())
            calls = (home/"calls").read_text().splitlines()
            self.assertEqual(calls.count("one new"), 1)
            self.assertEqual(calls.count("one stop"), 1)
            self.assertNotIn("two new", calls)
