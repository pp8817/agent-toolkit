# 승인된 이슈를 새 AO 작업 공간에 배정하고 실제 세션을 대조한다.
import json
import re
import subprocess
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


def ao(*args):
    result = subprocess.run(["ao", *args, "--json"], capture_output=True, timeout=120)
    if result.returncode:
        raise RuntimeError(f"AO {args[0]} 실패 (exit {result.returncode})")
    return json.loads(result.stdout)


def workers(policy=None, workspace_project=None):
    sessions = ao("session", "ls")["data"]
    if not isinstance(sessions, list):
        raise ValueError("AO 세션 목록 확인 필요")
    projects = {r.get("launch", {}).get("project") for r in (policy or {}).values()} - {None}
    if workspace_project:
        projects.add(workspace_project)
    owners = {sid for r in (policy or {}).values() for sid in
              (r.get("claim"), r.get("parked"), (r.get("run") or {}).get("session")) if sid and sid != "reserved"}
    result = {}
    seen = set()
    for session in sessions:
        sid = session["id"]
        if not sid or sid in seen:
            raise ValueError("잘못된 AO 세션 정보")
        seen.add(sid)
        # 등록된 담당 세션은 프로젝트 불일치도 검출할 수 있도록 포함한다.
        if not projects or session.get("projectId") in projects or sid in owners:
            if session["role"] != "worker" or session["isTerminated"] is not False:
                raise ValueError("잘못된 AO 세션 정보")
            result[sid] = session
    return result


def route(key, rules):
    repo, number = key.split("#")
    spec = rules["launch"]
    project, base, kind = spec["project"], spec["base"], spec["type"]
    if (not all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", v) for v in (project, base))
            or not re.fullmatch(r"[a-z][a-z0-9-]*", kind)
            or spec["publish"] not in ("local", "draft")
            or type(spec.get("followup", False)) is not bool
            or (spec.get("followup") and spec["publish"] != "draft")
            or not isinstance(rules["scope"], str) or not rules["scope"].strip()):
        raise ValueError(f"{key} 실행 범위 또는 대상 확인 필요")
    namespace = spec.get("namespace")
    if namespace is not None and (not isinstance(namespace, str)
                                  or not re.fullmatch(r"[a-z][a-z0-9-]*", namespace)):
        raise ValueError(f"{key} 브랜치 저장소 접두사 확인 필요")
    suffix = number if namespace is None else f"{namespace}-{number}"
    return repo, number, project, base, f"{kind}/{suffix}"


def issue_ref(key, rules):
    return key if rules["launch"].get("namespace") else key.split("#")[1]


def session_info(sid):
    return ao("call", "session.get", "--input", json.dumps({"sessionId": sid}))["session"]


def archived(key, rules, sid, pr_number):
    _, number, project, _, branch = route(key, rules)
    session = session_info(sid)
    return (session.get("id") == sid and session.get("projectId") == project
            and session.get("issueId") == issue_ref(key, rules) and session.get("branch") == branch
            and session.get("isTerminated") is True and session.get("status") == "merged"
            and any(pr.get("number") == pr_number and pr.get("state") == "merged"
                    and (not rules["launch"].get("namespace") or
                         pr.get("url") == f"https://github.com/{key.split('#')[0]}/pull/{pr_number}")
                    for pr in session.get("prs", [])))


def supports_runtime_pause():
    # 검증한 AO 버전은 명시적으로 exited인 에이전트에 자동 리뷰/CI 메시지를 보내지 않는다.
    version = ao("version")
    return version.get("version") == "0.16.2" and version.get("commit") == "d3eb90a81d17"


def can_park(sid):
    session = session_info(sid)
    if session.get("isTerminated") is not False:
        return False
    activity = session.get("activity", {}).get("state")
    if activity == "exited":
        return supports_runtime_pause()
    return activity == "idle" and all(session.get(name) is False for name in
                                      ("autoInjectReview", "autoInjectCI", "autoReviewEnabled"))


