# 이슈와 PR의 현재 상태로 실행 가능한 작업을 계산한다. 외부 상태는 변경하지 않는다.
FLAGS = ("closed", "done", "approved", "active", "checks_ok", "review_ok", "hold")
PRS = ("none", "draft", "open", "merged", "closed")


def _names(value):
    return isinstance(value, list) and all(
        isinstance(name, str) and name.strip() == name and name for name in value
    )


def _state(state, reason, dispatch=False):
    return {"state": state, "reason": reason, "dispatch": dispatch}


def _classify(row):
    if row["hold"]:
        return _state("blocked", "보류 사유 해소 후 총괄이 재확인해야 함")
    if row["failures"] >= 2:
        return _state("blocked", "반복 실패로 중단. 총괄이 원인 확인 후 재승인해야 함")
    if row["done"]:
        return _state("done", "완료 조건 검증됨")
    if row["closed"] or row["pr"] == "merged":
        return _state("blocked", "이슈 종료 또는 PR 병합 이후의 완료 조건 미확인")
    if row["pr"] in ("draft", "open"):
        if row["pr"] == "open" and not row["active"] and row["checks_ok"] and row["review_ok"]:
            return _state("merge-ready", "최신 변경의 검사와 리뷰 통과. 병합 판단 대기")
        return _state("review", "기존 PR에서 검증과 리뷰 진행")
    if row.get("prepared"):
        return _state("working", "로컬 변경 준비 완료. 게시 요청 대기")
    if row["active"]:
        return _state("working", "이미 실행 중")
    if row["pr"] == "closed":
        return _state("blocked", "미병합 PR 종료. 재작업 여부 확인 필요")
    if not row["approved"]:
        return _state("backlog", "실행 승인 대기")
    return _state("ready", "실행 상한으로 대기")


def evaluate(items, limit=4):
    """전체 스냅샷을 입력 순서로 배정한다. 실제 실행 직전에 잠금 안에서 재평가한다."""
    if type(limit) is not int or not 0 <= limit <= 4:
        raise ValueError("동시 실행 상한은 0부터 4까지의 정수여야 합니다.")
    results, locks, pending = {}, {}, {}
    unknown = []
    slots = limit
    for key, row in items.items():
        if not isinstance(row, dict):
            row = {}
        if (type(row.get("active")) is not bool or type(row.get("occupied", row.get("active"))) is not bool or row.get("pr") not in PRS
                or not _names(row.get("conflicts"))):
            unknown.append(key)
            results[key] = _state("blocked", "실행, PR 또는 자원 점유 정보 불명")
            continue
        slots -= int(row.get("occupied", row["active"]))
        if row.get("occupied", row["active"]) or row.get("prepared") or row["pr"] in ("draft", "open"):
            for resource in row["conflicts"]:
                locks.setdefault(resource, key)
        if (any(type(row.get(flag)) is not bool for flag in FLAGS)
                or type(row.get("failures")) is not int or row["failures"] < 0
                or not _names(row.get("requires"))):
            results[key] = _state("blocked", "상태 또는 선행 조건 정보 오류")
            continue
        missing = [dep for dep in row["requires"] if dep not in items]
        if missing:
            results[key] = _state("blocked", "선행 정보 없음 " + ", ".join(missing))
        else:
            pending[key] = row

    # 상하위 분류를 섞지 않고 실제 선행 관계만 해소한다. 남은 작업은 순환 또는 그 후속이다.
    while pending:
        resolved = [key for key, row in pending.items() if all(d in results for d in row["requires"])]
        if not resolved:
            for key in pending:
                results[key] = _state("blocked", "선행 관계 순환 또는 순환 작업에 의존")
            break
        for key in resolved:
            row = pending.pop(key)
            waiting = [d for d in row["requires"] if results[d]["state"] != "done"]
            if row["done"] and row["closed"]:
                results[key] = _classify(row)
                continue
            results[key] = (_state("blocked", "선행 미완료 " + ", ".join(waiting))
                            if waiting else _classify(row))

    for key, row in items.items():
        if results[key]["state"] != "ready":
            continue
        if unknown:
            results[key] = _state("blocked", "점유 정보 확인 필요 " + ", ".join(unknown))
            continue
        busy = [f"{r} ({locks[r]})" for r in row["conflicts"] if r in locks]
        if busy:
            results[key] = _state("blocked", "자원 사용 중 " + ", ".join(busy))
        elif slots > 0:
            results[key] = _state("ready", "배정 가능", True)
            slots -= 1
            locks.update(dict.fromkeys(row["conflicts"], key))
    return {key: results[key] for key in items}
