# AO 작업자의 독립 리뷰 증빙과 PR 검사 상태를 조정한다.
import json
import re
import secrets

from dispatch import ao, route, check_workers, review_prompt, can_park
from feedback import inspect_pr



def receipt(sid, ticket, number, head):
    turns = ao("session", "history", sid, "--limit", "1")["turns"]
    if not turns:
        return False
    content = turns[0]["agentResponse"].rstrip()
    return bool(re.fullmatch(r"REVIEWED " + re.escape(ticket) + " " + str(number)
                             + " " + re.escape(head) + r" [A-Za-z0-9_-]+",
                             content.splitlines()[-1] if content else ""))


def reconcile_workers(rows, policy, active, digest, limit, save, *, followup=True, required_ci=None, eligible=None):
    """기존 예약은 유지한다. 자동 반응 가능한 세션은 유휴 상태에도 슬롯을 점유한다."""
    if type(limit) is not int or not 0 <= limit <= 4:
        raise ValueError("동시 실행 상한은 0부터 4까지")
    if not any(r.get("run") for r in policy.values()):
        return
    check_workers(policy, active, can_park)
    for key, rules in policy.items():
        run = rules.get("run")
        sid = rules.get("claim") or rules.get("parked") or (run or {}).get("session")
        if not run or not sid or rules.get("pending"):
            continue
        row = rows[key]
        if run["approval"] != digest(row | {"head": ""}, rules):
            rules["hold"] = "승인된 작업 범위 변경"
            continue
        _, _, _, base, branch = route(key, rules)
        if row["pr"] in ("closed", "merged"):
            if sid not in active and row["pr"] == "merged":
                rules.pop("claim", None)
                rules.pop("parked", None)
            continue
        if row["pr"] not in ("draft", "open") or row["hold"] or row.get("base") != base or row.get("branch") != branch:
            continue
        head, number = row["head"], row.get("number")
        if not number or not re.fullmatch(r"[0-9a-f]{40}", head):
            continue
        session = active.get(sid)
        if session and session.get("activity") != "idle":
            continue
        repo = key.split("#")[0]
        result = inspect_pr(repo, number, head, (required_ci or {}).get(repo, ()))
        reviewed = (rules.get("reviewed") == digest(row, rules) and
                    run.get("review_ticket") == run["ticket"] and run.get("review_number") == number) or receipt(sid, run["ticket"], number, head)
        actionable = result["ci"] == "failed" or bool(result["threads"])
        if followup and rules.get("parked") and session is not None and rules["launch"].get("followup") and actionable:
            if not reviewed or row["closed"]:
                rules["hold"] = "현재 PR의 독립 검토 증빙 또는 열린 이슈 확인 필요"
                continue
            if (eligible is not None and key not in eligible or
                    any(r.get("pending") for r in policy.values()) or rules.get("failures", 0) >= 2):
                continue
            if not can_park(sid):
                raise ValueError("대기 세션 자동 반응 설정 변경")
            if rules.get("hold") or run.get("attempts", 0) >= 2:
                rules.setdefault("hold", "자동 수정 반복 한도에 도달. 수동 확인 필요")
                continue
            resources = set(rules["resources"])
            if any(other != key and (r.get("claim") or r.get("prepared") or r.get("parked")
                                    or rows[other]["pr"] in ("open", "draft"))
                   and (not r.get("resources") or resources.intersection(r["resources"]))
                   for other, r in policy.items()):
                continue
            if sum(bool(r.get("claim")) for r in policy.values()) >= limit:
                continue
            fingerprint = json.dumps([head, result["ci"], result["threads"]], sort_keys=True)
            if run.get("last_feedback") == fingerprint:
                rules["hold"] = "수정 요청 이후 동일한 검사 또는 리뷰가 미해결"
                continue
            run["last_feedback"] = fingerprint
            run["ticket"] = secrets.token_hex(16)
            run["attempts"] = run.get("attempts", 0) + 1
            rules["claim"] = rules.pop("parked")
            rules["pending"] = True
            save()
            ao("send", "--session", sid, "--client-message-id", run["ticket"], "--message",
               f"승인된 이슈 {key}의 PR #{number}, 현재 HEAD {head}의 CI 실패와 리뷰 지적을 직접 확인하라. "
               "승인 범위 안의 결함만 수정한다. 미해결 지적과 확인 결과를 보고한다. "
               "초안 해제, 병합, 배포 금지. " + review_prompt(rules))
            rules.pop("pending")
            save()
            continue
        if not reviewed:
            continue
        rules["reviewed"] = digest(row, rules)
        run["review_ticket"] = run["ticket"]
        run["review_number"] = number
        rules["feedback"] = {"head": head, **result}
        row["worker_idle"] = True
        row["feedback_ok"] = (result["rabbit"] in ("passed", "limited")
                              and result["ci"] == "passed")
        if result["rabbit"] == "limited":
            # 기존 CI 실패와 실제 미해결 리뷰는 별도의 차단 조건으로 남는다.
            row["checks_ok"] = result["ci"] == "passed"
        if result["threads"] or result["changes_requested"]:
            row["review_clear"] = False
        if session is None:
            rules.pop("claim", None)
            rules.pop("parked", None)
        elif rules.get("claim") and can_park(sid):
            rules["parked"] = rules.pop("claim")
        # AO의 기본 후속 검사가 켜진 작업은 직접 중복 메시지를 보내거나 슬롯을 반환하지 않는다.