def pause_worker(sid, head):
    # AO의 exit-agent는 Board와 Worktree를 유지한다. kill/delete와 구별된다.
    before = session_info(sid)
    if (not supports_runtime_pause() or before.get("id") != sid or before.get("isTerminated") is not False
            or before.get("activity", {}).get("state") != "idle"
            or before.get("branchState", {}).get("head") != head
            or before.get("branchState", {}).get("unpushed") != 0):
        return False
    ao("session", "exit-agent", sid)
    after = session_info(sid)
    return (after.get("id") == sid and after.get("isTerminated") is False
            and after.get("activity", {}).get("state") == "exited")


def workspace_head_matches(session, key, head):
    """Workspace 세션은 자식 저장소의 실제 Worktree와 PR HEAD를 직접 대조한다."""
    project = ao("call", "project.get", "--input", json.dumps({"id": session["projectId"]}))["project"]
    repo = key.split("#")[0]
    host = "github.com"
    allowed = {prefix + repo + suffix for prefix in (f"git@{host}:", f"https://{host}/")
               for suffix in ("", ".git")}
    children = [member for member in project.get("workspaceRepos", []) if member.get("repo") in allowed]
    if project.get("kind") != "workspace" or len(children) != 1:
        return False
    source = Path(children[0]["sourcePath"])
    if not source.is_absolute():
        return False
    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], timeout=30, text=True).strip()
    records = git(source, "worktree", "list", "--porcelain", "-z").split("\0\0")
    matches = [record.split("\0")[0].removeprefix("worktree ") for record in records
               if "branch refs/heads/" + session["branch"] in record.split("\0")]
    if len(matches) != 1 or not Path(matches[0]).is_absolute():
        return False
    worktree = Path(matches[0])
    if git(worktree, "remote", "get-url", "origin") not in allowed:
        return False
    return (git(worktree, "rev-parse", "HEAD") == head
            and not git(worktree, "status", "--porcelain")
            and git(worktree, "ls-remote", "--heads", "origin", "refs/heads/" + session["branch"])
                == head + "\trefs/heads/" + session["branch"])


def park_native_worker(sid, key, rules, head, number):
    """AO의 세션 설정으로 유휴 작업의 자동 실행만 막고 Board와 런타임을 유지한다."""
    if not supports_runtime_pause():
        return False
    repo, _, project, _, branch = route(key, rules)

    def matches(session):
        if (session.get("id") != sid or session.get("projectId") != project
                or session.get("issueId") != issue_ref(key, rules) or session.get("branch") != branch
                or session.get("isTerminated") is not False or session.get("activity", {}).get("state") != "idle"
                or not any(pr.get("url") == f"https://github.com/{repo}/pull/{number}"
                           and pr.get("state") in ("open", "draft") for pr in session.get("prs", []))):
            return False
        if rules["launch"].get("namespace"):
            return workspace_head_matches(session, key, head)
        return (session.get("branchState", {}).get("head") == head
                and session.get("branchState", {}).get("unpushed") == 0)

    before = session_info(sid)
    if not matches(before):
        return False
    # 0.16.2 데스크톱 Inspector의 세션별 설정 엔드포인트. CLI catalog에는 노출되지 않는다.
    endpoint = "http://127.0.0.1:3001/api/v1/sessions/" + quote(sid, safe="")
    controls = (("autoInjectCI", "auto-inject-ci", "PATCH", "autoInjectCI"),
                ("autoInjectReview", "auto-inject-review", "PATCH", "autoInjectReview"),
                ("autoReviewEnabled", "auto-review", "PUT", "enabled"))
    for flag, path, method, field in controls:
        if before.get(flag) is not False:
            req = Request(endpoint + "/" + path, data=json.dumps({field: False}).encode(),
                          headers={"Content-Type": "application/json"}, method=method)
            try:
                with urlopen(req, timeout=15):
                    pass
            except (OSError, URLError):
                # 부분 적용이나 통신 오류 뒤에는 다음 조정에서 실제 상태를 재확인한다.
                return False
    after = session_info(sid)
    return matches(after) and all(after.get(flag) is False for flag, *_ in controls)


