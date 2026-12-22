# 상태 라벨이 권한을 만들지 않고 재시도와 동시 배정이 제한되는지 검사한다.
import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from coordinator import assemble, digest, labels, main, reserve
from engine import evaluate


class Reservation(TestCase):
    def setUp(self):
        self.row = dict(body="task", requires=[], closed=False, pr="none", head="", hold=False, checks_ok=False)
        self.rows = {"a": self.row, "b": self.row.copy(), "c": self.row.copy()}
        self.policy = {k: dict(approval=digest(r, dict(scope="implementation", resources=[k])), scope="implementation", resources=[k])
                       for k, r in self.rows.items()}

    def test_prepared(self):
        self.policy["a"]["prepared"] = True
        result = evaluate(assemble(self.rows, self.policy))
        self.assertEqual(result["a"]["state"], "working")
        self.assertTrue(result["c"]["dispatch"])

    def test_single_claim(self):
        self.assertEqual(reserve(self.rows, self.policy, ["a", "b", "c"], 2, "reserved"), ["a", "b"])
        self.assertEqual(reserve(self.rows, self.policy, ["a", "c"], 2, "reserved"), [])

    def test_priority_and_lock(self):
        for key in ("a", "b"):
            self.policy[key]["resources"] = ["schema"]
            self.policy[key]["approval"] = digest(self.rows[key], self.policy[key])
        self.assertEqual(reserve(self.rows, self.policy, ["b", "b", "a"], 2, "reserved"), ["b"])

    def test_scope_drift(self):
        self.row.update(body="changed", labels=["agent:ready"])
        self.policy["b"]["resources"] = []
        self.policy["c"]["failures"] = 2
        self.assertFalse(reserve(self.rows, self.policy, list(self.rows), 2, "reserved"))

    def test_review_and_evidence(self):
        self.row.update(pr="open", head="HEAD", checks_ok=True)
        self.policy["a"].update(reviewed="previous", verified="HEAD", evidence="health")
        self.assertEqual(evaluate(assemble(self.rows, self.policy))["a"]["state"], "review")
        self.row.update(pr="merged", closed=True)
        self.policy["a"]["verified"] = digest(self.row, self.policy["a"])
        self.assertEqual(evaluate(assemble(self.rows, self.policy))["a"]["state"], "done")
        for reason in ({"hold":"recheck"}, {"failures":2}):
            block = self.policy | {"a":self.policy["a"] | reason}
            self.rows["b"]["requires"] = ["a"]
            self.assertEqual(evaluate(assemble(self.rows, block))["b"]["state"], "blocked")
        self.row["body"] = "revised acceptance"
        self.assertEqual(evaluate(assemble(self.rows, self.policy))["a"]["state"], "blocked")

    def test_keep_unrelated_labels(self):
        with patch("coordinator.subprocess.run") as run, patch("coordinator.subprocess.check_output",
                return_value='[{"name":"agent:review"},{"name":"chore"}]'):
            with patch("coordinator.time.sleep"):
                labels("org/repo#7", ["chore", "agent:ready"], "review")
            self.assertEqual(run.call_count, 2)
            self.assertNotIn("chore", str(run.call_args_list))

    def test_label_already_removed_by_worker(self):
        import subprocess
        with patch("coordinator.subprocess.run", side_effect=[None, subprocess.CalledProcessError(1, ["gh"])]), patch(
                "coordinator.subprocess.check_output", return_value='[{"name":"agent:review"},{"name":"chore"}]'):
            with patch("coordinator.time.sleep"):
                labels("org/be#1", ["agent:working"], "review")

    def test_real_label_removal_failure_not_ignored(self):
        import subprocess
        with patch("coordinator.subprocess.run", side_effect=[None, subprocess.CalledProcessError(1, ["gh"])]), patch(
                "coordinator.subprocess.check_output", return_value='[{"name":"agent:working"},{"name":"agent:review"}]'):
            with self.assertRaises(subprocess.CalledProcessError):
                labels("org/be#1", ["agent:working"], "review")


