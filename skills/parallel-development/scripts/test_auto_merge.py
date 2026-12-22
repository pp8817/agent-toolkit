# 외부 변경 없이 자동 병합 승인, 최신성 및 결과 복구를 검증한다.
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch
import subprocess

from auto_merge import cycle, target_ci
from coordinator import digest, assemble

KEY = 'org/backend#7'
HEAD, BASE, MERGE = 'a'*40, 'b'*40, 'c'*40


class AutoMergeTests(TestCase):
    def setUp(self):
        self.row = dict(key=KEY, title='test', body='scope', requires=[], closed=False,
                        pr='open', head=HEAD, hold=False, checks_ok=True, review_clear=True,
                        closing_issues=[KEY], threads_clear=True, review_decision='APPROVED', base='develop', branch='feat/7', number=42)
        self.rules = dict(resources=['schema'], scope='scope', parked='s', launch=dict(
            project='backend', base='develop', type='feat', publish='draft', followup=True))
        approval = digest(self.row | {'head': ''}, self.rules)
        self.rules.update(run=dict(approval=approval, session='s', ticket='ticket', review_ticket='ticket', review_number=42),
                          merge_approval=approval, reviewed=digest(self.row, self.rules))
        self.rows = {KEY: self.row}
        self.config = dict(auto_merge=True, repos=['org/backend'], items={KEY: self.rules}, limit=4,
                           required_ci={'org/backend': ['verify']})
        self.pr = dict(number=42, head=HEAD, base_sha=BASE, branch='feat/7', base='develop', head_repo='org/backend',
                       base_repo='org/backend', state='open', draft=False, merged=False, merge_sha=MERGE,
                       mergeable=True, merge_state='clean')
        self.final = self.pr | dict(state='closed', merged=True)
        self.result = dict(ci='passed', rabbit='limited', threads=[], changes_requested=False)
        self.save = Mock()
        self.command = self.enterContext(patch('auto_merge.command'))
        self.snapshot = self.enterContext(patch('auto_merge.snapshot', side_effect=lambda *a: self.pr.copy()))
        self.collect = self.enterContext(patch('auto_merge.collect', side_effect=lambda *a: deepcopy(self.rows)))
        self.enterContext(patch('auto_merge.workers', return_value={}))
        self.enterContext(patch('auto_merge.check_workers'))
        self.assigned = self.enterContext(patch('auto_merge.assigned', return_value=True))
        self.inspect = self.enterContext(patch('auto_merge.inspect_pr', return_value=self.result))
        self.target = self.enterContext(patch('auto_merge.target_ci', return_value='head'))
        self.queue = self.enterContext(patch("auto_merge.direct_merge_allowed", return_value=True))
        self.api = self.enterContext(patch('auto_merge.api', side_effect=lambda path: [] if "/rules/" in path else
                                           {"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": MERGE}}))

    def run_cycle(self):
        return cycle(self.config, self.rows, digest, assemble, self.save)

    def test_merge_persists_intent_and_verifies_result(self):
        def merge(*args):
            self.assertEqual(args[-2:], ('--match-head-commit', HEAD))
            self.assertEqual(self.rules['merge_attempt']['head'], HEAD)
            self.assertTrue(self.save.called)
            self.pr.update(self.final)
        self.command.side_effect = merge
        self.assertTrue(self.run_cycle())
        self.command.assert_called_once()

    def test_legacy_opt_out_and_scope_drift(self):
        self.config.pop('auto_merge')
        self.run_cycle()
        self.config['auto_merge'] = True
        self.rules.pop('merge_approval')
        self.run_cycle()
        self.rules['merge_approval'] = self.rules['run']['approval']
        self.row['body'] = 'changed'
        self.run_cycle()
        self.command.assert_not_called()

    def test_draft_ready_then_wait_for_rabbit(self):
        self.row.update(pr='draft', review_clear=False, review_decision='REVIEW_REQUIRED')
        self.pr['draft'] = True
        self.result['rabbit'] = 'pending'
        self.assertTrue(self.run_cycle())
        self.command.assert_called_once_with('pr', 'ready', '42', '--repo', 'org/backend')
        self.run_cycle()
        self.assertEqual(self.command.call_count, 1)
        self.row.update(pr='open', review_clear=True, review_decision='APPROVED')
        self.pr['draft'] = False
        self.run_cycle()
        self.assertEqual(self.command.call_count, 1)

    def draft_opt_out(self):
        self.config["require_coderabbit"] = False
        self.row.update(pr="draft", review_clear=False, review_decision="REVIEW_REQUIRED")
        self.pr["draft"] = True
        self.result["rabbit"] = "pending"

    def remote_ready(self):
        self.row.update(pr="open", review_clear=True, review_decision="APPROVED")
        self.pr.update(draft=False, merge_state="unstable")

    def test_opt_out_ready_and_merge_in_same_cycle(self):
        self.draft_opt_out()
        def action(*args):
            if args[:2] == ("pr", "ready"):
                self.assertEqual(self.rules["ready_attempt"], {"number": 42, "head": HEAD})
                self.remote_ready()
            else:
                self.assertEqual(self.rules["merge_attempt"]["head"], HEAD)
                self.pr.update(self.final)
        self.command.side_effect = action
        self.assertTrue(self.run_cycle())
        self.assertEqual([call.args[:2] for call in self.command.call_args_list], [("pr", "ready"), ("pr", "merge")])
        self.assertEqual(self.collect.call_count, 3)  # ready 직전, 직후, merge 직전
        self.assertEqual(self.target.call_count, 4)  # 각 변경 전 CI 재검증

    def test_opt_out_revalidates_after_ready_and_defers_on_change(self):
        for case in ("head", "base_ci", "review", "ci", "protection", "not_visible", "scope"):
            with self.subTest(case=case):
                self.setUp_draft_case()
                def ready(*args):
                    if args[:2] != ("pr", "ready"):
                        self.fail("검증되지 않은 병합")
                    self.remote_ready()
                    if case == "head":
                        self.row["head"] = self.pr["head"] = "d"*40
                    elif case == "base_ci":
                        self.pr["base_sha"] = "d"*40
                        self.target.return_value = "pending"
                    elif case == "review":
                        self.row.update(review_clear=False, review_decision="REVIEW_REQUIRED")
                    elif case == "ci":
                        self.result["ci"] = "failed"
                    elif case == "protection":
                        self.pr["merge_state"] = "blocked"
                    elif case == "not_visible":
                        self.row["pr"] = "draft"
                    else:
                        self.row["body"] = "changed"
                self.command.side_effect = ready
                self.assertTrue(self.run_cycle())
                self.command.assert_called_once_with("pr", "ready", "42", "--repo", "org/backend")
                self.assertNotIn("merge_attempt", self.rules)

    def setUp_draft_case(self):
        self.row.update(head=HEAD, body="scope")
        self.pr.update(head=HEAD, base_sha=BASE, state="open", merged=False, merge_state="clean")
        self.result["ci"] = "passed"
        self.target.return_value = "head"
        self.rules.pop("ready_attempt", None)
        self.command.reset_mock()
        self.draft_opt_out()

    def test_opt_out_can_merge_new_base_after_ready_if_fresh_target_passes(self):
        self.draft_opt_out()
        updated_base = "d"*40
        def action(*args):
            if args[:2] == ("pr", "ready"):
                self.remote_ready()
                self.pr["base_sha"] = updated_base
                self.target.return_value = "passed"
                self.api.side_effect = lambda path: [] if "/rules/" in path else {"parents": [{"sha": updated_base}, {"sha": HEAD}], "tree": {"sha": MERGE}}
            else:
                self.pr.update(state="closed", merged=True)
        self.command.side_effect = action
        self.assertTrue(self.run_cycle())
        self.assertEqual(self.command.call_count, 2)
        self.assertEqual(self.rules["merge_attempt"]["base_sha"], updated_base)
        self.assertEqual(self.rules["merge_attempt"]["ci_sha"], MERGE)

    def test_ready_response_lost_then_remote_open_does_not_repeat_ready(self):
        self.draft_opt_out()
        def lost(*args):
            self.remote_ready()
            raise subprocess.CalledProcessError(1, "gh")
        self.command.side_effect = lost
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_cycle()
        self.assertIn("ready_attempt", self.rules)
        self.command.side_effect = lambda *a: self.pr.update(self.final)
        self.assertTrue(self.run_cycle())
        self.assertEqual([call.args[:2] for call in self.command.call_args_list], [("pr", "ready"), ("pr", "merge")])

    def test_no_full_candidate_reload_until_mutation_is_possible(self):
        self.result["ci"] = "pending"
        self.run_cycle()
        self.collect.assert_not_called()
        self.result["ci"] = "passed"
        self.command.side_effect = lambda *a: self.pr.update(self.final)
        self.run_cycle()
        self.collect.assert_called_once()

    def test_latest_test_merge_only_ci(self):
        self.result.update(ci='pending', ci_pending=False)
        self.target.return_value = 'passed'
        self.command.side_effect = lambda *a: self.pr.update(self.final)
        self.assertTrue(self.run_cycle())
        self.command.assert_called_once()

    def test_no_merge_on_blockers(self):
        for key, value in [('ci', 'failed'), ('ci', 'pending'), ('rabbit', 'pending'), ('threads', ['x']), ('changes_requested', True)]:
            old = self.result[key]
            self.result[key] = value
            self.run_cycle()
            self.result[key] = old
        for key, value in [('review_clear', False), ('threads_clear', False), ('hold', True), ('closed', True), ('requires', ['org/backend#99'])]:
            old = self.row[key]
            self.row[key] = value
            self.run_cycle()
            self.row[key] = old
        self.assigned.return_value = False
        self.run_cycle()
        self.assigned.return_value = True
        self.target.return_value = "pending"
        self.run_cycle()
        self.command.assert_not_called()

    def test_rabbit_required_by_default_and_explicit_opt_in(self):
        for setting in (None, True, "false", 0):
            for rabbit in ("pending", "skipped", "failed"):
                with self.subTest(setting=setting, rabbit=rabbit):
                    if setting is None:
                        self.config.pop("require_coderabbit", None)
                    else:
                        self.config["require_coderabbit"] = setting
                    self.result["rabbit"] = rabbit
                    self.pr["merge_state"] = "unstable"
                    self.run_cycle()
        self.command.assert_not_called()

    def test_opt_out_clean_and_unstable_normal_merge(self):
        self.config["require_coderabbit"] = False
        for state in ("clean", "unstable"):
            for rabbit in ("pending", "skipped", "failed"):
                with self.subTest(state=state, rabbit=rabbit):
                    self.rules.pop("merge_attempt", None)
                    self.pr.update(state="open", merged=False, merge_state=state)
                    self.result["rabbit"] = rabbit
                    self.command.reset_mock()
                    self.command.side_effect = lambda *a: self.pr.update(self.final)
                    self.assertTrue(self.run_cycle())
                    self.command.assert_called_once_with("pr", "merge", "42", "--repo", "org/backend",
                                                         "--merge", "--match-head-commit", HEAD)
                    self.assertIs(self.rules["merge_attempt"]["require_coderabbit"], False)
                    self.assertEqual(self.rules["merge_attempt"]["rabbit"], rabbit)

    def test_opt_out_keeps_ci_review_and_branch_protection(self):
        self.config["require_coderabbit"] = False
        self.result["rabbit"] = "failed"
        self.pr["merge_state"] = "unstable"
        for field, value in (("ci", "failed"), ("ci", "pending"), ("ci_pending", True),
                             ("threads", ["unresolved"]), ("changes_requested", True)):
            with self.subTest(field=field, value=value):
                original = self.result.copy()
                self.result[field] = value
                self.run_cycle()
                self.result.clear()
                self.result.update(original)
        # 시험 병합만 성공해도 현재 HEAD에 진행 중인 검사가 있으면 대기한다.
        self.target.return_value = "passed"
        self.result.update(ci="pending", ci_pending=True)
        self.run_cycle()
        self.result.update(ci="passed", ci_pending=False)
        self.target.return_value = "head"
        for state in ("blocked", "behind", "dirty", "unknown", "has_hooks", "draft"):
            self.pr["merge_state"] = state
            self.run_cycle()
        self.pr["merge_state"] = "unstable"
        self.row.update(review_clear=False, review_decision="REVIEW_REQUIRED")
        self.run_cycle()
        self.row.update(review_clear=True, review_decision="APPROVED", threads_clear=False)
        self.run_cycle()
        self.command.assert_not_called()

    def test_opt_out_rechecks_other_checks_and_reviews_while_rollup_unchanged(self):
        self.config["require_coderabbit"] = False
        self.result["rabbit"] = "failed"
        self.pr["merge_state"] = "unstable"
        self.row["checks_ok"] = False
        for change in (dict(ci="failed"), dict(ci="pending", ci_pending=True),
                       dict(threads=["new-thread"]), dict(changes_requested=True)):
            with self.subTest(change=change):
                self.inspect.side_effect = [self.result, self.result | change]
                self.run_cycle()
                self.command.assert_not_called()
        self.inspect.side_effect = None
        self.target.side_effect = ["head", "failed"]
        self.run_cycle()
        self.command.assert_not_called()

    def test_opt_out_does_not_retry_rejected_protected_merge(self):
        self.config["require_coderabbit"] = False
        self.result["rabbit"] = "failed"
        self.pr["merge_state"] = "unstable"
        self.command.side_effect = subprocess.CalledProcessError(1, "gh")
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_cycle()
        self.run_cycle()
        self.command.assert_called_once_with("pr", "merge", "42", "--repo", "org/backend",
                                             "--merge", "--match-head-commit", HEAD)

    def test_unapproved_closing_issue(self):
        self.row['closing_issues'].append('org/backend#99')
        self.run_cycle()
        self.command.assert_not_called()

    def test_resource_overlap(self):
        other = 'org/backend#8'
        self.rows[other] = self.row | dict(key=other, number=43)
        self.config['items'][other] = dict(resources=['schema'])
        self.run_cycle()
        self.command.assert_not_called()

    def test_stale_head_or_base(self):
        for field, value in [('head', 'd'*40), ('base_sha', 'd'*40)]:
            self.snapshot.side_effect = [self.pr.copy(), self.pr | {field: value}]
            self.run_cycle()
        self.command.assert_not_called()

    def test_failed_or_lost_merge_response_is_not_repeated(self):
        self.command.side_effect = subprocess.CalledProcessError(1, 'gh')
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_cycle()
        self.run_cycle()
        self.command.assert_called_once()

    def test_api_failure_is_fail_closed(self):
        self.inspect.side_effect = ValueError('API')
        with self.assertRaises(ValueError):
            self.run_cycle()
        self.command.assert_not_called()

    def test_finish_after_close_and_archive(self):
        self.rules['merge_attempt'] = dict(number=42, head=HEAD, base='develop', base_sha=BASE,
                                           branch='feat/7', session='s', ci=['verify'], review_ticket='ticket', tree=MERGE, ci_sha=HEAD)
        self.row['pr'] = 'merged'
        self.pr.update(self.final)
        self.assertTrue(self.run_cycle())
        self.command.assert_called_once_with('issue', 'close', '7', '--repo', 'org/backend')
        self.row['closed'] = True
        self.run_cycle()
        self.assertNotIn('evidence', self.rules)
        self.rules.pop('parked')
        with patch('auto_merge.archived', return_value=True):
            self.run_cycle()
        self.assertEqual(self.rules['verified'], digest(self.row, self.rules))
        self.assertTrue(self.rules['merge_attempt']['completed'])

    def test_actual_merge_tree_mismatch_blocks_completion(self):
        self.rules['merge_attempt'] = dict(number=42, head=HEAD, base='develop', base_sha=BASE,
                                           branch='feat/7', session='s', ci=['verify'], review_ticket='ticket',
                                           tree='d'*40, ci_sha=HEAD)
        self.row['pr'] = 'merged'
        self.pr.update(self.final)
        self.run_cycle()
        self.assertIn('hold', self.rules)
        self.assertNotIn('evidence', self.rules)
        self.command.assert_not_called()

    def test_same_repo_second_merge_deferred(self):
        other = 'org/backend#8'
        row = self.row | dict(key=other, branch='feat/8', number=43, closing_issues=[other])
        rules = deepcopy(self.rules)
        rules.update(parked='t', resources=['other'])
        approval = digest(row | {'head': ''}, rules)
        rules.update(merge_approval=approval, reviewed=digest(row, rules))
        rules['run'].update(approval=approval, session='t', review_number=43)
        self.rows[other] = row
        self.config['items'][other] = rules
        self.command.side_effect = lambda *a: self.pr.update(self.final)
        self.run_cycle()
        self.command.assert_called_once()
        self.assertNotIn('merge_attempt', rules)

    def test_merge_queue_blocked(self):
        self.queue.return_value = False
        self.run_cycle()
        self.command.assert_not_called()


