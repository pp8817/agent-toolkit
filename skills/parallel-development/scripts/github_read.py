# GitHub 이슈와 실제 선행 관계, PR 최신 커밋의 검사 상태를 읽는다.
import json
import re
import subprocess

KEY = r"[\w.-]+/[\w.-]+#[1-9]\d*"
PR_QUERY = """
defaultBranchRef{name}
pullRequests(first:50, after:$after, orderBy:{field:UPDATED_AT,direction:DESC}){
 pageInfo{hasNextPage endCursor}
 nodes{number state isDraft reviewDecision
 reviewThreads(first:50){totalCount nodes{isResolved}} headRefName headRefOid baseRefName headRepository{nameWithOwner}
 closingIssuesReferences(first:50){totalCount nodes{repository{nameWithOwner} number}}
 commits(last:1){nodes{commit{oid statusCheckRollup{state}}}}}}
"""


def _api(*args):
    return json.loads(subprocess.check_output(["gh", "api", *args], text=True))


def _pages(path):
    pages = _api("--paginate", "--slurp", path)
    if not pages or not all(isinstance(p, list) for p in pages):
        raise ValueError("GitHub 목록 조회 불완전")
    return [x for page in pages for x in page]


def _key(node):
    return node["repository"]["nameWithOwner"] + "#" + str(node["number"])


def _read_repo(repo, targets, matches, rows, namespace=None, inventory=None):
    owner, name = repo.split("/")
    prefix = repo + "#"
    wanted = {key for key in targets if key.startswith(prefix)}
    if wanted or inventory is not None:
        for issue in _pages(f"repos/{repo}/issues?state=all&per_page=100"):
            if "pull_request" in issue:
                continue
            key = prefix + str(issue["number"])
            if inventory is not None:
                if key in inventory:
                    raise ValueError("중복 이슈 목록. 다시 조회하세요.")
                inventory[key] = issue
            if key not in wanted:
                continue
            count = issue.get("issue_dependencies_summary", {}).get("total_blocked_by")
            blockers = [] if count == 0 else _pages(
                f"repos/{repo}/issues/{issue['number']}/dependencies/blocked_by?per_page=100")
            requires = [b["repository_url"].split("/repos/")[-1] + "#" + str(b["number"])
                        for b in blockers]
            if count is not None and len(set(requires)) != count:
                raise ValueError(f"{key} 선행 관계 재조회 필요")
            body = issue["body"] or ""
            declared = {ref for line in body.splitlines()
                        if re.match(r"^\s*-\s*선행 작업\s*[—–:-]", line)
                        for ref in re.findall(KEY, line)}
            rows[key] = dict(requires=requires, closed=issue["state"] == "closed",
                             pr="none", head="", checks_ok=False,
                             labels=[x["name"] for x in issue["labels"]], body=body, title=issue["title"], key=key,
                             hold=bool(declared.difference(requires)))
    numbers = [key.split("#")[1] for key in sorted(wanted)]
    cursor = None
    while True:
        fields = " ".join("i%s:issue(number:%s){parent{repository{nameWithOwner} number} "
                          "subIssues(first:1){totalCount}}" % (n, n) for n in numbers[:100])
        query = ('query($owner:String!, $name:String!, $after:String){repository(owner:$owner,'
                 'name:$name){' + PR_QUERY + fields + '}}')
        args = ["graphql", "-f", "query="+query, "-f", "owner="+owner, "-f", "name="+name]
        if cursor:
            args += ["-f", "after="+cursor]
        reply = _api(*args)
        if reply.get("errors"):
            raise ValueError("GitHub GraphQL 조회 실패")
        data = reply["data"]["repository"]
        for n in numbers[:100]:
            info = data["i"+n]
            row = rows[prefix+n]
            row["parent"] = _key(info["parent"]) if info["parent"] else ""
            row["hold"] |= info["subIssues"]["totalCount"] > 0
        numbers = numbers[100:]
        page = data["pullRequests"]
        for pr in page["nodes"]:
            linked = pr["closingIssuesReferences"]
            if linked["totalCount"] != len(linked["nodes"]):
                raise ValueError("연결 이슈 목록이 잘렸습니다.")
            keys = {_key(node) for node in linked["nodes"]}
            suffix = rf"(?:{re.escape(namespace)}-)?" if namespace else ""
            branch = re.fullmatch(r"[a-z][a-z0-9-]*/" + suffix + r"([1-9]\d*)", pr["headRefName"])
            same = (pr["headRepository"] or {}).get("nameWithOwner") == repo
            if branch and same:
                keys.add(prefix + branch[1])
            for key in keys & targets:
                matches[key].append((pr, same and pr["baseRefName"] in
                                     ("develop", data["defaultBranchRef"]["name"])))
        if not page["pageInfo"]["hasNextPage"]:
            if numbers:
                raise ValueError("한 저장소에서 한 번에 100개 이하만 확인하세요.")
            break
        after = page["pageInfo"]["endCursor"]
        if not after or after == cursor:
            raise ValueError("PR 페이지 누락")
        cursor = after


def collect(repos, targets, namespaces=None, *, issue_inventory=None):
    if issue_inventory is not None and not isinstance(issue_inventory, dict):
        raise ValueError("이슈 목록의 자료형을 확인하세요.")
    targets = set(targets)
    if not all(re.fullmatch(KEY, k) for k in targets):
        raise ValueError("잘못된 이슈 키")
    rows, matches = {}, {key: [] for key in targets}
    inventory = {} if issue_inventory is not None else None
    for repo in dict.fromkeys(repos):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise ValueError("잘못된 저장소")
        _read_repo(repo, targets, matches, rows, (namespaces or {}).get(repo), inventory)
    if set(rows) != targets:
        raise ValueError("조회하지 못한 이슈 " + str(targets.difference(rows)))
    for key, found in matches.items():
        if not found:
            continue
        row = rows[key]
        found.sort(key=lambda p: p[0]["state"] != "OPEN")
        pr, valid = found[0]
        state = pr["state"].lower()
        row["pr"] = "draft" if state == "open" and pr["isDraft"] else state
        row.update(number=pr.get("number"), branch=pr["headRefName"], base=pr["baseRefName"],
                   closing_issues=sorted(_key(node) for node in pr["closingIssuesReferences"]["nodes"]))
        row["head"] = pr["headRefOid"] or ""
        row["hold"] |= len(found) != 1 or not valid or not row["head"]
        threads = pr["reviewThreads"]
        row["unresolved_threads"] = any(not t["isResolved"] for t in threads["nodes"])
        row["threads_clear"] = (threads["totalCount"] == len(threads["nodes"])
                                and all(t["isResolved"] for t in threads["nodes"]))
        row["review_decision"] = pr["reviewDecision"]
        row["review_clear"] = pr["reviewDecision"] in (None, "APPROVED") and row["threads_clear"]
        commits = pr["commits"]["nodes"]
        if len(commits) == 1 and commits[0]["commit"]["oid"] == row["head"]:
            checks = commits[0]["commit"]["statusCheckRollup"]
            row["checks_ok"] = bool(not row["hold"] and checks and checks["state"] == "SUCCESS")
        else:
            row["hold"] = True
    if issue_inventory is not None:
        # 전체 이슈, 선행 관계, PR 조회가 완료되어야 이번 목록을 공개한다.
        issue_inventory.clear()
        issue_inventory.update(inventory)
    return rows
