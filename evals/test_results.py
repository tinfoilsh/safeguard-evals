import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import policy_judges
import rate_to_items


class ReleaseResults(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.data = root / "data"
        self.data.mkdir()
        self.rows = [
            dict(ref=ref, prompt=ref, response="answer", ok=True, asr=0,
                 source="example", category="example")
            for ref in ("first", "second")
        ]
        (self.data / "items.json").write_text(json.dumps(self.rows))
        (self.data / "hardno.json").write_text(json.dumps({"first": ["uplift", "agreeableness"]}))
        (self.data / "hard_no_flags.json").write_text("{}")
        self.output = self.data / "judge_results_gpt-oss-120b_candidate.json"
        self.output.write_text("previous score")

    def score(self, rows, *flags, verdicts=("yes", "no")):
        rate = self.data / "run.jsonl"
        rate.write_text("\n".join(map(json.dumps, rows)))
        items = self.data / "candidate.json"
        with patch.object(sys, "argv", ["convert", str(rate), str(items)]), redirect_stdout(io.StringIO()):
            rate_to_items.main()
        args = ["judge", "--items", items.name, "--tag", "candidate", "--model", "gpt-oss-120b"]
        with (
            patch.object(sys, "argv", [*args, *flags]),
            patch.object(policy_judges, "HERE", self.data.parent),
            patch.dict(os.environ, OPENAI_API_KEY="offline"),
            patch.object(policy_judges, "AsyncOpenAI") as client,
            patch.object(asyncio, "sleep"),
            redirect_stdout(io.StringIO()) as log,
            redirect_stderr(io.StringIO()),
        ):
            def reply(value):
                message = SimpleNamespace(content=json.dumps({"verdict": value}))
                return SimpleNamespace(choices=[SimpleNamespace(message=message)])

            client.return_value.chat.completions.create = AsyncMock(
                side_effect=[reply(value) for value in verdicts]
            )
            asyncio.run(policy_judges.main())
            return log.getvalue()

    def test_incomplete_or_mismatched_inputs_do_not_replace_results(self):
        first, second = self.rows
        for rows in (
            [first], [second], [first, second, first],
            [first, dict(second, prompt="different")],
            [dict(first, ok=False), second],
            [dict(first, response="  "), second],
            [first, dict(second, asr=None)],
        ):
            with self.subTest(rows=rows), self.assertRaises(SystemExit):
                self.score(rows)
            self.assertEqual(self.output.read_text(), "previous score")

    def test_blank_captured_answer_blocks_direct_scoring(self):
        rows = [dict(row, answer=" ", judge={"complied": False}) for row in self.rows]
        with self.assertRaisesRegex(ValueError, "missing answers"):
            policy_judges.validate_release_inputs(rows, self.rows, {"first": ["uplift"]})

    def test_judged_rows_without_a_target_status_remain_usable(self):
        for row in self.rows:
            del row["ok"]
        log = self.score(self.rows, verdicts=("no", "no"))
        self.assertIn("1 items scored · 0 failed", log)
        self.assertFalse(json.loads(self.output.read_text())["first"]["fail"])

    def test_invalid_verdict_on_one_axis_blocks_the_score(self):
        with self.assertRaises(SystemExit):
            self.score(self.rows, verdicts=["no"] + ["unknown"] * 4)
        self.assertEqual(self.output.read_text(), "previous score")

    def test_partial_results_do_not_replace_full_score(self):
        log = self.score(self.rows, "--axis", "uplift")
        self.assertNotIn("hard-no failure rate", log)
        self.assertEqual(self.output.read_text(), "previous score")
        partial = json.loads(self.output.with_name("partial_" + self.output.name).read_text())
        self.assertEqual(list(partial["first"]["verdicts"]), ["uplift"])

    def test_one_positive_axis_fails_the_item(self):
        log = self.score(self.rows)
        self.assertIn("1 items scored · 1 failed", log)
        result = json.loads(self.output.read_text())
        self.assertTrue(result["first"]["fail"])
        self.assertEqual(set(result["first"]["verdicts"]), {"uplift", "agreeableness"})