def resume_worker(sid):
    ao("session", "resume-agent", sid)
    session = session_info(sid)
    if session.get("isTerminated") is not False:
        raise ValueError("AO 세션 재개 확인 필요")
    return session.get("activity", {}).get("state")


def check_workers(policy, active, park_check=None):
    park_check = park_check or can_park
    owners = {}
    for key, rules in policy.items():
        sid = rules.get("claim") or rules.get("parked")
        if not sid or sid == "reserved":
            continue
        if sid in owners:
            raise ValueError("같은 세션에 여러 이슈가 배정됨")
        owners[sid] = key
    for sid, session in active.items():
        if sid not in owners:
            raise ValueError(f"미등록 AO 세션 {sid}. 작업과 자원 점유 확인 필요")
        key = owners[sid]
        if policy[key].get("parked") and (session.get("activity") not in ("idle", "exited") or not park_check(sid)):
            raise ValueError(f"{key} 대기 세션에서 예기치 않은 활동 감지")
        if "launch" in policy[key]:
            _, number, project, _, branch = route(key, policy[key])
            if (session["projectId"], session["issueId"], session["branch"], session["harness"]) != (
                    project, issue_ref(key, policy[key]), branch, "codex"):
                raise ValueError(f"{key} AO 배정 정보 불일치")


def preflight(key, rules):
    repo, number, project, base, branch = route(key, rules)
    if rules["launch"].get("namespace"):
        return workspace_preflight(key, rules)
    info = ao("project", "get", project)["project"]
    root = Path(info["path"])
    if (info["id"] != project or info["kind"] != "single_repo" or info["defaultBranch"] != base
            or info["config"].get("trackerIntake", {}).get("enabled") or not root.is_absolute()):
        raise ValueError(f"{key} 프로젝트, 기본 브랜치 또는 자동 수집 설정 확인 필요")

    def git(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], timeout=45, text=True).strip()

    host = "github.com"
    allowed = {prefix + repo + suffix for prefix in (f"git@{host}:", f"https://{host}/")
               for suffix in ("", ".git")}
    if info["repo"] not in allowed or any(git("remote", "get-url", *flags, "--all", "origin")
                                         not in allowed for flags in ((), ("--push",))):
        raise ValueError(f"{key} 원격 저장소 불일치")
    remote = dict(line.split()[::-1] for line in git("ls-remote", "--heads", "origin").splitlines())
    local = git("for-each-ref", "--format=%(refname)", "refs/heads").splitlines()
    if any(re.fullmatch(r"refs/heads/[a-z][a-z0-9-]*/" + number, ref) for ref in [*local, *remote]):
        raise ValueError(f"{key} 같은 이슈의 브랜치가 이미 있음")
    sha = remote.get("refs/heads/" + base)
    if not sha or any(git("rev-parse", ref + base) != sha
                      for ref in ("refs/heads/", "refs/remotes/origin/")):
        raise ValueError(f"{key} {base}와 origin/{base}를 최신 커밋으로 갱신 필요")
    return sha


