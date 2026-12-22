# GitHub 가짜 응답으로 저장소 경계와 미완료 검사의 오탐을 검증한다.
from unittest import TestCase, main
from unittest.mock import patch
from github_read import collect


class GitHubRead(TestCase):
    def setUp(self):
        self.issue = dict(number=1, title="test", body="- 선행 작업 — org/iac#2", state="open",
                          issue_dependencies_summary={"total_blocked_by": 1, "blocked_by": 0}, labels=[{"name": "test"}])
        self.pr = dict(state="OPEN", reviewDecision=None, reviewThreads={"totalCount":0,"nodes":[]}, isDraft=False, headRefName="feat/1", headRefOid="abc",
                       baseRefName="develop", headRepository={"nameWithOwner": "org/be"},
                       closingIssuesReferences={"totalCount": 0, "nodes": []},
                       commits={"nodes": [{"commit": {"oid": "abc", "statusCheckRollup": {"state": "SUCCESS"}}}]})
        self.prs = [self.pr]

    def api(self, *args):
        if args[0] == "graphql":
            self.assertEqual(args[2].count("{"), args[2].count("}"))
            return {"data": {"repository": {
                "defaultBranchRef": {"name": "develop"},
                "i1": {"parent": {"repository": {"nameWithOwner": "org/be"}, "number": 5},
                       "subIssues": {"totalCount": 0}},
                "pullRequests": {"nodes": self.prs, "pageInfo": {"hasNextPage": False}}}}}
        if "/blocked_by" in args[-1]:
            return [[{"repository_url": "https://api.github.com/repos/org/iac", "number": 2}]]
        return [[], [self.issue]]

    def read(self, namespaces=None):
        with patch("github_read._api", side_effect=self.api):
            return collect(["org/be"], {"org/be#1"}, namespaces)["org/be#1"]

    def test_complete(self):
        row = self.read()
        self.assertEqual(row["requires"], ["org/iac#2"])
        self.assertEqual(row["parent"], "org/be#5")
        self.assertTrue(row["checks_ok"])
        self.assertFalse(row["hold"])

    def test_missing_dependency_and_duplicate(self):
        self.issue["issue_dependencies_summary"]["total_blocked_by"] = 0
        self.assertTrue(self.read()["hold"])
        self.issue["body"] = ""
        self.prs.append(self.pr)
        self.assertTrue(self.read()["hold"])

    def test_review_blocked_on_same_head(self):
        self.assertTrue(self.read()["review_clear"])
        self.pr["reviewDecision"] = "CHANGES_REQUESTED"
        self.assertFalse(self.read()["review_clear"])
        self.pr.update(reviewDecision=None, reviewThreads={"totalCount": 1, "nodes":[{"isResolved":False}]})
        self.assertFalse(self.read()["review_clear"])

    def test_incomplete(self):
        self.pr["commits"]["nodes"][0]["commit"]["statusCheckRollup"] = None
        self.assertFalse(self.read()["checks_ok"])
        self.pr["commits"]["nodes"][0]["commit"]["oid"] = "old"
        self.assertTrue(self.read()["hold"])

    def test_namespace_matches_only_target_repository(self):
        namespaces = {"org/be": "be", "org/iac": "iac"}
        self.pr["headRefName"] = "feat/be-1"
        self.assertTrue(self.read(namespaces)["checks_ok"])
        self.pr["headRefName"] = "feat/iac-1"
        self.assertEqual(self.read(namespaces)["pr"], "none")
        self.pr["headRefName"] = "feat/1"
        self.assertTrue(self.read(namespaces)["checks_ok"])

    def test_linked_and_fork(self):
        self.pr["headRepository"] = {"nameWithOwner": "fork/be"}
        self.assertEqual(self.read()["pr"], "none")
        self.pr["closingIssuesReferences"] = {
            "nodes": [{"repository": {"nameWithOwner": "org/be"}, "number": 1}], "totalCount": 1}
        self.assertTrue(self.read()["hold"])


    def test_inventory_includes_non_policy_and_repository_without_targets(self):
        extra = dict(number=2, state="closed", labels=[])
        pull = dict(number=3, pull_request={})
        calls = []

        def api(*args):
            calls.append(args)
            if args[0] == "graphql" and "name=iac" in args:
                return {"data": {"repository": {
                    "defaultBranchRef": {"name": "main"},
                    "pullRequests": {"nodes": [], "pageInfo": {"hasNextPage": False}}}}}
            if args[-1].startswith("repos/org/be/issues?"):
                return [[self.issue, extra, pull]]
            if args[-1].startswith("repos/org/iac/issues?"):
                return [[dict(number=1, state="open", labels=[])]]
            return self.api(*args)

        inventory = {"stale/repo#1": {}}
        with patch("github_read._api", side_effect=api):
            rows = collect(["org/be", "org/iac"], {"org/be#1"}, issue_inventory=inventory)
        self.assertEqual(set(rows), {"org/be#1"})
        self.assertEqual(set(inventory), {"org/be#1", "org/be#2", "org/iac#1"})
        self.assertEqual(inventory["org/be#2"], extra)
        self.assertEqual(sum("/issues?state=all" in args[-1] for args in calls), 2)
        self.assertEqual(sum("/dependencies/blocked_by" in args[-1] for args in calls), 1)

    def test_inventory_58_policy_rows_and_84_issues_share_two_repository_reads(self):
        repos = ["org/be", "org/iac"]
        targets = {f"{repo}#{n}" for repo in repos for n in range(1, 30)}
        inventory = {}

        def api(*args):
            if args[0] == "graphql":
                data = dict(defaultBranchRef={"name": "main"},
                            pullRequests={"nodes": [], "pageInfo": {"hasNextPage": False}})
                data.update({f"i{n}": {"parent": None, "subIssues": {"totalCount": 0}} for n in range(1, 30)})
                return {"data": {"repository": data}}
            repo = next(repo for repo in repos if args[-1].startswith(f"repos/{repo}/issues?"))
            return [[dict(number=n, title="test", body="", state="open", labels=[],
                          node_id=f"{repo}-{n}", repository_url=f"https://api.github.com/repos/{repo}",
                          issue_dependencies_summary={"total_blocked_by": 0}) for n in range(1, 43)]]

        with patch("github_read._api", side_effect=api) as calls:
            self.assertEqual(len(collect(repos, targets, issue_inventory=inventory)), 58)
        self.assertEqual(len(inventory), 84)
        self.assertEqual(calls.call_count, 4)
        self.assertEqual(sum(call.args[0] == "graphql" for call in calls.call_args_list), 2)

    def test_inventory_only_updated_after_successful_collection(self):
        previous = {"old/repo#1": {"number": 1}}
        inventory = previous.copy()
        self.pr["closingIssuesReferences"]["totalCount"] = 1
        with patch("github_read._api", side_effect=self.api):
            with self.assertRaisesRegex(ValueError, "연결 이슈"):
                collect(["org/be"], {"org/be#1"}, issue_inventory=inventory)
        self.assertEqual(inventory, previous)

    def test_inventory_rejects_duplicate_issue_rows(self):
        inventory = {}
        with patch("github_read._pages", return_value=[self.issue, self.issue]):
            self.issue["issue_dependencies_summary"]["total_blocked_by"] = 0
            with self.assertRaisesRegex(ValueError, "중복 이슈"):
                collect(["org/be"], {"org/be#1"}, issue_inventory=inventory)
        self.assertEqual(inventory, {})


if __name__ == "__main__":
    main()
