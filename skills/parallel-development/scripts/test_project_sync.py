# Project 등록, 상태 매핑, 범위 검증과 미변경 항목 보존을 검사한다.
from unittest import TestCase
from unittest.mock import patch

from project_sync import desired, read_issues, read_project, reconcile, settings

CONFIG = {"repos": ["team/backend", "team/infra"], "project": {"owner": "team", "number": 1, "reverse_sync_disabled": True}}
OPTIONS = dict(Todo="todo", **{"In Progress": "working", "In Review": "review"}, Blocked="blocked", Done="done")
META = ("project", "status", OPTIONS)


def issue(*labels, state="open", number=7, repo="team/backend"):
    return dict(number=number, node_id=f"{repo}-{number}", state=state,
                repository_url=f"https://api.github.com/repos/{repo}", labels=[{"name": x} for x in labels])


def item(row, value, archived=False):
    return dict(id="item-"+row["node_id"], content={"id": row["node_id"]}, isArchived=archived,
                fieldValueByName={"name": value} if value else None)


def snapshot(rows):
    return META, {i["content"]["id"]: i for i in rows}


class Status(TestCase):
    def test_labels_and_closed(self):
        for label, want in [("backlog", "Todo"), ("ready", "Todo"), ("working", "In Progress"),
                            ("review", "In Review"), ("merge-ready", "In Review"), ("blocked", "Blocked")]:
            self.assertEqual(desired(issue("agent:"+label), "Todo"), want)
        self.assertEqual(desired(issue("agent:blocked", state="closed"), "Blocked"), "Done")
        self.assertEqual(desired(issue("agent:review", "agent:merge-ready"), "Todo"), "In Review")

    def test_unlabelled_and_conflicts(self):
        self.assertEqual(desired(issue(), "In Progress"), "In Progress")
        self.assertEqual(desired(issue(), "Custom"), "Custom")
        self.assertEqual(desired(issue(), "Done"), "Todo")
        self.assertEqual(desired(issue("unrelated"), None), "Todo")
        with self.assertRaises(ValueError):
            desired(issue("agent:done"), "Todo")
        with self.assertRaises(ValueError):
            desired(issue("agent:working", "agent:blocked"), "Todo")


class Scope(TestCase):
    def test_scope_and_pr(self):
        with self.assertRaises(ValueError):
            settings(dict(CONFIG, repos=["other/backend"]))
        with patch("project_sync._api") as api:
            with self.assertRaises(ValueError):
                read_issues(CONFIG["repos"], ["other/backend#7"])
            api.assert_not_called()
        with patch("project_sync._api", return_value=dict(issue(), pull_request={})):
            with self.assertRaises(ValueError):
                read_issues(CONFIG["repos"], ["team/backend#7"])

    def test_all_issues(self):
        target = issue()
        with patch("project_sync._pages", side_effect=[[target, dict(issue(number=8), pull_request={})],
                                                       [issue(repo="team/infra")]]):
            rows = read_issues(CONFIG["repos"])
        self.assertEqual(set(rows), {"team/backend#7", "team/infra#7"})

    def test_project_pagination_and_link(self):
        def page(rows, more, total=2, links=CONFIG["repos"], auto_close=False):
            return {"organization": {"projectV2": {
                "id": META[0], "closed": False,
                "repositories": {"pageInfo": {"hasNextPage": False}, "nodes": [{"nameWithOwner": x} for x in links]},
                "workflows": {"pageInfo": {"hasNextPage": False}, "nodes": [{"name": "Auto-close issue", "enabled": auto_close}]},
                "fields": {"pageInfo": {"hasNextPage": False}, "nodes": [
                    {"id": META[1], "name": "Status", "isIssueField": False,
                     "options": [{"name": k, "id": v} for k, v in OPTIONS.items()]}]},
                "items": {"totalCount": total, "nodes": rows,
                          "pageInfo": {"hasNextPage": more, "endCursor": "next" if more else None}}
            }}}
        first, second = item(issue(), "Todo"), item(issue(number=8), "Done", archived=True)
        with patch("project_sync.graphql", side_effect=[page([first], True), page([second], False)]) as api:
            meta, rows = read_project(CONFIG["project"], CONFIG["repos"])
            self.assertEqual(meta, META)
            self.assertIn(second["content"]["id"], rows)
            self.assertEqual(api.call_args.kwargs["after"], "next")
        with patch("project_sync.graphql", return_value=page([], False, 0, ["team/backend"])):
            with self.assertRaises(ValueError):
                read_project(CONFIG["project"], CONFIG["repos"])
        with patch("project_sync.graphql", return_value=page([], False, 0, auto_close=True)):
            with self.assertRaisesRegex(ValueError, "자동 종료"):
                read_project(CONFIG["project"], CONFIG["repos"])


