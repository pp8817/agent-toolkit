# 승인된 조직 Project에 저장소 이슈를 등록하고 상태만 동기화한다.
import re

from github_read import KEY, _api, _pages


LABEL_STATUS = {
    "agent:backlog": "Todo", "agent:ready": "Todo",
    "agent:working": "In Progress", "agent:review": "In Review",
    "agent:merge-ready": "In Review", "agent:blocked": "Blocked",
    "agent:done": "Done",
}
REQUIRED = set(LABEL_STATUS.values())

PROJECT_QUERY = """
query($owner:String!, $number:Int!, $after:String) {
  organization(login:$owner) { projectV2(number:$number) {
    id closed
    repositories(first:100) { pageInfo{hasNextPage} nodes{nameWithOwner} }
    workflows(first:100) { pageInfo{hasNextPage} nodes{name enabled} }
    fields(first:100) { pageInfo{hasNextPage} nodes {
      ... on ProjectV2SingleSelectField { id name isIssueField options{id name} }
    }}
    items(first:100, after:$after, archivedStates:[ARCHIVED, NOT_ARCHIVED]) { totalCount pageInfo{hasNextPage endCursor}
      nodes { id isArchived content{... on Issue{id}}
        fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}
      }
    }
  }}
}
"""
ADD = """
mutation($project:ID!, $issue:ID!) {
  addProjectV2ItemById(input:{projectId:$project,contentId:$issue}) {
    item{id isArchived content{... on Issue{id}}
         fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}}
  }
}
"""
UPDATE = """
mutation($project:ID!, $item:ID!, $field:ID!, $option:String!) {
  updateProjectV2ItemFieldValue(input:{projectId:$project,itemId:$item,
      fieldId:$field,value:{singleSelectOptionId:$option}}) {
    projectV2Item{id fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}}
  }
}
"""


def settings(config):
    project = config.get("project")
    repos = config.get("repos")
    if (not isinstance(project, dict) or not isinstance(project.get("owner"), str)
            or not re.fullmatch(r"[\w.-]+", project["owner"])
            or type(project.get("number")) is not int or project["number"] < 1
            or project.get("reverse_sync_disabled") is not True
            or not isinstance(repos, list) or not repos
            or not all(isinstance(r, str) and re.fullmatch(r"[\w.-]+/[\w.-]+", r)
                       and r.split("/")[0].lower() == project["owner"].lower() for r in repos)):
        raise ValueError("같은 조직의 Project와 대상 저장소, 역방향 자동화 비활성 확인값을 지정하세요.")
    return project, list(dict.fromkeys(repos))


def graphql(query, **variables):
    args = ["graphql", "-f", "query="+query]
    for k, v in variables.items():
        args.extend(("-F" if type(v) is int else "-f", f"{k}={v}"))
    response = _api(*args)
    if response.get("errors") or not isinstance(response.get("data"), dict):
        raise ValueError("GitHub Project GraphQL 응답 확인 필요")
    return response["data"]


def read_project(project, repos):
    items, after, identity = {}, None, None
    count = 0
    while True:
        args = dict(owner=project["owner"], number=project["number"])
        if after:
            args["after"] = after
        org = graphql(PROJECT_QUERY, **args)["organization"]
        current = (org or {}).get("projectV2")
        if not current or current["closed"]:
            raise ValueError("활성 조직 Project 확인 필요")
        links, fields, workflows = current["repositories"], current["fields"], current["workflows"]
        if workflows["pageInfo"]["hasNextPage"] or any(
                w["name"] == "Auto-close issue" and w["enabled"] for w in workflows["nodes"]):
            raise ValueError("Project의 이슈 자동 종료 워크플로를 먼저 끄세요.")
        if (links["pageInfo"]["hasNextPage"] or fields["pageInfo"]["hasNextPage"]
                or not set(repos) <= {x["nameWithOwner"] for x in links["nodes"]}):
            raise ValueError("설정된 저장소가 모두 Project에 연결됐는지 확인하세요.")
        field = [f for f in fields["nodes"] if f.get("name") == "Status"]
        if len(field) != 1 or field[0].get("isIssueField") or not REQUIRED <= {
                o["name"] for o in field[0]["options"]}:
            raise ValueError("Project 전용 Status 필드와 다섯 상태 옵션을 확인하세요.")
        meta = current["id"], field[0]["id"], {o["name"]: o["id"] for o in field[0]["options"]}
        if identity is not None and meta != identity:
            raise ValueError("조회 중 Project 설정이 변경됐습니다.")
        identity = meta
        page = current["items"]
        count += len(page["nodes"])
        for item in page["nodes"]:
            issue = (item.get("content") or {}).get("id")
            if issue:
                if issue in items:
                    raise ValueError("중복 Project 항목을 확인하세요.")
                items[issue] = item
        if not page["pageInfo"]["hasNextPage"]:
            if count != page["totalCount"]:
                raise ValueError("조회 중 Project 항목이 변경됐습니다. 다시 실행하세요.")
            return identity, items
        cursor = page["pageInfo"]["endCursor"]
        if not cursor or cursor == after:
            raise ValueError("Project 페이지 누락")
        after = cursor


def issue_key(repo, issue):
    if (issue.get("repository_url", "").split("/repos/")[-1] != repo
            or not isinstance(issue.get("number"), int) or not issue.get("node_id")
            or "pull_request" in issue or issue.get("state") not in ("open", "closed")):
        raise ValueError("이슈 저장소와 유형을 확인하세요.")
    return repo + "#" + str(issue["number"])


