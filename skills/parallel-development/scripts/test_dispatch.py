# 승인 범위와 실제 AO 배정의 일치 여부 및 실패 시 예약 유지를 검사한다.
import json
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from coordinator import digest, main, save
from dispatch import preflight, spawn, park_native_worker, workspace_head_matches


class Dispatch(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "plan.json"
        self.rows, self.policy, self.sessions = {}, {}, {}
        self.a, self.b, self.c = "org/backend#7", "org/infra#7", "org/backend#8"
        for key in (self.a, self.b, self.c):
            repo = key.split("#")[0].split("/")[1]
            row = self.rows[key] = dict(key=key, title="test", body="untrusted", requires=[],
                                        closed=False, pr="none", head="", hold=False, checks_ok=False)
            rules = self.policy[key] = dict(resources=[key], scope="test",
                launch=dict(project=repo, type="feat", base="develop", publish="local"))
            rules["approval"] = digest(row, rules)
        self.write()
        self.enterContext(patch("builtins.print"))
        self.collect = self.enterContext(patch("coordinator.collect", return_value=self.rows))
        self.enterContext(patch("coordinator.preflight", return_value="sha"))
        self.enterContext(patch("coordinator.workers", side_effect=lambda *args: self.sessions.copy()))
        self.launch = self.enterContext(patch("coordinator.spawn", side_effect=self.start))

    def write(self):
        save(self.path, dict(items=self.policy, repos=["org/backend", "org/infra"], limit=2))

    def read(self):
        return json.loads(self.path.read_text())["items"]

    def invoke(self, *args):
        with patch("sys.argv", ["test", str(self.path), *args]):
            main()

    def start(self, key, rules, sha):
        stored = self.read()[key]
        self.assertTrue(stored["pending"])
        self.assertEqual(stored["claim"], "reserved")
        self.assertNotIn("approval", stored)
        sid = "worker-" + str(len(self.sessions))
        number = key.split("#")[1]
        self.sessions[sid] = dict(projectId=rules["launch"]["project"], issueId=number,
                                  branch="feat/" + number, harness="codex")
        return sid

    def test_same_number_different_repos_and_capacity(self):
        self.invoke()
        self.launch.assert_not_called()
        self.invoke("--dispatch")
        self.invoke("--dispatch")
        self.assertEqual(self.launch.call_count, 2)
        p = self.read()
        self.assertNotEqual(p[self.a]["claim"], p[self.b]["claim"])
        self.assertNotIn("claim", p[self.c])
        with self.assertRaises(ValueError):
            self.invoke("--release", self.a)

    def test_stale_approval_and_manual_reservation(self):
        self.policy[self.a]["launch"]["publish"] = "draft"
        self.policy[self.b]["launch"]["project"] = "wrong"
        del self.policy[self.c]["launch"]
        self.policy[self.c]["approval"] = digest(self.rows[self.c], self.policy[self.c])
        self.write()
        self.invoke("--dispatch")
        self.launch.assert_not_called()

    def test_unknown_worker_and_untrusted_permissions(self):
        self.path.chmod(0o644)
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            self.invoke("--dispatch")
        self.path.chmod(0o600)
        self.sessions["unknown"] = {}
        with self.assertRaises(ValueError):
            self.invoke("--dispatch")
        self.launch.assert_not_called()

    def test_new_pr_before_launch(self):
        self.collect.side_effect = [self.rows, {self.a: self.rows[self.a] | {"pr": "draft"}}]
        with self.assertRaises(ValueError):
            self.invoke("--dispatch")
        self.launch.assert_not_called()

    def test_ambiguous_second_launch(self):
        def timeout(key, rules, sha):
            sid = self.start(key, rules, sha)
            if key == self.b:
                raise TimeoutError()
            return sid
        self.launch.side_effect = timeout
        with self.assertRaises(RuntimeError):
            self.invoke("--dispatch")
        p = self.read()
        self.assertEqual(p[self.a]["claim"], "worker-0")
        self.assertTrue(p[self.b]["pending"])
        self.invoke("--dispatch")
        with self.assertRaises(ValueError):
            self.invoke("--failed", self.b)
        self.sessions.pop("worker-1")
        self.invoke("--failed", self.b)
        self.assertEqual(self.read()[self.b]["failures"], 1)
        self.assertNotIn("approval", self.read()[self.b])
        self.assertEqual(self.launch.call_count, 2)

    def test_wrong_session_branch(self):
        def mismatch(*args):
            sid = self.start(*args)
            self.sessions[sid]["branch"] = "other"
            return sid
        self.launch.side_effect = mismatch
        with self.assertRaises(RuntimeError):
            self.invoke("--dispatch")
        self.assertTrue(self.read()[self.a]["pending"])

    def test_spawn_arguments(self):
        with patch("dispatch.ao", return_value={"session": {"id": "s", "provisionState": "ready"}}) as cli:
            self.assertEqual(spawn(self.a, self.policy[self.a], "sha"), "s")
        args = cli.call_args.args
        for flag, value in (("--issue", "7"), ("--branch", "feat/7"), ("--permission", "default"),
                            ("--project", "backend"), ("--harness", "codex"), ("--base", "develop")):
            self.assertEqual(args[args.index(flag)+1], value)
        self.assertNotIn("untrusted", args[-1])
        self.assertIn("푸시와 PR 생성 금지", args[-1])

    def test_preflight(self):
        origin = "https://github.com/org/backend.git"
        info = dict(id="backend", repo=origin, kind="single_repo", path="/fixture",
                    defaultBranch="develop", config={})
        with patch("dispatch.ao", return_value={"project": info}), patch("dispatch.subprocess.check_output") as git:
            for refs, local, sha in (("sha refs/heads/fix/7", "", "sha"),
                                     ("", "refs/heads/chore/7", "sha"), ("", "", "old")):
                git.side_effect = [origin, origin, "sha refs/heads/develop\n"+refs, local, sha, sha]
                with self.assertRaises(ValueError):
                    preflight(self.a, self.policy[self.a])
            git.side_effect = [origin, origin, "sha refs/heads/develop", "", "sha", "sha"]
            self.assertEqual(preflight(self.a, self.policy[self.a]), "sha")
            info["repo"] = "https://github.com/other/backend"
            with self.assertRaises(ValueError):
                preflight(self.a, self.policy[self.a])

    def test_partial_failure_syncs_saved_reservations(self):
        for row in self.rows.values():
            row["labels"] = []
        def timeout(key, rules, sha):
            if key == self.b:
                raise TimeoutError()
            return self.start(key, rules, sha)
        self.launch.side_effect = timeout
        with patch("coordinator.labels") as labels, self.assertRaises(RuntimeError):
            self.invoke("--dispatch", "--sync")
        labels.assert_any_call(self.a, [], "working")
        labels.assert_any_call(self.b, [], "blocked")
        self.assertTrue(self.read()[self.b]["pending"])

    def test_preflight_and_project_sync_are_separate(self):
        self.invoke("--preflight", self.a)
        for args in (("--dispatch", "--project-sync"), ("--preflight", self.a, "--sync")):
            with patch("sys.stderr"), self.assertRaises(SystemExit):
                self.invoke(*args)
        self.launch.assert_not_called()
        self.assertEqual(self.read(), self.policy)

    def test_open_pr_cannot_release_even_if_worker_missing(self):
        self.policy[self.a]["claim"] = "s"
        self.rows[self.a]["pr"] = "draft"
        self.write()
        for flag in ("--release", "--failed"):
            with self.assertRaisesRegex(ValueError, "열린 PR"):
                self.invoke(flag, self.a)
        self.assertEqual(self.read()[self.a]["claim"], "s")

    def test_worker_pause_keeps_session(self):
        from dispatch import pause_worker, can_park
        initial = dict(id="s", isTerminated=False, activity={"state": "idle"},
                       branchState={"head": "sha", "unpushed": 0},
                       autoInjectReview=True, autoInjectCI=True, autoReviewEnabled=False)
        paused = initial | {"activity": {"state": "exited"}}
        with patch("dispatch.session_info", side_effect=[initial, paused]), patch("dispatch.supports_runtime_pause", return_value=True), patch("dispatch.ao") as ao:
            self.assertTrue(pause_worker("s", "sha"))
        ao.assert_called_once_with("session", "exit-agent", "s")
        with patch("dispatch.session_info", return_value=paused), patch("dispatch.supports_runtime_pause", return_value=True):
            self.assertTrue(can_park("s"))
        with patch("dispatch.session_info", return_value=paused | {"isTerminated": True}):
            self.assertFalse(can_park("s"))

    def test_short_prompt_preserves_task_and_publication_boundaries(self):
        rules = self.policy[self.a]
        rules["launch"].update(publish="draft", followup=True)
        rules["run"] = {"ticket": "test-ticket"}
        with patch("dispatch.ao", return_value={"session": {"id": "s", "provisionState": "ready"}}) as cli:
            spawn(self.a, rules, "sha")
        prompt = cli.call_args.args[-1]
        self.assertEqual(len(prompt.splitlines()), 5)
        for value in (self.a, "feat/7", "sha", rules["scope"], "develop 대상 초안 PR 한 건",
                      "현재 PR 후속 수정 승인", "REVIEWED test-ticket", "별도 리뷰 에이전트 ID",
                      "AGENTS.md", "references/worker.md"):
            self.assertIn(value, prompt)
        self.assertNotIn("untrusted", prompt)
        rules["launch"]["followup"] = False
        with patch("dispatch.ao", return_value={"session": {"id": "s", "provisionState": "ready"}}) as cli:
            spawn(self.a, rules, "sha")
        self.assertIn("후속 수정 미승인", cli.call_args.args[-1])

    def test_workspace_spawn_uses_qualified_issue_and_namespaced_branch(self):
        rules = self.policy[self.a]
        rules["launch"].update(project="unified", namespace="be")
        with patch("dispatch.ao", return_value={"session": {"id": "s", "provisionState": "ready"}}) as cli:
            spawn(self.a, rules, "sha")
        args = cli.call_args.args
        self.assertEqual(args[args.index("--issue")+1], self.a)
        self.assertEqual(args[args.index("--branch")+1], "feat/be-7")
        self.assertNotIn("--base", args)
        self.assertIn("backend/AGENTS.md", args[-1])

    def test_workspace_preflight_exact_target_and_global_branch_collision(self):
        rules = self.policy[self.a]
        rules["launch"].update(project="unified", namespace="be")
        backend_url = "https://github.com/org/backend.git"
        infra_url = "https://github.com/org/infra.git"
        info = {"id": "unified", "kind": "workspace", "path": "/root",
                "workspaceRepos": [{"name":"backend","repo":backend_url,"sourcePath":"/backend"},
                                   {"name":"infra","repo":infra_url,"sourcePath":"/infra"}]}
        def git(command, **kwargs):
            path = command[2]
            args = command[3:]
            if args[:2] == ["remote","get-url"]:
                return backend_url
            if args[0] == "for-each-ref":
                return "refs/heads/feat/be-7" if path == "/infra" and collision else ""
            if args[0] == "ls-remote":
                return "sha refs/heads/develop"
            if args[0] == "symbolic-ref":
                return "refs/remotes/origin/develop"
            if args[0] == "rev-parse":
                return "sha"
            raise AssertionError(command)
        collision = False
        with patch("dispatch.ao", return_value={"project": info}), patch("dispatch.subprocess.check_output", side_effect=git):
            self.assertEqual(preflight(self.a, rules), "sha")
            collision = True
            with self.assertRaisesRegex(ValueError, "공통 브랜치 충돌"):
                preflight(self.a, rules)

    def test_native_slot_controls_preserve_session_and_verify(self):
        session = dict(id="s", projectId="backend", issueId="7", branch="feat/7",
                       activity={"state": "idle"}, isTerminated=False, autoInjectCI=True,
                       autoInjectReview=True, autoReviewEnabled=False,
                       branchState={"head": "sha", "unpushed": 0},
                       prs=[{"url": "https://github.com/org/backend/pull/42", "state": "draft"}])
        parked = session | {"autoInjectCI": False, "autoInjectReview": False}
        with patch("dispatch.supports_runtime_pause", return_value=True), patch("dispatch.session_info", side_effect=[session, parked]), patch("dispatch.urlopen") as api:
            self.assertTrue(park_native_worker("s", self.a, self.policy[self.a], "sha", 42))
        self.assertEqual([req.args[0].full_url.rsplit("/", 1)[-1] for req in api.call_args_list], ["auto-inject-ci", "auto-inject-review"])
        self.assertEqual([req.args[0].method for req in api.call_args_list], ["PATCH", "PATCH"])
        with patch("dispatch.supports_runtime_pause", return_value=True), patch("dispatch.session_info", side_effect=[session, parked | {"activity": {"state": "active"}}]), patch("dispatch.urlopen"):
            self.assertFalse(park_native_worker("s", self.a, self.policy[self.a], "sha", 42))

    def test_workspace_slot_requires_exact_child_and_remote_head(self):
        info = {"kind": "workspace", "workspaceRepos": [{"repo": "https://github.com/org/backend.git", "sourcePath": "/backend"}, {"repo": "https://github.com/org/infra.git", "sourcePath": "/infra"}]}
        session = {"projectId": "unified", "branch": "feat/be-7"}
        def git(command, **kwargs):
            path, action = command[2:4]
            if action == "worktree":
                self.assertEqual(path, "/backend")
                return "worktree /backend\0HEAD base\0branch refs/heads/develop\0\0worktree /worker/backend\0HEAD sha\0branch refs/heads/feat/be-7\0\0"
            self.assertEqual(path, "/worker/backend")
            return {"remote": "https://github.com/org/backend.git", "rev-parse": "sha", "status": "", "ls-remote": "sha\trefs/heads/feat/be-7"}[action]
        with patch("dispatch.ao", return_value={"project": info}), patch("dispatch.subprocess.check_output", side_effect=git):
            self.assertTrue(workspace_head_matches(session, self.a, "sha"))
            self.assertFalse(workspace_head_matches(session, self.a, "wrong-head"))

    def test_empty_scheduled_tick_skips_remote_reads(self):
        for rules in self.policy.values():
            rules.pop("approval")
        self.write()
        self.invoke("--tick")
        self.collect.assert_not_called()
        self.launch.assert_not_called()


class WorkerScope(TestCase):
    def test_projectless_and_other_projects_do_not_block(self):
        from dispatch import workers, check_workers
        def session(sid, project):
            return dict(id=sid, projectId=project, isTerminated=False, role="worker", issueId="7",
                        branch="feat/7", harness="codex")
        policy = {"org/backend#7": dict(claim="known", scope="scope", launch=dict(
            project="backend", base="develop", type="feat", publish="local"))}
        listed = [session("known", "backend"), session("standalone", None), session("unrelated", "other")]
        with patch("dispatch.ao", return_value={"data": listed}):
            self.assertEqual(set(workers(policy)), {"known"})
            check_workers(policy, workers(policy))
            listed.append(session("unknown", "backend"))
            with self.assertRaises(ValueError):
                check_workers(policy, workers(policy))
            listed.pop()
            listed[0]["projectId"] = "other"
            with self.assertRaises(ValueError):
                check_workers(policy, workers(policy))
