# 명시 승인된 대기 PR의 검증, 병합 및 결과 복구를 조정한다.
import json
import re
import subprocess
from urllib.parse import quote

from dispatch import archived, can_park, check_workers, issue_ref, route, session_info, workspace_head_matches, workers, ao
from engine import evaluate
from feedback import inspect_pr, rabbit_clear
from github_read import collect


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", path], text=True, timeout=60))


def command(*args):
    subprocess.run(["gh", *args], check=True, timeout=120, stdin=subprocess.DEVNULL)


def snapshot(repo, number):
    pr = api(f"repos/{repo}/pulls/{number}")
    return dict(number=pr["number"], head=pr["head"]["sha"], base_sha=pr["base"]["sha"],
                branch=pr["head"]["ref"], base=pr["base"]["ref"],
                head_repo=(pr["head"]["repo"] or {}).get("full_name"), base_repo=pr["base"]["repo"]["full_name"],
                state=pr["state"], draft=pr["draft"], merged=pr["merged"], merge_sha=pr["merge_commit_sha"],
                mergeable=pr["mergeable"], merge_state=pr["mergeable_state"], auto_merge=pr["auto_merge"])


def identity(pr, repo, row):
    return (pr["number"], pr["head"], pr["branch"], pr["base"], pr["head_repo"], pr["base_repo"]) == (
        row["number"], row["head"], row["branch"], row["base"], repo, repo)


def enabled(config, rules):
    run = rules.get("run", {})
    return (config.get("auto_merge") is True and rules.get("merge_approval") is not None
            and rules["merge_approval"] == run.get("approval") and rules.get("launch", {}).get("publish") == "draft")


def valid_resources(resources):
    return isinstance(resources, list) and bool(resources) and all(isinstance(r, str) and r.strip() == r and r for r in resources)


def resources_clear(key, rows, policy):
    resources = policy[key].get("resources")
    if not valid_resources(resources):
        return False
    return not any(other != key and (r.get("claim") or r.get("parked") or r.get("prepared")
                                    or rows[other]["pr"] in ("open", "draft"))
                   and (not valid_resources(r.get("resources")) or set(resources).intersection(r["resources"]))
                   for other, r in policy.items())


def assigned(key, rules, row):
    repo, _, project, base, branch = route(key, rules)
    sid = rules.get("parked")
    if not sid or sid != rules["run"].get("session") or row["base"] != base or row["branch"] != branch:
        return False
    session = session_info(sid)
    if (session.get("id") != sid or session.get("projectId") != project or session.get("issueId") != issue_ref(key, rules)
            or session.get("branch") != branch or session.get("isTerminated") is not False
            or not any(p.get("url") == f"https://github.com/{repo}/pull/{row['number']}" and p.get("state") in ("open", "draft")
                       for p in session.get("prs", [])) or not can_park(sid)):
        return False
    if rules["launch"].get("namespace"):
        return workspace_head_matches(session, key, row["head"])
    info = ao("project", "get", project)["project"]
    host = "github.com"
    allowed = {prefix + repo + suffix for prefix in (f"git@{host}:", f"https://{host}/") for suffix in ("", ".git")}
    return (info.get("repo") in allowed
            and session.get("branchState", {}).get("head") == row["head"]
            and session.get("branchState", {}).get("unpushed") == 0)


def target_ci(repo, pr, required):
    """HEAD가 base를 포함하거나 현재 두 부모의 시험 병합 커밋에 CI 증빙이 있어야 한다."""
    base, head, test = pr["base_sha"], pr["head"], pr["merge_sha"]
    if not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (base, head, test)):
        return "pending"
    comparison = api(f"repos/{repo}/compare/{base}...{head}")
    contains_base = comparison["merge_base_commit"]["sha"] == base
    parents = api(f"repos/{repo}/git/commits/{test}")["parents"]
    if [p["sha"] for p in parents] != [base, head]:
        return "pending"
    integrated = inspect_pr(repo, pr["number"], test, required, thread_head=head, details=True)
    if contains_base and integrated["ci"] == "pending" and not integrated["ci_observed"]:
        return "head"
    return integrated["ci"]


def direct_merge_allowed(repo, number, head):
    owner, name = repo.split("/")
    query = """query($owner:String!, $name:String!, $number:Int!){repository(owner:$owner,name:$name){
      pullRequest(number:$number){headRefOid isMergeQueueEnabled isInMergeQueue}}}"""
    response = json.loads(subprocess.check_output(["gh", "api", "graphql", "-f", "query="+query,
                                                   "-f", "owner="+owner, "-f", "name="+name,
                                                   "-F", f"number={number}"], text=True, timeout=60))
    pr = response["data"]["repository"]["pullRequest"]
    return (not response.get("errors") and pr["headRefOid"] == head
            and pr["isMergeQueueEnabled"] is False and pr["isInMergeQueue"] is False)