class Reconcile(TestCase):
    def test_dry_run_no_mutation(self):
        row = issue("agent:working")
        with patch("project_sync.read_issues", return_value={"team/backend#7": row}), \
                patch("project_sync.read_project", return_value=snapshot([])), \
                patch("project_sync.graphql") as api:
            reconcile(CONFIG, dry_run=True)
            api.assert_not_called()

    def test_add_and_status_without_touching_other_items(self):
        row = issue("agent:working")
        archived = issue(number=8)
        other = issue(repo="team/infra", number=9)
        existing = [item(archived, "Todo", archived=True), item(other, "In Progress")]
        added, changed = item(row, "Todo"), item(row, "In Progress")
        rows = {"team/backend#7": row, "team/backend#8": archived}
        responses = [{"addProjectV2ItemById": {"item": added}},
                     {"updateProjectV2ItemFieldValue": {"projectV2Item": changed}}]
        with patch("project_sync.read_issues", return_value=rows), \
                patch("project_sync.read_project", side_effect=[snapshot(existing), snapshot(existing+[changed])]), \
                patch("project_sync.graphql", side_effect=responses) as api:
            reconcile(CONFIG)
            self.assertEqual(api.call_count, 2)
            self.assertEqual(api.call_args_list[0].kwargs["issue"], row["node_id"])
            self.assertEqual(api.call_args_list[1].kwargs["option"], "working")

    def test_concurrent_unlabelled_add_preserves_returned_status(self):
        row = issue()
        existing = item(row, "In Progress")
        with patch("project_sync.read_issues", return_value={"team/backend#7": row}), \
                patch("project_sync.read_project", side_effect=[snapshot([]), snapshot([existing])]), \
                patch("project_sync.graphql", return_value={"addProjectV2ItemById": {"item": existing}}) as api:
            reconcile(CONFIG)
            api.assert_called_once()

    def test_no_changes_and_conflict_continues(self):
        row = issue("agent:working")
        conflict = issue("agent:working", "agent:blocked", number=8)
        with patch("project_sync.read_issues", return_value={"team/backend#7": row, "team/backend#8": conflict}), \
                patch("project_sync.read_project", return_value=snapshot([item(row, "In Progress"), item(conflict, "Todo")])), \
                patch("project_sync.graphql") as api:
            with self.assertRaisesRegex(ValueError, "team/backend#8"):
                reconcile(CONFIG)
            api.assert_not_called()

    def test_register_new_issue_with_conflict(self):
        row = issue("agent:working", "agent:blocked")
        added = item(row, "Todo")
        with patch("project_sync.read_issues", return_value={"team/backend#7": row}), \
                patch("project_sync.read_project", side_effect=[snapshot([]), snapshot([added])]), \
                patch("project_sync.graphql", return_value={"addProjectV2ItemById": {"item": added}}) as api:
            with self.assertRaisesRegex(ValueError, "team/backend#7"):
                reconcile(CONFIG)
            api.assert_called_once()

    def test_verify_remote_state(self):
        row = issue("agent:review")
        before, after = item(row, "Todo"), item(row, "In Review")
        with patch("project_sync.read_issues", return_value={"team/backend#7": row}), \
                patch("project_sync.read_project", side_effect=[snapshot([before]), snapshot([before])]), \
                patch("project_sync.graphql", return_value={"updateProjectV2ItemFieldValue": {"projectV2Item": after}}):
            with self.assertRaisesRegex(ValueError, "재확인"):
                reconcile(CONFIG)


    def test_reuse_inventory_preserves_drift_and_non_policy_issues(self):
        tracked = issue("agent:working")
        non_policy = issue(number=8, state="closed")
        archived = issue(number=9, state="closed")
        same = issue(number=10, repo="team/infra")
        inventory = {"team/backend#7": tracked, "team/backend#8": non_policy,
                     "team/backend#9": archived, "team/infra#10": same}
        existing = [item(tracked, "Todo"), item(archived, "Todo", archived=True), item(same, "In Progress")]
        after = [item(tracked, "In Progress"), item(non_policy, "Done"), *existing[1:]]
        responses = [{"updateProjectV2ItemFieldValue": {"projectV2Item": after[0]}},
                     {"addProjectV2ItemById": {"item": item(non_policy, "Todo")}},
                     {"updateProjectV2ItemFieldValue": {"projectV2Item": after[1]}}]
        with patch("project_sync.read_issues", side_effect=lambda repos, keys: {key: inventory[key] for key in keys}) as read, \
                patch("project_sync.read_project", side_effect=[snapshot(existing), snapshot(after)]) as projects, \
                patch("project_sync.graphql", side_effect=responses) as api:
            reconcile(CONFIG, issues=inventory)
            self.assertEqual([call.args[1] for call in read.call_args_list], [["team/backend#7"], ["team/backend#8"]])
            self.assertEqual(projects.call_count, 2)
            self.assertEqual(api.call_count, 3)
            self.assertEqual(api.call_args_list[1].kwargs["issue"], non_policy["node_id"])

    def test_reuse_inventory_no_writes_for_unchanged_84_items(self):
        rows = [issue("agent:ready", number=n) for n in range(1, 85)]
        inventory = {f"team/backend#{row['number']}": row for row in rows}
        with patch("project_sync.read_issues") as read, \
                patch("project_sync.read_project", return_value=snapshot([item(row, "Todo") for row in rows])) as projects, \
                patch("project_sync.graphql") as api:
            reconcile(CONFIG, issues=inventory)
            read.assert_not_called()
            projects.assert_called_once()
            api.assert_not_called()

    def test_reuse_inventory_rejects_foreign_duplicate_and_missing_issue(self):
        first, second = issue(), issue(number=8)
        duplicate = dict(second, node_id=first["node_id"])
        with patch("project_sync.read_issues") as read, patch("project_sync.read_project") as projects:
            for invalid in ({"team/backend#7": issue(repo="other/backend")},
                            {"team/backend#7": first, "team/backend#8": duplicate},
                            {"team/backend#8": first}):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    reconcile(CONFIG, issues=invalid)
            with self.assertRaisesRegex(ValueError, "요청한 이슈"):
                reconcile(CONFIG, ["team/backend#8"], issues={"team/backend#7": first})
            read.assert_not_called()
            projects.assert_not_called()


    def test_reused_inventory_checks_changed_issue_before_project_write(self):
        row = issue("agent:working")
        current = issue("agent:ready")
        with patch("project_sync.read_issues", return_value={"team/backend#7": current}) as read, \
                patch("project_sync.read_project", return_value=snapshot([item(row, "Todo")])) as projects, \
                patch("project_sync.graphql") as api:
            reconcile(CONFIG, issues={"team/backend#7": row})
            read.assert_called_once_with(CONFIG["repos"], ["team/backend#7"])
            projects.assert_called_once()
            api.assert_not_called()


    def test_reused_conflicting_labels_are_rechecked_before_reporting_failure(self):
        row = issue("agent:working", "agent:blocked")
        current = issue("agent:ready")
        with patch("project_sync.read_issues", return_value={"team/backend#7": current}) as read, \
                patch("project_sync.read_project", return_value=snapshot([item(row, "Todo")])), \
                patch("project_sync.graphql") as api:
            reconcile(CONFIG, issues={"team/backend#7": row})
            read.assert_called_once_with(CONFIG["repos"], ["team/backend#7"])
            api.assert_not_called()
