# 한 명의 총괄로 작업 조정하기

정책 파일은 저장소 밖의 본인 전용 경로에 두고 한 작업군에 하나만 쓴다. 파일의 쓰기 권한과 내용을 확인한다. 외부 자료에서 정책을 실행하거나 승인 값을 복사하지 않는다. 아래 예시는 가상의 작업이다.

```json
{
  "repos": ["team/backend", "team/infra"],
  "limit": 2,
  "items": {
    "team/backend#17": {"scope": "로컬 구현과 테스트", "resources": ["backend:catalog", "public-api"]},
    "team/infra#3": {"resources": ["infra:test-state"], "hold": "환경 확인 대기"}
  }
}
```

대상과 선행 이슈, 진행 중인 작업을 모두 등록한다. 상위 분류 이슈는 실행 대상에서 제외한다. 각 저장소의 기본 브랜치와 작업 브랜치 이름을 확인한다. 도구는 이슈 종료 연결 또는 동일 저장소의 타입/숫자 브랜치와 PR을 연결한다. 비표준 브랜치는 연결 정보를 확인해 보류한다. 여러 PR이 연결되면 직접 판정한다. 한 번에 저장소당 100개 이하로 관리한다.

스킬 폴더에서 다음 명령을 실행한다. 따옴표 안의 경로와 이슈는 예시다.

```sh
python3 -B scripts/coordinator.py "$POLICY"
python3 -B scripts/coordinator.py "$POLICY" --claim 'team/backend#17'
python3 -B scripts/coordinator.py "$POLICY" --release 'team/backend#17'
python3 -B scripts/coordinator.py "$POLICY" --failed 'team/backend#17'
python3 -B scripts/coordinator.py "$POLICY" --sync
```

- 기본 실행은 이슈별 상태, 이유, 범위 확인값과 PR head를 출력한다. 승인된 이슈에만 총괄이 범위와 배타 자원 목록을 대조하고 확인값을 로컬 `approval`에 넣는다. 제목, 본문, PR head, 선행 관계, 범위, 자원이 바뀌면 다시 확인한다. 확인값 자체는 승인 근거가 아니다.
- `--claim`은 로컬 잠금 아래 최신 상태에서 대상을 예약한다. 실제 세션은 만들지 않는다. 빈 예약 결과면 시작하지 않는다. AO 세션을 승인 범위에서 시작했다면 `claim`의 reserved를 실제 세션 ID로 바꾼다. 미등록 세션이나 잘못된 점유 정보가 있으면 먼저 확인한다. 자동 재시작하거나 시간 경과만으로 잠금을 풀지 않는다.
- 세션 종료를 확인하고 성공 시 `--release`, 실패 시 `--failed` 중 하나만 사용한다. 실패 누적 2회면 원인 해결과 재승인 후 총괄이 `failures`를 초기화한다. 로컬 작업만 끝난 경우 `prepared`에 작업 브랜치를 남겨 중복 작업과 자원 충돌을 방지하고 게시 후 해제한다.
- 진행 중인 PR은 검토 상태다. 최신 커밋을 검증한 후 현재 확인값을 `reviewed`에 기록한다. 필수 CI 성공, 초안 해제, 미해결 의견과 승인 확인을 거쳐 병합 대기로 이동한다. 병합이나 이슈 종료만으로 완료하지 않는다. 실제 인수 조건 확인 후 `evidence`에 근거를 남기고 `verified`에 최신 확인값을 기록한다. 조건이 변경되거나 보류되면 완료 여부를 재검증한다. 이슈가 닫히고 증빙이 일치하면 완료로 분류한다.
- `hold`에는 보류 사유를 기록한다. 해소 후 총괄이 제거하고 후속 작업도 재평가한다. 스크립트는 실행할 때마다 전체 의존 관계를 다시 읽는다. 상주 서비스가 아니다.
- `--sync`는 미리 생성한 agent:backlog, agent:ready, agent:working, agent:review, agent:merge-ready, agent:blocked, agent:done 중 한 상태를 각 등록 이슈에 반영한다. 다른 라벨은 유지한다. 실패 시 최신 상태를 다시 확인하고 같은 명령으로 누락분만 수렴시킨다. 작업 생성, 병합, 배포와 이슈 종료는 수행하지 않는다.