class TargetTests(TestCase):
    def test_base_ancestor_or_fresh_test_merge(self):
        pr = dict(base_sha=BASE, head=HEAD, merge_sha=MERGE, number=42)
        with patch('auto_merge.api', side_effect=[{'merge_base_commit': {'sha': BASE}},
                                                  {'parents': [{'sha': BASE}, {'sha': HEAD}]}]), \
             patch('auto_merge.inspect_pr', return_value={'ci': 'pending', 'ci_observed': False}) as checks:
            self.assertEqual(target_ci('org/backend', pr, ['verify']), 'head')
        with patch('auto_merge.api', side_effect=[{'merge_base_commit': {'sha': BASE}},
                                                  {'parents': [{'sha': BASE}, {'sha': HEAD}]}]), \
             patch('auto_merge.inspect_pr', return_value={'ci': 'failed'}):
            self.assertEqual(target_ci('org/backend', pr, ['verify']), 'failed')
        older = {'merge_base_commit': {'sha': 'd'*40}}
        with patch('auto_merge.api', side_effect=[older, {'parents': [{'sha': BASE}, {'sha': HEAD}]}]), \
             patch('auto_merge.inspect_pr', return_value={'ci': 'passed'}) as checks:
            self.assertEqual(target_ci('org/backend', pr, ['verify']), 'passed')
            checks.assert_called_once_with('org/backend', 42, MERGE, ['verify'], thread_head=HEAD, details=True)
        with patch('auto_merge.api', side_effect=[older, {'parents': [{'sha': 'd'*40}, {'sha': HEAD}]}]):
            self.assertEqual(target_ci('org/backend', pr, ['verify']), 'pending')
