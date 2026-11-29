import unittest
from pathlib import Path


class DotfilesWorkflowTests(unittest.TestCase):
    def test_workflow_preserves_reviewer_exit_status_and_gates_decline_notes(self):
        workflow = (
            Path(__file__).resolve().parent.parent / "workflows/openai-pr-review.yml"
        )
        raw = workflow.read_text(encoding="utf-8")
        job = raw.split("\n  review:\n", 1)[1].split("\n  comment:\n", 1)[0]
        self.assertNotIn("continue-on-error", job)
        self.assertIn("\n          python3 -B .github/openai-review/review.py\n", job)
        self.assertIn(
            "outputs.identity != '' && steps.review.outputs.decline_note == ''", job
        )
        self.assertIn("needs.review.outputs.decline_note != ''", raw)
        self.assertIn('if [[ "${revision}" == "open ${DECLINE_HEAD}" ]]; then', raw)


class AutofixTransportTests(unittest.TestCase):
    def test_generate_job_uses_the_responses_adapter(self):
        root = Path(__file__).resolve().parent
        self.assertIn(
            '"autofix_transport": "responses"', (root / "repo.json").read_text()
        )
        raw = (root.parent / "workflows/openai-pr-autofix.yml").read_text()
        job = raw.split("\n  generate:\n", 1)[1].split("\n  verify:\n", 1)[0]
        self.assertNotIn("openai/codex-action", job)
        self.assertIn("autofix.py generate", job)
        self.assertIn("FIX_API_KEY: ${{ secrets.OPENAI_FIX_API_KEY }}", job)
        self.assertIn('-f "${SOURCE}/autofix_responses.py"', job)
        # The bare source must survive until the adapter validates the patch against it.
        prompt = job.split("name: Build the prompt", 1)[1].split("name: Generate", 1)[0]
        self.assertNotIn("rm -rf -- source\n          mkdir", prompt)
        self.assertIn("trap 'rm -rf -- source' EXIT", job)


class AutofixSmokeTests(unittest.TestCase):
    def test_smoke_is_manual_read_only_and_runs_the_trusted_generator(self):
        root = Path(__file__).resolve().parent
        raw = (root.parent / "workflows/openai-autofix-smoke.yml").read_text()
        self.assertIn("\n  workflow_dispatch:\n", raw)
        self.assertNotIn("pull_request", raw)
        self.assertIn("permissions: {}", raw)
        self.assertIn("contents: read", raw)
        self.assertNotIn("write", raw.split("\njobs:\n", 1)[1])
        self.assertIn("autofix.py generate", raw)
        self.assertNotIn("openai/codex-action", raw)

    def test_smoke_fixture_is_a_valid_pinned_finding(self):
        import json
        import re

        from repo_config import REPO_CONFIG

        root = Path(__file__).resolve().parent
        fixture = json.loads((root / "smoke-findings.json").read_text())
        self.assertEqual(fixture["triage"], "completed")
        for key in ("base", "head"):
            self.assertRegex(fixture[key], r"^[0-9a-f]{40}$")
        (finding,) = fixture["findings"]
        self.assertTrue(
            re.fullmatch(REPO_CONFIG["autofix_path_pattern"], finding["file"])
        )
