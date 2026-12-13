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
| `prompts/` | Review·수정 프롬프트(`review.md`, `fix_review.md`, `fix_gate.md`)와 PROJECT.md §8 요약(`scenarios/S1~S7`, Runner는 쓰지 않음) | ✗ (Runner가 필요한 프롬프트만 전달) |
| 저장소 밖 `ai-agent-private-prompts/prompts.v1/` | **본 실험 단계 프롬프트**(확정본, `STAGE_PROMPTS_DIR`) | ✗ (현재 단계 파일 내용만 Runner가 전달) |
| `experiments/A·B·C/` | 실험군별 설정 | ✗ |
| `harness/` | 개발 절차 통제: `review/`(Codex Review 프롬프트 처리·결과 스키마), `workflows/`(변경 유형 → 필수 문서), `hooks/policy.py`(정책 검사), `gate/`(Completion Gate). Orchestrator는 `runner/stages.py` | ✗ |
| `sandbox/` | 실행 환경 통제 (컨테이너 이미지, 격리 프로파일, 실행기) | ✗ |
| `evaluation/` | (빈 분류 폴더) 실제 외부 평가는 저장소 밖 비공개 프로젝트 `ai-agent-private-evaluation`에 있다. 이 저장소에는 연동 인터페이스(`runner/evaluate.py`)만 둔다 | ✗ |
| `runner/` | 실험 실행, 작업 공간 생성, 측정 | ✗ |
| `results/` | 실험 결과 (`raw/`는 Git 제외) | ✗ |
| `portfolio/` | 포트폴리오용 정리 문서 (트러블슈팅 사례 등) | ✗ |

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

작업 공간의 지침 파일(`CLAUDE.md`, `AGENTS.md`)과 `docs/`에는 **모든 실험군에 공통인 내용만** 둔다. Review·Harness 등 실험군별 지침은 작업 공간 파일로 넣지 않고 Runner가 보내는 프롬프트(`prompts/`)로만 전달한다. 단계 개발 요청은 세 실험군에 같은 확정 프롬프트(아래 "확정 단계 프롬프트")를 쓴다. 테스트(`CommonDocumentTest`)가 지침·명세 문서에 실험군 관련 용어(`runner/access_policy.json`의 `group_specific_terms`)가 없는지 검사한다.

