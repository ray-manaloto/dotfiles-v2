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
        # A base without the adapter is declined in prepare, before a round is reserved.
        prepare = raw.split("\n  prepare:\n", 1)[1].split("\n  generate:\n", 1)[0]
        adapter_check = prepare.index("-f .github/openai-review/autofix_responses.py")
        self.assertLess(adapter_check, prepare.index("openai-autofix-round:"))
        self.assertIn("predates the Responses autofix adapter", prepare)
        # The bare source must survive until the adapter validates the patch against it:
        # the prompt step deletes it only on the branch that sets no `present=yes`.
        prompt = job.split("name: Build the prompt", 1)[1].split("name: Generate", 1)[0]
        keep, _, drop = prompt.partition("          else\n")
        self.assertIn("present=yes", keep)
        self.assertNotIn("rm -rf -- source", keep)
        self.assertIn("rm -rf -- source", drop)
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


class AutofixFailureCauseTests(unittest.TestCase):
    def test_each_failure_names_a_fixed_cause_without_echoing_details(self):
        import tempfile

        import autofix_responses
        from autofix import FAILURE_CAUSES, PROMPT_SEPARATOR, AutofixFailure
        from review import ReviewError

        prompt = Path(tempfile.mkdtemp()) / "prompt.md"
        prompt.write_text(
            "Fix it." + PROMPT_SEPARATOR + '{"sources": {}}\n', encoding="utf-8"
        )
        secret = "sk-" + "never-printed"

        def raising(message):
            def send(*_args, **_kwargs):
                raise ReviewError(message)

            return send

        def replying(reply):
            return lambda *_args, **_kwargs: reply

        cases = {
            "http": raising(f"OpenAI returned HTTP 429 (rate_limit). {secret}"),
            "request": raising(f"OpenAI request or JSON decoding failed. {secret}"),
            "truncated": replying(
                {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                }
            ),
            "not-completed": replying({"status": "failed", "error": secret}),
            "empty-output": replying({"status": "completed", "output": secret}),
            "not-a-diff": replying(
                {
                    "status": "completed",
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "no"}],
                        }
                    ],
                }
            ),
        }
        for cause, send in cases.items():
            with self.subTest(cause=cause):
                with self.assertRaises(AutofixFailure) as caught:
                    autofix_responses.generate_patch(
                        prompt,
                        prompt.with_suffix(".patch"),
                        "key",
                        send,
                        source=None,
                        head="0" * 40,
                    )
                self.assertEqual(caught.exception.cause, cause)
                self.assertNotIn(secret, str(caught.exception))
        with self.assertRaises(AutofixFailure) as caught:
            autofix_responses.generate_patch(
                prompt, prompt, "", source=None, head="0" * 40
            )
        self.assertEqual(caught.exception.cause, "missing-key")
        self.assertEqual(
            str(AutofixFailure("http", 429)), FAILURE_CAUSES["http"].format(status=429)
        )
        # An unknown cause or a bogus status can never inject text.
        self.assertEqual(str(AutofixFailure("x" + secret)), FAILURE_CAUSES["request"])
        self.assertEqual(str(AutofixFailure("http", secret)), FAILURE_CAUSES["request"])
