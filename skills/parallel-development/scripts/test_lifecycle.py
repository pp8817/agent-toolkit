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
                                  session="s", ticket="ticket", board_pause=True)
        self.policy = {KEY: self.rules}
        self.rows = {KEY: self.row}
        self.active = {"s": dict(projectId="backend", issueId="7", branch="feat/7",
                                 harness="codex", activity="idle")}
        self.result = dict(ci="passed", rabbit="limited", threads=[], changes_requested=False)
        self.save = Mock()
        self.enterContext(patch("lifecycle.receipt", return_value=True))
        self.enterContext(patch("lifecycle.inspect_pr", return_value=self.result))
        self.pr_state = dict(state="open", mergeable=True, merge_state="unstable")
        self.enterContext(patch("lifecycle.snapshot", return_value=self.pr_state))
        self.enterContext(patch("lifecycle.identity", return_value=True))

    def run_cycle(self, **kwargs):
        reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, **kwargs)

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
        self.assertEqual(send.call_args.args[:4], ("send", "--steer", "--session", "s"))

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

    def test_open_pr_missing_session_keeps_reservation(self):
        self.active.clear()
        self.run_cycle()
        self.assertEqual(self.rules["claim"], "s")
        self.assertIn("hold", self.rules)
        self.assertTrue(assemble(self.rows, self.policy)[KEY]["occupied"])

    def test_merged_releases_only_verified_archive(self):
        self.row["pr"] = "merged"
        self.active.clear()
        with patch("lifecycle.archived", return_value=False):
            self.run_cycle()
        self.assertEqual(self.rules["claim"], "s")
        with patch("lifecycle.archived", return_value=True) as archive:
            self.run_cycle()
        archive.assert_called_once_with(KEY, self.rules, "s", 42)
        self.assertNotIn("claim", self.rules)

    def test_merged_live_session_remains_registered(self):
        self.row["pr"] = "merged"
        with patch("lifecycle.archived") as archive:
            self.run_cycle()
        archive.assert_not_called()
        self.assertEqual(self.rules["claim"], "s")

    def test_watcher_parks_native_worker_without_archiving(self):
        with patch("lifecycle.can_park", return_value=False), patch("lifecycle.pause_worker", return_value=True) as pause:
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, pause=True)
        pause.assert_called_once_with("s", HEAD)
        self.assertEqual(self.rules["parked"], "s")
        self.assertNotIn("claim", self.rules)

    def test_watcher_preserves_native_worker_during_feedback(self):
        self.result["ci"] = "failed"
        with patch("lifecycle.can_park", return_value=False), patch("lifecycle.pause_worker") as pause:
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, pause=True)
        pause.assert_not_called()
        self.assertEqual(self.rules["claim"], "s")

    def test_exited_worker_reserved_before_resume(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.active["s"]["activity"] = "exited"
        self.result["ci"] = "failed"

        def resume(sid):
            self.assertEqual(sid, "s")
            self.assertEqual(self.rules["claim"], "s")
            self.assertTrue(self.rules["pending"])
            return "idle"

        with patch("lifecycle.can_park", return_value=True), patch("lifecycle.resume_worker", side_effect=resume), patch("lifecycle.ao") as send:
            self.run_cycle()
            send.assert_not_called()
            self.assertEqual(self.rules["claim"], "s")
            self.assertTrue(self.rules["run"]["resume_needs_check"])
            self.active["s"]["activity"] = "idle"
            self.run_cycle()
            send.assert_called_once()
        self.assertNotIn("parked", self.rules)
        self.assertNotIn("pending", self.rules)

    def test_existing_runs_are_not_runtime_paused(self):
        self.rules["run"].pop("board_pause")
        with patch("lifecycle.can_park", return_value=False), patch("lifecycle.pause_worker") as pause:
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, pause=True)
        pause.assert_not_called()
        self.assertEqual(self.rules["claim"], "s")

    def test_attention_for_idle_before_pr_reports_once(self):
        self.row.update(pr="none", head="")
        from lifecycle import check_attention, ATTENTION_HOLD
        with patch("lifecycle.ao", return_value={"turns": [{"at": "2026-01-01", "agentResponse": "blocked"}]}), patch("builtins.print") as report:
            check_attention(KEY, self.rules, self.active["s"], self.row)
            check_attention(KEY, self.rules, self.active["s"], self.row)
            report.assert_called_once()
        self.assertEqual(self.rules["hold"], ATTENTION_HOLD)
        self.assertEqual(self.rules["run"]["attention"]["session"], "s")
        self.active["s"]["activity"] = "active"
        check_attention(KEY, self.rules, self.active["s"], self.row)
        self.assertNotIn("attention", self.rules["run"])
        self.assertNotIn("hold", self.rules)

    def test_pr_already_exists_does_not_create_attention(self):
        from lifecycle import check_attention
        with patch("lifecycle.ao") as cli:
            check_attention(KEY, self.rules, self.active["s"], self.row)
        cli.assert_not_called()
        self.assertNotIn("attention", self.rules["run"])

    def test_codex_canonical_reviewer_id_receipt(self):
        with patch("lifecycle.ao", return_value={"turns": [{"agentResponse": "REVIEWED ticket 42 "+HEAD+" /root/issue30_doc_review"}]}):
            self.assertTrue(receipt("s", "ticket", 42, HEAD))
            self.assertFalse(receipt("s", "ticket", 43, HEAD))

    def test_native_supervision_does_not_send_followup_or_pause(self):
        self.result["ci"] = "failed"
        self.rules["parked"] = self.rules.pop("claim")
        with patch("lifecycle.can_park", return_value=True), patch("lifecycle.pause_worker") as pause, patch("lifecycle.ao") as send:
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, native=True)
        self.assertEqual(self.rules["claim"], "s")
        self.assertNotIn("parked", self.rules)
        pause.assert_not_called()
        send.assert_not_called()

    def test_native_supervision_reclaims_reactivated_slot(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.active["s"]["activity"] = "active"
        with patch("lifecycle.can_park", return_value=False):
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, native=True)
        self.assertEqual(self.rules["claim"], "s")
        self.assertNotIn("parked", self.rules)

    def test_native_supervision_keeps_unseen_legacy_reservation(self):
        self.rules["parked"] = self.rules.pop("claim")
        reconcile_workers(self.rows, self.policy, {}, digest, 4, self.save, native=True)
        self.assertEqual(self.rules["claim"], "s")
        self.assertNotIn("parked", self.rules)

    def test_native_board_slot_released_without_exiting_agent(self):
        with patch("lifecycle.can_park", return_value=False), patch("lifecycle.park_native_worker", return_value=True) as park, patch("lifecycle.pause_worker") as exit_agent:
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, native=True, pause=True)
        park.assert_called_once_with("s", KEY, self.rules, HEAD, 42)
        exit_agent.assert_not_called()
        self.assertEqual(self.rules["parked"], "s")
        self.assertFalse(assemble(self.rows, self.policy)[KEY]["occupied"])
        self.assertEqual(assemble(self.rows, self.policy)[KEY]["conflicts"], ["schema"])

    def test_native_parked_feedback_reserves_slot_before_send(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.result["ci"] = "failed"
        def send(*args):
            self.assertEqual(self.rules["claim"], "s")
            self.assertTrue(self.rules["pending"])
        with patch("lifecycle.can_park", return_value=True), patch("lifecycle.ao", side_effect=send) as cli:
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, native=True, pause=True)
        cli.assert_called_once()
        self.assertNotIn("parked", self.rules)

    def test_native_parked_feedback_waits_for_available_slot(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.result["ci"] = "failed"
        with patch("lifecycle.can_park", return_value=True), patch("lifecycle.ao") as send:
            reconcile_workers(self.rows, self.policy, self.active, digest, 0, self.save, native=True, pause=True)
        send.assert_not_called()
        self.assertEqual(self.rules["parked"], "s")

    def test_native_board_external_activity_restores_reservation(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.active["s"]["activity"] = "active"
        reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, native=True, pause=True)
        self.assertEqual(self.rules["claim"], "s")
        self.assertNotIn("parked", self.rules)

    def test_partial_native_parking_completes_even_if_feedback_arrived(self):
        with patch("lifecycle.can_park", return_value=False), patch("lifecycle.park_native_worker", side_effect=[False, True]) as park:
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, native=True, pause=True)
            self.assertTrue(self.rules["run"]["parking"])
            self.assertEqual(self.rules["claim"], "s")
            self.result["ci"] = "failed"
            reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save, native=True, pause=True)
        self.assertEqual(park.call_count, 2)
        self.assertEqual(self.rules["parked"], "s")
        self.assertNotIn("parking", self.rules["run"])


    def test_conflict_and_integration_failure_use_existing_reservation(self):
        for conflict in (True, False):
            with self.subTest(conflict=conflict):
                self.rules.pop('pending', None)
                self.rules.pop('hold', None)
                self.rules.pop('claim', None)
                self.rules['parked'] = 's'
                self.rules['run'].pop('last_feedback', None)
                self.rules['run']['attempts'] = 0
                pr = dict(state='open', mergeable=not conflict, merge_state='dirty' if conflict else 'clean', base_sha='b'*40)
                with patch('lifecycle.can_park', return_value=True), patch('lifecycle.snapshot', return_value=pr), \
                     patch('lifecycle.identity', return_value=True), patch('lifecycle.target_ci', return_value='failed'), \
                     patch('lifecycle.ao') as send:
                    reconcile_workers(self.rows, self.policy, self.active, digest, 4, self.save,
                                      merge_keys={KEY}, required_ci={'org/backend': ['verify']})
                    send.assert_called_once()
                    self.assertIn('시험 병합 CI 실패', send.call_args.args[-1])
                    self.assertEqual(self.rules['claim'], 's')

    def test_legacy_fingerprint_still_prevents_duplicate_feedback(self):
        import json
        self.rules['parked'] = self.rules.pop('claim')
        self.result['ci'] = 'failed'
        self.rules['run']['last_feedback'] = json.dumps([HEAD, 'failed', [], False, False], sort_keys=True)
        with patch('lifecycle.can_park', return_value=True), patch('lifecycle.ao') as send:
            self.run_cycle()
            send.assert_not_called()
        self.assertIn('hold', self.rules)


    def test_rabbit_opt_out_changes_readiness_and_rollback(self):
        for rabbit in ("pending", "skipped", "failed"):
            with self.subTest(rabbit=rabbit), patch("lifecycle.can_park", return_value=False):
                self.result["rabbit"] = rabbit
                self.row["checks_ok"] = False  # GitHub rollup includes the bot.
                self.run_cycle(require_coderabbit=False)
                self.assertEqual(evaluate(assemble(self.rows, self.policy))[KEY]["state"], "merge-ready")
                self.row["checks_ok"] = False  # next GitHub collection
                self.run_cycle(require_coderabbit=True)
                self.assertEqual(evaluate(assemble(self.rows, self.policy))[KEY]["state"], "review")

    def test_rabbit_opt_out_keeps_other_ci_and_actual_review(self):
        self.result["rabbit"] = "failed"
        for result, expected in ((dict(ci="failed"), "review"), (dict(ci="pending"), "review"),
                                 (dict(threads=["unresolved"]), "review"), (dict(changes_requested=True), "review")):
            with self.subTest(result=result), patch("lifecycle.can_park", return_value=False):
                self.result.update(ci="passed", threads=[], changes_requested=False)
                self.result.update(result)
                self.row.update(checks_ok=True, review_clear=True)
                self.run_cycle(require_coderabbit=False)
                self.assertEqual(evaluate(assemble(self.rows, self.policy))[KEY]["state"], expected)

    def test_opt_out_only_actual_feedback_reactivates_parked(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.result["rabbit"] = "failed"
        with patch("lifecycle.can_park", return_value=True), patch("lifecycle.ao") as send:
            self.run_cycle(require_coderabbit=False)
            send.assert_not_called()
            self.assertEqual(self.rules["parked"], "s")
            self.result["threads"] = ["real-thread"]
            self.run_cycle(require_coderabbit=False)
            send.assert_called_once()
            self.assertEqual(self.rules["claim"], "s")


    def test_opt_out_checks_current_integrated_ci_in_lifecycle(self):
        self.rules["parked"] = self.rules.pop("claim")
        self.result.update(rabbit="failed", ci="pending", ci_pending=False)
        self.row["checks_ok"] = False
        pr = dict(state="open", mergeable=True, merge_state="unstable", base_sha="b"*40)
        with patch("lifecycle.can_park", return_value=True), patch("lifecycle.snapshot", return_value=pr), \
             patch("lifecycle.identity", return_value=True), patch("lifecycle.target_ci", return_value="passed") as ci:
            self.run_cycle(require_coderabbit=False, merge_keys={KEY}, required_ci={"org/backend": ["verify"]})
            self.assertEqual(evaluate(assemble(self.rows, self.policy))[KEY]["state"], "merge-ready")
            self.row["checks_ok"] = True
            ci.return_value = "pending"
            self.run_cycle(require_coderabbit=False, merge_keys={KEY}, required_ci={"org/backend": ["verify"]})
            self.assertEqual(evaluate(assemble(self.rows, self.policy))[KEY]["state"], "review")


    def test_opt_out_does_not_mark_github_blocked_merge_ready(self):
        self.result["rabbit"] = "pending"
        self.pr_state["merge_state"] = "blocked"
        with patch("lifecycle.can_park", return_value=False):
            self.run_cycle(require_coderabbit=False)
        self.assertEqual(evaluate(assemble(self.rows, self.policy))[KEY]["state"], "review")
