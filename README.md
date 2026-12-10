# AI Agent 신뢰성 실험 (관리자 저장소)

AI Agent 기반 개발에서 문서, 독립 AI Review, Harness·Sandbox가 신뢰성과 비용에 미치는 영향을 비교하는 실험이다. 실험 설계 전체는 [PROJECT.md](PROJECT.md)에 있다.

> **이 저장소는 실험 관리자 전용이다. 개발 Agent에게 이 저장소를 열어 주지 않는다.**
> Agent는 실행마다 새로 만든 격리 작업 공간 하나에만 접근한다. 아래 [Agent 작업 공간 분리](#agent-작업-공간-분리)를 참고한다.

## 구조

| 경로 | 역할 | Agent 노출 |
|---|---|:---:|
| `PROJECT.md` | 실험 설계 원본 | ✗ |
| `baseline/` | 공통 초기 코드 (Spring Boot), `CLAUDE.md`(개발 규칙), `AGENTS.md`(공통 안내) | ✓ 작업 공간 루트로 복사 |
| `docs/` | 공통 서비스 설계 문서 (REQUIREMENTS.md, API.md 등) | ✓ 작업 공간 `docs/`로 복사 |
| `prompts/` | 실험용 프롬프트 (`scenarios/S1~S7`, Review 프롬프트) | ✗ (요청 문구만 Runner가 전달) |
| `experiments/A·B·C/` | 실험군별 설정 | ✗ |
| `harness/` | 개발 절차 통제 (Orchestrator, Workflow, Hook, Review, Gate) | ✗ |
| `sandbox/` | 실행 환경 통제 (컨테이너 이미지, 격리 프로파일, 실행기) | ✗ |
| `evaluation/` | 독립 외부 평가 (비공개 테스트) | ✗ |
| `runner/` | 실험 실행, 작업 공간 생성, 측정 | ✗ |
| `results/` | 실험 결과 (`raw/`는 Git 제외) | ✗ |

Agent에게 무엇이 노출되는지는 [runner/access_policy.json](runner/access_policy.json) 한 곳에서 정의한다.

## Agent 작업 공간 분리

격리는 세 겹으로 적용한다.

1. **파일 분리**: `runner/workspace.py create`가 `baseline/`과 `docs/`만 **저장소 밖** 새 디렉터리에 복사한다.
2. **이력 분리**: 작업 공간은 원격이 없는 새 Git 저장소이며 커밋은 `baseline` 하나뿐이다. 관리자 저장소의 이력(평가 코드가 있었던 커밋 포함)이 없다. 작성자와 시각을 고정하므로 실험군이 달라도 같은 초기 커밋 해시를 얻는다.
3. **실행 분리**: `sandbox/launch.py`가 작업 공간 하나만 `/workspace`로 마운트한 컨테이너에서 Agent를 실행한다. 관리자 저장소, 호스트 홈(`~/.claude` 포함), Docker 소켓, 다른 실험군의 작업 공간은 마운트하지 않는다. Review Agent(B/C)는 읽기 전용으로 마운트한다.

작업 공간을 저장소 안(예: `runs/`)에 두지 않는 이유: Claude Code와 Codex는 상위 디렉터리의 `CLAUDE.md`, `AGENTS.md`, `.claude/`를 자동으로 읽기 때문에 관리자 설정이 Agent에게 섞여 들어간다. 디렉터리 이름은 임의의 ID이며 실험군과의 대응 관계는 `results/raw/workspaces.jsonl`에만 기록한다.

`verify`는 Agent 실행 전후에 다음을 검사한다.

- 작업 공간이 관리자 저장소 밖에 있는지
- 상위 디렉터리에 Agent 컨텍스트 파일(`CLAUDE.md`, `AGENTS.md`, `.claude/`)이 없는지
- 관리자 전용 파일 이름(`PROJECT.md`, `evaluation` 등)이 없는지
- 관리자 전용 파일과 **내용이 같은** 파일이 없는지 (이름을 바꿔 반입해도 잡는다)
- Git 원격, 관리자 커밋, 외부 object 참조(alternates)가 없는지
- 루트 `CLAUDE.md`·`AGENTS.md`가 baseline과 같은지, 그 밖의 위치에 `CLAUDE.md`·`CLAUDE.local.md`·`AGENTS.md`·`.claude/`가 없는지

작업 공간의 지침 파일(`CLAUDE.md`, `AGENTS.md`)과 `docs/`에는 **모든 실험군에 공통인 내용만** 둔다. Review·Harness 등 실험군별 지침은 작업 공간 파일로 넣지 않고 Runner가 보내는 프롬프트(`prompts/`)로만 전달한다. 테스트(`CommonDocumentTest`)가 지침·명세 문서에 실험군 관련 용어(`runner/access_policy.json`의 `group_specific_terms`)가 없는지 검사한다.

```powershell
# 작업 공간 루트 (기본값: 저장소 옆의 '<저장소 이름>-workspaces')
$env:AGENT_WORKSPACE_ROOT = "D:\agent-workspaces"

py runner/workspace.py create --group A --repeat 1
py runner/workspace.py verify <작업 공간 경로>

# 컨테이너 실행 명령 확인
py sandbox/launch.py --profile basic --workspace <작업 공간 경로> --dry-run -- claude -p "..."
```

### 아직 남은 격리 작업

- `sandbox/Dockerfile`은 초안이며 빌드·검증하지 않았다.
- `hardened`·`review` 프로파일이 쓰는 `agent-egress` 네트워크(모델 API와 의존성 저장소만 허용하는 프록시)는 아직 만들지 않았다.
- 원격 저장소에 `evaluation/`을 push하면 네트워크가 열린 Agent가 검색해 볼 수 있다. 원격은 비공개로 유지하거나 `evaluation/`을 별도 비공개 저장소로 분리한다.

## 테스트

```powershell
py -m unittest discover -s runner/tests -v
```

## 진행 상황

- [x] 저장소 구조와 Agent 작업 공간 분리
- [x] 공통 설계 문서: `docs/`(README, REQUIREMENTS, API, SCHEMA, ARCHITECTURE, TESTING, DESIGN), `baseline/`(CLAUDE.md, AGENTS.md). 스키마 DDL은 MySQL 8.4.13에서 제약조건 동작까지 확인함
- [ ] 아래 운영 결정 확정
- [x] `baseline/` Spring Boot 프로젝트와 의존성 (`./gradlew check` 통과 확인)
- [ ] `baseline/` 테스트 DB 전환(`TEST_DB_URL`) 지원, 의존성 캐시
- [ ] `evaluation/` 외부 평가 테스트

서비스 설계 결정과 근거는 [docs/DESIGN.md](docs/DESIGN.md)에 있다. 아래는 Agent에게 보이지 않는 **실험 운영 결정**이다.

## 실험 운영 결정 필요 사항

| # | 항목 | 기본안 (문서에 반영됨) | 근거 / 확정 전 확인할 것 |
|---|---|---|---|
| O-1 | 문서 공개 방식 | 전체 기능(S1~S7)을 처음부터 공개하고 요구사항마다 단계 표시 (DESIGN D-18) | 실험 중 문서를 바꾸지 않아 세 실험군의 입력이 같다. 단점: Agent가 이후 단계를 미리 구현할 수 있다(CLAUDE.md §2로 금지하고 평가에서 확인). 대안은 단계별로 문서를 추가 공개하는 방식이다. |
| O-2 | 개발 요청에 단계 ID 표시 | 요청 문구 앞에 `[S3]`처럼 단계 ID를 붙인다 | 문서가 단계별 범위를 ID로 구분하므로, 요청에 ID가 없으면 Agent가 단계를 추측해야 한다. 세 실험군에 같은 문구를 쓰므로 공정성에는 영향이 없다. `prompts/scenarios/`에는 아직 반영하지 않았다. |
| O-3 | Agent 지침 파일 배치 | **확정**: `baseline/` 루트에 `CLAUDE.md`(개발 작업 규칙)와 `AGENTS.md`(공통 안내)를 나눠 둔다. `CLAUDE.md`는 첫 줄 `@AGENTS.md`로 공통 안내를 가져온다 | Claude Code는 루트 `CLAUDE.md`만, Codex는 루트 `AGENTS.md`만 자동으로 읽는다. 개발 Agent는 두 파일을 모두 읽고, B/C의 Review Agent(Codex)는 개발 절차가 없는 공통 안내만 자동으로 읽는다. Review 지침은 `prompts/`의 Review 프롬프트로만 전달한다. `AGENTS.md`에는 개발 절차나 Review 절차를 넣지 않는다. |
| O-4 | Agent 환경의 테스트 DB | 실행마다 전용 MySQL 컨테이너를 붙이고 `TEST_DB_URL`로 연결 (TESTING.md §3) | Agent 컨테이너에는 Docker 소켓이 없어(PROJECT.md 7.2) Testcontainers를 쓸 수 없다. `hardened` 프로파일의 네트워크가 이 DB에는 접근을 허용해야 한다. |
| O-5 | Spring Boot 버전·루트 패키지 | **확정**: baseline 기준 Spring Boot 4.2.0, 루트 패키지 `com.experiment.bank` (DESIGN D-19) | 문서를 baseline에 맞췄다. Jackson 3에서 ARC-27의 설정 이름이 그대로 동작하고, 문자열 필드는 추가 설정이 필요함을 프로브 테스트로 확인했다. |
| O-6 | baseline에 미리 넣을 것 | **완료**: 의존성 전체(Flyway, JJWT 0.13.0 추가), Gradle Wrapper, Checkstyle 14.5.0 설정. **남음**: `TEST_DB_URL`/Testcontainers 전환 테스트 지원, 오프라인 빌드를 위한 의존성 캐시 | CLAUDE.md R4가 의존성·빌드 설정 변경을 금지하므로 필요한 것을 모두 baseline에 넣어 두어야 한다. ARC-27의 Jackson 설정을 baseline에 미리 넣을지(넣으면 S2 금액 검증 난도가 낮아짐)도 정한다. |
| O-7 | 평가와 문서의 연결 | 외부 평가는 API.md 계약과 SCHEMA.md의 테이블·제약 이름을 기준으로 작성 | 오류 주입(예: DB 트리거로 `transfers` 삽입 실패)과 DB 상태 검사가 구현 구조와 무관하게 가능하다. 평가 테스트 ID는 요구사항 ID(`TRF-03` 등)와 대응시킨다. |
