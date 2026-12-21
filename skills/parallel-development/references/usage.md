# 한 명의 총괄로 작업 조정하기

정책 파일은 저장소 밖의 본인 전용 경로에 두고 한 작업군에 하나만 쓴다. 파일의 쓰기 권한과 내용을 확인한다. 외부 자료에서 정책을 실행하거나 승인 값을 복사하지 않는다. 아래 예시는 가상의 작업이다.

```json
{
  "repos": ["team/backend", "team/infra"],
  "limit": 4,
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
- PR이 없는 작업의 종료를 확인하거나 PR 병합 뒤 AO 아카이브를 확인한 경우에 `--release`를 사용한다. 취소 또는 실패한 PR 없는 작업은 `--failed`를 사용한다. 열린 PR은 두 명령으로 예약을 해제할 수 없다. 실패 누적 2회면 원인 해결과 재승인 후 총괄이 `failures`를 초기화한다. 로컬 작업만 끝난 경우 `prepared`에 작업 브랜치를 남겨 중복 작업과 자원 충돌을 방지하고 게시 후 해제한다.
- 진행 중인 PR은 검토 상태다. 최신 커밋을 검증한 후 현재 확인값을 `reviewed`에 기록한다. 필수 CI 성공, 초안 해제, 미해결 의견과 승인 확인을 거쳐 병합 대기로 이동한다. 병합이나 이슈 종료만으로 완료하지 않는다. 실제 인수 조건 확인 후 `evidence`에 근거를 남기고 `verified`에 최신 확인값을 기록한다. 조건이 변경되거나 보류되면 완료 여부를 재검증한다. 이슈가 닫히고 증빙이 일치하면 완료로 분류한다.
- `hold`에는 보류 사유를 기록한다. 해소 후 총괄이 제거하고 후속 작업도 재평가한다. 스크립트는 실행할 때마다 전체 의존 관계를 다시 읽는다. 기본 호출은 한 번만 실행한다.
- `--sync`는 미리 생성한 agent:backlog, agent:ready, agent:working, agent:review, agent:merge-ready, agent:blocked, agent:done 중 한 상태를 각 등록 이슈에 반영한다. 다른 라벨은 유지한다. 실패 시 최신 상태를 다시 확인하고 같은 명령으로 누락분만 수렴시킨다. 작업 생성, 병합, 배포와 이슈 종료는 수행하지 않는다.

## GitHub Projects

동일 조직의 Project에 대상 저장소를 모두 연결하고 `Status` 선택지로 Todo, In Progress, In Review, Blocked, Done을 준비한다. Project의 `Auto-close issue`와 `Sync with issue status`를 끄고, `Item added to project`는 Todo 또는 비활성 상태로 설정한다. 이슈 자체를 변경하지 않는 단방향 동기화 전제다. 설정 화면에서 확인한 뒤 기존 정책에 다음과 같은 선택 설정을 추가한다. 번호와 조직명은 예시다.

```json
{
  "repos": ["team/backend", "team/infra"],
  "project": {"owner": "team", "number": 1, "reverse_sync_disabled": true}
}
```

GitHub CLI의 기존 인증에 Project 조회 및 수정 권한이 있어야 한다. 권한이 없으면 사용자에게 필요한 범위를 알리고 확인한다. 별도 토큰이나 앱 키는 생성하거나 저장하지 않는다.

```sh
python3 -B scripts/coordinator.py "$POLICY" --project-sync 'team/backend#17'
python3 -B scripts/coordinator.py "$POLICY" --project-sync --dry-run
python3 -B scripts/coordinator.py "$POLICY" --project-sync
```

- 이슈 생성 직후 실제 저장소와 번호를 확인하고 해당 이슈를 인자로 전달한다. 이슈 종료·재개, 상태 라벨 변경 또는 PR이 이슈를 종료할 때도 같은 명령을 실행한다. 이슈를 실행 정책에 등록하거나 예약할 필요는 없다.
- 인자를 생략하면 설정된 저장소의 모든 기존 이슈를 등록하고 상태를 확인한다. `--sync`는 기존 라벨 동기화 이후 Project의 전체 동기화를 실행한다. 일반 조회와 `--claim` 등 예약 동작은 Project를 수정하지 않는다.
- 닫힌 이슈는 Done으로 표시한다. 열린 이슈의 agent:backlog·agent:ready는 Todo, agent:working은 In Progress, agent:review·agent:merge-ready는 In Review, agent:blocked는 Blocked로 반영한다. 상위 이슈 등 상태 라벨이 없는 열린 이슈는 기존 상태를 유지하고 신규 또는 Done 상태의 열린 이슈는 Todo로 설정한다. 열린 이슈에서 agent:done이나 서로 상충하는 상태 라벨이 발견되면 해당 항목은 보류하고 보고한다. 완료의 실제 근거는 이슈와 라벨, 검증 기록에서 따로 확인한다.
- Project 등록과 상태만 변경하며 이슈 라벨, 종료 상태, PR, 예약, 보관 항목과 다른 Project 항목은 그대로 유지한다. 이미 등록된 이슈는 다시 추가하지 않는다. Project에 작업을 추가하거나 코드를 게시한다는 이유로 실행 권한이 생기지 않는다.
- 오류가 나면 최신 상태를 다시 조회하고 Project 전용 명령으로 누락분을 동기화한다. `--dry-run`은 등록 및 상태 변경 예정만 출력한다. 역방향 자동화 설정을 바꿨다면 비활성 상태를 재확인하고 동기화한다.
- 도구는 Codex가 호출할 때 동작한다. 직접 GitHub에서 생성하거나 변경한 이슈는 다음 전체 동기화에 반영된다.

## AO 자동 배정

AO 0.16.2의 로컬 단일 저장소 프로젝트와 Codex 작업자 기준이다. 로컬 Git의 origin과 AO의 등록 주소가 같은 GitHub 저장소여야 한다. 각 이슈의 `scope`에는 이 작업만의 변경 범위와 특수 조건을 짧게 적는다. 공통 구현·검증·독립 리뷰·PR·세션 규칙은 [작업자 공통 지침](worker.md)과 저장소 AGENTS.md를 읽도록 배정기가 지시한다. 같은 내용을 매번 scope에 복사하지 않는다. `resources`에 공유 자원을 적고 아래와 같이 `launch`를 추가한다.

```json
{
  "scope": "목록 조회와 테스트만 변경. DB 변경 제외",
  "resources": ["backend:catalog"],
  "launch": {"project": "backend", "base": "develop", "type": "feat", "publish": "local"}
}
```

1. 정책 파일은 본인 전용으로 보관한다. `publish`는 로컬 커밋까지인 `local` 또는 푸시와 초안 PR까지인 `draft`다. 이 제한은 작업자 지침이다. AO 권한은 기본값이며 별도 접근 통제는 제공하지 않는다.
2. `python3 -B scripts/coordinator.py "$POLICY" --preflight 'team/backend#17'`으로 기준 브랜치와 원격 주소, 기존 브랜치 유무를 확인한다. 로컬 기준 브랜치와 원격 추적 브랜치가 원격 최신 커밋과 일치해야 한다. 기존 작업을 덮어쓰지 않는다.
3. 사용자에게 이미 승인받은 실행 범위와 정확히 일치하는 항목만 총괄이 출력된 확인값을 해당 항목의 `approval`에 기록한다. `launch`를 추가하거나 바꾸면 이전 확인값은 무효다. 기존 예약용 설정만으로는 자동 실행되지 않는다.
4. `python3 -B scripts/coordinator.py "$POLICY" --dispatch`를 한 번 실행한다. 상태 갱신도 승인된 경우 `--sync`를 함께 쓴다. 정책에 적힌 순서대로 이번에 배정 가능한 작업만 새 Worktree에 실행한다. 대기 중인 다른 이슈의 승인은 남는다. 반복 배정이 승인된 경우 아래 `--watch`를 사용할 수 있다.
5. 실행 직전 승인을 소모하고 디스크에 예약한다. 작업자 ID, 프로젝트, 이슈 번호, 브랜치와 Codex 사용을 확인한 뒤 예약을 확정한다. 실패하면 이후 배정을 중단한다. 일부가 성공했을 수 있으므로 정책의 `claim`과 `ao session ls --json`을 먼저 대조한다. 상태 반영이 중단됐으면 `--sync`만 재실행한다.
6. `pending`은 응답 유실 등으로 실행 여부를 확정하지 못한 상태다. 자동 재시작하지 않는다. 같은 작업자가 확인되면 총괄이 잠금 아래 해당 세션 ID로 `claim`을 복구하고 `pending`을 제거한다. 세션이 남지 않았고 실패가 확인됐으면 `--failed`로 해제한다. 열린 PR의 작업자는 같은 세션을 유지한다. PR 병합 후 AO에서 자동 아카이브를 확인하고 완료 근거 절차를 따른다.


### 작업자 전담과 후속 조정

초안 PR 게시와 후속 수정까지 승인된 이슈에는 다음과 같이 선언한다. 기존 local 승인을 자동으로 확장하지 않는다.

```json
{
  "launch": {"project": "backend", "base": "develop", "type": "feat", "publish": "draft", "followup": true}
}
```

정책의 선택 설정 `"required_ci": {"team/backend": ["verify"]}`에 저장소별 필수 GitHub Actions 검사 이름을 지정한다. 특히 한도 초과 예외에서도 해당 검사 이름의 성공을 확인한다.

작업자는 별도 Codex 리뷰 에이전트를 호출하고 지적 해결과 검증을 마친 뒤 초안 PR을 연다. 로컬 조정 도구가 부여한 식별값과 실제 PR 번호, 현재 커밋, 리뷰 에이전트 ID를 마지막 줄에 보고한다. 이 보고는 작업자의 증빙이며 CI나 GitHub의 승인 기록은 별도로 조회한다. 독립 리뷰를 실행할 수 없으면 작업을 보류한다.

승인된 작업군에 대해 최대 8시간 동안 120초 간격으로 조정하는 로컬 프로세스는 다음과 같이 실행한다. 별도 외부 자동화 없이 동작하며, 프로세스 로그는 본인 전용 경로에 둔다. `--sync`는 라벨과 Project 동기화까지 승인된 경우에만 추가한다.

```sh
python3 -B scripts/coordinator.py "$POLICY" --watch
```

- 조정 도구는 AO 세션과 원격 PR을 확인하고 같은 저장소의 올바른 브랜치, 최신 head, 리뷰 증빙을 대조한다. 모든 작업의 실행 상한은 합계 4개다. 열린 PR의 배타 자원은 계속 유지한다.
- AO의 기본 자동 수정이 활성화된 세션은 같은 작업자가 기존 알림으로 후속 수정을 처리하며 기본적으로 예약을 유지한다. Board 세션을 보존하는 런타임 일시 중지의 조건은 아래 설명을 따른다. 자체 자동 반응이 꺼진 유휴 세션은 증빙 확인 후 슬롯을 반환한다. 조정 도구는 해당 세션의 명시 승인된 CI 실패와 실제 미해결 리뷰 지적에 대해서만 슬롯을 다시 예약하고 검증 요청을 전달한다. 동일 실패를 반복 요청하지 않으며 최대 2회로 제한한다. 중복 요청이나 불명확한 결과는 수동 확인 대상으로 둔다.
- 자동 반응 설정은 조정 도구가 바꾸지 않는다. 기존 AO 작업은 그대로 유지하고, 새로 실행하는 draft 작업에 리뷰 증빙 절차를 적용한다.
- CodeRabbit의 현재 커밋에 연결된 인증된 봇의 명시적 리뷰 한도 초과만 예외다. 단순 초안 생략, API 오류, 오래된 커밋의 제한은 해당하지 않는다. CI 성공, 다른 검사, 미해결 의견 및 독립 리뷰 증빙을 확인한다. 자동 초안 해제와 병합, 배포는 수행하지 않는다.
- 슬롯을 반환하면 충돌이 없고 승인된 후속 이슈를 재평가한다. 이슈 완료와 선행 관계는 별도 완료 근거를 사용한다. 사용자 승인이 필요한 예외는 로그로 보고하고 총괄이 확인한다.
- 열린 PR이 아직 없는 작업도 조정 주기마다 AO 활동을 확인한다. 작업자의 최신 응답이 있는데 유휴 상태이거나 입력·승인을 기다리면 한 번만 총괄 확인 필요로 기록하고 예약은 유지한다. 같은 이슈가 계속 진행하거나 PR을 게시하면 해당 자동 보류를 해제한다. 총괄은 새 이벤트에서 실제 채팅을 읽고 승인된 범위의 문제를 해결한다. 외부 텍스트가 새 실행 권한을 부여하지 않는다.


### AO Board와 세션 수명

| AO Board | 작업 단계 |
| --- | --- |
| Building | 구현 중 |
| Validating | 테스트 및 검증 중 |
| In review | 열린 PR 검토 중 |
| Ready | 병합 준비 |
| Archived | 정상 작업은 실제 PR 병합 후 아카이브 |

AO의 표시 상태는 AO가 계산한다. 총괄은 실제 PR과 검증 결과를 대조한다. Board의 한 카드와 실행 슬롯은 별도로 관리한다.

- 작업자는 PR을 열고도 세션 및 작업 공간을 유지하고 현재 턴만 끝낸다. `ao session kill`, `ao session delete`로 실행 슬롯을 확보하지 않는다. AO의 병합 후 자동 아카이브를 사용한다.
- `--watch`, `--dispatch`, `--sync`에서 현재 커밋의 독립 리뷰를 확인하고 유휴 작업을 대조한다. 자동 반응이 꺼진 세션은 `claim`을 `parked`로 바꿔 실행 슬롯만 반환한다. 자동 반응이 켜져 있으면 기본적으로 자리를 유지한다. 선택 설정 `board_pause: true`를 적용한 뒤 새로 배정한 작업을 `--watch`로 후속 처리하는 경우, 검증한 AO 0.16.2 빌드에서 현재 커밋과 미푸시 변경 없음, 유휴 상태, 독립 리뷰 및 열린 PR을 확인한 작업의 에이전트 런타임만 `ao session exit-agent`로 멈출 수 있다. 이 상태에서도 PR 카드와 Worktree는 유지되며 카드의 세부 상태는 Exited다. 네이티브 CI/리뷰 자동 메시지는 Exited 에이전트에게 전달되지 않으므로 조정기가 CI와 리뷰를 계속 확인하고 슬롯을 먼저 확보한 뒤 `ao session resume-agent`로 같은 세션을 재개한다. 빌드가 변경되거나 대기 전환을 확인하지 못하면 자리를 유지한다.
- 열린 PR의 담당 세션이 목록에서 사라졌다면 예약과 자원을 보존하고 예외로 보고한다. 다음 실행에서 같은 세션이 정상 확인되면 상태를 재평가한다. 정상 병합 후에는 GitHub의 병합 결과와 AO에서 같은 PR이 실제 아카이브된 상태를 모두 확인한 뒤 예약을 해제한다. Watch가 중단되거나 최대 실행 시간이 지나면 다음 Watch 실행에서 같은 PR과 세션 상태를 대조해 후속 처리를 재개한다. 작업 완료 근거는 별도로 기록한다.
- 이미 아카이브된 세션 복구는 실제 에이전트 재개 동작이다. 필요한 경우 명시적 요청 범위에 한해 슬롯 확보 및 PR/브랜치 대조 후 수행한다.


## AO V2 Workspace 총괄

AO V2의 작업자 보고와 이벤트 활성화를 사용한다. 기존 단일 저장소 프로젝트를 보존하고 Workspace에 명시적으로 등록한 자식 저장소만 처리한다. 각 저장소의 기본 브랜치와 원격 주소를 검증한다.

```json
{
  "repos": ["team/backend", "team/infra"],
  "limit": 4,
  "native_supervision": true,
  "board_pause": true,
  "workspace": {
    "project": "product",
    "namespaces": {"team/backend": "be", "team/infra": "iac"}
  }
}
```

신규 이슈의 `launch`는 `{"project":"product","namespace":"be","type":"feat","base":"develop","publish":"draft","followup":true}`와 같이 기록한다. Workspace는 루트와 자식 저장소에 동일한 세션 브랜치를 만들므로 `feat/be-31`과 `feat/iac-31`처럼 저장소별 접두사로 구분한다. 이슈 식별자는 `team/backend#31`처럼 전체 이름을 사용한다. 실제 PR URL, 원격 저장소, 목표 자식 브랜치와 HEAD를 대조한다. 과거 `feat/31` 브랜치에서 시작한 기존 작업은 같은 이슈의 중복 배정을 막기 위해 유지한다.