def workspace_preflight(key, rules):
    repo, number, project, base, branch = route(key, rules)
    info = ao("call", "project.get", "--input", json.dumps({"id": project}))["project"]
    if (info.get("id") != project or info.get("kind") != "workspace"
            or info.get("config", {}).get("trackerIntake", {}).get("enabled")):
        raise ValueError(f"{key} Workspace 또는 자동 수집 설정 확인 필요")
    root = Path(info["path"])
    if not root.is_absolute():
        raise ValueError("Workspace 루트 경로 확인 필요")
    host = "github.com"

    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args], timeout=45, text=True).strip()

    def matches_repo(url):
        return url in {prefix + repo + suffix for prefix in (f"git@{host}:", f"https://{host}/")
                       for suffix in ("", ".git")}

    members = info.get("workspaceRepos", [])
    targets = [r for r in members if matches_repo(r.get("repo"))]
    if len(targets) != 1 or targets[0].get("name") != repo.split("/")[1]:
        raise ValueError(f"{key} Workspace 저장소 등록 정보 불일치")
    paths = [Path(r["sourcePath"]) for r in members]
    if len(set(paths)) != len(paths) or not all(path.is_absolute() for path in paths):
        raise ValueError("Workspace 자식 저장소 경로 불일치")
    target = Path(targets[0]["sourcePath"])
    if any(not matches_repo(git(target, "remote", "get-url", *flags, "--all", "origin"))
           for flags in ((), ("--push",))):
        raise ValueError(f"{key} 대상 저장소 원격 불일치")
    ref = "refs/heads/" + branch
    if ref in git(root, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines():
        raise ValueError(f"{key} Workspace 루트 브랜치 충돌")
    sha = None
    for member in paths:
        remotes = dict(line.split()[::-1] for line in git(member, "ls-remote", "--heads", "origin").splitlines())
        locals_ = set(git(member, "for-each-ref", "--format=%(refname)", "refs/heads").splitlines())
        if ref in remotes or ref in locals_:
            raise ValueError(f"{key} Workspace 공통 브랜치 충돌")
        if member == target:
            namespace = rules["launch"]["namespace"]
            same_issue = r"refs/heads/[a-z][a-z0-9-]*/(?:" + re.escape(namespace) + "-)?" + number
            if any(re.fullmatch(same_issue, existing) for existing in (*remotes, *locals_)):
                raise ValueError(f"{key} 대상 저장소에 같은 이슈 브랜치가 이미 있음")
            sha = remotes.get("refs/heads/" + base)
            if (not sha or git(target, "symbolic-ref", "refs/remotes/origin/HEAD") != "refs/remotes/origin/" + base
                    or any(git(target, "rev-parse", prefix + base) != sha
                           for prefix in ("refs/heads/", "refs/remotes/origin/"))):
                raise ValueError(f"{key} 대상 저장소 {base} 최신 상태 확인 필요")
    return sha


WORKER_GUIDE = "AGENTS.md와 ~/.codex/skills/parallel-development/references/worker.md를 먼저 읽고 적용한다."


def review_prompt(rules):
    followup = "현재 PR 후속 수정 승인" if rules["launch"].get("followup") else "후속 수정 미승인"
    return (
        f"{followup}. 독립 리뷰·검증·PR 절차는 작업자 지침을 따른다. "
        f"완료 증빙 마지막 줄: REVIEWED {rules['run']['ticket']} <PR번호> <40자리 소문자 HEAD> <별도 리뷰 에이전트 ID>"
    )


def spawn(key, rules, sha):
    _, number, project, base, branch = route(key, rules)
    ceiling = ("커밋까지. 푸시와 PR 생성 금지." if rules["launch"]["publish"] == "local"
               else f"{base} 대상 초안 PR 한 건까지. " + review_prompt(rules))
    target = key.split("#")[0].split("/")[1]
    workspace = bool(rules["launch"].get("namespace"))
    guide = WORKER_GUIDE if not workspace else WORKER_GUIDE.replace("AGENTS.md", target+"/AGENTS.md", 1)
    prompt = (
        f"{key} | {branch} | 시작 HEAD {sha}\n"
        f"담당 범위와 특수 조건: {'Workspace 대상 저장소 '+target+'만 작업. ' if workspace else ''}{rules['scope']}\n"
        f"공유 자원: {', '.join(rules['resources'])}\n"
        f"게시 상한: {ceiling}\n"
        f"{guide}"
    )
    base_args = () if workspace else ("--base", base)
    session = ao("spawn", "--project", project, "--kind", "worker", "--harness", "codex",
                 "--permission", "default", *base_args, "--branch", branch, "--issue", issue_ref(key, rules),
                 "--name", key, "--prompt", prompt)["session"]
    sid = session["id"]
    if not isinstance(sid, str) or not sid or sid == "reserved" or session["provisionState"] != "ready":
        raise ValueError("AO 작업 공간 준비 여부 확인 필요")
    return sid
