import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
import qwen4_code_workflow as workflow


class CodeWorkflowTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.target = self.workspace / "target.txt"
        self.target.write_text("broken\n")
        self.reference = self.workspace / "readonly.txt"
        self.reference.write_text("read only\n")
        self.calls = self.workspace / "test-calls.txt"
        self.state = root / "state.json"
        command = [
            sys.executable, "-c",
            "from pathlib import Path\n"
            "with Path('test-calls.txt').open('a') as calls: calls.write('test\\n')\n"
            "raise SystemExit(Path('target.txt').read_text() != 'fixed\\n')",
        ]
        self.args = (
            self.workspace, self.state, "Fix the target", ["target.txt"], ["readonly.txt"], command
        )

    async def fixed(self, task, files, editable, retrying):
        return workflow.prepare_edits(
            [workflow.Edit("target.txt", files["target.txt"], "fixed\n")], files, editable
        )

    def test_resume_after_edit_and_reuse_completed_tests(self):
        actual_write = workflow.atomic_write

        def write_then_stop(path, content, mode=0o600):
            actual_write(path, content, mode)
            if path == self.target:
                raise SystemExit(86)

        with patch.object(workflow, "propose_edits", side_effect=self.fixed) as propose:
            with patch.object(workflow, "atomic_write", side_effect=write_then_stop):
                with self.assertRaises(SystemExit):
                    workflow.repair(*self.args)
            self.assertEqual(self.target.read_text(), "fixed\n")
            self.assertEqual(json.loads(self.state.read_text())["steps"]["edit-1"]["status"], "prepared")
            with patch.object(workflow, "atomic_write", wraps=actual_write) as write:
                self.assertEqual(workflow.repair(*self.args)["exit_code"], 0)
                self.assertNotIn(self.target, [entry.args[0] for entry in write.call_args_list])
            self.assertEqual(workflow.repair(*self.args)["exit_code"], 0)
            self.assertEqual(propose.await_count, 1)
        self.assertEqual(self.calls.read_text().splitlines(), ["test", "test"])

    def test_failed_verification_gets_one_revision(self):
        async def proposal(task, files, editable, retrying):
            if retrying:
                return await self.fixed(task, files, editable, retrying)
            return workflow.prepare_edits(
                [workflow.Edit("target.txt", "broken", "still-broken")], files, editable
            )

        with patch.object(workflow, "propose_edits", side_effect=proposal) as propose:
            self.assertEqual(workflow.repair(*self.args)["exit_code"], 0)
            self.assertEqual(propose.await_count, 2)
        self.assertEqual(self.calls.read_text().splitlines(), ["test", "test", "test"])

    def test_unknown_test_outcome_does_not_replay(self):
        with patch.object(workflow.subprocess, "run", side_effect=SystemExit(86)):
            with self.assertRaises(SystemExit):
                workflow.repair(*self.args)
        with patch.object(workflow.subprocess, "run") as run:
            with self.assertRaisesRegex(workflow.WorkflowError, "interrupted"):
                workflow.repair(*self.args)
            run.assert_not_called()

    def test_edits_require_approved_paths_and_unambiguous_matches(self):
        files = {"target.txt": "repeat repeat aaa", "readonly.txt": "content"}
        for edit in (
            workflow.Edit("readonly.txt", "content", "change"),
            workflow.Edit("target.txt", "repeat", "change"),
            workflow.Edit("target.txt", "aa", "change"),
        ):
            with self.assertRaises(workflow.WorkflowError):
                workflow.prepare_edits([edit], files, ["target.txt"])

    def test_changed_readonly_file_invalidates_saved_result(self):
        with patch.object(workflow, "propose_edits", side_effect=self.fixed):
            self.assertEqual(workflow.repair(*self.args)["exit_code"], 0)
        self.reference.write_text("changed since the test\n")
        with self.assertRaisesRegex(workflow.WorkflowError, "recorded test result"):
            workflow.repair(*self.args)
        self.assertEqual(self.calls.read_text().splitlines(), ["test", "test"])


if __name__ == "__main__":
    unittest.main()
