# Agent Toolkit

Codex에서 변경을 작은 커밋으로 나누고, 독립적으로 검토하고, 근거를 담은 PR을 작성하기 위한 개인 도구 모음입니다. 기술 경험 검토와 블로그 작성에도 같은 검증 기준을 적용합니다.

## 빠른 시작

Git과 Python 3.11 이상이 필요합니다. 이 저장소와 설치할 지침을 검토한 뒤 필요한 항목을 선택하세요.

```sh
git clone https://github.com/pp8817/agent-toolkit.git
cd agent-toolkit
python3 scripts/validate.py
python3 scripts/install.py skills/commit
```

전체 설치는 `python3 scripts/install.py`로 실행합니다. 설치 경로는 `$CODEX_HOME`이며 기본값은 `~/.codex`입니다. 스킬 폴더와 역할 TOML 파일을 하나씩 심볼릭 링크로 연결합니다. 기존 경로는 보존하고 건너뜁니다. 전역 AGENTS.md와 모델, 권한 설정은 바꾸지 않습니다.

저장소를 이동하면 링크도 다시 연결해야 합니다. 업데이트 전 변경 내용을 확인하고 `git pull --ff-only`로 반영하세요. 제거할 때는 설치한 링크인지 확인한 다음 해당 링크만 해제하세요.

## 스킬

| 스킬 | 요청 예시 |
| --- | --- |
| [commit](skills/commit/SKILL.md) | 이번 변경만 동작 단위로 나눠서 커밋해 줘. |
| [independent-review](skills/independent-review/SKILL.md) | 대상 브랜치와 비교하고 아직 커밋하지 않은 파일까지 독립 리뷰해 줘. |
| [pr](skills/pr/SKILL.md) | 마이그레이션 번호 중복을 확인하고 PR 본문을 작성해 줘. |
| [capture](skills/capture/SKILL.md) | 모바일에서 저장 전후의 같은 영역을 캡처해 줘. |
| [toss-diagram](skills/toss-diagram/SKILL.md) | 실패 후 재시도를 검토할 수 있게 호출 순서를 그려 줘. |
| [engineering-case-review](skills/engineering-case-review/SKILL.md) | 처리량 개선을 주장할 수 있는 측정 조건과 반례를 확인해 줘. |
| [resume-engineering-blog](skills/resume-engineering-blog/SKILL.md) | 의사결정과 측정 근거 중심으로 기술 글을 다듬어 줘. |

PR 작업은 commit, independent-review, capture, toss-diagram과 연결됩니다. 독립 리뷰는 사용 가능한 코드 그래프 도구와 [외부 보안 검토 스킬](https://github.com/trailofbits/skills/tree/main/plugins/differential-review/skills/differential-review)을 조건에 따라 활용합니다. 외부 도구와 원본 패키지는 설치하지 않습니다. 캡처와 도식은 이용 가능한 도구에 맞춰 동작하는 공개용 지침입니다.

## 에이전트

| 역할 | 독립적으로 확인할 질문 |
| --- | --- |
| [architect](agents/architect.toml) | 작업을 어떻게 나눠야 공유 파일과 배포 순서가 충돌하지 않는가? |
| [tester](agents/tester.toml) | 명세에서 도출한 경계값과 실제 동작이 일치하는가? |
| [reviewer](agents/reviewer.toml) | 어떤 조건에서 기존 동작이 깨지는가? |
| [db_reviewer](agents/db_reviewer.toml) | 동시 쓰기와 스키마 전환 도중에도 데이터가 보존되는가? |
| [security_reviewer](agents/security_reviewer.toml) | 변경 경로에서 인증과 권한 검사가 유지되는가? |

작업에 필요한 역할만 호출하세요. 역할별 지침은 별도의 운영체제 권한 경계를 만들지 않습니다. 개인 규칙은 [AGENTS.md](AGENTS.md)에서 필요한 부분만 선택해 사용할 수 있습니다.

## 공개본 관리

공개 가능한 내용만 이 저장소의 `skills/<name>/` 또는 `agents/<name>.toml`에 작성합니다. 비공개 프로젝트 지침, 계정 정보, 사용자 데이터와 재배포 권한이 불분명한 자료는 제외합니다. 스킬·역할의 메타데이터와 로컬 링크, 일부 민감정보 패턴을 검사합니다. 자동 검사만으로 공개 가능 여부를 판단할 수 없으므로 diff도 검토합니다.

```sh
python3 -B -m unittest discover -s tests -v
python3 scripts/sync.py skills/commit
```

첫 실행은 선택한 경로의 변경과 Git 트리 ID를 보여줍니다. 게시 권한을 가진 관리자는 최초 한 번 로컬 설정에 신뢰하는 원격 주소를 등록하고, 실제 검토한 ID로 게시합니다. 아래 예시의 값을 본인 저장소에 맞게 바꾸세요.

```sh
git config --local toolkit.publishTarget git@github.com:OWNER/REPO.git
python3 scripts/sync.py skills/commit --publish REVIEWED_TREE_ID
```

로컬 main과 원격 main이 다르거나 검토 후 내용이 바뀌면 게시를 중단합니다. 푸시가 실패하면 로컬 커밋을 보존합니다. 원격과 비교한 뒤 일반 푸시로 재시도하세요. 동기화 명령은 선택한 공개본만 다루며 홈 디렉터리를 감시하지 않습니다. 개인 차단어는 `~/.config/agent-toolkit/private-terms`에 한 줄에 하나씩 보관할 수 있습니다.
