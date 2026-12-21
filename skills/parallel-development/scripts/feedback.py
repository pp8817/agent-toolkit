# PR의 현재 커밋에 대한 검사 결과와 미해결 리뷰를 읽는다.
import json
import re
import subprocess

THREADS = """
query($owner:String!, $name:String!, $number:Int!, $endCursor:String){
 repository(owner:$owner,name:$name){pullRequest(number:$number){
 headRefOid reviewThreads(first:100,after:$endCursor){
 totalCount pageInfo{hasNextPage endCursor}
 nodes{id isResolved comments(first:1){nodes{author{__typename login}}}}}}}}
"""
LIMIT = re.compile(r"\brate limit(?:s)? (?:exceeded|reached|hit)\b|\brate[- ]limited\b", re.I)
BOT = "coderabbitai[bot]"


def _pages(*args):
    result = subprocess.check_output(["gh", "api", "--paginate", "--slurp", *args],
                                     text=True, timeout=60, stderr=subprocess.PIPE)
    pages = json.loads(result)
    if not isinstance(pages, list) or not pages:
        raise ValueError("GitHub 페이지 누락")
    return pages


def _rows(path):
    for page in _pages(path + "?per_page=100"):
        if not isinstance(page, list):
            raise ValueError("GitHub 목록 누락")
        yield from page


def _threads(repo, number, sha, *, all_threads=False):
    owner, name = repo.split("/")
    pages = _pages("graphql", "-f", "query="+THREADS, "-f", "owner="+owner,
                   "-f", "name="+name, "-F", f"number={number}")
    seen, open_ids = set(), []
    for index, response in enumerate(pages):
        pr = response["data"]["repository"]["pullRequest"]
        page = pr["reviewThreads"]
        if (response.get("errors") or pr["headRefOid"] != sha
                or page["pageInfo"]["hasNextPage"] != (index + 1 < len(pages))):
            raise ValueError("PR 재조회 필요")
        for thread in page["nodes"]:
            seen.add(thread["id"])
            if thread["isResolved"] is False:
                author = thread["comments"]["nodes"][0]["author"] or {}
                if all_threads or (author.get("__typename") == "Bot" and author["login"] in (BOT, "coderabbitai")):
                    open_ids.append(thread["id"])
    if len(seen) != page["totalCount"]:
        raise ValueError("리뷰 누락")
    return sorted(open_ids)


def _bot(user):
    return user.get("login") == BOT and user.get("type") == "Bot"


def _result(states):
    for state in ("failed", "pending", "limited", "passed"):
        if state in states:
            return state
    return "pending"


def rabbit_clear(result, require_coderabbit=True):
    return require_coderabbit is False or result["rabbit"] in ("passed", "limited")


def _record(ci, rabbit, trusted, name, state, message):
    if not trusted:
        if name.lower() in ("coderabbit", "coderabbitai"):
            rabbit.append("pending")
        # 이름만 같은 검사는 CodeRabbit 응답으로 신뢰하지 않으며 일반 CI에 포함한다.
        if state not in ("neutral", "skipped"):
            ci.append({"success": "passed", "pending": "pending"}.get(state, "failed"))
    elif state == "pending":
        rabbit.append("pending")
    elif LIMIT.search(message):
        rabbit.append("limited")
    elif state in ("skipped", "neutral") or re.search(r"\bskip(?:ped|ping)?\b", message, re.I):
        rabbit.append("skipped")
    else:
        rabbit.append("passed" if state == "success" else "failed")


def _inspect(repo, number, sha, required_checks, thread_head=None, details=False):
    base = f"repos/{repo}"
    commit = f"{base}/commits/{sha}"
    ci, rabbit = [], []
    successful_checks = set()
    runs = _pages(commit + "/check-runs?filter=latest&per_page=100")
    ids = set()
    for page in runs:
        for run in page["check_runs"]:
            if run["head_sha"] != sha:
                raise ValueError("검사 커밋 불일치")
            ids.add(run["id"])
            state = run["conclusion"] if run["status"] == "completed" else "pending"
            output = run["output"] or {}
            app = (run["app"] or {}).get("slug")
            # 성공한 실제 Actions 검사 없이는 일반 상태 메시지만으로 CI를 통과시키지 않는다.
            if app == "github-actions" and state == "success":
                successful_checks.add(run["name"])
            _record(ci, rabbit, app == "coderabbitai",
                    run["name"], state, output.get("title") or "")
    if len(ids) != runs[-1]["total_count"]:
        raise ValueError("검사 누락")
    contexts = set()
    for status in _rows(commit + "/statuses"):  # GitHub returns newest first.
        name = status["context"].lower()
        if name in contexts:
            continue
        contexts.add(name)
        _record(ci, rabbit, _bot(status["creator"] or {}), name, status["state"],
                status["description"] or "")

    opinions = {}
    for review in _rows(f"{base}/pulls/{number}/reviews"):
        user = review["user"] or {}
        if review["state"] in ("CHANGES_REQUESTED", "APPROVED"):
            opinions[user["login"]] = review["state"]

    if not rabbit or set(rabbit) == {"skipped"}:
        for comment in _rows(f"{base}/issues/{number}/comments"):
            if _bot(comment["user"] or {}):
                body = comment["body"] or ""
                hashes = set(re.findall(r"\b[0-9a-f]{40}\b", body))
                if hashes == {sha} and re.search(
                        r"(?im)^(?:[#* ]*|<!-- This is an auto-generated comment: )"
                        r"(?:review )?rate limit(?:s)? (?:exceeded|reached|hit)\b", body):
                    rabbit = ["limited"]
    if "skipped" in rabbit:
        rabbit.append("pending")
    ci_details = {"ci_observed": bool(ci), "ci_pending": "pending" in ci}
    if not successful_checks or not set(required_checks).issubset(successful_checks):
        ci.append("pending")
    result = dict(ci=_result(ci), rabbit=_result(rabbit), threads=_threads(repo, number, thread_head or sha, all_threads=details),
                  changes_requested="CHANGES_REQUESTED" in opinions.values())
    if details:
        result.update(ci_details)
    return result


def inspect_pr(repo, number, sha, required_checks=(), *, thread_head=None, details=False):
    if (not isinstance(repo, str) or not isinstance(sha, str)
            or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[1-9]\d*", str(number))
            or not re.fullmatch(r"[a-f0-9]{40}", sha)):
        raise ValueError("잘못된 PR 식별자")
    try:
        if not isinstance(required_checks, (tuple, list)) or not all(isinstance(x, str) and x for x in required_checks):
            raise ValueError("필수 CI 검사 목록 오류")
        return _inspect(repo, number, sha, required_checks, thread_head, details)
    except (OSError, subprocess.SubprocessError, LookupError, ValueError, TypeError, AttributeError):
        raise ValueError("PR 피드백을 확인할 수 없습니다.") from None