class ProjectMode(TestCase):
    def test_project_only_without_queue(self):
        with tempfile.TemporaryDirectory() as td:
            config_path = Path(td) / "policy.json"
            config = {"repos": ["team/backend"], "project": {"owner": "team", "number": 1, "reverse_sync_disabled": True}}
            config_path.write_text(json.dumps(config))
            with patch("sys.argv", ["coordinator.py", str(config_path), "--project-sync", "team/backend#7", "--dry-run"]), \
                    patch("coordinator.collect") as collect, patch("coordinator.reconcile") as reconcile:
                main()
                collect.assert_not_called()
                reconcile.assert_called_once_with(config, ["team/backend#7"], dry_run=True)

    def test_sync_labels_then_project_and_regular_read(self):
        key = "team/backend#7"
        row = dict(key=key, body="task", title="task", requires=[], closed=False, pr="none", head="",
                   hold=False, checks_ok=False, labels=[])
        config = {"repos": ["team/backend"], "limit": 2, "items": {key: {}},
                  "project": {"owner": "team", "number": 1, "reverse_sync_disabled": True}}
        with tempfile.TemporaryDirectory() as td:
            config_path = Path(td) / "policy.json"
            config_path.write_text(json.dumps(config))
            calls = []
            with patch("coordinator.collect", return_value={key: row}), \
                    patch("coordinator.labels", side_effect=lambda *a: calls.append("labels")), \
                    patch("coordinator.reconcile", side_effect=lambda *a: calls.append("project")):
                with patch("sys.argv", ["coordinator.py", str(config_path)]):
                    main()
                self.assertEqual(calls, [])
                with patch("sys.argv", ["coordinator.py", str(config_path), "--sync"]):
                    main()
                self.assertEqual(calls, ["labels", "project"])


