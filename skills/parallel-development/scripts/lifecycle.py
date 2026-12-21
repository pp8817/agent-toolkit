# AO 작업자의 독립 리뷰 증빙과 PR 검사 상태를 조정한다.
import json
import re
import secrets

from dispatch import ao, route, check_workers, review_prompt, can_park, archived, pause_worker, park_native_worker, resume_worker
from feedback import inspect_pr, rabbit_clear
from auto_merge import snapshot, identity, target_ci, ci_clear



def receipt(sid, ticket, number, head):
    turns = ao("session", "history", sid, "--limit", "1")["turns"]
    if not turns:
        return False
    content = turns[0]["agentResponse"].rstrip()
    return bool(re.fullmatch(r"REVIEWED " + re.escape(ticket) + " " + str(number)
                             + " " + re.escape(head) + r" (?:[A-Za-z0-9_-]+|/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*)",
                             content.splitlines()[-1] if content else ""))


def send_feedback(key, rules, sid, number, head, save, *, integration=False):
    run = rules["run"]
    run["ticket"] = secrets.token_hex(16)
    rules["pending"] = True
    save()
    extra = "현재 base와의 실제 병합 충돌 또는 최신 시험 병합 CI 실패도 확인하고 필요한 수정만 수행한다. " if integration else ""
    ao("send", "--steer", "--session", sid, "--client-message-id", run["ticket"], "--message",
       f"승인된 이슈 {key}의 PR #{number}, 현재 HEAD {head}의 CI 실패와 리뷰 지적을 직접 확인하라. " + extra +
       "승인 범위 안의 결함만 수정한다. 미해결 지적과 확인 결과를 보고한다. "
       "초안 해제, 병합, 배포 금지. " + review_prompt(rules))
    rules.pop("pending")
    save()


ATTENTION_HOLD = "PR 게시 전 작업자 응답 대기. 최신 AO 채팅 확인 필요"


def check_attention(key, rules, session, row):
    """PR 생성 전 유휴 또는 입력 대기 작업을 한 번만 보고한다."""
    run = rules["run"]
    if row["pr"] != "none" or session and (session.get("activity") == "active" or session.get("prs")):
        run.pop("attention", None)
        if rules.get("hold") == ATTENTION_HOLD:
            rules.pop("hold")
        return
    sid = rules.get("claim")
    if not sid:
        return
    session = session or {}
    activity = session.get("activity", "missing")
    status = session.get("status")
    waiting = activity in ("waiting", "waiting_for_input", "needs_input", "blocked", "missing", "exited", "awaiting_input", "awaiting_approval") or status in (
        "waiting", "needs_input", "needs-input", "blocked", "stuck", "error")
    if activity != "idle" and not waiting:
        return
    turns = ao("session", "history", sid, "--limit", "1")["turns"] if session else []
    latest = turns[0] if turns else {}
    if not waiting and not latest.get("agentResponse"):
        return
    event = {"session": sid, "activity": activity, "status": status, "at": latest.get("at")}
    if run.get("attention") == event:
        return
    run["attention"] = event
    rules.setdefault("hold", ATTENTION_HOLD)
    print("총괄 확인 필요", key, sid, "AO 채팅 또는 승인 대기", flush=True)


