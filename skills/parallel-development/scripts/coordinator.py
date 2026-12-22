# 최신 GitHub 상태와 신뢰한 로컬 승인 기록을 병합해 이슈를 예약하고 상태 라벨을 동기화한다.
import argparse
import fcntl
import hashlib
import json
import os
import re
import secrets
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.parse import quote

from auto_merge import cycle as merge_cycle, enabled as merge_enabled
from dispatch import archived, check_workers, preflight, spawn, workers
from engine import evaluate
from github_read import collect
from lifecycle import reconcile_workers
from project_sync import reconcile

LABELS = {"agent:" + s for s in ("ready", "backlog", "working", "review", "merge-ready", "blocked", "done")}


def digest(row, rules):
    scope = [row.get("key"), row.get("title"), row["head"], row["body"], sorted(row["requires"]), rules.get("scope"), rules.get("resources")]
    if "launch" in rules:
        scope.append(rules["launch"])
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def assemble(rows, policy, requested=None):
    items = {}
    for key, rules in policy.items():
        r = rows[key]
        resources = rules.get("resources")
        approved = (rules.get("approval") == digest(r, rules) and bool(rules.get("scope"))
                    and (requested is None or key in requested))
        active = bool(rules.get("claim"))
        prepared = bool(rules.get("prepared") or rules.get("parked"))
        evidence = bool(rules.get("evidence") and rules.get("verified") == digest(r, rules))
        items[key] = dict(
            requires=r["requires"], closed=r["closed"], pr=r["pr"],
            checks_ok=r["checks_ok"], review_ok=bool(r["head"] and r.get("review_clear")
                                                and (not rules.get("run") or r.get("feedback_ok"))
                                                and rules.get("reviewed") == digest(r, rules)),
            done=evidence and r["closed"] and r["pr"] in ("none", "merged") and not r["hold"],
            approved=approved, active=active and not r.get("worker_idle"), occupied=active, prepared=prepared, failures=rules.get("failures", 0),
            hold=bool(rules.get("pending") or r["hold"] or rules.get("hold") or (approved and not resources)),
            conflicts=resources or (None if active or prepared or r["pr"] in ("open","draft") else []))
    return items


def reserve(rows, policy, requested, limit, claim_id):
    requested = list(dict.fromkeys(requested))
    selected = {key: policy[key] for key in requested}
    result = evaluate(assemble(rows, selected | policy, requested), limit)
    chosen = [key for key in requested if result[key]["dispatch"]]
    for key in chosen:
        policy[key]["claim"] = claim_id
    return chosen


def labels(key, previous, state):
    target = "agent:" + state
    if target not in LABELS:
        raise ValueError("unknown state")
    repo, number = key.split("#")
    endpoint = f"repos/{repo}/issues/{number}/labels"
    old = set(previous) & LABELS
    if old == {target}:
        return
    if target not in old:
        subprocess.run(["gh", "api", "-X", "POST", endpoint, "-f", "labels[]="+target, "--silent"], check=True)
    for obsolete in sorted(old - {target}):
        try:
            subprocess.run(["gh", "api", "-X", "DELETE", endpoint+"/"+quote(obsolete, safe=""), "--silent"], check=True)
        except subprocess.CalledProcessError:
            # 작업자가 이미 같은 라벨을 제거한 경우 최신 상태로 확인하고 수렴한다.
            actual = json.loads(subprocess.check_output(["gh", "api", endpoint+"?per_page=100"]))
            if obsolete in {x["name"] for x in actual}:
                raise
    actual = json.loads(subprocess.check_output(["gh", "api", endpoint+"?per_page=100"]))
    if {x["name"] for x in actual} & LABELS != {target}:
        raise ValueError(f"{key} 라벨 재확인 필요")
    time.sleep(1)