def ci_clear(result, integrated):
    return (result["ci"] != "failed" and not result.get("ci_pending", False)
            and (integrated == "passed" or (integrated == "head" and result["ci"] == "passed")))


def feedback_clear(result, draft, integrated, require_coderabbit=True):
    return (ci_clear(result, integrated) and not result["threads"] and not result["changes_requested"]
            and (draft or rabbit_clear(result, require_coderabbit)))


def finish(key, rules, row, digest, save):
    """병합 의도가 디스크에 남은 경우에만 종료/완료 기록을 복구한다."""
    event = rules["merge_attempt"]
    repo, number = key.split("#")
    pr = snapshot(repo, event["number"])
    if (row["pr"] != "merged" or row["hold"] or set(row["closing_issues"]).difference({key})
            or not identity(pr, repo, row) or not pr["merged"]
            or pr["head"] != event["head"] or pr["base"] != event["base"] or pr["branch"] != event["branch"]
            or rules["run"]["approval"] != digest(row | {"head": ""}, rules)):
        return False
    commit = api(f"repos/{repo}/git/commits/{pr['merge_sha']}")
    if ([p["sha"] for p in commit["parents"]] != [event["base_sha"], event["head"]]
            or commit["tree"]["sha"] != event["tree"]):
        rules["hold"] = "실제 병합 부모 또는 파일 트리가 검증 대상과 다름. 수동 완료 확인 필요"
        save()
        return False
    if not row["closed"]:
        command("issue", "close", number, "--repo", repo)
        return True  # 다음 최신 조회에서 실제 종료 확인
    if (rules.get("claim") or rules.get("parked") or event["session"] != rules["run"].get("session")
            or not archived(key, rules, event["session"], event["number"])):
        return False  # 기존 lifecycle의 AO 아카이브 확인을 기다린다.
    rules["evidence"] = {"pr": event["number"], "head": event["head"], "base": event["base_sha"],
                         "merge": pr["merge_sha"], "tree": event["tree"], "review_ticket": event["review_ticket"],
                         "ci": event["ci"], "ci_sha": event["ci_sha"]}
    if "require_coderabbit" in event:
        rules["evidence"].update(require_coderabbit=event["require_coderabbit"], rabbit=event["rabbit"])
    rules["verified"] = digest(row, rules)
    event["completed"] = True
    save()
    return False