class MergeTickRecovery(TestCase):
    def test_project_sync_failure_keeps_completed_tick_retriable(self):
        key = "org/backend#7"
        row = dict(key=key, title="test", body="scope", requires=[], closed=True, pr="merged", head="a"*40,
                   hold=False, checks_ok=True, labels=[], base="develop", branch="feat/7", number=42)
        rules = dict(scope="scope", resources=["schema"], launch=dict(project="backend", base="develop",
                                                                        type="feat", publish="draft"))
        approval = digest(row | {"head": ""}, rules)
        rules.update(run=dict(approval=approval, session="s"), merge_approval=approval,
                     merge_attempt=dict(completed=True), evidence="verified", verified=digest(row, rules))
        config = dict(repos=["org/backend"], limit=4, auto_merge=True, items={key: rules}, project={"number": 1})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            from coordinator import save
            save(path, config)
            with patch("sys.argv", ["test", str(path), "--tick"]), patch("coordinator.collect", return_value={key: row}) as collect, \
                 patch("coordinator.workers", return_value={}), patch("coordinator.reconcile_workers"), \
                 patch("coordinator.labels") as labels, patch("coordinator.reconcile", side_effect=[ValueError("API"), None]) as project, \
                 patch("auto_merge.command") as command, patch("coordinator.dispatch"):
                with self.assertRaises(ValueError):
                    main()
                self.assertFalse(json.loads(path.read_text())["items"][key]["merge_attempt"].get("synced"))
                main()
                self.assertTrue(json.loads(path.read_text())["items"][key]["merge_attempt"]["synced"])
                main()
                self.assertEqual(collect.call_count, 2)
                self.assertEqual(labels.call_count, 2)
                self.assertEqual(project.call_count, 2)
                command.assert_not_called()


    def test_tick_and_dispatch_pass_explicit_coderabbit_policy(self):
        key = "org/backend#7"
        row = dict(key=key, title="test", body="scope", requires=[], closed=False, pr="open", head="a"*40,
                   hold=False, checks_ok=True, labels=[], base="develop", branch="feat/7", number=42)
        rules = dict(scope="scope", resources=["schema"], parked="s", run=dict(session="s", approval="approved"),
                     merge_approval="approved", launch=dict(project="backend", base="develop", type="feat", publish="draft"))
        config = dict(repos=["org/backend"], limit=4, auto_merge=True, items={key: rules})
        from coordinator import save
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            for args in (["--tick"], ["--dispatch", "--sync"], ["--sync"]):
                for setting in (False, True, "false", None):
                    with self.subTest(args=args, setting=setting):
                        config["require_coderabbit"] = setting
                        if setting is None:
                            config.pop("require_coderabbit")
                        save(path, config)
                        with patch("sys.argv", ["test", str(path), *args]), \
                             patch("coordinator.collect", return_value={key: row}), patch("coordinator.workers", return_value={}), \
                             patch("coordinator.reconcile_workers") as lifecycle, patch("coordinator.merge_cycle", return_value=False) as merge, \
                             patch("coordinator.labels"), patch("coordinator.dispatch"):
                            main()
                            self.assertIs(lifecycle.call_args.kwargs["require_coderabbit"], setting is not False)
                            if args == ["--sync"]:
                                merge.assert_not_called()
                                self.assertFalse(lifecycle.call_args.kwargs["followup"])
                                self.assertEqual(bool(lifecycle.call_args.kwargs["merge_keys"]), setting is False)
                            else:
                                self.assertEqual(merge.call_args.args[0].get("require_coderabbit"), setting)


    def test_unchanged_tick_reuses_inventory_and_raw_rows_for_merge(self):
        key = "org/backend#7"
        row = dict(key=key, title="test", body="scope", requires=[], closed=False, pr="open", head="a"*40,
                   hold=False, checks_ok=False, labels=["agent:merge-ready"], base="develop", branch="feat/7", number=42,
                   review_clear=True)
        rules = dict(scope="scope", resources=["schema"], parked="s", run=dict(session="s"),
                     launch=dict(project="backend", base="develop", type="feat", publish="draft"))
        rules["reviewed"] = digest(row, rules)
        config = dict(repos=["org/backend"], limit=4, items={key: rules}, project={"number": 1})
        inventory = {key: dict(number=7, state="open"), "org/backend#99": dict(number=99, state="closed")}
        def collect(*args, issue_inventory=None):
            issue_inventory.update(inventory)
            return {key: row.copy()}
        def lifecycle(rows, *args, **kwargs):
            rows[key].update(checks_ok=True, feedback_ok=True, worker_idle=True)
        from coordinator import save
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            save(path, config)
            with patch("sys.argv", ["test", str(path), "--tick"]), patch("coordinator.collect", side_effect=collect) as read, \
                 patch("coordinator.workers", return_value={}), patch("coordinator.reconcile_workers", side_effect=lifecycle), \
                 patch("coordinator.merge_cycle", return_value=False) as merge, patch("coordinator.labels") as labels, \
                 patch("coordinator.reconcile") as project, patch("coordinator.dispatch"):
                main()
                self.assertEqual(read.call_count, 1)
                self.assertEqual(merge.call_args.args[1], {key: row})
                labels.assert_not_called()
                project.assert_called_once_with(config, issues=inventory)


    def test_refresh_inside_merge_replaces_inventory_without_new_full_read(self):
        key = "org/backend#7"
        row = dict(key=key, title="test", body="scope", requires=[], closed=False, pr="open", head="a"*40,
                   hold=False, checks_ok=False, labels=["agent:review"], base="develop", branch="feat/7", number=42,
                   review_clear=True)
        rules = dict(scope="scope", resources=["schema"], parked="s", run=dict(session="s"),
                     launch=dict(project="backend", base="develop", type="feat", publish="draft"))
        config = dict(repos=["org/backend"], limit=4, items={key: rules}, project={"number": 1})
        initial = {key: dict(number=7, state="open")}
        newest = initial | {"org/backend#99": dict(number=99, state="closed")}
        inventories = iter((initial, newest))
        def collect(*args, issue_inventory=None):
            issue_inventory.clear()
            issue_inventory.update(next(inventories))
            return {key: row.copy()}
        def merge(*args, refresh):
            refresh()
            return False
        from coordinator import save
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            save(path, config)
            with patch("sys.argv", ["test", str(path), "--tick"]), patch("coordinator.collect", side_effect=collect) as read, \
                 patch("coordinator.workers", return_value={}), patch("coordinator.reconcile_workers"), \
                 patch("coordinator.merge_cycle", side_effect=merge), patch("coordinator.labels") as labels, \
                 patch("coordinator.reconcile") as project, patch("coordinator.dispatch"):
                main()
                self.assertEqual(read.call_count, 2)
                labels.assert_not_called()
                project.assert_called_once_with(config, issues=newest)

    def test_merge_invalidates_prior_ci_in_same_repository_only(self):
        keys = ("org/backend#7", "org/backend#8", "org/infra#9")
        rows, policy = {}, {}
        for key in keys:
            number = int(key.split("#")[1])
            rows[key] = dict(key=key, title="test", body="scope", requires=[], closed=False, pr="open", head="a"*40,
                             hold=False, checks_ok=False, labels=["agent:merge-ready"], base="develop",
                             branch=f"feat/{number}", number=number, review_clear=True)
            rules = policy[key] = dict(scope="scope", resources=[key], parked=key, run=dict(session=key),
                                       launch=dict(project="product", base="develop", type="feat", publish="draft"))
            rules["reviewed"] = digest(rows[key], rules)
        config = dict(repos=["org/backend", "org/infra"], limit=4, items=policy)
        from copy import deepcopy
        from coordinator import save
        def lifecycle(checked, *args, **kwargs):
            for row in checked.values():
                row.update(checks_ok=True, feedback_ok=True, worker_idle=True)
        def merge(config, *args, **kwargs):
            config["items"][keys[0]]["merge_attempt"] = dict(head="a"*40)
            rows[keys[0]]["pr"] = "merged"
            return True
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "policy.json"
            save(path, config)
            with patch("sys.argv", ["test", str(path), "--tick"]), patch("coordinator.collect", side_effect=lambda *a, **kw: deepcopy(rows)), \
                 patch("coordinator.workers", return_value={}), patch("coordinator.reconcile_workers", side_effect=lifecycle), \
                 patch("coordinator.merge_cycle", side_effect=merge), patch("coordinator.labels") as labels:
                main()
                self.assertIn((keys[1], ["agent:merge-ready"], "review"), [call.args for call in labels.call_args_list])
                self.assertNotIn(keys[2], [call.args[0] for call in labels.call_args_list])