def reconcile_workers(rows, policy, active, digest, limit, save, *, followup=True, required_ci=None, eligible=None, pause=False, native=False, merge_keys=(), require_coderabbit=True):
    """Board 세션을 유지하고 실행 중 또는 자동 반응 가능한 작업만 슬롯에 포함한다."""
    if type(limit) is not int or not 0 <= limit <= 4:
        raise ValueError("동시 실행 상한은 0부터 4까지")
    if not any(r.get("run") for r in policy.values()):
        return
    if native:
        # 외부에서 대기 세션을 재개했거나 상태를 확인할 수 없으면 슬롯을 복원한다.
        for rules in policy.values():
            sid = rules.get("parked")
            if sid and (not pause or sid not in active or
                        active[sid].get("activity") not in ("idle", "exited") or not can_park(sid)):
                rules["claim"] = rules.pop("parked")
        if not pause:
            followup = False
    if sum(bool(r.get("claim")) for r in policy.values()) > limit:
        save()
        raise ValueError("실행 상한 초과. 대기 세션의 외부 재개 여부 확인 필요")
    check_workers(policy, active, can_park)
    for key, rules in policy.items():
        run = rules.get("run")
        sid = rules.get("claim") or rules.get("parked") or (run or {}).get("session")
        if not run or not sid or rules.get("pending"):
            continue
        row = rows[key]
        if not native:
            check_attention(key, rules, active.get(sid), row)
        _, _, _, base, branch = route(key, rules)
        if row["pr"] in ("closed", "merged"):
            if (row["pr"] == "merged" and not row["hold"] and row.get("base") == base
                    and row.get("branch") == branch and (rules.get("claim") or rules.get("parked"))
                    and sid not in active):
                try:
                    confirmed = archived(key, rules, sid, row["number"])
                except RuntimeError:
                    if not native or rules["launch"].get("namespace"):
                        raise
                    print("기존 프로젝트 아카이브 확인 필요", key, sid, flush=True)
                    continue
                if confirmed:
                    rules.pop("claim", None)
                    rules.pop("parked", None)
                    if rules.get("hold") == "PR이 열린 상태에서 AO 세션이 사라짐. Board와 세션 상태 재확인 필요":
                        rules.pop("hold")
            continue
        if run["approval"] != digest(row | {"head": ""}, rules):
            rules["hold"] = "승인된 작업 범위 변경"
            continue
        if row["pr"] not in ("draft", "open") or row["hold"] or row.get("base") != base or row.get("branch") != branch:
            continue
        head, number = row["head"], row.get("number")
        if not number or not re.fullmatch(r"[0-9a-f]{40}", head):
            continue
        session = active.get(sid)
        if session is None:
            if native and not rules["launch"].get("namespace"):
                # 다른 프로젝트에서 유지 중인 기존 PR은 통합 총괄의 세션 조회 범위 밖일 수 있다.
                continue
            if rules.get("claim") or rules.get("parked"):
                rules.setdefault("hold", "PR이 열린 상태에서 AO 세션이 사라짐. Board와 세션 상태 재확인 필요")
            continue
        if rules.get("hold") == "PR이 열린 상태에서 AO 세션이 사라짐. Board와 세션 상태 재확인 필요":
            rules.pop("hold")
        if session.get("activity") not in ("idle", "exited"):
            continue
        repo = key.split("#")[0]
        result = inspect_pr(repo, number, head, (required_ci or {}).get(repo, ()),
                            details=require_coderabbit is False)
        reviewed = (rules.get("reviewed") == digest(row, rules) and
                    run.get("review_ticket") == run["ticket"] and run.get("review_number") == number) or receipt(sid, run["ticket"], number, head)
        conflict = False
        integrated = None
        target_failed = False
        integration_followup = (followup and key in merge_keys and rules["launch"].get("followup")
                                and (rules.get("parked") or run.get("resume_needs_check")))
        if integration_followup or require_coderabbit is False:
            pr = snapshot(repo, number)
            if not identity(pr, repo, row) or pr["state"] != "open":
                continue
            required = (required_ci or {}).get(repo)
            if key in merge_keys and pr["mergeable"] is True and required:
                integrated = target_ci(repo, pr, required)
            if integration_followup:
                conflict = pr["mergeable"] is False and pr["merge_state"] == "dirty"
                target_failed = integrated == "failed"
        actionable = (conflict or target_failed or result["ci"] == "failed" or bool(result["threads"]) or
                      result["changes_requested"] or row.get("unresolved_threads", False))
        if run.get("resume_needs_check") and (not native or pause):
            if not followup:
                continue
            if not actionable:
                run.pop("resume_needs_check")
            elif (rules.get("claim") == sid and session.get("activity") == "idle"
                  and reviewed and not row["closed"] and not rules.get("hold")
                  and (eligible is None or key in eligible)
                  and not any(r.get("pending") for r in policy.values())):
                # Resume가 먼저 시작한 AO 턴이 끝났으나 여전히 피드백이 있다.
                # 동일 작업의 두 번째 수정을 현재 승인 범위와 HEAD를 다시 확인하고 요청한다.
                run.pop("resume_needs_check")
                if run.get("attempts", 0) >= 2:
                    rules["hold"] = "자동 수정 반복 한도에 도달. 수동 확인 필요"
                else:
                    run["attempts"] += 1
                    send_feedback(key, rules, sid, number, head, save, integration=conflict or target_failed)
                    continue
            else:
                rules.setdefault("hold", "재개 후 현재 PR의 검토 증빙 또는 실행 상태 확인 필요")
                continue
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
            feedback = [head, result["ci"], result["threads"], result["changes_requested"],
                        row.get("unresolved_threads", False)]
            if conflict or target_failed:
                feedback.append([pr["base_sha"], conflict, target_failed])
            fingerprint = json.dumps(feedback, sort_keys=True)
            if run.get("last_feedback") == fingerprint:
                rules["hold"] = "수정 요청 이후 동일한 검사 또는 리뷰가 미해결"
                continue
            run["last_feedback"] = fingerprint
            run["attempts"] = run.get("attempts", 0) + 1
            rules["claim"] = rules.pop("parked")
            rules["pending"] = True
            save()
            if native and pause and not can_park(sid):
                rules["hold"] = "후속 수정 예약 후 외부 세션 활동 감지. 수동 확인 필요"
                rules.pop("pending")
                save()
                continue
            if session.get("activity") == "exited":
                activity = resume_worker(sid)
                if activity not in ("idle", "active"):
                    raise ValueError("AO 재개 결과 확인 필요. 예약 유지")
                # 다음 조정 때 네이티브 피드백 진행과 실제 원격 상태를 먼저 확인한다.
                run["resume_needs_check"] = True
                rules.pop("pending")
                save()
                continue
            send_feedback(key, rules, sid, number, head, save, integration=conflict or target_failed)
            continue
        if not reviewed:
            continue
        rules["reviewed"] = digest(row, rules)
        run["review_ticket"] = run["ticket"]
        run["review_number"] = number
        rules["feedback"] = {"head": head, **result}
        row["worker_idle"] = True
        ci_ok = result["ci"] == "passed"
        if require_coderabbit is False:
            if integrated is not None:
                ci_ok = ci_clear(result, integrated)
            ci_ok = ci_ok and pr["mergeable"] is True and pr["merge_state"] in ("clean", "unstable")
        row["feedback_ok"] = rabbit_clear(result, require_coderabbit) and ci_ok
        if require_coderabbit is False or result["rabbit"] == "limited":
            # 기존 CI 실패와 실제 미해결 리뷰는 별도의 차단 조건으로 남는다.
            row["checks_ok"] = ci_ok
        if result["threads"] or result["changes_requested"]:
            row["review_clear"] = False
        if (not native or pause) and rules.get("claim") and not rules.get("hold"):
            safe = can_park(sid)
            if not safe and pause and run.get("board_pause") is True and (not actionable or native and run.get("parking")):
                if native:
                    # 일부 스위치만 변경된 경우에도 다음 실행에서 대기 전환을 안전하게 마친다.
                    run["parking"] = True
                    save()
                    safe = park_native_worker(sid, key, rules, head, number)
                elif rules["launch"].get("followup"):
                    safe = pause_worker(sid, head)
                if not safe:
                    print(key, "AO 대기 전환 미확인. 예약 유지", flush=True)
            if safe:
                run.pop("parking", None)
                rules["parked"] = rules.pop("claim")