def save(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        json.dump(data, out, ensure_ascii=False, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def dispatch(path, config, rows):
    """정책 잠금을 잡은 호출자만 실행한다. 실패가 불명확하면 예약을 보존한다."""
    policy = config["items"]
    candidates = [k for k, r in policy.items() if "launch" in r]
    plan = evaluate(assemble(rows, policy, candidates), config["limit"])
    for key in candidates:
        if not plan[key]["dispatch"]:
            continue
        rules = policy[key]
        if config.get("native_supervision"):
            workspace = config["workspace"]
            repo = key.split("#")[0]
            if (rules["launch"]["project"] != workspace["project"]
                    or rules["launch"].get("namespace") != workspace["namespaces"].get(repo)
                    or repo not in workspace["namespaces"]):
                raise ValueError(f"{key} 통합 Workspace 배정 설정 불일치")
        sha = preflight(key, rules)
        # 대기 중 이슈 수정이나 새 PR이 생겼다면 이전 승인으로 실행하지 않는다.
        current = collect([key.split("#")[0]], [key], config.get("workspace", {}).get("namespaces"))[key]
        if (current["pr"] != "none" or current["hold"] or current["closed"]
                or rules["approval"] != digest(current, rules)):
            raise ValueError(f"{key} 실행 직전 이슈 또는 PR 변경. 다시 계획하세요.")
        active = workers(policy, config.get("workspace", {}).get("project"))
        check_workers(policy, active)
        if any(r.get("pending") for r in policy.values()):
            raise ValueError("이전 실행 결과 확인 필요")
        rules["claim"] = "reserved"
        rules["pending"] = True
        approval = rules.pop("approval")
        if rules["launch"]["publish"] == "draft":
            rules["run"] = {"approval": approval, "ticket": secrets.token_hex(16),
                            "board_pause": config.get("board_pause") is True}
        save(path, config)
        try:
            sid = spawn(key, rules, sha)
            if sid in active or any(r.get("claim") == sid for r in policy.values()):
                raise ValueError("기존 세션 ID 재사용")
            rules["claim"] = sid
            if "run" in rules:
                rules["run"]["session"] = sid
            after = workers(policy, config.get("workspace", {}).get("project"))
            if sid not in after:
                raise ValueError("신규 작업자 조회 실패")
            check_workers(policy, after)
        except Exception as exc:
            raise RuntimeError(f"{key} 실행 결과 확인 필요. 예약 유지, 자동 재시도 금지") from exc
        rules.pop("pending")
        save(path, config)
        print("배정 완료", key, sid, sha, flush=True)


def feedback_eligible(rows, policy, limit):
    return {key for key, result in evaluate(assemble(rows, policy), limit).items()
            if result["state"] in ("review", "merge-ready")}


def watch(path, sync, interval, duration):
    """한 번 승인된 큐를 일반 프로세스로 조정한다. 반복 호출 사이에 정책 잠금을 해제한다."""
    deadline = time.monotonic() + duration
    project_pending = set()
    with path.with_suffix(".watch.lock").open("a") as watch_lock:
        fcntl.flock(watch_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            with path.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                config = json.loads(path.read_text())
                if config.get("native_supervision"):
                    raise ValueError("네이티브 AO 총괄은 이벤트별 --dispatch --sync를 사용하세요.")
                policy = config["items"]
                if not any(r.get("approval") or r.get("run") and
                           (r.get("claim") or r.get("parked")) for r in policy.values()):
                    break
                rows = collect(config["repos"], policy, config.get("workspace", {}).get("namespaces"))
                reconcile_workers(rows, policy, workers(policy, config.get("workspace", {}).get("project")), digest, config["limit"], lambda: save(path, config), required_ci=config.get("required_ci"),
                                  eligible=feedback_eligible(rows, policy, config["limit"]),
                                  pause=config.get("board_pause") is True,
                                  merge_keys={k for k, r in policy.items() if merge_enabled(config, r)}
                                  if config.get("require_coderabbit") is False else (),
                                  require_coderabbit=config.get("require_coderabbit") is not False)
                save(path, config)
                dispatch(path, config, rows)
                if sync:
                    result = evaluate(assemble(rows, policy), config["limit"])
                    for key, outcome in result.items():
                        if set(rows[key]["labels"]) & LABELS != {"agent:"+outcome["state"]}:
                            try:
                                labels(key, rows[key]["labels"], outcome["state"])
                            except (subprocess.CalledProcessError, ValueError) as error:
                                print("라벨 재조회 필요", key, type(error).__name__, flush=True)
                                continue
                            project_pending.add(key)
                    if project_pending and config.get("project") is not None:
                        try:
                            reconcile(config, sorted(project_pending))
                        except (subprocess.CalledProcessError, ValueError, RuntimeError) as error:
                            print("Project 재조회 필요", type(error).__name__, flush=True)
                        else:
                            project_pending.clear()
            if time.monotonic() >= deadline:
                break
            time.sleep(min(interval, max(0, deadline-time.monotonic())))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("policy", type=Path)
    parser.add_argument("--sync", action="store_true", help="승인된 저장소에 상태 라벨 반영")
    parser.add_argument("--project-sync", nargs="*", help="Project에 지정 이슈 또는 설정된 저장소 전체를 동기화")
    parser.add_argument("--dry-run", action="store_true", help="Project 동기화 예정 변경만 확인")
    parser.add_argument("--watch", action="store_true", help="승인된 큐를 백그라운드에서 계속 조정")
    parser.add_argument("--interval", type=int, default=120, help="자동 조정 주기(초)")
    parser.add_argument("--duration", type=int, default=8*3600, help="자동 조정 최대 실행 시간(초)")
    parser.add_argument("--dispatch", action="store_true", help="승인된 자동 배정 대상만 한 번 실행")
    parser.add_argument("--tick", action="store_true", help="예약 또는 승인 작업이 있을 때만 조정 및 동기화 한 번 실행")
    parser.add_argument("--preflight", nargs="+", help="실행 없이 지정한 AO 프로젝트와 브랜치 검사")
    parser.add_argument("--claim", nargs="+", help="지정한 승인 이슈 중 배정 가능한 작업을 로컬 예약")
    parser.add_argument("--failed", help="실패한 예약 한 건을 해제하고 실패 누적")
    parser.add_argument("--release", help="PR 병합 뒤 아카이브 또는 PR 없는 작업 종료가 확인된 예약 해제")
    args = parser.parse_args()
    if args.tick:
        if any((args.sync, args.dispatch, args.watch, args.claim, args.release, args.failed,
                args.preflight, args.project_sync is not None, args.dry_run)):
            parser.error("--tick은 다른 실행 옵션과 함께 사용하지 않습니다.")
        args.dispatch = args.sync = True
    if args.preflight and args.sync:
        parser.error("사전 확인은 상태 변경과 별도로 실행하세요.")
    if sum(bool(x) for x in (args.claim, args.release, args.failed, args.dispatch, args.watch, args.preflight)) > 1:
        parser.error("한 번에 한 종류의 예약 변경만 허용합니다.")
    if args.project_sync is not None and any((args.sync, args.claim, args.failed, args.release, args.dispatch, args.watch, args.preflight)):
        parser.error("Project 전용 동기화는 예약 또는 라벨 변경과 따로 실행하세요.")
    if args.dry_run and args.project_sync is None:
        parser.error("--dry-run은 --project-sync와 함께 사용하세요.")
    path = args.policy.resolve()
    if (args.dispatch or args.watch) and (path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077):
        parser.error("자동 배정은 본인 전용 정책 파일에서만 실행하세요.")
    if args.watch:
        if args.interval < 60 or args.duration < 1:
            parser.error("--interval은 60초 이상, --duration은 양수여야 합니다.")
        watch(path, args.sync, args.interval, args.duration)
        return
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        config = json.loads(path.read_text())
        if args.project_sync is not None:
            reconcile(config, args.project_sync, dry_run=args.dry_run)
            return
        policy = config["items"]
        if not policy or not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*/[A-Za-z0-9_][A-Za-z0-9._-]*#[1-9][0-9]*", k) for k in policy):
            raise ValueError("이슈 키 확인 필요")
        limit = config["limit"]
        if args.tick and not any(r.get("approval") or (r.get("run") and (r.get("claim") or r.get("parked")))
                                 or (merge_enabled(config, r) and r.get("merge_attempt") and not r["merge_attempt"].get("synced"))
                                 for r in policy.values()):
            return
        inventory = {} if args.sync and config.get("project") is not None else None
        latest_raw = None

        def read_rows():
            nonlocal latest_raw
            options = {"issue_inventory": inventory} if inventory is not None else {}
            collected = collect(config["repos"], policy, config.get("workspace", {}).get("namespaces"), **options)
            latest_raw = {key: row.copy() for key, row in collected.items()}
            return collected

        rows = read_rows()
        if args.preflight:
            check_workers(policy, workers(policy, config.get("workspace", {}).get("project")))
            for key in args.preflight:
                print("대상 확인", key, preflight(key, policy[key]))
        dispatch_error = None
        if args.dispatch or args.sync and any(r.get("run") for r in policy.values()):
            try:
                raw_rows = latest_raw
                reconcile_workers(rows, policy, workers(policy, config.get("workspace", {}).get("project")), digest, config["limit"], lambda: save(path, config), followup=args.dispatch, required_ci=config.get("required_ci"),
                                  eligible=feedback_eligible(rows, policy, config["limit"]),
                                  native=config.get("native_supervision") is True,
                                  pause=config.get("board_pause") is True,
                                  merge_keys={k for k, r in policy.items() if merge_enabled(config, r)}
                                  if args.dispatch or config.get("require_coderabbit") is False else (),
                                  require_coderabbit=config.get("require_coderabbit") is not False)
                save(path, config)
                if args.dispatch:
                    previous_attempts = {key: r.get("merge_attempt") for key, r in policy.items()}
                    changed = merge_cycle(config, raw_rows, digest, assemble, lambda: save(path, config), refresh=read_rows)
                    if changed:
                        read_rows()
                    # 병합된 저장소는 base와 시험 병합 CI가 달라질 수 있으므로 이전 판정을 재사용하지 않는다.
                    merged_repos = {key.split("#")[0] for key, r in policy.items()
                                    if r.get("merge_attempt") is not previous_attempts[key]
                                    or (raw_rows[key]["pr"] != "merged" and latest_raw[key]["pr"] == "merged")}
                    rows = {key: rows[key] if raw_rows[key] == row and key.split("#")[0] not in merged_repos else row
                            for key, row in latest_raw.items()}
                    if not changed:
                        dispatch(path, config, rows)
            except Exception as error:
                if not args.sync:
                    raise
                dispatch_error = error
                config = json.loads(path.read_text())
                policy = config["items"]
                rows = read_rows()
        key = args.failed or args.release
        if key and rows[key]["pr"] in ("open", "draft"):
            raise ValueError("열린 PR의 AO 세션과 예약을 유지하세요. --sync로 대기 전환 여부를 확인합니다.")
        if args.claim or key:
            active = workers(policy, config.get("workspace", {}).get("project"))
            check_workers(policy, active)
            if key and (policy[key].get("claim") or policy[key].get("parked")) in active:
                raise ValueError("AO에 유지된 세션입니다. 병합 후 자동 아카이브를 확인하세요.")
        if args.claim:
            chosen = reserve(rows, policy, list(dict.fromkeys(args.claim)), limit, "reserved")
            if chosen:
                save(path, config)
            print("예약", chosen)
        if key:
            entry = policy[key]
            sid = entry.get("claim") or entry.get("parked")
            if rows[key]["pr"] == "merged" and sid and sid != "reserved" and "launch" in entry:
                if rows[key]["hold"] or not archived(key, entry, sid, rows[key]["number"]):
                    raise ValueError("AO에서 병합된 PR의 아카이브를 확인해야 합니다.")
            if not (entry.pop("claim", None) or entry.pop("parked", None)):
                raise ValueError("예약되지 않은 작업입니다.")
            entry.pop("pending", None)
            if args.failed:
                entry["failures"] = entry.get("failures", 0) + 1
            entry.pop("approval", None)
            save(path, config)
        result = evaluate(assemble(rows, policy), limit)
        label_changed = False
        for key, outcome in result.items():
            if not args.tick:
                print(key, outcome["state"], outcome["reason"], digest(rows[key], policy[key]), rows[key]["head"], flush=True)
            if args.sync and set(rows[key]["labels"]) & LABELS != {"agent:"+outcome["state"]}:
                labels(key, rows[key]["labels"], outcome["state"])
                label_changed = True
        if args.sync and config.get("project") is not None:
            if inventory and not label_changed:
                reconcile(config, issues=inventory)
            else:
                # 라벨 변경 뒤에는 최신 이슈 상태를 다시 확인하는 기존 동기화 경로를 사용한다.
                reconcile(config)
        if args.sync:
            for rules in policy.values():
                event = rules.get("merge_attempt", {})
                if event.get("completed") and not event.get("synced"):
                    event["synced"] = True
                    save(path, config)
        if args.tick:
            print("실행 예약", sum(bool(r.get("claim")) for r in policy.values()),
                  "대기 세션", sum(bool(r.get("parked")) for r in policy.values()), flush=True)
        if dispatch_error:
            raise dispatch_error


if __name__ == "__main__":
    main()
