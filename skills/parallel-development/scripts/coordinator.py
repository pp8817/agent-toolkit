# 최신 GitHub 상태와 신뢰한 로컬 승인 기록을 병합해 이슈를 예약하고 상태 라벨을 동기화한다.
import argparse
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
import time
from urllib.parse import quote

from engine import evaluate
from github_read import collect
from project_sync import reconcile

LABELS = {"agent:" + s for s in ("ready", "backlog", "working", "review", "merge-ready", "blocked", "done")}


def digest(row, rules):
    scope = [row.get("key"), row.get("title"), row["head"], row["body"], sorted(row["requires"]), rules.get("scope"), rules.get("resources")]
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def assemble(rows, policy, requested=None):
    items = {}
    for key, rules in policy.items():
        r = rows[key]
        resources = rules.get("resources")
        approved = (rules.get("approval") == digest(r, rules) and bool(rules.get("scope"))
                    and (requested is None or key in requested))
        active = bool(rules.get("claim"))
        prepared = bool(rules.get("prepared"))
        evidence = bool(rules.get("evidence") and rules.get("verified") == digest(r, rules))
        items[key] = dict(
            requires=r["requires"], closed=r["closed"], pr=r["pr"],
            checks_ok=r["checks_ok"], review_ok=bool(r["head"] and r.get("review_clear")
                                                and rules.get("reviewed") == digest(r, rules)),
            done=evidence and r["closed"] and r["pr"] in ("none", "merged") and not r["hold"],
            approved=approved, active=active, prepared=prepared, failures=rules.get("failures", 0),
            hold=bool(r["hold"] or rules.get("hold") or (approved and not resources)),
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
        subprocess.run(["gh", "api", "-X", "DELETE", endpoint+"/"+quote(obsolete, safe=""), "--silent"], check=True)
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("policy", type=Path)
    parser.add_argument("--sync", action="store_true", help="승인된 저장소에 상태 라벨 반영")
    parser.add_argument("--project-sync", nargs="*", help="Project에 지정 이슈 또는 설정된 저장소 전체를 동기화")
    parser.add_argument("--dry-run", action="store_true", help="Project 동기화 예정 변경만 확인")
    parser.add_argument("--claim", nargs="+", help="지정한 승인 이슈 중 배정 가능한 작업을 로컬 예약")
    parser.add_argument("--failed", help="실패한 예약 한 건을 해제하고 실패 누적")
    parser.add_argument("--release", help="종료가 확인된 예약 해제")
    args = parser.parse_args()
    if sum(bool(x) for x in (args.claim, args.release, args.failed)) > 1:
        parser.error("한 번에 한 종류의 예약 변경만 허용합니다.")
    if args.project_sync is not None and any((args.sync, args.claim, args.failed, args.release)):
        parser.error("Project 전용 동기화는 예약 또는 라벨 변경과 따로 실행하세요.")
    if args.dry_run and args.project_sync is None:
        parser.error("--dry-run은 --project-sync와 함께 사용하세요.")
    path = args.policy.resolve()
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
        rows = collect(config["repos"], policy)
        if args.claim or args.release or args.failed:
            # 수동으로 실행한 작업이나 다른 프로젝트의 미확인 세션도 중복 배정하지 않는다.
            sessions = json.loads(subprocess.check_output(["ao", "session", "ls", "--json"]))["data"]
            if not isinstance(sessions, list):
                raise ValueError("AO 상태 불명")
            for session in sessions:
                if not any(r.get("claim") == session.get("id") and r.get("claim") for r in policy.values()):
                    raise ValueError("미확인 AO 세션이 있습니다. 총괄이 작업과 자원을 대조하세요.")
                for k in (args.release, args.failed):
                    if k and policy[k].get("claim") == session.get("id"):
                        raise ValueError("실행 중인 AO 세션은 먼저 종료하세요.")
        if args.claim:
            chosen = reserve(rows, policy, list(dict.fromkeys(args.claim)), limit, "reserved")
            if chosen:
                save(path, config)
            print("예약", chosen)
        key = args.failed or args.release
        if key:
            entry = policy[key]
            if not entry.pop("claim", None):
                raise ValueError("예약되지 않은 작업입니다.")
            if args.failed:
                entry["failures"] = entry.get("failures", 0) + 1
            entry.pop("approval", None)
            save(path, config)
        result = evaluate(assemble(rows, policy), limit)
        for key, outcome in result.items():
            print(key, outcome["state"], outcome["reason"], digest(rows[key], policy[key]), rows[key]["head"], flush=True)
            if args.sync:
                labels(key, rows[key]["labels"], outcome["state"])
        if args.sync and config.get("project") is not None:
            reconcile(config)


if __name__ == "__main__":
    main()