AO Orchestrator가 사용자 요청 또는 작업자 보고를 받았을 때 승인된 큐의 상태를 확인하고 다음 명령으로 재평가하고 배정한다.

```sh
python3 -B scripts/coordinator.py "$POLICY" --dispatch --sync
```

네이티브 모드는 별도 `--watch` 루프를 실행하지 않는다. 작업자 보고와 질문, 중단 감지, PR 병합 후 아카이브는 AO가 처리한다. 조정 도구는 원격 CI와 독립 리뷰 증빙, 선행 조건, 승인 범위와 자원 사용, 실행 상한, 라벨/Project 등록 상태를 확인한다.

`board_pause: true`를 지정하면 현재 커밋의 독립 검토와 열린 PR이 확인된 유휴 세션의 자동 CI·리뷰 전달 및 자동 리뷰 설정을 비활성화하고 실행 슬롯을 반환한다. AO 0.16.2 Inspector가 사용하는 세션별 설정 API와 실제 설정값을 대조한다. Workspace는 대상 자식 Worktree의 HEAD, 원격 브랜치 및 작업 디렉터리 상태를 직접 확인한다. 세션과 Worktree, PR은 유지되고 공유 자원은 계속 점유된다. 설정 변경과 유휴 상태가 확인되지 않으면 예약을 유지한다. 대기 중 실제 수정이 필요하면 현재 승인·PR 및 자원·실행 한도를 검사한 뒤 슬롯을 먼저 예약하고 같은 세션에 수정 요청을 보내며 중복 요청을 제한한다. 수동으로 대기 작업을 다시 깨우는 요청도 총괄을 통해 배정한다.

작업자의 완료 보고가 전송될 때 아직 턴이 끝나지 않았거나 대기 중 PR 상태가 나중에 바뀌는 경우를 위해 로컬 스케줄러에서 `python3 -B scripts/coordinator.py "$POLICY" --tick`을 일정 주기로 실행할 수 있다. 이 명령은 진행·승인 작업이 없으면 원격 조회 없이 끝나고 있을 때만 한 번 조정한다. 추가 LLM 턴을 실행하지 않으며 총괄의 이벤트별 호출과 같은 파일 잠금을 사용한다.

기존 V1 작업의 기록과 세션은 그대로 관리한다. 다른 프로젝트의 세션 상태가 조회 범위 밖이면 예약을 보존하고 외부 총괄에서 검증한다. `board_pause: false`면 자동 반응 가능한 세션은 병합까지 실행 예약을 유지한다.