def cycle(config, rows, digest, assemble, save, *, refresh=None):
    """정책 잠금 안에서만 호출한다. 저장소별 한 건의 병합 시도 후 재조회한다."""
    if config.get("auto_merge") is not True:
        return False
    policy = config["items"]
    if refresh is None:
        refresh = lambda: collect(config["repos"], policy, config.get("workspace", {}).get("namespaces"))
    require_coderabbit = config.get("require_coderabbit") is not False
    changed = False
    touched = set()
    for key, rules in policy.items():
        if not enabled(config, rules) or rules.get("hold") or rules.get("pending"):
            continue
        repo = key.split("#")[0]
        row = rows[key]
        event = rules.get("merge_attempt")
        if event and row["pr"] == "merged" and not event.get("completed"):
            # 종료된 이슈가 아카이브 대기 중이면 실제 병합 결과만 검증한다.
            if not row["closed"] or not (rules.get("claim") or rules.get("parked")):
                row = refresh()[key]
            changed |= finish(key, rules, row, digest, save)
            continue
        if repo in touched or row["pr"] not in ("draft", "open") or not rules.get("parked"):
            continue
        # 최초 전체 조회로 후보를 선별하고 실제 변경 직전만 전체 안전 조건을 재확인한다.
        for phase in range(2):
            if (row["pr"] not in ("draft", "open") or row["closed"] or row["hold"]
                    or set(row["closing_issues"]).difference({key})):
                break
            if (any(r.get("pending") for r in policy.values()) or not resources_clear(key, rows, policy)
                    or sum(bool(r.get("claim")) for r in policy.values()) > config["limit"]
                    or evaluate(assemble(rows, policy), config["limit"])[key]["state"] not in ("review", "merge-ready")):
                break
            check_workers(policy, workers(policy, config.get("workspace", {}).get("project")))
            run = rules["run"]
            if (run["approval"] != digest(row | {"head": ""}, rules) or rules.get("reviewed") != digest(row, rules)
                    or run.get("review_ticket") != run.get("ticket") or run.get("review_number") != row["number"]
                    or not assigned(key, rules, row)):
                break
            required = config.get("required_ci", {}).get(repo)
            if not isinstance(required, list) or not required:
                break
            pr = snapshot(repo, row["number"])
            if not identity(pr, repo, row) or pr["state"] != "open" or pr["merged"] or pr.get("auto_merge") or pr["draft"] != (row["pr"] == "draft"):
                break
            result = inspect_pr(repo, row["number"], row["head"], required, details=True)
            integrated = target_ci(repo, pr, required) if pr["mergeable"] is True else "pending"
            if (not feedback_clear(result, pr["draft"], integrated, require_coderabbit) or not row.get("threads_clear")
                    or row.get("review_decision") == "CHANGES_REQUESTED"
                    or (not pr["draft"] and not row.get("review_clear"))):
                print("자동 병합 보류", key, "CI 또는 리뷰 대기", flush=True)
                break
            if pr["draft"]:
                if pr["mergeable"] is not True or phase:
                    break
                ready = {"number": pr["number"], "head": pr["head"]}
                if rules.get("ready_attempt") == ready:
                    print("이전 초안 해제 시도 확인 필요", key, flush=True)
                    break
                latest = refresh()
                if (latest[key] != row or not resources_clear(key, latest, policy)
                        or evaluate(assemble(latest, policy), config["limit"])[key]["state"] not in ("review", "merge-ready")
                        or not assigned(key, rules, row)):
                    break
                if not require_coderabbit:
                    result = inspect_pr(repo, row["number"], row["head"], required, details=True)
                    integrated = target_ci(repo, pr, required)
                    if not feedback_clear(result, True, integrated, require_coderabbit):
                        break
                if snapshot(repo, row["number"]) != pr:
                    break
                rules["ready_attempt"] = ready
                save()
                command("pr", "ready", str(row["number"]), "--repo", repo)
                changed = True
                touched.add(repo)
                if require_coderabbit:
                    break  # 기본 정책에서는 다음 주기에 봇 결과를 확인한다.
                # 실제 ready 전환을 즉시 확인한 뒤 동일한 병합 검증 흐름을 다시 거친다.
                rows = refresh()
                row = rows[key]
                if row["pr"] != "open" or row.get("number") != ready["number"] or row["head"] != ready["head"]:
                    break
                continue
            if pr["mergeable"] is not True or (pr["merge_state"] != "clean" and not
                    (pr["merge_state"] == "unstable" and (not require_coderabbit or result["rabbit"] == "limited"))):
                break
            # 큐 등록이나 GitHub 자체 자동 병합은 승인된 동기 병합과 다른 수명 주기를 가진다.
            if (not direct_merge_allowed(repo, row["number"], row["head"])
                    or any(rule["type"] == "merge_queue" for rule in api(f"repos/{repo}/rules/branches/{quote(pr['base'], safe='')}"))):
                break
            if event and all(event.get(field) == pr[field] for field in ("number", "head", "base_sha")):
                print("이전 병합 시도 결과 확인 필요", key, flush=True)
                break
            test_commit = api(f"repos/{repo}/git/commits/{pr['merge_sha']}")
            if [p["sha"] for p in test_commit["parents"]] != [pr["base_sha"], pr["head"]]:
                break
            tree = test_commit["tree"]["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", tree):
                break
            latest = refresh()
            if (latest[key] != row or not resources_clear(key, latest, policy)
                    or evaluate(assemble(latest, policy), config["limit"])[key]["state"] not in ("review", "merge-ready")
                    or not assigned(key, rules, row) or not direct_merge_allowed(repo, row["number"], row["head"])):
                break
            if not require_coderabbit:
                # 봇의 비통과 상태가 다른 검사 변화를 집계 상태에서 가릴 수 있다.
                result = inspect_pr(repo, row["number"], row["head"], required, details=True)
                integrated = target_ci(repo, pr, required)
                if not feedback_clear(result, False, integrated, require_coderabbit):
                    break
            if snapshot(repo, row["number"]) != pr:
                break
            rules["merge_attempt"] = {field: pr[field] for field in ("number", "head", "base", "base_sha", "branch")}
            rules["merge_attempt"].update(review_ticket=run["ticket"], ci=required, session=run["session"], tree=tree,
                                          ci_sha=pr["merge_sha"] if integrated == "passed" else pr["head"],
                                          require_coderabbit=require_coderabbit, rabbit=result["rabbit"])
            save()  # 응답 유실 시 실제 원격 결과를 먼저 대조한다.
            touched.add(repo)
            command("pr", "merge", str(row["number"]), "--repo", repo, "--merge", "--match-head-commit", pr["head"])
            after = snapshot(repo, row["number"])
            if not after["merged"] or not identity(after, repo, row):
                raise ValueError(f"{key} 실제 병합 결과 확인 필요")
            changed = True
            break
    return changed
