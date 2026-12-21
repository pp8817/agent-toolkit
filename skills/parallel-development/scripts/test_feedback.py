# GitHub 모의 응답으로 현재 커밋과 봇 신원 및 차단 조건을 검증한다.
import json
import subprocess
import unittest
from unittest.mock import patch

from feedback import inspect_pr

SHA, OLD = "a" * 40, "b" * 40
BOT = dict(login="coderabbitai[bot]", type="Bot")
USER = dict(login="reviewer", type="User")


def status(message, state="success", creator=BOT, context="CodeRabbit"):
    return dict(description=message, state=state, creator=creator, context=context)


def page(head=SHA, more=False, thread_id="1", author=BOT, resolved=False):
    author = {"__typename": author["type"], "login": author["login"].removesuffix("[bot]")}
    thread = dict(id=thread_id, isResolved=resolved, comments=dict(nodes=[dict(author=author)]))
    threads = dict(nodes=[thread], totalCount=1, pageInfo=dict(hasNextPage=more))
    return dict(data=dict(repository=dict(pullRequest=dict(headRefOid=head, reviewThreads=threads))))


class FeedbackTests(unittest.TestCase):
    def setUp(self):
        self.run_ci = dict(id=1, head_sha=SHA, name="ci", status="completed", conclusion="success",
                           app=dict(slug="github-actions"), output={})
        self.runs = [dict(total_count=1, check_runs=[self.run_ci])]
        self.statuses = [[status("Review completed")]]
        self.comments = [[]]
        self.reviews = [[]]
        self.threads = [page()]

    def read(self, required=(), **kwargs):
        def fake(command, **kwargs):
            self.assertEqual(command[:4], ["gh", "api", "--paginate", "--slurp"])
            path = command[4].split("?")[0].split("/")[-1]
            return json.dumps({"check-runs": self.runs, "statuses": self.statuses,
                               "reviews": self.reviews, "comments": self.comments,
                               "graphql": self.threads}[path])
        with patch("feedback.subprocess.check_output", side_effect=fake):
            return inspect_pr("org/backend", 1, SHA, required, **kwargs)

    def test_pagination_and_latest(self):
        self.threads = [page(more=True, author=USER), page(thread_id="2")]
        self.threads[1]["data"]["repository"]["pullRequest"]["reviewThreads"]["totalCount"] = 2
        self.reviews = [[dict(user=USER, state="CHANGES_REQUESTED")]]
        self.statuses.append([status("Rate limit exceeded")])
        self.assertEqual(self.read(), dict(ci="passed", rabbit="passed", threads=["2"],
                                           changes_requested=True))
        self.assertEqual(self.read(details=True)["threads"], ["1", "2"])
        self.reviews.append([dict(user=USER, state="APPROVED")])
        self.assertFalse(self.read()["changes_requested"])

    def test_ci_requires_success(self):
        for result, expected in [("skipped", "pending"), ("neutral", "pending"),
                                 ("failure", "failed"), ("cancelled", "failed")]:
            self.run_ci["conclusion"] = result
            self.assertEqual(self.read()["ci"], expected)
        self.run_ci["conclusion"] = "success"
        self.statuses.append([status("test", "pending", USER, "test")])
        self.assertEqual(self.read()["ci"], "pending")

    def test_limit_and_skip(self):
        self.statuses = [[status("Rate limit exceeded")]]
        self.assertEqual(self.read()["rabbit"], "limited")
        self.statuses = [[status("Review skipped")]]
        for user, sha in [(BOT, OLD), (USER, SHA), (BOT, ""), (BOT, SHA+" "+OLD)]:
            self.comments = [[dict(user=user, body="Rate limit exceeded "+sha)]]
            self.assertEqual(self.read()["rabbit"], "pending")
        self.comments = [[dict(user=BOT, body="Rate limit exceeded "+SHA)]]
        self.assertEqual(self.read()["rabbit"], "limited")
        self.statuses = [[status("Rate limit exceeded", creator=USER)]]
        self.assertEqual(self.read()["rabbit"], "pending")

    def test_app_and_multiple_check_pages(self):
        self.statuses = [[]]
        self.runs[0]["total_count"] = 2
        run = dict(self.run_ci, id=2, app=dict(slug="coderabbitai"),
                   output=dict(title="Rate limit exceeded"), conclusion="neutral")
        self.runs.append(dict(total_count=2, check_runs=[run]))
        self.assertEqual(self.read()["rabbit"], "limited")
        run["status"] = "in_progress"
        self.assertEqual(self.read()["rabbit"], "pending")
        run.update(status="completed", conclusion="failure", output={})
        self.assertEqual(self.read()["rabbit"], "failed")
        self.runs.pop()
        with self.assertRaises(ValueError):
            self.read()

    def test_reject_stale_or_incomplete(self):
        self.threads = [page(OLD)]
        with self.assertRaises(ValueError):
            self.read()
        self.threads = [page()]
        self.run_ci["head_sha"] = OLD
        with self.assertRaises(ValueError):
            self.read()
        with patch("feedback.subprocess.check_output", side_effect=subprocess.TimeoutExpired("gh", 60)):
            with self.assertRaises(ValueError):
                inspect_pr("org/backend", 1, SHA)


    def test_non_rabbit_failure_with_same_name_is_ci(self):
        for state, expected in (("failure", "failed"), ("pending", "pending")):
            with self.subTest(state=state):
                self.statuses = [[status("Other CI", state=state, creator=USER)]]
                result = self.read(["ci"], details=True)
                self.assertEqual(result["rabbit"], "pending")
                self.assertEqual(result["ci"], expected)
                self.assertEqual(result["ci_pending"], state == "pending")
        self.statuses = [[]]
        other = dict(self.run_ci, id=2, name="CodeRabbit", app=dict(slug="other-ci"), conclusion="failure")
        self.runs = [dict(total_count=2, check_runs=[self.run_ci, other])]
        self.assertEqual(self.read(["ci"])["ci"], "failed")
        other.update(app=dict(slug="coderabbitai"))
        self.assertEqual(self.read(["ci"])["ci"], "passed")
        self.assertEqual(self.read(["ci"])["rabbit"], "failed")

    def test_required_ci_and_actual_bot_review_survive_opt_out(self):
        self.statuses = [[status("Review failed", state="failure")]]
        self.reviews = [[dict(user=BOT, state="CHANGES_REQUESTED")]]
        result = self.read(["ci", "missing"], details=True)
        self.assertEqual(result["ci"], "pending")
        self.assertEqual(result["rabbit"], "failed")
        self.assertEqual(result["threads"], ["1"])
        self.assertTrue(result["changes_requested"])
        self.assertEqual(self.read(["ci"])["ci"], "passed")
        self.reviews[0].append(dict(user=BOT, state="APPROVED"))
        self.assertFalse(self.read(["ci"])["changes_requested"])