def read_issues(repos, keys=None):
    issues = {}
    if keys:
        for key in dict.fromkeys(keys):
            if not re.fullmatch(KEY, key) or key.split("#")[0] not in repos:
                raise ValueError("설정된 저장소의 이슈 번호만 지정하세요.")
            repo, number = key.split("#")
            issue = _api(f"repos/{repo}/issues/{number}")
            if issue_key(repo, issue) != key:
                raise ValueError("요청한 이슈와 조회 결과가 다릅니다.")
            issues[key] = issue
    else:
        for repo in repos:
            for issue in _pages(f"repos/{repo}/issues?state=all&per_page=100"):
                if "pull_request" not in issue:
                    issues[issue_key(repo, issue)] = issue
    return issues


def status(item):
    return ((item or {}).get("fieldValueByName") or {}).get("name")


def desired(issue, current):
    if issue["state"] == "closed":
        return "Done"
    states = {LABEL_STATUS[x["name"]] for x in issue["labels"] if x["name"] in LABEL_STATUS}
    if "Done" in states or len(states) > 1:
        raise ValueError("열린 이슈의 agent 상태 라벨을 먼저 확인하세요.")
    if states:
        return states.pop()
    # 상위 이슈와 수동 관리 중인 열린 이슈의 기존 상태를 보존한다.
    return current if current and current != "Done" else "Todo"


def reconcile(config, keys=None, dry_run=False, *, issues=None):
    project, repos = settings(config)
    reused = issues is not None
    if issues is None:
        issues = read_issues(repos, keys)
    else:
        # 정책 조회의 전체 이슈 목록을 쓰더라도 Project 변경 전에 출처와 범위를 검증한다.
        if not isinstance(issues, dict):
            raise ValueError("재사용 이슈 목록을 확인하세요.")
        seen = set()
        for key, issue in issues.items():
            if (not isinstance(key, str) or not re.fullmatch(KEY, key) or key.split("#")[0] not in repos
                    or not isinstance(issue, dict) or issue_key(key.split("#")[0], issue) != key
                    or not isinstance(issue["node_id"], str) or issue["node_id"] in seen
                    or not isinstance(issue.get("labels"), list) or not all(
                        isinstance(label, dict) and isinstance(label.get("name"), str) for label in issue["labels"])):
                raise ValueError("재사용 이슈 목록의 저장소와 식별자를 확인하세요.")
            seen.add(issue["node_id"])
        if keys:
            if not set(keys) <= issues.keys():
                raise ValueError("요청한 이슈가 재사용 목록에 없습니다.")
            issues = {key: issues[key] for key in dict.fromkeys(keys)}
    (project_id, field, options), items = read_project(project, repos)
    added = updated = archived = 0
    expected, failures = {}, []
    for key, issue in issues.items():
        issue_id = issue["node_id"]
        item = items.get(issue_id)
        if item and item["isArchived"]:
            archived += 1
            continue
        try:
            target = desired(issue, status(item))
        except ValueError:
            target = None
        if reused and not dry_run and (not item or target is None or status(item) != target):
            # 변경이 필요한 이슈만 직전에 새로 읽어 오래된 목록으로 상태를 쓰지 않는다.
            issue = read_issues(repos, [key])[key]
            if issue["node_id"] != issue_id:
                raise ValueError(f"{key} 이슈 식별자가 변경됐습니다.")
            try:
                target = desired(issue, status(item))
            except ValueError:
                target = None
        if target is None:
            failures.append(key)
        if not item:
            print(key, "Project 추가", target or "상태 확인 필요", flush=True)
            added += 1
            if dry_run:
                continue
            item = graphql(ADD, project=project_id, issue=issue_id)["addProjectV2ItemById"]["item"]
            if (item.get("content") or {}).get("id") != issue_id:
                raise ValueError(f"{key} 추가 결과 확인 필요")
            if item["isArchived"]:
                archived += 1
                continue
            if target is not None:
                # 동시에 등록된 항목이면 반환된 상태를 기준으로 다시 계산한다.
                target = desired(issue, status(item))
        if target is None:
            expected[issue_id] = None
            continue
        if status(item) != target:
            print(key, "Project 상태", target, flush=True)
            updated += 1
            if not dry_run:
                changed = graphql(UPDATE, project=project_id, item=item["id"], field=field,
                                  option=options[target])["updateProjectV2ItemFieldValue"]["projectV2Item"]
                if changed["id"] != item["id"] or status(changed) != target:
                    raise ValueError(f"{key} 상태 변경 확인 필요")
        expected[issue_id] = target
    if not dry_run and (added or updated):
        actual_meta, actual = read_project(project, repos)
        if actual_meta != (project_id, field, options) or any(
                i not in actual or actual[i]["isArchived"] or (target is not None and status(actual[i]) != target)
                for i, target in expected.items()):
            raise ValueError("Project 상태 재확인 필요. 최신 상태에서 다시 동기화하세요.")
    print(f"Project 이슈 {len(issues)}건, 추가 {added}건, 상태 변경 {updated}건, 보관 유지 {archived}건")
    if failures:
        raise ValueError("상태 라벨 확인 필요: " + ", ".join(failures))