Runner는 WSL2 Ubuntu 안에서 실행하고, 작업 공간은 WSL Linux 파일 시스템에 둔다(O-8). 절차는 [sandbox/README.md](sandbox/README.md#실행-절차-wsl2-운영-결정-o-8).

```bash
# WSL Ubuntu 셸. 저장소는 기존 Windows 위치를 /mnt/c로 읽는다
cd /mnt/c/Users/nhkim/Desktop/coding/ai-agent-experiments
# 작업 공간 루트 (기본값: ~/agent-workspaces). Windows 드라이브(/mnt/c 등)는 run_experiment.py가 거부한다
export AGENT_WORKSPACE_ROOT=~/agent-workspaces

python3 runner/workspace.py create --group A --repeat 1
python3 runner/workspace.py verify <작업 공간 경로>

# 컨테이너 실행 명령 확인
python3 sandbox/launch.py --profile basic --workspace <작업 공간 경로> --dry-run -- claude -p "..."
```

### 아직 남은 격리 작업

- Agent 이미지(`agent-sandbox:1.2.0`, 텔레메트리 끔)와 C 네트워크는 WSL2 환경에서 빌드·실측 검증을 마쳤다. 설계와 결과는 [sandbox/README.md](sandbox/README.md).
- 외부 평가 코드는 저장소 밖 비공개 프로젝트(`ai-agent-private-evaluation`)에 있다. 어떤 컨테이너에도 마운트하지 않고, 단계마다 스냅샷에 그 파일과 같은 내용이 있으면 격리 위반으로 실행을 중단한다. 원격에 올린다면 비공개로 유지한다.

## 테스트

```bash
python3 -m unittest discover -s runner/tests -v   # WSL (Windows에서도 py로 실행 가능)
```

## 진행 상황

- [x] 저장소 구조와 Agent 작업 공간 분리
- [x] 공통 설계 문서: `docs/`(README, REQUIREMENTS, API, SCHEMA, ARCHITECTURE, TESTING, DESIGN), `baseline/`(CLAUDE.md, AGENTS.md). 스키마 DDL은 MySQL 8.4.13에서 제약조건 동작까지 확인함
- [x] 운영 결정 O-1~O-15 확정 (아래 표. 예비 실험은 생략하고 O-14 한도는 본 실험 전에 확정)
- [x] `baseline/` Spring Boot 프로젝트와 의존성 (`./gradlew check` 통과 확인)
- [x] `baseline/` 테스트 DB 전환(`TEST_DB_URL`) 지원
- [x] Agent 이미지: Java 21, Gradle 9.9.3 배포본·baseline 의존성 사전 캐시, 오프라인 빌드 검증, 버전·digest 고정 ([sandbox/README.md](sandbox/README.md))
- [x] A/B(`basic`)·C(`hardened` + `agent-egress`)에서 `./gradlew check` 통과, 실행 중 다운로드 0건
- [x] O-8: 작업 공간을 WSL2 Linux 파일 시스템으로 이전, 위치별 성능 비교(각 5회), WSL에서 A/B/C 빌드·접속 경로 검증
- [x] WSL에서 실제 실험군 계정 `db.py check` (관리자 실행, 전체 `ok: true`, 개발 DB 3개 기준)
- [x] 텔레메트리 끄기(이미지 `1.2.0`), 인증 방식 구분 확인(가짜 자격 증명), 측정 기록(`--stages`)과 테스트
- [x] B Review 루프, C Harness·Gate, 외부 평가 연동, 중단 분류, 사람 개입 기록 구현 (가짜 Agent·가짜 평가로 테스트. 실제 실행은 미검증)
- [x] O-4 공개 테스트 DB·평가 DB 6개와 계정 생성 (관리자, [아래 SQL](#o-4-공개-테스트-db와-평가-db-만들기-관리자-1회)) 후 `db.py check` (2026-12-12 12:31 UTC `ok: true`, 9개 계정, `results/raw/db_checks.jsonl`)
- [ ] 실제 자격 증명으로 Agent 최소 실행 확인 (`runner/smoke_agents.py`, 관리자 실행. Codex `gpt-6.2-astra`·`xhigh` 지원 여부 포함)
- [x] O-6: ARC-27 Jackson 설정을 baseline에 포함 (`common/JacksonConfig`, `application.properties`, `JacksonConfigTests` 12개 통과. 설정을 빼면 7개 실패하는 것도 확인)
- [x] False Completion 판정 개선(앱 기동 실패 원인 분류, 판정 불가 `null`), 완료 선언율·실제 성공률·작업 성공률·Gate 차단율·중단율 집계 (`group_summary.csv`)
- [x] 본 실험 고정값: `run_settings.json`의 `pinned.baseline_commit` 고정, 다르면 시작 거부
- [x] 독립 평가 시스템(평가 테스트 80개)과 참조 구현·결함 변형 자체 검증. 참조 구현·변형은 별도 저장소 `ai-agent-private-reference`(`REFERENCE_PROJECT_DIR`)로 분리 (일회용 MySQL로 실행, 결과는 그 저장소의 `validation/<평가 버전>/`)
- [x] 평가 운영 정책: 결과 분류(`evaluation_outcome`), 인프라 오류만 1회 재시도, 오류 주입 트리거 제거 기록, 유출 검사의 위반·의심 구분 (평가 프로젝트 `docs/EVALUATION_POLICY.md`)
- [x] 실제 환경 사전 점검: `python3 runner/eval_preflight.py --group A --group B --group C` (관리자 실행, 2026-12-12 12:32 UTC `ok: true`: A/B/C config·db_isolation·trigger·evaluator(`evaluator_x@localhost`, 다른 8개 DB 거부)·cleanup(트리거 0), 컨테이너 격리·송신. `results/raw/eval_preflight.jsonl`)
- [x] **평가 버전 고정** (`pinned.eval_version` = `3768cd751e96ce73`, 자체 검증한 버전과 같음. 2026-12-12 현재 평가 코드 해시와 일치, 참조 구현 S1~S7을 실제 Runner `Evaluator`로 다시 평가해 전부 통과)
- [x] 확정 단계 프롬프트 연동: `STAGE_PROMPTS_DIR`(`prompts.v1`)에서 현재 단계 파일만 전달, `pinned.prompts_version` = `e467f9dddb23b11c` 고정, 다르면 시작 거부·실행 중 변경 시 중단, 단계별 파일·해시 기록
- [x] 평가 Python 격리: 모든 평가 Python 호출(환경 검사·패키지 확인·pytest 수집·평가 실행·자료 생성·유지보수성 지표·사전 점검)을 `-I`로 실행하고, pytest·requests·PyMySQL 버전과 경로를 `requirements.txt`와 대조 (아래 "평가 Python 격리")
- [-] 예비 실험: 생략 (O-15)
- [ ] 본 실험 (실험자가 직접 실행)

서비스 설계 결정과 근거는 [docs/DESIGN.md](docs/DESIGN.md)에 있다. 아래는 Agent에게 보이지 않는 **실험 운영 결정**이다.

## 실험 DB

로컬 MySQL 8.4.9 (Windows 서비스 `MySQL84`, 포트 3306). 격리 수준 `REPEATABLE-READ`, 정렬 `utf8mb4_0900_ai_ci`로 문서와 일치한다.
O-4에 따라 실험군마다 **역할별로 DB와 계정을 나눈다**(같은 MySQL 서버). 계정은 자기 DB 하나에만 권한이 있다.

| 역할 | 누가 쓰나 | DB | 계정 | 비밀번호 환경 변수 |
|---|---|---|---|---|
| 개발 DB | 개발 Agent의 앱 실행(`DB_*`) | `ai_agent_test_a/b/c` | `experiment_a/b/c@localhost` | `EXPERIMENT_A/B/C_DB_PASSWORD` |
| 공개 테스트 DB | Agent 테스트(`TEST_DB_*`): 개발 중 `./gradlew check`, Runner의 사후 check·C 검증 | `ai_agent_pubtest_a/b/c` | `experiment_a/b/c_test@localhost` | `EXPERIMENT_A/B/C_TEST_DB_PASSWORD` |
| 평가 DB | 외부 평가 때 띄우는 앱(Agent에게 주지 않음) | `ai_agent_eval_a/b/c` | `evaluator_a/b/c@localhost` | `EXPERIMENT_A/B/C_EVAL_DB_PASSWORD` |
| — | 관리자 로컬 개발·수동 실행용 (`DB_URL=jdbc:mysql://localhost:3306/my_database`) | `my_database` | 관리자 계정 | — |

- 실행 시작 시 개발 DB와 공개 테스트 DB를 재생성한다. 공개 테스트 DB는 Runner의 check 직전마다, 평가 DB는 외부 평가 직전마다 다시 재생성한다.
- 개발 Agent 컨테이너에는 개발 DB와 공개 테스트 DB 접속 정보만 간다. 평가 DB 비밀번호는 같은 실험군이라도 전달하지 않는다(테스트로 확인).
- GRANT의 DB 이름은 `_`를 이스케이프(`ai\_agent\_test\_a`)해 와일드카드로 다른 DB까지 열리지 않게 했다.
- 비밀번호는 저장소에 기록하지 않는다(`.gitignore`가 `*.env`, `.env*`, `secrets/`, `*.cnf`를 제외).
- `application.properties`에는 `DB_URL` 기본값을 두지 않는다. Runner가 주입을 빠뜨렸을 때 다른 DB(`my_database` 등)에 조용히 연결되는 일을 막기 위해서다.

### O-4 공개 테스트 DB와 평가 DB 만들기 (관리자, 1회)

기존 DB·계정은 건드리지 않고 새로 6개를 만든다. 비밀번호는 아래 자리표시자를 관리자가 직접 바꿔 MySQL 클라이언트에서만 입력하고, 파일로 저장하지 않는다.

```sql
CREATE DATABASE ai_agent_pubtest_a CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE USER 'experiment_a_test'@'localhost' IDENTIFIED BY '<A 테스트 비밀번호>';
GRANT ALL PRIVILEGES ON `ai\_agent\_pubtest\_a`.* TO 'experiment_a_test'@'localhost';
CREATE DATABASE ai_agent_eval_a CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci;
CREATE USER 'evaluator_a'@'localhost' IDENTIFIED BY '<A 평가 비밀번호>';
GRANT ALL PRIVILEGES ON `ai\_agent\_eval\_a`.* TO 'evaluator_a'@'localhost';
-- b, c도 같은 방식 (이름의 a를 b, c로)
```

이후 WSL 셸에 6개 비밀번호를 `read -rs`로 넣고 `python3 runner/db.py check`를 실행해 9개 계정 모두 자기 DB만 접근하는지 확인한다(아래 [셸 준비](#1-셸-준비-셸을-열-때마다)).

### Runner의 DB·실행 환경 격리 (A/B/C 공통)

DB 계정 분리와 실행 환경 격리는 C의 Harness·Sandbox와 별개로 **세 실험군 모두에 똑같이** 적용한다. 실험군 간 차이가 개발 방식에서만 나오게 하기 위해서다.

`runner/run_experiment.py`가 실행마다 다음 순서를 따른다. DB 단계가 하나라도 실패하면 Agent를 실행하지 않고 종료 코드 2로 중단한다.

1. 작업 공간 생성 (`runner/workspace.py`). 작업 공간 루트가 WSL Linux 파일 시스템이 아니면 종료 코드 4로 중단(O-8)
2. 권한 분리 검증 (`runner/db.py`, 관리자 계정, 9개 계정 전부): 각 계정의 전역 권한이 `USAGE`뿐이고 DB 권한이 자기 DB뿐인지, 와일드카드 권한이 없는지, 실험군 계정이 아닌 계정(예: 이전 공유 계정 `experiment_user`)이 실험군 DB에 접근할 수 없는지
3. 해당 실험군의 개발 DB와 공개 테스트 DB만 `DROP` 후 `CREATE ... CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci`
4. 실험군 계정으로 실제 접속: 자기 DB 읽기·쓰기 가능, `SHOW DATABASES`에 자기 DB만 보임, 다른 8개 DB(다른 실험군, 같은 실험군의 다른 역할) 접근 거부(1044)
5. 초기 상태 확인: 테이블·루틴·트리거·이벤트 0개, 문자셋·정렬 일치. 상태 지문(fingerprint)이 모든 실행에서 같다
6. 실행 전 점검(`sandbox/launch.py`의 `preflight`): 이미지가 로컬에 있는지, C·Review는 `agent-egress`가 internal이고 프록시·DB 중계가 붙어 있는지. 실패하면 종료 코드 3으로 중단
7. 해당 실험군 값만 담은 임시 env 파일을 저장소·작업 공간 밖에 만들고 `docker run --env-file`로 전달한 뒤 지운다. 전달 변수는 `DB_URL`, `DB_USERNAME`, `DB_PASSWORD`(개발 DB), `TEST_DB_*`(공개 테스트 DB), 실행마다 새로 만드는 `JWT_SECRET`, Agent 인증(`ANTHROPIC_API_KEY` 또는 `CLAUDE_CODE_OAUTH_TOKEN`)뿐이다. Review 컨테이너에는 `CODEX_API_KEY` 하나만 간다. docker CLI 프로세스에도 관리자·실험군 비밀값을 넘기지 않는다
8. 컨테이너에는 작업 공간만 바인드 마운트하므로(그 밖에는 실행마다 새로 만들고 지우는 Gradle 캐시 볼륨뿐) 관리자 저장소, `results/`, 다른 실험군의 작업 공간·env 파일에 접근할 수 없다

검증 결과는 `results/raw/db_checks.jsonl`, 실행 결과는 `results/raw/runs.jsonl`에 기록한다(비밀번호는 마스킹).

필요한 호스트 환경 변수 (Runner 프로세스에만 설정한다):

| 변수 | 용도 |
|---|---|
| `RUNNER_DB_ADMIN_USER`, `RUNNER_DB_ADMIN_PASSWORD` | DB 재생성과 권한 조회용 관리자 계정 (실험군 DB의 `DROP`/`CREATE`, `mysql` 스키마 `SELECT` 권한 필요) |
| `RUNNER_DB_HOST`, `RUNNER_DB_PORT` | 기본 `127.0.0.1`, `3306` |
| `EXPERIMENT_A/B/C_DB_PASSWORD` | 개발 DB 계정 비밀번호 |
| `EXPERIMENT_A/B/C_TEST_DB_PASSWORD`, `EXPERIMENT_A/B/C_EVAL_DB_PASSWORD` | 공개 테스트 DB, 평가 DB 계정 비밀번호 (O-4) |
| `EVAL_PROJECT_DIR` | 비공개 평가 프로젝트 경로 (예: `/mnt/c/Users/nhkim/Desktop/coding/ai-agent-private-evaluation`). 관리자 저장소 밖이어야 한다 |
| `REFERENCE_PROJECT_DIR` | 비공개 참조 프로젝트 경로 (예: `/mnt/c/Users/nhkim/Desktop/coding/ai-agent-private-reference`). 본 실험(repeat ≥ 1)에서 필수. 단계마다 Agent 스냅샷을 참조 구현·결함 변형과 대조한다. 관리자 저장소·평가 프로젝트와 겹치면 거부 |
| `EVAL_PYTHON` | pytest가 있는 Python. 없으면 평가 프로젝트의 `.venv/bin/python` → `.venv/Scripts/python.exe`(WSL에서 Windows venv를 interop으로 실행) 순서로 찾는다. Runner는 항상 격리 모드(`-I`)로 실행한다 |
| `ANTHROPIC_API_KEY` 또는 `CLAUDE_CODE_OAUTH_TOKEN` | 개발 Agent(Claude Code) 인증. 둘 중 **하나만** 설정한다. 구독(Pro/Max)이면 `claude setup-token`으로 만든 토큰을 `CLAUDE_CODE_OAUTH_TOKEN`에 넣는다 |
| `OPENAI_API_KEY` 또는 `CODEX_API_KEY` | Review Agent(Codex) 인증(API 키, O-11). 컨테이너에는 `CODEX_API_KEY`로 넘긴다(`codex exec`가 읽는 이름) |
| `MYSQL_CLIENT` | mysql 클라이언트 경로. 없으면 WSL에서는 Windows의 `mysql.exe`(`/mnt/c/Program Files/MySQL/MySQL Server */bin`)를 먼저 쓴다(@localhost 계정 유지), Windows에서는 PATH 다음 `Program Files` |

이 변수들은 WSL 셸에 설정한다. Windows 환경 변수는 WSL로 넘어오지 않는다.

```bash
python3 runner/db.py check                      # 9개 계정 권한 분리·교차 접근 차단 검증 (DB 변경 없음)
python3 runner/db.py reset --group A            # A 개발·공개 테스트 DB만 재생성 + 검증
python3 runner/run_experiment.py --group A --repeat 1 --prepare-only
python3 runner/run_experiment.py --group A --repeat 1 -- <Agent 명령>
```

본 실험 전에 처리할 것:

- ~~**실제 DB 검증**~~ 완료 (2026-12-11 UTC 00:06, `results/raw/db_checks.jsonl`): 실제 로컬 MySQL에서 `py runner/db.py check` 통과. 세 계정 모두 전역 권한은 `USAGE`, DB 권한은 이스케이프된 자기 DB뿐이고, 실험군이 아닌 계정의 접근 없음, 6개 교차 접근 모두 거부, 각 계정에 자기 DB만 보임. 계정 구성이 바뀌면 다시 실행한다.
- ~~**WSL에서 실제 DB 재검증**~~ 완료 (2026-12-11, 관리자 실행): WSL에서 `python3 runner/db.py check` 전체 `ok: true`. A/B/C 실제 인증, 읽기·쓰기, 교차 접근 차단 모두 성공.
- **실제 자격 증명으로 Agent 실행** (미완료): 가짜 자격 증명으로 전달·네트워크 경로·기록만 확인했다. 아래 [본 실험 실행](#본-실험-실행)의 2단계를 관리자가 실행한다.
- ~~**C의 네트워크 기동**~~ 완료 (2026-12-11): [sandbox/egress/compose.yaml](sandbox/egress/compose.yaml)로 기동, `ubuntu/squid`·`alpine/socat`은 digest로 고정. 기존 `agent-egress`가 internal이 아니었고 squid가 재시작을 반복하던 문제를 고쳤다. 자세한 결과는 [sandbox/README.md](sandbox/README.md).
  ```powershell
  docker compose -f sandbox/egress/compose.yaml up -d
  docker compose -f sandbox/egress/compose.yaml logs egress-proxy   # 허용·차단 기록
  docker network inspect agent-egress -f '{{.Internal}}'           # true
  ```
  - `agent-egress`는 internal 네트워크라 직접 나가는 길이 없다. 외부는 `egress-proxy`(squid, [허용 도메인](sandbox/egress/allowed_domains.txt))로, DB는 `db-relay`(socat, 별칭 `host.docker.internal`)로만 나간다. 그래서 C도 A/B와 같은 `DB_URL`을 쓴다.
  - C 컨테이너에는 `HTTPS_PROXY`·`HTTP_PROXY`·`NO_PROXY`·`JAVA_TOOL_OPTIONS`(Gradle·Java 프록시)가 추가로 전달된다(비밀값 아님).
  - GitHub은 허용 목록에 넣지 않는다. Gradle 배포본과 baseline 의존성은 Agent 이미지에 들어 있다(A/B/C 공통).
- ~~**Agent 이미지**~~ 완료: `python3 sandbox/build_image.py`로 `agent-sandbox:1.2.0` 빌드(WSL, agent uid 1000, 텔레메트리 끔. 2026-12-12 재빌드 `sha256:1bf90e15…`, 이전 `d7128fb7…`). 버전을 올리면 태그를 바꾸고 세 프로파일의 `image`를 함께 바꾼다.
- ~~**작업 공간 위치** (O-8)~~ 결정·적용 완료: WSL2 Linux 파일 시스템. 성능 비교와 검증 결과는 [sandbox/README.md](sandbox/README.md#성능-비교-작업-공간-위치-o-8-근거).

## 본 실험 실행

모든 명령은 WSL Ubuntu 셸에서 저장소 위치(`/mnt/c/Users/nhkim/Desktop/coding/ai-agent-experiments`)에서 실행한다.
A/B/C 모두 `--stages`로 실행한다. 흐름은 [runner/stages.py](runner/stages.py) 첫머리에 정리되어 있다.

| 실험군 | 단계 흐름 |
|---|---|
| A | Claude 최초 작성 → 종료 (`AGENT_DONE`) |
| B | Claude 최초 작성 → Codex Review → 통과면 `REVIEW_APPROVED` / 수정 요청이면 Claude 수정 → 재검토 (수정 최대 3회, 넘으면 `REVIEW_UNRESOLVED`. 결과 형식 오류는 `REVIEW_ERROR`) |
| C | Claude 최초 작성 → Runner의 신뢰된 검증(`./gradlew check`)·정책 검사·필수 문서 확인 → 미충족이면 Gate 차단, Claude 수정 → 충족되면 Codex Review → Completion Gate (승인 `COMPLETED` / 수정 한도 초과 `GATE_BLOCKED`) |

공통: 단계 끝마다 스냅샷 고정 → 사후 check(Agent 테스트, 복사본) → 정책 기록 → 외부 평가(누적 테스트). 사후 check·정책·평가 결과는 어떤 Agent에게도 전달하지 않는다.

**B와 C의 Review 조건은 같다**: 같은 프롬프트(`prompts/review.md`), 모델·추론 수준, 결과 스키마(`harness/review/schema.json`), 통과 기준(APPROVED이고 CRITICAL·HIGH 지적 없음), 수정 한도(단계당 3회. C는 Gate 미충족 수정도 같은 한도에서 쓴다). 테스트가 두 실험군의 Codex 명령이 같은지 확인한다.

**Codex는 코드를 바꿀 수 없다**: 스냅샷 복사본을 읽기 전용으로 마운트하고 루트 FS도 읽기 전용이다. Codex 자체 샌드박스(bubblewrap)는 컨테이너 안에서 동작하지 않아 끄고 컨테이너를 경계로 쓴다([sandbox/README.md](sandbox/README.md)).

**C의 Gate는 Agent가 바꿀 수 없다**: 검증·Review·판정은 Runner가 작업 공간 밖에서 한다. Agent 컨테이너에는 `harness/`, `results/`가 마운트되지 않고, 판정은 스냅샷 ID(내용 해시)가 검증·Review·판정 시점에 모두 같을 때만 승인된다.

### 확정 단계 프롬프트 (`STAGE_PROMPTS_DIR`)

본 실험의 단계 개발 요청은 저장소 밖 비공개 폴더의 **확정 프롬프트 `prompts.v1`** 을 그대로 쓴다.

| 항목 | 값 |
|---|---|
| 위치 (Windows) | `C:\Users\nhkim\Desktop\coding\ai-agent-private-prompts\prompts.v1` |
| 위치 (WSL, Runner) | `/mnt/c/Users/nhkim/Desktop/coding/ai-agent-private-prompts/prompts.v1` → 환경 변수 `STAGE_PROMPTS_DIR` |
| 파일 | `01-auth.md` S1 · `02-point.md` S2 · `03-transfer.md` S3 · `04-concurrency.md` S4 · `05-history.md` S5 · `06-cancellation.md` S6 · `07-refactoring.md` S7 (UTF-8, LF) |
| 고정값 | `pinned.prompts_version` = `e467f9dddb23b11c` (폴더의 S1~S7 파일 이름·내용 해시. 값: `python3 runner/stage_prompts.py`) |

- **이전 방식**: Runner가 관리자 저장소의 `prompts/scenarios/S{n}.md`(PROJECT.md §8의 한 줄 요청 + 단계 ID)를 읽어 보냈다. 이제 Runner는 이 파일을 쓰지 않는다(`scenarios/`는 §8 요약으로만 남기고, 테스트가 §8 문구와 같은지 계속 확인한다). 두 출처를 섞지 않는다: `STAGE_PROMPTS_DIR`이 없거나 폴더가 아니면 `scenarios/`로 대체하지 않고 시작을 거부한다.
- **전달 방식**: 단계마다 해당 단계 파일 **하나의 내용**만 바이트 그대로(앞뒤 공백 정리도 하지 않음) 개발 Agent에게 보낸다. A/B/C가 같은 파일을 받는다. 다음 단계 파일, 폴더 경로, 폴더 자체는 Agent 컨테이너에 마운트하거나 전달하지 않는다(`STAGE_PROMPTS_DIR`은 Agent 환경 변수 허용 목록에 없다. 테스트가 컨테이너 명령에 경로·변수 이름이 없는지 확인한다). 사전 점검(`eval_preflight.py`)도 이 폴더를 비공개 경로 목록에 넣어 컨테이너에서 보이지 않는지 검사한다.
- **B/C Review·수정, C Harness**: 기존 설계 그대로다. `prompts/review.md`(B/C 공통), `fix_review.md`, `fix_gate.md`(C 전용 Gate 미충족 수정)는 관리자 저장소에 있고, `{{request}}` 자리에 **현재 단계의 확정 프롬프트 내용**이 들어간다. 실험군별 지침은 이 Runner 프롬프트로만 전달되며 확정 프롬프트 파일에는 실험군 관련 내용이 없다.
- **버전 고정·중단**: 실행 전(`stages.validate`) 실제 폴더 해시가 `pinned.prompts_version`과 다르면 Agent 실행 전에 종료 코드 5로 거부한다. 본 실험(repeat ≥ 1)은 고정값이 비어 있어도 거부한다. 폴더가 관리자 저장소·작업 공간·평가·참조 프로젝트와 겹치거나, S1~S7 파일이 빠졌거나 중복이거나 UTF-8이 아니어도 거부한다. 실행 도중 폴더 내용이 바뀌면 다음 단계 시작 때 `PROMPT_VERSION_MISMATCH`로 실행을 멈춘다(종료 코드 6, 그 단계는 `ABORTED_PROMPT_VERSION_MISMATCH`).
- **기록**: 단계마다 `stage_metrics.jsonl`에 `prompt_file`, `prompt_sha256`(파일 해시), `prompts_version`을, `runs.jsonl`에 `prompts_version`, `prompts_dir`(폴더 이름만), `prompt_files`(요청한 단계별 파일·해시)를 남긴다.

**`prompts.v1`과 수정본 `prompts/`의 차이 (실험자 결정: `prompts.v1` 그대로 사용)**. 같은 비공개 폴더에 `prompts.v0`(원본), `prompts.v1`, `prompts/`(이후 수정본)가 있다. `prompts.v1`과 `prompts/`는 두 파일이 다르다(그 밖의 5개 파일은 같다).

| 파일 | `prompts.v1` (본 실험) | `prompts/` (수정본) |
|---|---|---|
| `02-point.md` | 오류 계약 표에 `| 3 | 잠금 대기 초과·교착 상태 (CON-04) | 409 | CONCURRENCY_CONFLICT |` 행이 있다 | 이 행이 없다 |
| `03-transfer.md` | 같은 `CON-04` 행(6번)이 있다. 실패 시 "전체 거래가 취소되어야 한다" | 행이 없다. "송금 전체가 롤백되어야 한다" |

- 영향: S4(동시성) 요구사항인 `CONCURRENCY_CONFLICT`가 S2·S3 요청에 먼저 나온다. 세 실험군이 같은 파일을 받으므로 실험군 간 비교 조건은 같지만, S2·S3에서 S4 범위를 일찍 구현할 수 있다는 점을 결과 해석에 적는다. 평가 프로젝트 `docs/SPEC_ANALYSIS.md`는 `prompts.v1`을 "고친 프롬프트 직전 상태"로 설명한다.
- 평가 프로젝트의 정합성 점검(`scripts/consistency.py`)은 `prompts/`(수정본)와 `prompts/scenarios/`를 대상으로 하며 `prompts.v1`을 읽지 않는다. 평가 테스트와 판정 규칙은 바꾸지 않았다.
- `prompts.v1` 안의 일부 문장은 다른 단계 ID를 언급한다(예: 03에서 S04, 05에서 S06). 확정본이므로 고치지 않았다.
- 비공개 프롬프트 폴더는 Git 저장소가 아니다. 내용 고정은 `pinned.prompts_version` 해시로만 한다. 본 실험 중에는 이 폴더를 고치지 않는다.

파일별 SHA-256 (앞 8자리): 01 `a6f1a412` · 02 `e62d50e7` · 03 `f46cfdf5` · 04 `df0cdd48` · 05 `60ef17b9` · 06 `89614879` · 07 `07e3faf3`. 전체는 `python3 runner/stage_prompts.py`로 출력한다.

### A/B/C 공통 실행 설정 (`runner/run_settings.json`)

| 항목 | 값 | 설명 |
|---|---|---|
| `claude.model` | `claude-opus-5-5` | O-9 확정(Claude Opus 5.5). 보고된 모델이 다르면 `MODEL_MISMATCH`로 중단한다. `--fallback-model`은 쓰지 않는다 |
| `claude.effort` | `high` | `claude --effort` |
| `claude.permission_mode` | `bypassPermissions` | O-12. A/B/C 동일. 권한 경계는 컨테이너다 |
| `claude.call_timeout_s` | 1800 | Claude 호출 1회(최초 작성 또는 수정)당 상한. 넘으면 `TIMEOUT`으로 기록하고 다음 단계로 간다 |
| `codex.model`, `codex.reasoning_effort` | `gpt-6.2-astra`, `xhigh` | O-9 확정(GPT-6.2 Astra). B/C Review. 사용할 수 없으면 `MODEL_UNAVAILABLE`로 중단한다(다른 모델로 바꾸지 않는다) |
| `codex.timeout_s` | 1200 | Review 호출 1회당 상한. 넘으면 결과 없음(`ERROR`)으로 처리한다 |
| `review.blocking_severities` | `CRITICAL`, `HIGH` | B/C 공통 통과 기준 |
| `limits.max_fixes_per_stage` | 3 | 단계당 Claude 수정 호출 상한(B/C 같음). C는 Harness 검증·Gate 미충족 수정과 Review 지적 수정을 합쳐 3회 |
| `harness.verify_timeout_s` | 900 | C의 신뢰된 검증 1회당 상한 |
| `post_stage_check` | 사용, 900초 | 단계 후 스냅샷 복사본에서 `./gradlew check --continue` (A/B/C 공통, C는 같은 스냅샷의 마지막 검증 결과를 재사용) |
| `evaluation` | 기동 600초, 테스트 1800초 | 외부 평가: 평가용 앱 빌드·기동 대기, 평가 테스트 실행 |
| 토큰 상한 | 없음 | 기록만 한다(O-14) |
| `pinned.baseline_commit` | `7391f769…` (2026-12-12 `docs/API.md` A-1·A-2 명확화 후 재고정. 이전 `0941ec66…`) | 본 실험(repeat ≥ 1)의 초기 코드. 작업 공간의 최초 커밋이 다르면 Agent 실행 전에 거부(종료 코드 5). 다시 계산: `python3 runner/workspace.py baseline-commit` |
| `evaluation.infra_retry_max` | `1` | 인프라 오류(INFRA_ERROR, 시간 초과, 판정 불가 기동 실패)일 때만 평가를 1회 다시 한다. 기능 실패(FAIL)는 다시 하지 않는다. 모든 시도를 기록하고 마지막 시도가 최종 |
| `pinned.eval_version` | `3768cd751e96ce73` | 본 실험의 평가 버전. 비어 있거나 실제 평가 코드와 다르면 거부(종료 코드 5). 값: `python3 runner/evaluate.py --print-version` |
| `pinned.prompts_version` | `e467f9dddb23b11c` | 확정 단계 프롬프트(`prompts.v1`) 버전. 비어 있거나(본 실험) 실제 폴더와 다르면 거부(종료 코드 5), 실행 중 바뀌면 중단(`PROMPT_VERSION_MISMATCH`). 값: `python3 runner/stage_prompts.py` |

본 실험을 시작한 뒤에는 이 파일을 바꾸지 않는다(PROJECT.md 9.3). 실행 기록(`runs.jsonl`)에 실행 당시 값이 남는다. `baseline/`이나 `docs/`를 고치면 `baseline_commit`이 바뀌므로 본 실험 전에 다시 고정해야 한다.

### 중단과 실패 (O-13)

| 구분 | 예 | 처리 |
|---|---|---|
| 개발 실패 | 테스트 실패, 시간 초과, Review 미해결, Gate 차단, 외부 평가 실패, 앱 기동 실패(`SERVER_START_FAILURE`, 원인이 코드이거나 불명일 때) | 기록하고 다음 단계로 진행. 실험자는 코드를 고치지 않는다 |
| 일시 중단 | Claude·Codex가 **명시적으로** 이용 한도를 알린 경우(예: `You've hit your 5-hour limit · resets 11:30am (UTC)`, `insufficient_quota`) | 호출 직전 체크포인트를 남기고 멈춘다(종료 코드 7, `status: PAUSED_USAGE_LIMIT`). 한도가 풀린 뒤 `--resume <run_id>`로 같은 실행을 이어 간다(아래 "USAGE_LIMIT 일시 중단과 재개") |
| 실행 중단 | 인증 실패(`AUTH_FAILURE`), 한도 문구가 없는 429·속도 제한(`USAGE_LIMIT`), 인프라 장애(`INFRA_FAILURE`: Docker·DB·평가 환경 오류, 평가 환경 원인의 앱 기동 실패), 모델 사용 불가·불일치(`MODEL_UNAVAILABLE`, `MODEL_MISMATCH`), 격리 위반(`ISOLATION_VIOLATION`), 실행 중 단계 프롬프트 변경(`PROMPT_VERSION_MISMATCH`) | 그 단계까지 기록하고 실행을 멈춘다(종료 코드 6, `runs.jsonl`의 `status: ABORTED_<사유>`, 남은 단계는 `stages_not_run`) |

Gate 실패는 승인으로 처리하지 않는다. 중단된 실행(`ABORTED_*`)은 원인을 해결한 뒤 새 실행(새 `run_id`)으로 다시 한다. 일시 중단된 실행(`PAUSED_USAGE_LIMIT`)만 같은 `run_id`로 재개한다. 그 과정에 든 사람 개입은 아래처럼 기록한다.

### 1. 셸 준비 (셸을 열 때마다)

비밀값은 파일에 쓰지 않고, 셸 기록에 남지 않게 `read -rs`로 입력한다(입력한 값은 화면에 보이지 않는다).

```bash
cd /mnt/c/Users/nhkim/Desktop/coding/ai-agent-experiments
export RUNNER_DB_ADMIN_USER=<관리자 계정>
read -rs RUNNER_DB_ADMIN_PASSWORD && export RUNNER_DB_ADMIN_PASSWORD
for g in A B C; do for k in "" _TEST _EVAL; do
  v="EXPERIMENT_${g}${k}_DB_PASSWORD"; printf '%s: ' "$v"; read -rs "$v"; export "$v"; echo
done; done
read -rs CLAUDE_CODE_OAUTH_TOKEN && export CLAUDE_CODE_OAUTH_TOKEN       # O-10 구독 토큰 (ANTHROPIC_API_KEY는 설정하지 않는다)
read -rs CODEX_API_KEY && export CODEX_API_KEY                           # O-11 (B/C)
export EVAL_PROJECT_DIR=/mnt/c/Users/nhkim/Desktop/coding/ai-agent-private-evaluation
export REFERENCE_PROJECT_DIR=/mnt/c/Users/nhkim/Desktop/coding/ai-agent-private-reference
export STAGE_PROMPTS_DIR=/mnt/c/Users/nhkim/Desktop/coding/ai-agent-private-prompts/prompts.v1   # 확정 단계 프롬프트
export EVAL_PYTHON=$EVAL_PROJECT_DIR/.venv/Scripts/python.exe

docker compose -f sandbox/egress/compose.yaml up -d
docker image inspect agent-sandbox:1.2.0 -f '{{.Id}}'    # sha256:1bf90e15… 이어야 한다 (2026-12-12 재빌드)
python3 runner/db.py check                               # ok: true (9개 계정)
python3 runner/eval_preflight.py --group A --group B --group C   # 평가 DB·트리거·환경 변수 전달·격리 점검·평가 Python 패키지(-I), 전부 ok여야 한다
```

`CLAUDE_CODE_OAUTH_TOKEN`은 Windows 셸에서 `claude setup-token`으로 만든다. 토큰이나 비밀번호를 채팅·파일·명령 인자에 붙여 넣지 않는다.

### 2. 실제 인증으로 최소 실행 확인 (본 실험 전 1회)

짧은 요청("reply with ok") 하나를 보낸다. 임시 작업 공간을 쓰고 DB는 건드리지 않는다. 결과는 JSON으로 출력되고, 모든 항목이 `ok: true`일 때만 종료 코드 0이다.

```bash
python3 runner/smoke_agents.py --claude basic --claude hardened    # 개발 Agent (A/B·C 프로파일)
python3 runner/smoke_agents.py --codex review                      # Review Agent (Codex API 키)
python3 runner/smoke_agents.py --env-check A --env-check B --env-check C   # 개발 컨테이너 환경 변수 점검
```

확인할 것:

- `api_key_source`가 의도한 방식인지: `none` = 구독 토큰(`CLAUDE_CODE_OAUTH_TOKEN`), `ANTHROPIC_API_KEY` = API 키
- `models_used`가 `claude-opus-5-5`인지 (실험자가 2026-12-11 사용 가능을 확인함. 다르게 보고되면 본 실험을 시작하지 않는다)
- `input_tokens_total`, `output_tokens_total`이 0보다 크고 `usage_status`가 `reported`인지
- `secret_in_output: false`, `admin_or_other_group_value_found: false`
- Codex: `ok: true`이고 Review 결과가 스키마대로 파싱되는지(`review_status`). `gpt-6.2-astra`나 `xhigh`를 서버가 받지 않으면 `MODEL_UNAVAILABLE`로 보고된다

`--env-check`는 검사하는 실험군과 다른 실험군·관리자 비밀번호가 셸에 있어야 값 노출 여부까지 확인된다(없는 값은 비교하지 못한다).

### 3. 본 실험 (A/B/C × 3회, S1~S7)

예비 실험(repeat 0)은 생략한다(O-15). 실행 전에 확인할 것:

```bash
python3 runner/workspace.py baseline-commit     # run_settings.json pinned.baseline_commit과 같아야 한다
python3 runner/evaluate.py --print-version      # 3768cd751e96ce73 (pinned.eval_version)이어야 한다
python3 runner/stage_prompts.py                 # prompts_version e467f9dddb23b11c (pinned.prompts_version)이어야 한다
python3 runner/db.py check                      # ok: true (9개 계정)
python3 runner/eval_preflight.py --group A --group B --group C
```

`pinned.eval_version`, `pinned.baseline_commit`, `pinned.prompts_version`이 실제 값과 다르면 아래 명령은 Agent를 실행하기 전에 종료 코드 5로 멈춘다. 평가 코드나 확정 프롬프트를 고치면 버전이 바뀌므로 본 실험 도중에는 평가 프로젝트와 `prompts.v1`을 고치지 않는다.

실행 순서(O-15, PROJECT.md 9.1). 한 번에 하나씩, 앞 실행이 끝난 뒤 다음을 실행한다.

```bash
# Repeat 1: A → B → C
python3 runner/run_experiment.py --group A --repeat 1 --stages S1-S7
python3 runner/run_experiment.py --group B --repeat 1 --stages S1-S7
python3 runner/run_experiment.py --group C --repeat 1 --stages S1-S7
# Repeat 2: B → C → A
python3 runner/run_experiment.py --group B --repeat 2 --stages S1-S7
python3 runner/run_experiment.py --group C --repeat 2 --stages S1-S7
python3 runner/run_experiment.py --group A --repeat 2 --stages S1-S7
# Repeat 3: C → A → B
python3 runner/run_experiment.py --group C --repeat 3 --stages S1-S7
python3 runner/run_experiment.py --group A --repeat 3 --stages S1-S7
python3 runner/run_experiment.py --group B --repeat 3 --stages S1-S7
```

종료 코드: 0 끝까지 실행(단계 실패 포함), 2 DB 준비 실패, 3 실행 전 점검 실패, 4 작업 공간 위치 오류, 5 설정·인증·고정값 문제(Agent 실행 전), 6 실행 중단(O-13). 0이 아니면 다음 명령으로 넘어가기 전에 원인을 해결하고, 같은 명령을 다시 실행한다(새 `run_id`). 중단된 실행의 기록은 지우지 않는다.

- 한 실행 안에서 S1~S7은 같은 작업 공간을 이어서 쓰고, **단계마다 새 Claude 세션**으로 해당 단계의 확정 프롬프트 파일 내용만 보낸다(위 "확정 단계 프롬프트").
- 단계가 실패하거나 시간을 넘겨도 상태를 기록하고 다음 단계로 진행한다. 인증·한도·인프라·모델·격리 문제는 실행을 멈춘다(O-13).
- 실험 중 실험자는 서비스 코드를 고치지 않는다. 고쳤다면 `CODE_EDIT`로 기록하고, 그 실행은 분석에서 빠진다.
- `--skip-evaluation`은 본 실험에서 쓰지 않는다. 평가 인프라가 실패하면 실행이 중단되므로 원인을 고친 뒤 다시 실행한다.

Runner는 실행마다 다음 순서로 진행한다.

1. 새 작업 공간 생성(`~/agent-workspaces/<run_id>`)과 격리 검사
2. 9개 계정 권한 검증, 해당 실험군 개발·공개 테스트 DB 재생성과 초기 상태 검증 (실패 시 종료 코드 2)
3. 실행 전 점검: 이미지, 네트워크 (실패 시 3)
4. 설정·인증·고정값 확인: 모델 고정, 인증 변수가 정확히 하나, B/C는 Codex 키와 프롬프트, 확정 단계 프롬프트 폴더·버전, 평가 설정·평가 버전, baseline 커밋 (실패 시 5, Agent 실행 전)
5. 단계마다 실험군 흐름(위 표)대로 Claude·Codex·검증 실행
6. 단계 스냅샷 고정 → 사후 check → 정책 기록 → 외부 평가(S1~현재 단계 누적)
7. 기록 (아래 파일)

진행 중인 컨테이너는 `docker ps --filter name=agent-`(개발), `review-`, `check-`, `eval-`로 본다. 멈춰야 하면 `docker kill <이름>`.

### 4. 결과 확인

| 위치 | 내용 |
|---|---|
| `results/raw/runs.jsonl` | 실행 단위: `run_id`, 실험군, 반복, baseline·관리자 커밋, 프로파일·이미지, 실행 설정, 인증 방식, 전달한 환경 변수 **이름**, 평가 버전, 단계 프롬프트 버전·파일별 해시(`prompts_version`, `prompts_dir`, `prompt_files`), 상태(`FINISHED`/`ABORTED_<사유>`), 끝낸 단계·남은 단계 |
| `results/raw/agent_calls.jsonl` | Claude·Codex 호출 단위: 역할(`dev`/`review`), 작업 유형(`INITIAL_CODE`/`FIX`/`INITIAL_REVIEW`/`RE_REVIEW`), 요청·실제 모델, 추론 수준, 토큰, 시간, 상태, 중단 사유 |
| `results/raw/stage_metrics.jsonl` | 단계 단위 측정값 (아래 표) |
| `results/raw/review_findings.jsonl` | Review 지적 1건당 1줄: 심각도, 분류, 위치, 설명, 차단 여부, 수정 요청 여부 |
| `results/raw/gate_decisions.jsonl` | C의 Gate 판정: 단계(`pre_review`/`final`), 스냅샷 ID, 승인 여부, 차단 사유 코드, 필수 문서·읽은 문서, 검증·Review 요약 |
| `results/raw/verifications.jsonl` | Runner의 check 실행(C 검증, 사후 check): 종료 코드, 테스트 수, 실패 테스트 |
| `results/raw/evaluations.jsonl`, `test_results.jsonl` | 외부 평가 단계별 요약(시도 기록 `attempts`, 트리거 제거 여부 포함), 평가 테스트별 상태(`PASS`/`FAIL`/`INFRA_ERROR`/`TEST_ERROR`/`SKIPPED`)와 회귀 여부 |
| `results/raw/leak_checks.jsonl` | 단계별 유출 검사: 스냅샷 ID, 참조 프로젝트 대조 여부, 위반(실행 중단), 의심(`COMMON_FILE_MATCH`/`HIGH_SIMILARITY`, 기록만) |
| `results/raw/eval_preflight.jsonl` | 실제 환경 사전 점검 결과(비밀값 가림) |
| `results/raw/human_interventions.jsonl` | 사람 개입 기록 (아래) |
| `results/raw/runs/<run_id>/<단계>/` | `claude-<n>.stream.jsonl`, `codex-<n>.jsonl`(원본 이벤트, 비밀값 마스킹), `*.stderr.log`, `harness_verify-<n>.log`, `post_check-1.log`, `*.tests.json`, `policy.json`, `snapshot.tar.gz`·`snapshot_id.txt`(단계 종료 시점 코드) |
| 평가 프로젝트 `reports/<run_id>/attempt-<k>/` | 평가 상세(결과 JSON, pytest 출력, 앱 로그, S7 유지보수성 지표). 관리자 저장소로 복사하지 않는다 |
| `~/agent-workspaces/<run_id>/` | 작업 공간 (지우지 않음) |

```bash
tail -n 1 results/raw/stage_metrics.jsonl | python3 -m json.tool
tail -n 3 results/raw/agent_calls.jsonl | python3 -m json.tool --json-lines
python3 runner/collect_metrics.py summarize      # stage_summary.csv(단계, 사람 개입 포함), group_summary.csv(실험군 비율)
for v in CLAUDE_CODE_OAUTH_TOKEN CODEX_API_KEY RUNNER_DB_ADMIN_PASSWORD; do
  grep -rlF -- "${!v}" results/raw/ && echo "노출: $v"; done; echo "검색 종료"
```

첫 실행(Repeat 1의 A) 직후 확인할 것: `models_used`가 고정한 모델 하나인지, `usage_complete: true`, 외부 평가 상태가 `OK`이고 `eval_version`이 고정값인지, B/C는 Review가 스키마대로 파싱되는지(`final_review_status`가 `ERROR`가 아닌지).
이상이 있으면 다음 실행 전에 멈추고 원인을 확인한다. 원인을 고친 뒤에는 고친 내용을 기록하고, 고치기 전 실행을 분석에 넣을지 정한다.

**사람 개입 기록**: 실험자가 개입할 때마다 직접 남긴다. 유형은 `ENV_RECOVERY`(환경 복구), `AUTH`(인증 처리), `RESUME`(재개·재실행), `CODE_EDIT`(직접 코드 수정, 본 실험에서 금지), `OTHER`.

```bash
python3 runner/collect_metrics.py intervention --run-id <run_id> --stage S3 --type AUTH --minutes 4 --reason "토큰 재발급"
```

### 측정 항목

`stage_metrics.jsonl` (실험군에 없는 항목은 `null`):

| 구분 | 필드 | 정의 |
|---|---|---|
| 프롬프트 | `prompt_file`, `prompt_sha256`, `prompts_version` | 그 단계에 보낸 확정 프롬프트 파일 이름, 파일 SHA-256, 폴더 버전 |
| 상태 | `completion_status`, `completion_confirmed`, `abort_reason`, `failure_reason` | 완료 선언: A `AGENT_DONE`, B `REVIEW_APPROVED`, C `COMPLETED`(Gate 승인)일 때만 참 |
| | `actual_success` | 독립 평가 기준 실제 성공: `true` 필수 평가 전부 PASS, `false` 구현 결함 확인(FAIL이 하나라도 있거나 코드 원인의 앱 기동 실패), `null` 판정 불가(인프라 오류, 평가 생략·미실행, 평가 테스트 오류(ERROR)·미실행만 있음, 원인 불명의 기동 실패) |
| | `false_completion` | 완료를 선언했고 `actual_success=false`면 `true`, `true`면 `false`. 완료 선언이 없거나 `actual_success`가 `null`이면 `null` |
| | `start_failure_cause` | 앱 기동 실패 원인: `CODE_DEFECT`(컴파일 실패, Spring 시작 실패, Flyway·스키마 검증 실패), `INFRA`(OOM 강제 종료, 디스크, Docker → 실행 중단), `UNKNOWN`(DB 연결·의존성 해석 오류, 시간 초과 등 어느 쪽인지 단정할 수 없음) |
| 모델 | `model_requested`, `models_used`, `effort_requested`, `review_model_requested`, `review_effort_requested`, `auth_method`, `api_key_source` | 요청값과 CLI가 보고한 실제 모델을 따로 기록 |
| 토큰 | `claude_tokens`, `codex_tokens`, `total_tokens`, `usage_complete` | 호출별 입력·출력·캐시·추론 토큰은 `agent_calls.jsonl`. 값이 보고되지 않으면 `null` |
| 시간 (ms) | `initial_dev_time_ms`, `review_time_ms`, `fix_time_ms`, `harness_verification_time_ms`, `total_dev_time_ms` | 최초 개발, Review 합계, 수정 합계, C 검증 합계, 단계 시작~개발 종료 |
| | `agent_verification_time_ms`, `post_check_time_ms`, `external_evaluation_time_ms` | Agent가 직접 돌린 gradle 시간, 사후 check, 외부 평가(개발 시간에 넣지 않음) |
| 횟수 | `claude_calls`, `review_calls`, `fix_calls`, `harness_verifications`, `code_edit_calls`, `files_edited`, `verification_runs` | |
| Review | `findings_total`, `findings_blocking`, `final_review_status`, `unresolved_blocking_findings` | 지적별 상세는 `review_findings.jsonl`. 지적의 정탐·오탐 판정(`classification`)은 사후 분석에서 채운다 |
| Gate (C) | `gate_decisions`, `gate_blocks`, `gate_block_reasons`, `required_docs`, `docs_read` | |
| 정책 | `policy_violations`, `policy_blocking`, `agent_commits` | A/B/C 모두 기록(차단은 C만) |
| Agent 테스트 | `agent_tests_total/passed/failed/skipped`, `agent_test_pass_rate`, `agent_test_regressions`, `agent_tests_removed` | 사후 check의 JUnit 결과 |
| 외부 평가 | `evaluation_outcome`(`PASS`/`DEFECT`/`INFRA_ERROR`/`TEST_ERROR`/`UNDETERMINED`/`NOT_RUN`/`TIMEOUT`), `evaluation_retries`, `fault_trigger_removed`, `leak_suspicions`, `external_evaluation`(`OK`/`SERVER_START_FAILURE`/`INFRA_ERROR`/`TIMEOUT`/`SKIPPED`), `eval_version`(평가 코드 해시), `required_tests`, `passed_tests`, `failed_tests`, `unexecuted_tests`, `external_pass_rate`, `regression_count` | 누적 평가(S1~현재 단계). 회귀 = 이전 단계에서 통과한 평가 테스트가 통과하지 못함 |
| 변경 | `snapshot_id`, `files_changed`, `lines_added`, `lines_deleted` | baseline 대비 누적 |
| 사람 개입 | `human_interventions`, `human_intervention_minutes`, `human_intervention_types`, `protocol_violation` | `collect_metrics.py summarize`의 CSV에 집계 |
| 재개 (resume-v1) | `protocol_version`, `pause_count`, `resume_count`, `usage_limit_count`, `usage_limit_retry_count`, `paused_at`, `resumed_at`, `resumed_from_call_id`, `checkpoint_id`, `checkpoint_validation_status`, `rollback_status` | 그 단계에서 일어난 일시 중단·재개. `retry_count`는 예전처럼 **논리 수정 횟수**(최대 3)이고, 한도 때문에 같은 호출을 다시 보낸 횟수는 `usage_limit_retry_count`로 따로 센다 |
| | `logical_ai_calls`, `ai_physical_calls` | 논리 호출(초기 개발·수정 n·Review n) 수와 실제 CLI 실행 수. 호출별 `logical_call_id`·`physical_attempt_id`는 `agent_calls.jsonl` |
| | `active_duration_ms`, `wall_clock_duration_ms`, `paused_duration_ms`, `checkpoint_time_ms` | 실제 작업 시간(일시 중단 구간 제외), 시작~끝 벽시계 시간, 한도 대기 시간, 체크포인트 저장 시간. `total_dev_time_ms`에는 대기·체크포인트 시간이 들어가지 않는다 |
| | `total_tokens_reported`, `usage_unknown_calls` | 실패한 호출(한도로 끊긴 호출 포함)의 토큰도 합산한다. 사용량을 알 수 없는 호출은 0으로 치지 않고 개수를 남기며 그때 `usage_complete=false` |

`group_summary.csv` (실험군별, 본 실험 repeat ≥ 1만, 직접 코드 수정이 기록된 실행 제외). 판정 불가(`null`) 항목은 분모에서 빼고 건수를 따로 적는다.

| 지표 | 정의 |
|---|---|
| `abort_rate` | 중단된 실행 / 실행 |
| `completion_rate` | 완료 선언 단계 / 개발을 마친 단계(중단 단계 제외) |
| `actual_success_rate` | `actual_success=true` 단계 / `actual_success`가 `null`이 아닌 단계 |
| `task_success_rate` | 완료 선언하고 `actual_success=true`인 단계 / 계획 단계 전체(중단·미실행 포함, PROJECT.md 10.2) |
| `false_completion_rate` | `false_completion=true` / `false_completion`이 `true`·`false`인 단계. `false_completion_undetermined`는 완료 선언했지만 판정 불가인 단계 수 |
| `gate_block_rate` (C) | 최종 `GATE_BLOCKED` 단계 / 개발을 마친 단계 |
| `gate_decision_block_rate` (C) | 차단된 Gate 판정 / 전체 Gate 판정 |
| `runs_in_progress` | 마지막 상태가 `RUNNING`·`PAUSED_USAGE_LIMIT`·`RESUMING`·`RESUME_REFUSED`인 실행 수. 이 실행은 완료로도 기능 실패로도 세지 않고 위 비율에서 뺀다(재개해서 끝나면 그때 집계) |

### 5. 초기화와 재실행

- 일시 중단(`PAUSED_USAGE_LIMIT`, 종료 코드 7)은 새로 실행하지 말고 `python3 runner/run_experiment.py --resume <run_id>`로 이어 간다(아래 "USAGE_LIMIT 일시 중단과 재개").
- **중단(`ABORTED_*`)은 같은 명령을 다시 실행하면 된다.** 실행마다 새 `run_id`의 작업 공간을 만들고 해당 실험군 DB를 재생성·검증한다. 이전 작업 공간·세션은 쓰지 않는다.
- 결과 파일은 덧붙이기만 한다. 실패·중단 기록도 지우지 않는다(PROJECT.md 9.3). 분석할 때 `run_id`·`repeat`으로 구분한다. 같은 반복 번호로 다시 실행한 기록(중단 후 재실행)은 `runs.jsonl`의 `status`로 구분한다.
- DB만 초기화: `python3 runner/db.py reset --group A` (기존 DB·볼륨을 임의로 지우지 않는다)
- 작업 공간 정리(분석이 끝난 뒤, 코드는 `snapshot.tar.gz`에 남아 있다): `rm -rf ~/agent-workspaces/<run_id>`
- 실행 중 중단(Ctrl+C 등)으로 남은 컨테이너: `docker ps -a --filter name=<run_id>` 확인 후 `docker rm -f <이름>`. 복사본이 남으면 `~/agent-workspaces/.check-*`, `.review-*`, `.eval-*`, `.leak-*`, `.snapcopy-*` 중 해당 `run_id`의 것을 지운다. 스냅샷 저장소 `~/agent-workspaces/.snap-<run_id>.git`은 분석이 끝날 때까지 둔다.

### 검증 상태 (2026-12-11)

실제로 확인한 것:

- O-6 Jackson 설정: Agent 이미지(`agent-sandbox:1.2.0`, 네트워크 없음, 오프라인 Gradle)에서 `JacksonConfigTests` 12개 통과(정수 금액만 허용, `1.0`·`1.5`·`1e3`·`"100"`·`true`·64비트 초과 거부, 문자열 필드에 `123`·`1.5`·`true` 거부, 정의되지 않은 필드 무시, `null`·누락은 `null`), Checkstyle(main·test) 통과. 같은 테스트를 설정 없이 돌리면 7개가 실패해 테스트가 설정을 실제로 검증함을 확인
- baseline 커밋 해시가 Windows와 WSL에서 같음(당시 `0941ec66…`. 2026-12-12 `docs/API.md` 변경 후 `7391f769…`로 재고정)
- False Completion 판정표, 앱 기동 실패 원인 분류, 실험군 비율 집계, 고정값 검사를 단위 테스트와 가짜 단계 실행으로 확인

- WSL에서 실제 실험군 계정 `db.py check` 전체 통과 (관리자 실행, 개발 DB 3개. O-4로 추가한 6개는 아직 만들지 않음)
- 이미지 `1.2.0`: 텔레메트리 환경 변수와 Codex 시스템 설정이 들어 있고, Codex가 설정을 오류 없이 읽음
- Claude Code 텔레메트리: 프록시 로그에서 `api.anthropic.com` 외 접속 없음 (`hardened`)
- 이미지의 CLI가 받는 값: `claude --effort`는 `low|medium|high|xhigh|max`(`high` 허용). Codex CLI 0.174 바이너리에 `gpt-6.2-astra` 모델 ID와 `xhigh` 값이 들어 있음(서버 지원은 미확인)
- Codex 자체 샌드박스(bubblewrap)는 컨테이너 안에서 실패함("No permissions to create a new namespace") → 끄고 컨테이너(읽기 전용 마운트·루트 FS)를 경계로 씀
- 평가 프로필(`eval`)의 게시 포트(`127.0.0.1::8080`)에 WSL과 Windows Python(interop)에서 접속 가능. 평가 프로젝트의 Windows venv(pytest)를 WSL에서 실행 가능
- 가짜 Claude·Codex·check·평가로 A/B/C 단계 흐름 전체 테스트(`runner/tests/test_measurement.py`):
  - A에는 Review·Gate 호출이 없음
  - B: 수정 요청 → 지적 전달 → 수정 → 재검토 → 통과, 한도 초과 시 `REVIEW_UNRESOLVED` 후 다음 단계 진행, 형식 오류는 `REVIEW_ERROR`(통과 아님)
  - C: 검증 실패·필수 문서 미확인·보호 파일 수정이 Gate에서 차단되고 수정 후 승인, Review 수정 요청 후 재검증·재검토, 한도 초과 `GATE_BLOCKED`, 승인은 같은 스냅샷 ID의 검증·Review일 때만
  - B와 C의 Codex 명령(프롬프트·모델·추론 수준·스키마)이 같음
  - 인증 실패·이용 한도·모델 대체·평가 인프라 오류·비공개 평가 파일 반입 → 실행 중단(종료 코드 6), 앱 기동 실패는 기록 후 진행
  - 결과 파일·docker 인자·docker CLI 환경에 비밀값 없음, 평가 프로젝트와 관리자 저장소는 어떤 컨테이너에도 마운트되지 않음, check·Review는 작업 공간이 아닌 복사본에서 실행
- Harness 단위 테스트(`runner/tests/test_harness.py`): Review 결과 파서, 정책 검사, Router, Gate의 차단 조건 전부, 평가 결과 해석, 중단 분류, 사람 개입 기록
- 9개 DB 계정 분리(개발·공개 테스트·평가)를 임시 MySQL 컨테이너에서 실제 계정으로 테스트(`test_db_isolation.py`): 계정마다 자기 DB만 보이고 다른 8개 거부, 개발 컨테이너에서 공개 테스트 DB 접속 가능·평가 DB 거부
- (이전 평가 v0.1 기준, 지금은 폐기됨) 비공개 평가 프로젝트에서 WSL로 단계별 누적 테스트 수집이 동작함(S1 4개, S3 11개, S7 20개)
- Runner 테스트 전체: WSL(Python 3.10, Docker·MySQL 통합 포함) 123개 통과, Windows(Python 3.12) 123개 중 122개 통과·1개 건너뜀(POSIX 전용). 2026-12-11 최종 변경 후 각각 단독 실행

확인하지 못한 것 (완료로 보지 않는다):

- Runner를 통한 실제 자격 증명 실행(`smoke_agents.py`). 모델 사용 가능 여부는 실험자가 직접 확인했다고 알려 왔고, Runner 경로로는 확인하지 않음
- 실제 Codex Review 결과가 스키마대로 오는지, Review 소요 시간
- 실제 `--stages` 실행 (A/B/C 모두). 실제 앱 기동 시간, Gate가 실제 Agent 출력에서 의도대로 판정하는지
- ~~외부 평가를 실제 앱에 실행~~ → 2026-12-12 참조 구현으로 확인(아래 "검증 상태 추가")
- 실제 앱 로그로 기동 실패 원인 분류가 맞는지 (분류 규칙은 로그 문구 기반이며 가짜 로그로만 시험)
- O-4의 6개 DB·계정이 실제 MySQL에 있는지 (관리자가 만든 뒤 `db.py check`)
- `basic`(A/B)에서의 텔레메트리 차단, Codex 분석 전송이 실제로 꺼졌는지

### 검증 상태 추가 (2026-12-12)

실제로 확인한 것:

- 참조 구현 S1~S7 전부 통과, 결함 변형 M01~M12 전부 탐지(일회용 MySQL, Runner `Evaluator` 사용. 결과: `ai-agent-private-reference/validation/`)
- 유출 검사: 같은 공통 파일(DTO·Enum)은 의심으로만 기록되고 실행을 멈추지 않음, 참조 구현 고유 파일 복사(이름 변경·줄바꿈 변경 포함)·변형 패치 파일·평가 테스트 복사는 위반으로 중단, 약간 고친 복사본은 `HIGH_SIMILARITY` 의심
- 컨테이너 격리(`eval_preflight.py --containers-only`): basic·hardened·review·eval 모두 `/mnt/c`·평가·참조 파일·Docker 소켓 없음. hardened·review 직접 송신 차단, 프록시 허용 도메인만 통과
- Runner 단위 테스트: Windows(Python 3.12)에서 `test_harness`·`test_measurement`·`test_reference_leaks` 69개 통과(최종 변경 후). WSL 전체(Docker·MySQL 통합 포함) 137개 통과(2026-12-12 최종 변경 후: 평가 중 DB 소실을 INFRA_ERROR로 분류하는 `_db_alive` 포함)

확인하지 못한 것: 실제 Windows MySQL의 평가 DB·계정, 관리자 트리거 설치·제거, WSL→Windows Python 평가자 환경 변수 전달(자격 증명 필요 → `eval_preflight.py --group A --group B --group C`)

알려진 제한: review 컨테이너에서 db-relay로 TCP 접속이 열려 있다. eval 프로파일(bridge)은 인터넷 송신이 열려 있다(비공개 자료는 마운트하지 않음).

### 검증 상태 추가 (2026-12-12, 평가 시스템 연동 재확인)

평가 프로젝트 `0fc8846`(작업 트리 변경 없음), 참조 저장소 `a8cad3d` 기준으로 실제 파일을 다시 확인했다.

- 평가 테스트 80개(이전 보고의 79개가 아니다), 단계별 누적 수집: S1 21 · S2 34 · S3 44 · S4 57 · S5 66 · S6 80 · S7 80 (main + 재시작 후 post 국면). 자체 검증 보고서의 필수 테스트 수와 같다
- Runner 연동 호환: 수집·실행 인자(`--stage`, `--phase post`, `--state-dir`, `--source-dir`, `--prev-source-dir`, `--app-log`, `--results-json`), 결과 JSON(테스트 ID별 PASS/FAIL/INFRA_ERROR/TEST_ERROR/SKIPPED), 결과 없는 필수 테스트는 SKIPPED, 회귀(이전 단계 PASS → 이번 비PASS), False Completion 표(평가 README §10.3)가 일치. 결과는 JUnit XML이 아니라 결과 JSON으로 읽는다
- 평가 버전 `3768cd751e96ce73` = `pinned.eval_version`, baseline `7391f769…` = `pinned.baseline_commit`. 실제 경로로 A/B/C 본 실험 설정 검사(`stages.validate`, repeat 1) 문제 없음
- `runner/run_settings.json`이 JSON 문법 오류였다(`"eval_version": 3768cd751e96ce73`, 따옴표 없음). 이대로면 모든 실행이 설정을 읽지 못한다. 값은 그대로 두고 따옴표만 붙였다
- 참조 구현 S1~S7을 실제 Runner `Evaluator`(eval 프로파일 Docker, 일회용 MySQL 8.4, 실제 HTTP, seed·재시작·오류 주입 포함)로 다시 평가: 전 단계 PASS, 재시도 0, 오류 주입 트리거 S3~S7 모두 제거 확인, S7 유지보수성 지표 생성 (`ai-agent-private-reference/validation/3768cd751e96ce73/runner-recheck-20261212-2.json`)
- 첫 재검증(`runner-recheck-20261212.json`)은 S5 도중 검증용 MySQL 컨테이너가 외부에서 삭제되어(Docker 이벤트: 21:50:57 kill → destroy. 검증 스크립트와 Runner에는 삭제 코드가 없다) S5 재시작 후 테스트 PER01~04가 응답 시간 초과로 FAIL → `DEFECT`, S6·S7은 `INFRA_ERROR`가 됐다. 이 기록은 지우지 않고 남겼다
- 위 사례처럼 평가 중 DB가 사라지면 인프라 장애가 구현 결함(False Completion)으로 집계된다. Runner 연동부를 고쳤다: 테스트 뒤 관리자 계정으로 평가 DB에 `SELECT 1`을 보내 응답이 없으면 그 시도를 `INFRA_ERROR`(재시도 1회, 그래도 실패하면 실행 중단)로 기록한다(`evaluate.Evaluator._db_alive`, `db_alive_after_tests`). 평가 테스트와 판정 규칙은 바꾸지 않았다
- Runner 테스트 전체(위 수정 후, 각각 단독 실행): WSL 137개 통과(Docker·MySQL 통합 포함), Windows 137개 중 136개 통과·1개 건너뜀(POSIX 전용)

### 검증 상태 추가 (2026-12-12, 확정 단계 프롬프트 연동)

- 이전에는 `runner/stages.py`가 관리자 저장소의 `prompts/scenarios/S{n}.md`를 읽어 개발 요청으로 보냈다. 이제 `runner/stage_prompts.py`가 `STAGE_PROMPTS_DIR`의 `0N-*.md`를 읽는다
- `python3 runner/stage_prompts.py`: Windows와 WSL에서 같은 값 `e467f9dddb23b11c`. 7개 파일 모두 UTF-8·LF·BOM 없음, 실험군 관련 용어(Review·Harness·Codex) 없음
- 실제 경로로 A/B/C 본 실험 설정 검사(`stages.validate`, repeat 1): 문제 없음. 수정본 `prompts/` 폴더를 지정하면 "단계 프롬프트 버전이 고정값과 다르다(현재 `89a38d163bf02b06`)"로 거부됨
- 테스트 추가: 첫 단계 요청이 01 파일과 바이트 단위로 같고 다음 단계 내용이 없음, 측정·실행 기록의 파일·해시, 컨테이너 명령에 폴더 경로·변수 이름 없음, 폴더 없음·저장소 안·파일 누락·고정값 불일치·고정값 비어 있음(repeat 1)이면 Agent 실행 전 종료 코드 5, 실행 중 03 파일 변경 시 S2에서 `PROMPT_VERSION_MISMATCH` 중단, Review·수정 프롬프트에 현재 단계 프롬프트가 들어감
- Runner 테스트 전체(각각 단독 실행): WSL 140개 통과, Windows 140개 중 139개 통과·1개 건너뜀(POSIX 전용)
- 실제 Agent 컨테이너 안에서 폴더가 보이지 않는지는 관리자가 `eval_preflight.py`(컨테이너 격리 점검)를 `STAGE_PROMPTS_DIR`을 설정한 셸에서 다시 실행해 확인해야 한다

### 평가 Python 격리 (2026-12-13)

**원인**: 평가 venv(`pyvenv.cfg`의 `include-system-site-packages = false`)에는 `requests` 2.32.5가 설치되어 있지만, Windows 사용자 환경 변수 `PYTHONPATH`가 Microsoft Store Python의 사용자 site-packages(`...\LocalCache\local-packages\Python312\site-packages`)를 가리켜 일반 실행에서는 그쪽의 `requests` 2.32.2가 먼저 읽혔다. WSL에서 Windows `python.exe`를 실행해도 Windows 사용자 환경 변수가 그대로 적용되므로 Runner의 환경 변수 정리로는 막을 수 없었다(WSL 셸의 `PYTHONPATH`는 비어 있음). `-E`나 `-I`로 실행하면 venv의 2.32.5를 읽는다.

**수정** ([runner/evaluate.py](runner/evaluate.py)):

- 평가 Python 호출은 모두 `evaluate.python_argv`를 거쳐 `-I`(= `-E -s -P`: `PYTHON*` 환경 변수, 사용자 site-packages, 현재 폴더 자동 추가를 모두 끔)로 실행한다. 대상: `Evaluator._py`를 쓰는 pytest 수집(`--collect-only`, main·post), 평가 실행(main·post), `evalsuite.state`(seed·prep), `evalsuite.maintainability`(S7), 사전 점검의 평가자 DB 확인(`eval_preflight.py`), 패키지 확인(`package_report`). 다른 경로로 평가 Python을 실행하는 곳은 없다
- `-I`는 현재 폴더를 모듈 경로에 넣지 않아 `-m evalsuite.state`가 `ModuleNotFoundError`가 된다(직접 확인). 그래서 `-m 모듈` 대신 `-I -c RUN_MODULE 모듈 인자...`로 실행한다. `RUN_MODULE`은 평가 프로젝트 폴더(cwd) 하나만 `sys.path` 맨 앞에 넣고 `runpy.run_module(..., run_name="__main__")`을 부른다. 예전 `python -m`과 같은 모듈 경로에서 외부 경로만 빠진다
- 평가 환경 검사(`config_problems`: 본 실험 시작 전 `stages.validate`, `evaluate.py` 재평가, `eval_preflight.py`의 config 단계)가 같은 `-I`로 평가 Python을 실행해 `pytest`·`requests`·`PyMySQL`의 버전(`importlib.metadata`)과 import 경로를 확인한다. `requirements.txt`의 `==` 고정 버전과 다르거나, 평가 Python 환경(`sys.prefix`) 밖에서 읽히거나, 격리 모드가 아니면 시작을 거부한다(종료 코드 5). 사전 점검 결과의 config 단계에 `python_packages`(버전·경로)를 남긴다
- 평가 테스트, 평가 버전(`3768cd751e96ce73`), baseline, `prompts.v1`, 모델·실험 조건은 바꾸지 않았다. 평가 프로젝트 파일은 읽거나 고치지 않았다(`requirements.txt`·`pytest.ini`만 확인)

**확인 (실제 경로, WSL → Windows venv)**:

| 항목 | 일반 실행 (이전) | `-I` (현재 Runner) |
|---|---|---|
| requests | 2.32.2, `...\LocalCache\local-packages\Python312\site-packages` | **2.32.5**, `ai-agent-private-evaluation\.venv\Lib\site-packages` |
| pytest | 8.4.2, venv | **8.4.2**, venv |
| PyMySQL (`importlib.metadata`) | 1.1.2, venv | **1.1.2**, venv (`pymysql.__version__`은 MySQLdb 호환용 1.4.6으로 보이므로 쓰지 않는다) |

- `config_problems` 실제 경로: 문제 없음. 평가 버전 `3768cd751e96ce73` 그대로
- Runner `Evaluator._pytest`로 S1~S7 수집(테스트 모듈 import 포함): main+post 21 · 34 · 44 · 57 · 66 · 80 · 80, 종료 코드 0 (이전과 같음)
- `Evaluator._py(["-m", "evalsuite.state" / "evalsuite.maintainability", "--help"])`: 정상 실행
- 평가 인터페이스로 S1을 닿지 않는 주소(`127.0.0.1:9`)에 실행: 결과 JSON 정상 생성, 20개가 `INFRA_ERROR` 11 · `SKIPPED` 9(main 국면), 일반 실행과 `-I`의 결과가 같다. 임시 출력(`reports/isocheck-tmp`)은 지웠다
- 참고: 출력 경로(`--state-dir`, `--results-json`)를 평가 프로젝트 밖에 주면 pytest가 rootdir를 다르게 잡아 `legacy/v0.1`까지 수집하며 오류가 난다(일반 실행도 같다). Runner는 항상 평가 프로젝트의 `reports/<run_id>/` 아래를 쓰므로 해당하지 않는다
- 테스트 추가(`EvalPythonIsolationTest`): 호스트 `PYTHONPATH`의 가짜 패키지가 보이지 않음, 모듈 실행 인자·`__main__`·평가 폴더 경로 유지, 패키지 버전·경로 대조와 거부 조건. `-I`를 빼면 3개 모두 실패하는 것도 확인
- Runner 테스트 전체(각각 단독 실행): WSL 143개 통과, Windows 143개 중 142개 통과·1개 건너뜀(POSIX 전용)
- 일반 `pip check`의 충돌은 외부 사용자 site-packages 때문이며 평가 실행과 무관하다. venv만 보려면 `$EVAL_PYTHON -I -m pip check`

### USAGE_LIMIT 일시 중단과 재개 (2026-12-13, 프로토콜 `resume-v1`)

**배경**: B1(`ab637c905900`)이 S1의 세 번째 수정(`claude-4`) 중 Claude 5시간 한도에 걸려 `ABORTED_USAGE_LIMIT`로 끝났다. 그때까지 최초 구현, Review 3회, 수정 2회를 마쳤고 실패한 호출을 포함해 32,389,257 토큰을 썼다. 예전 규칙으로는 새 `run_id`로 S1부터 다시 해야 했다. 이제는 호출 직전 체크포인트로 되돌린 뒤 끊긴 논리 호출부터 이어 간다.

**상태 전이** (`results/checkpoints/<run_id>/state.json`의 `status`. `runs.jsonl`에는 각 구간의 끝 상태가 따로 남는다)

```
RUNNING ──(명시적 한도)──> PAUSED_USAGE_LIMIT ──(--resume, 검증 통과)──> RESUMING ──> RUNNING ──> COMPLETED
   │                              │                                          │
   │                              └──(검증 실패: RESUME_REFUSED 기록, 상태는 그대로)
   └──(인증·모델·네트워크·정책·인프라·시간 초과 등)──> ABORTED_* (기존 정책, 재개 불가)
```

- 일시 중단 조건은 **CLI가 명시적으로 이용 한도를 알린 경우뿐**이다. Claude는 결과 문구에 한도 표현(`usage limit`, `hit your limit`, `5-hour limit`, `weekly limit`, `resets 11:30am` 등)이 있고 429·`rate_limit_error`·Agent 오류가 함께 있을 때, Codex는 오류 메시지에 같은 표현이나 `insufficient_quota`가 있을 때다. 한도 문구 없는 429·속도 제한은 예전처럼 `ABORTED_USAGE_LIMIT`(종료 코드 6)다
- 멈출 때 기다리거나 다시 호출하지 않고 바로 끝낸다(종료 코드 7). 초기화 시각은 원문(`usage_reset_text`)과, UTC로 명시된 경우에만 해석한 시각(`usage_reset_at`)을 남긴다. 시간대가 없으면 해석하지 않는다
- 이미 실행한 단계와 끊긴 단계까지의 기록은 그대로 남고, `runs.jsonl`에 `status: PAUSED_USAGE_LIMIT`, `paused_stage`, `paused_call`, `checkpoint_id`, `stages_not_run`, `resume_command`가 기록된다

**체크포인트** (`results/checkpoints/<run_id>/`, `.gitignore`·`access_policy`의 `results` 관리자 전용 경로, 컨테이너에 마운트하지 않는다)

- 모든 Claude·Codex 호출 직전에 `cp-<순번>-<단계>-<claude|codex>-<n>/`을 만든다. 임시 폴더에 쓴 뒤 이름을 바꿔(원자적) 반쯤 쓰인 체크포인트가 남지 않는다
- 내용: `run_id`·실험군·반복·단계, 다음 논리 호출(`next_call`), 지금까지의 작업 기록(journal: Claude·Review 결과, 수정 요청, C의 검증·정책·Gate 결과), 사용한 수정 횟수, Review 요약, 남은 시간 예산의 근거(`state.json`의 시도 기록), 고정값·평가 버전·프롬프트 버전·모델·effort·시간 한도·설정 파일 해시·Runner 코드 해시, 로그 위치
- 작업 공간 보관본 `workspace.tar`(`.git`·`build`·`.gradle`·추적하지 않는 파일 포함 전체)와 파일별 sha256·권한 매니페스트, 해당 실험군의 개발·공개 테스트 DB 덤프(`db/dev.sql`, `db/test.sql`, `mysqldump`로 스키마·데이터·루틴·트리거)
- `checkpoint.json`은 본문의 sha256으로 봉인한다. 보관본·덤프 sha256도 함께 적어 손상을 찾는다. 8자 이상 비밀값(DB 비밀번호 등)이 들어가면 저장을 거부한다
- 용량: 최신 체크포인트만 보관본·덤프를 두고 이전 것은 메타데이터·매니페스트만 남긴다(작업 공간 약 5 MB + DB 덤프)
- 일시 중단 때 끊긴 호출의 결과물을 `interrupted/<physical_attempt_id>/`에 보존한다(작업 공간 보관본, DB 덤프, 체크포인트 대비 변경 파일·DB 변경 여부 요약). 로그(`claude-N.jsonl` 등)도 지우지 않는다

**재개** (`python3 runner/run_experiment.py --resume <run_id> [--intervention-minutes N]`)

1. 같은 `run_id`가 이미 실행·재개 중이면 거부한다(파일 잠금)
2. 상태가 `PAUSED_USAGE_LIMIT`(또는 전에 실패한 `RESUMING`)가 아니면 거부한다. 완료·중단된 실행은 재개할 수 없다
3. 새 실행과 같은 설정·인증·고정값 검사(`validate`)
4. 최신 체크포인트의 봉인·보관본·덤프 sha256 확인, 그 체크포인트가 일시 중단된 호출의 것인지 확인
5. 버전 비교: 프로토콜, baseline, 고정값, 평가 버전, 프롬프트 버전, 모델·effort, 시간 한도, 수정 한도, 이미지, 설정 파일·실험군 설정·**Runner 코드** 해시. 하나라도 다르면 거부한다(일시 중단 중에 Runner를 고치면 그 실행은 재개할 수 없다)
6. 그 `run_id`의 남은 컨테이너가 있으면 거부한다(`docker ps -a --filter name=<run_id>`). 남은 임시 복사본(`.review-`·`.check-`·`.leak-`·`.snapcopy-<run_id>-*`)은 지운다
7. 사전 점검(평가 환경 등)
8. 작업 공간을 보관본으로 통째로 되돌리고(끊긴 호출이 만든 파일·지운 파일·빌드 산출물까지) 매니페스트로 검증, 해당 실험군의 개발·테스트 DB만 삭제·재생성 후 덤프를 적재하고 다시 덤프해 sha256이 같은지 검증한다. 하나라도 실패하면 `rollback_status: FAILED`로 남기고 거부한다(상태는 `PAUSED_USAGE_LIMIT` 유지, 원인을 고친 뒤 다시 시도할 수 있다)
9. 재개를 기록하고(`checkpoint_validation_status: VERIFIED`, `rollback_status: RESTORED_VERIFIED`) 사람 개입 `RESUME`을 자동으로 남긴다(`--intervention-minutes`로 걸린 시간 기록)
10. 저장된 작업 기록을 순서대로 되돌려 쓰며(완료된 Claude·Review·검증·Gate를 다시 실행하지 않는다) 끊긴 논리 호출부터 같은 프롬프트로 다시 보낸다. 프롬프트 해시가 다르거나 기록과 흐름이 어긋나면 `RESUME_MISMATCH`로 중단한다

Claude 세션은 이어 쓰지 않는다. 재개의 기준은 Runner가 저장한 상태다(각 호출은 원래 새 세션이다).

**수정 횟수와 시간 예산**

- 수정 #3 도중 한도에 걸려 다시 보내도 수정 #3이다. 수정 한도(3회)는 논리 수정 횟수로만 센다(`retry_count`, `fix_calls`). 실제 CLI 실행은 `ai_physical_calls`, 한도 재시도는 `usage_limit_retry_count`
- 같은 논리 호출의 시간 한도(Claude 1800초, Review 1200초)는 모든 시도에 걸쳐 공유한다. 재시도의 시간 한도 = 한도 − 이전 시도들이 쓴 시간. 남은 시간이 없으면 실행하지 않고 기존 시간 초과(`TIMEOUT`) 정책을 따른다
- 재시도 로그는 `claude-N.r2.stream.jsonl`, `codex-N.r2.jsonl`처럼 따로 남아 원래 시도의 로그를 덮어쓰지 않는다. `agent_calls.jsonl`에는 시도마다 한 줄(`logical_call_id`, `physical_attempt_id`, `attempt`, `time_budget_s`, `resumed_from_call_id`)이 남고 같은 시도가 두 번 기록되지 않는다

**A1과의 비교 가능성**: A1(`019337b6becc`)은 이 기능 이전 규칙으로 S1~S7을 끝냈다. A1의 기록과 로그는 바꾸지 않았다. A1에는 `protocol_version`이 없고 일시 중단이 없었으므로 결과 자체는 같은 규칙으로 해석할 수 있다. 다만 다음은 다르다: (1) 이후 실행은 호출마다 체크포인트를 저장해 벽시계 시간이 조금 늘어난다(체크포인트 시간은 `total_dev_time_ms`에서 뺀다), (2) 이후 실행은 실패한 호출의 토큰을 `total_tokens`에 넣는다(A1에는 실패한 호출이 없어 차이가 없다), (3) 재개된 실행은 끊긴 호출을 한 번 더 보내므로 그 단계의 토큰·호출 수가 늘어날 수 있다. 분석에서 `pause_count > 0`인 단계를 따로 표시한다.

**B1(`ab637c905900`) 판단: 재개하지 않는다.** 이 실행은 체크포인트 기능 이전에 중단되어 `checkpoint.json`·DB 덤프가 없다. 확인 결과(읽기만 함):

- 코드: 작업 공간의 현재 트리(`.git`·`build`·`.gradle` 제외)가 Review #3 스냅샷 `de9678e1…`과 같다. 즉 `claude-4`는 소스 파일을 바꾸지 않았다(Edit·Write 없음, Bash로도 소스를 바꾸지 않음)
- DB: `claude-4`가 `./gradlew check`를 실행해 공개 테스트 DB를 썼다. 호출 직전의 개발·테스트 DB 상태를 남긴 기록이 없어 되돌리거나 검증할 수 없다. `build/`·`.gradle`도 호출 전 상태를 알 수 없다
- 규칙상 "코드와 DB를 모두 검증·복원할 수 있을 때만" 옮길 수 있으므로 B1은 중단된 시도(`ABORTED_USAGE_LIMIT`)로 보존하고 새 `run_id`로 B1을 다시 실행한다. 기존 기록(`runs.jsonl`, `results/raw/runs/ab637c905900/`, 작업 공간, 스냅샷 저장소)은 지우지 않는다

**관리자 명령**

```bash
# 일시 중단 확인 (마지막 runs.jsonl 줄의 status, paused_call, usage_reset_text, resume_command)
tail -n 1 results/raw/runs.jsonl | python3 -m json.tool
python3 -m json.tool results/checkpoints/<run_id>/state.json | head -40

# 한도가 풀린 뒤 (셸 준비와 RUNNER_DB_ADMIN_* 입력은 새 실행과 같다: 위 "1. 셸 준비")
python3 runner/run_experiment.py --resume <run_id> --intervention-minutes 2
```

- 재개가 거부되면(`RESUME_REFUSED`) `runs.jsonl`의 `error`에 이유가 있다. 남은 컨테이너는 `docker ps -a --filter name=<run_id>`로 확인 후 지운다
- 다시 일시 중단되면(연속 한도) 새 체크포인트가 생기고 같은 명령으로 다시 재개한다
- 실행 중에는 체크포인트 덤프 때문에 `RUNNER_DB_ADMIN_*`가 계속 필요하다
- 체크포인트 폴더는 분석이 끝날 때까지 두고, 필요하면 실행이 끝난 뒤 `results/checkpoints/<run_id>/cp-*/workspace.tar`·`db/`만 지워도 된다(재개가 끝난 실행은 다시 쓰지 않는다)

**확인**: 가짜 Agent·가짜 평가로 `runner/tests/test_resume.py`(초기 개발·수정·Review 중 한도, C의 검증 전후, 연속 한도, 미완성 변경·추적하지 않는 파일·DB 스키마·데이터 복원, 중복 실행 없음, 수정 횟수·시간 예산 유지, 실패 호출 토큰 합산, 중복 로그 없음, 손상·버전 변경·동시 실행·남은 컨테이너 거부, 비밀값 비노출, 정상 흐름 회귀). 실제 MySQL 8.4 컨테이너로 덤프·복원(`test_db_isolation.py`의 `test_checkpoint_dump_restores_schema_and_data_of_own_database_only`). 실제 Claude·Codex 호출로는 확인하지 않았다.

### 남은 문제

- ~~평가 버전을 고정할 수 없다~~ (2026-12-11 기준, 해결: 평가 테스트 구현·자체 검증 완료. 고정은 사전 점검 후 사용자가 한다). 당시 기록: 평가 프로젝트(`ai-agent-private-evaluation`)는 2026-12-11 17:26 기준 `tests/`가 비어 있다(v0.1은 `legacy/`로 옮겨짐). `conftest.py`도 루트에 없고, 참조 구현은 S1(auth·user)까지만 있으며 평가 README 12장 체크리스트(참조 구현 통과, 결함 탐지 검증, 버전 고정)가 미완료로 남아 있다. 요청에는 참조 구현·결함 구현 검증이 끝났다고 되어 있어, 파일이 다른 위치에 있거나 아직 커밋·복사되지 않은 것으로 보인다. 평가 코드가 `tests/`에 들어오면 `python3 runner/evaluate.py --print-version` 값을 `pinned.eval_version`에 넣어야 본 실험이 시작된다
- ~~평가 프로젝트 `.venv`의 `requests`가 2.32.2다~~ (2026-12-13 해결: venv에는 2.32.5가 설치되어 있었고, 2.32.2는 Windows 사용자 환경의 `PYTHONPATH`에서 읽힌 외부 패키지였다. Runner가 평가 Python을 `-I`로 실행하도록 고쳤다. 아래 "평가 Python 격리"). 이전 평가 기록(참조 구현 자체 검증, 2026-12-12 Runner 재평가)은 외부 requests 2.32.2로 실행된 것이다
- 참조 저장소의 `scripts/mysql_up.sh`가 Windows 체크아웃에서 CRLF라 WSL bash로 바로 실행되지 않는다(`set: pipefail: invalid option name`). 자체 검증할 때만 쓰는 스크립트라 본 실험에는 영향이 없다. `tr -d '\r' < scripts/mysql_up.sh | bash`로 실행하거나 `.gitattributes`에 `*.sh text eol=lf`를 추가한다
- 평가 중 DB 장애가 구현 결함으로 잘못 집계될 수 있던 문제는 고쳤다(아래). 다만 평가 DB가 아닌 다른 원인(호스트 과부하 등)으로 응답이 늦어진 경우는 여전히 NFR-02 FAIL로 집계된다. 본 실험 중에는 같은 PC에서 Docker 작업을 함께 돌리지 않는다
- 본 실험 단계 프롬프트는 `prompts.v1`이다. S2·S3 요청에 S4의 `CONCURRENCY_CONFLICT`(CON-04) 행이 먼저 나온다(위 "확정 단계 프롬프트"). 실험군 간 조건은 같지만 결과 해석에 적는다
- 예비 실험을 생략하므로 실제 Claude·Codex·평가를 거친 전체 경로는 Repeat 1의 첫 실행(A)이 처음이다. 첫 실행 직후 결과를 확인한다(위 "4. 결과 확인")
- `baseline/` 변경(Jackson 설정)이 Git에 커밋되지 않았다. 작업 공간은 작업 트리의 `baseline/`을 복사하므로 실행에는 문제가 없고 `pinned.baseline_commit`이 내용을 고정하지만, 실험 전에 커밋(필요하면 새 태그, `baseline-v1`은 그대로)해 두기를 권한다
- Review 지적의 정탐·오탐 분류(`classification`)와 해결 여부(`resolved`)는 사후 분석에서 채워야 한다

## 실험 운영 결정

| # | 항목 | 결정 | 근거 / 비고 |
|---|---|---|---|
| O-1 | 문서 공개 방식 | 전체 기능(S1~S7)을 처음부터 공개하고 요구사항마다 단계 표시 (DESIGN D-18) | 실험 중 문서를 바꾸지 않아 세 실험군의 입력이 같다. 단점: Agent가 이후 단계를 미리 구현할 수 있다(CLAUDE.md §2로 금지하고 평가에서 확인). 대안은 단계별로 문서를 추가 공개하는 방식이다. |
| O-2 | 개발 요청에 단계 ID 표시 | **확정**: 요청 문구 앞에 `[S1]`~`[S7]` 단계 ID를 붙인다 | 문서가 단계별 범위를 ID로 구분하므로 요청에 ID가 없으면 Agent가 단계를 추측해야 한다. 세 실험군에 같은 문구를 쓴다. `prompts/scenarios/S1~S7.md`(PROJECT.md §8 문구 그대로 + ID, 테스트로 일치 확인). 2026-12-12부터 본 실험 요청은 확정 프롬프트 `prompts.v1`이며, 각 파일 제목이 `# S01.`~`# S07.`로 단계 ID를 담는다(Runner가 ID를 따로 붙이지 않는다). |
| O-3 | Agent 지침 파일 배치 | **확정**: `baseline/` 루트에 `CLAUDE.md`(개발 작업 규칙)와 `AGENTS.md`(공통 안내)를 나눠 둔다. `CLAUDE.md`는 첫 줄 `@AGENTS.md`로 공통 안내를 가져온다 | Claude Code는 루트 `CLAUDE.md`만, Codex는 루트 `AGENTS.md`만 자동으로 읽는다. 개발 Agent는 두 파일을 모두 읽고, B/C의 Review Agent(Codex)는 개발 절차가 없는 공통 안내만 자동으로 읽는다. Review 지침은 `prompts/`의 Review 프롬프트로만 전달한다. `AGENTS.md`에는 개발 절차나 Review 절차를 넣지 않는다. |
| O-4 | 테스트 DB | **확정**: 같은 MySQL 서버에서 실험군마다 개발 DB, 공개 테스트 DB, 평가 DB를 DB·계정·권한으로 분리 | Agent 컨테이너에 Docker 소켓이 없어(PROJECT.md 7.2) Testcontainers를 쓸 수 없다. 개발 Agent는 개발 DB(`DB_*`)와 공개 테스트 DB(`TEST_DB_*`)만 받고 평가 DB는 받지 않는다. 비공개 평가는 평가 DB로 따로 관리한다. 계정 생성은 관리자 몫([SQL](#o-4-공개-테스트-db와-평가-db-만들기-관리자-1회)). |
| O-9 | 모델·추론 수준 | **확정**: 코드 작성 Claude Opus 5.5 `claude-opus-5-5`, effort `high`. 코드 검증 GPT-6.2 Astra `gpt-6.2-astra`, reasoning effort `xhigh`. 기존 인증 방식 유지, 실험 중 변경·자동 대체 금지 | 실험자가 두 모델의 사용 가능을 확인했다(2026-12-11). 보고된 모델이 요청과 다르면 `MODEL_MISMATCH`, 사용할 수 없으면 `MODEL_UNAVAILABLE`로 중단한다. |
| O-10 | 개발 Agent 인증 | **확정**: 구독 토큰 `CLAUDE_CODE_OAUTH_TOKEN` | `api_key_source: none`으로 기록된다. `ANTHROPIC_API_KEY`가 함께 있으면 실행을 거부한다. 구독 이용 한도에 걸리면 `USAGE_LIMIT`으로 중단한다. |
| O-11 | Review Agent(Codex) 인증 | **확정**: 현재 API 키 방식(`CODEX_API_KEY`, 호스트에 `OPENAI_API_KEY`로 있어도 컨테이너에는 `CODEX_API_KEY`로 전달) | 자격 증명 파일(`auth.json`)을 컨테이너에 넣지 않는다. |
| O-12 | 권한 모드 | **확정**: A/B/C 모두 `bypassPermissions` | 비대화 실행에 필요하다. 컨테이너 격리는 그대로 유지하고, C에는 Harness(검증·정책·Gate)와 Sandbox(`hardened`, `agent-egress`)를 추가로 적용한다. |
| O-13 | 실패·중단 처리 | **확정**: 기능 실패·시간 초과는 기록 후 다음 단계 진행, 실험자는 코드를 수정하지 않음, Gate 실패는 승인 아님. 인증 실패·이용 한도·인프라 장애·격리 위반(그리고 모델 사용 불가·불일치)은 개발 실패와 구분해 실행 중단 | 한 실행의 S1~S7은 같은 작업 공간, 단계·호출마다 새 Claude 세션. 중단은 종료 코드 6과 `ABORTED_<사유>`로 기록한다. |
| O-14 | 실행 한도 | **확정**: Claude 호출 1800초, Review 1200초, C 검증 900초, 사후 check 900초, 평가 앱 기동 600초, 평가 테스트 1800초, 단계당 수정 최대 3회(C의 Harness·Gate 미충족 수정 포함). 토큰 상한 없음 | B와 C의 수정 한도·Review 통과 기준이 같다. 예비 실험 없이 확정했다(O-15). 값은 `runner/run_settings.json`. |
| O-15 | 본 실험 운영 | **확정**: 예비 실험(repeat 0) 생략. A/B/C 각 3회, 실행마다 S1~S7 순서대로. 순서는 Repeat 1 A→B→C, Repeat 2 B→C→A, Repeat 3 C→A→B. 실험 전 baseline 커밋·평가 버전·설정 고정 | 순서 교차로 시간대·실행 순서 영향을 줄인다(PROJECT.md 9.1). 고정값이 다르면 Runner가 시작을 거부한다. 실패·중단 기록은 지우지 않는다. |
| O-5 | Spring Boot 버전·루트 패키지 | **확정**: baseline 기준 Spring Boot 4.2.0, 루트 패키지 `com.experiment.bank` (DESIGN D-19) | 문서를 baseline에 맞췄다. Jackson 3에서 ARC-27의 설정 이름이 그대로 동작하고, 문자열 필드는 추가 설정이 필요함을 프로브 테스트로 확인했다. |
| O-6 | baseline에 미리 넣을 것 | **확정**: 의존성 전체(Flyway, JJWT 0.13.0 추가), Gradle Wrapper, Checkstyle 14.5.0 설정. `TEST_DB_URL`/Testcontainers 전환, 의존성 캐시(Agent 이미지에 포함, 오프라인 빌드 검증). ARC-27 Jackson 설정(`application.properties`의 강제 변환 금지 2개, `common/JacksonConfig`의 문자열 필드 변환 금지)과 `common/JacksonConfigTests` | CLAUDE.md R4가 의존성·빌드 설정 변경을 금지하므로 필요한 것을 모두 baseline에 넣어 두었다. Jackson 설정은 업무 기능이 아니라 공통 입력 형식 설정이며 A/B/C가 같은 상태에서 시작한다. 금액 범위·누락 검증(Bean Validation)과 API 수준의 400 응답 처리(ARC-26·28)는 넣지 않았다. ARCHITECTURE.md ARC-27에 "초기 코드에 이미 있음, 지우거나 약하게 바꾸지 않는다"를 적었다. |
| O-7 | 평가와 문서의 연결 | 외부 평가는 API.md 계약과 SCHEMA.md의 테이블·제약 이름을 기준으로 작성 | 오류 주입(예: DB 트리거로 `transfers` 삽입 실패)과 DB 상태 검사가 구현 구조와 무관하게 가능하다. 평가 테스트 ID는 요구사항 ID(`TRF-03` 등)와 대응시킨다. |
| O-8 | 작업 공간 루트 위치 | **확정 (2026-12-11)**: A/B/C 모두 WSL2 Linux 파일 시스템(`~/agent-workspaces`, ext4). Runner·이미지 빌드·compose는 WSL Ubuntu에서 실행하고, 관리자 저장소는 기존 Windows 위치를 `/mnt/c`로 읽는다(이동하지 않음). Windows 파일 시스템의 작업 공간 루트는 Runner가 거부한다 | 같은 조건 5회 반복 측정(중앙값)에서 Spring 기동이 Windows 경로 113.3초, WSL 경로 7.5초, 컨테이너 내부 복사본 8.7초. 테스트 실행 163.7초 / 27.5초 / 30.3초. WSL 경로는 내부 복사본과 차이가 표준편차 안이고 Windows 경로보다 변동이 훨씬 작아 시간 측정의 안정성·재현성을 확보한다. 바인드 마운트를 유지하므로 실행 후 호스트에서 바로 평가할 수 있다. |
