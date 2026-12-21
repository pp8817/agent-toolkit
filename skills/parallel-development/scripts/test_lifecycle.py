# 현재 PR의 독립 리뷰 증빙, 작업 슬롯과 제한 예외를 검증한다.
from unittest import TestCase
from unittest.mock import patch, Mock

from coordinator import assemble, digest
from engine import evaluate
from lifecycle import reconcile_workers, receipt

KEY = "org/backend#7"
HEAD = "a" * 40


class LifecycleTests(TestCase):
    def setUp(self):
        self.row = dict(key=KEY, title="test", body="scope", requires=[], closed=False,
                        pr="open", head=HEAD, hold=False, checks_ok=False, review_clear=True,
                        base="develop", branch="feat/7", number=42)
        self.rules = dict(resources=["schema"], scope="scope", claim="s",
                          launch=dict(project="backend", base="develop", type="feat",
                                      publish="draft", followup=True))
        self.rules["run"] = dict(approval=digest(self.row | {"head": ""}, self.rules),
                                  session="s", ticket="ticket")
        self.policy = {KEY: self.rules}
        self.rows = {KEY: self.row}
        self.active = {"s": dict(projectId="backend", issueId="7", branch="feat/7",
                                 harness="codex", activity="idle")}
        self.result = dict(ci="passed", rabbit="limited", threads=[], changes_requested=False)
        self.save = Mock()
        self.enterContext(patch("lifecycle.receipt", return_value=True))
        self.enterContext(patch("lifecycle.inspect_pr", return_value=self.result))

    def run_cycle(self):
        reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save)

    def test_native_automation_occupies_slot(self):
        with patch("lifecycle.can_park", return_value=False):
            self.run_cycle()
        self.assertEqual(self.rules["claim"], "s")
        self.assertEqual(evaluate(assemble(self.rows, self.policy))[KEY]["state"], "merge-ready")
        self.assertTrue(assemble(self.rows, self.policy)[KEY]["occupied"])

    def test_park_only_after_review_and_keep_resource(self):
        with patch("lifecycle.can_park", return_value=True):
            self.run_cycle()
        self.assertEqual(self.rules["parked"], "s")
        self.assertNotIn("claim", self.rules)
        self.assertFalse(assemble(self.rows, self.policy)[KEY]["occupied"])
        self.assertEqual(assemble(self.rows, self.policy)[KEY]["conflicts"], ["schema"])

    def test_limit_does_not_waive_ci_or_threads(self):
        self.result.update(ci="failed", threads=["thread"])
        with patch("lifecycle.can_park", return_value=False):
            self.run_cycle()
        self.assertFalse(self.row["checks_ok"])
        self.assertFalse(self.row["review_clear"])
        self.assertEqual(evaluate(assemble(self.rows, self.policy))[KEY]["state"], "review")

    def test_scope_drift_holds(self):
        self.row["body"] = "changed"
        self.run_cycle()
        self.assertIn("hold", self.rules)
        self.assertEqual(self.rules["claim"], "s")

    def test_receipt_current_pr_and_head(self):
        with patch("lifecycle.ao", return_value={"turns": [{"agentResponse": "done\nREVIEWED ticket 42 "+HEAD+" reviewer-1"}]}):
            self.assertTrue(receipt("s", "ticket", 42, HEAD))
            self.assertFalse(receipt("s", "ticket", 43, HEAD))
            self.assertFalse(receipt("s", "ticket", 42, "b"*40))

    def test_parked_followup_reserved_before_send(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.result["ci"] = "failed"
        with patch("lifecycle.can_park", return_value=True), patch("lifecycle.ao") as send:
            self.run_cycle()
        self.assertEqual(self.rules["claim"], "s")
        self.assertNotIn("pending", self.rules)
        self.assertEqual(self.rules["run"]["attempts"], 1)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[:3], ("send", "--session", "s"))

    def test_external_head_requires_fresh_receipt(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.result["ci"] = "failed"
        with patch("lifecycle.can_park", return_value=True), patch("lifecycle.receipt", return_value=False), patch("lifecycle.ao") as send:
            self.run_cycle()
        self.assertIn("hold", self.rules)
        send.assert_not_called()

    def test_invalid_limit_and_reactivated_session(self):
        with self.assertRaises(ValueError):
            reconcile_workers(self.rows, self.policy, self.active, digest, 5, self.save)
        self.rules["parked"] = self.rules.pop("claim")
        self.rules["hold"] = "manual"
        with patch("lifecycle.can_park", return_value=False), self.assertRaises(ValueError):
            self.run_cycle()
