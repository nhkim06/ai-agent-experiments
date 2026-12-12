# Agent 실행 환경 (sandbox/) — 관리자 전용

A/B/C가 공통으로 쓰는 Agent 이미지와, 실험군별 격리 프로파일, C·Review용 제한 네트워크를 둔다.
이 디렉터리는 Agent 작업 공간에 복사되지 않는다.

| 파일 | 역할 |
|---|---|
| `Dockerfile` | Agent 이미지 `agent-sandbox:1.2.0` (A/B/C 공통) |
| `codex-config.toml` | 이미지의 `/etc/codex/config.toml`(Codex 시스템 설정: 분석·피드백·OTel 끄기) |
| `build_image.py` | 이미지 빌드. 빌드 컨텍스트는 `sandbox/`이고 `baseline/`은 이름 있는 컨텍스트로만 넘긴다 |
| `resolve-all.init.gradle` | 이미지 빌드 때만 쓰는 Gradle init 스크립트(의존성 전체 사전 캐시). baseline은 수정하지 않는다 |
| `.dockerignore` | 빌드 컨텍스트를 `resolve-all.init.gradle`, `codex-config.toml` 두 파일로 제한 |
| `launch.py` | `docker run` 명령 생성과 실행 전 점검(`preflight`) |
| `profiles/*.json` | `basic`(A/B 개발, A/B의 Runner check), `hardened`(C 개발·C 검증·C 사후 check), `review`(B/C의 Codex), `eval`(외부 평가용 앱 기동) |
| `bench_mounts.py` | 작업 공간 위치별 성능 비교(O-8 근거). WSL에서 실행 |
| `egress/` | `agent-egress` internal 네트워크, `egress-proxy`(squid 허용 목록), `db-relay`(socat → 호스트 MySQL) |

## 실행 절차 (WSL2, 운영 결정 O-8)

Runner·이미지 빌드·compose는 **WSL2 Ubuntu 안에서** 실행한다. 관리자 저장소는 기존 Windows 위치 그대로 두고
`/mnt/c/...`로 읽는다(이동·복제하지 않으므로 기존 변경 사항과 Git 이력이 그대로다).
작업 공간만 WSL Linux 파일 시스템(ext4)의 `~/agent-workspaces`에 만든다(A/B/C 동일).

사전 조건 (한 번만):

1. Docker Desktop → Settings → Resources → WSL integration → **Ubuntu 켜기** (2026-12-11 설정함).
   꺼져 있으면 WSL에 `docker`가 없고, WSL 경로 바인드 마운트도 실패한다.
2. WSL 사용자 uid가 1000인지 확인(`id -u`). 이미지의 `agent` uid(1000)와 같아야 작업 공간에 쓸 수 있다.
   다르면 `AGENT_UID` 빌드 인자와 세 프로파일의 `agent_uid`·tmpfs `uid=`를 함께 바꾼다(`launch.py`가 불일치를 거부).
3. 비밀값은 WSL 셸에만 설정한다(파일에 쓰지 않는다): `RUNNER_DB_ADMIN_USER/PASSWORD`, `EXPERIMENT_A/B/C_DB_PASSWORD`,
   Agent 인증 `ANTHROPIC_API_KEY` 또는 `CLAUDE_CODE_OAUTH_TOKEN`, Review 인증 `OPENAI_API_KEY` 또는 `CODEX_API_KEY`.
   Windows에 설정한 환경 변수는 WSL로 넘어오지 않는다.

```bash
cd /mnt/c/Users/nhkim/Desktop/coding/ai-agent-experiments
python3 sandbox/build_image.py                         # agent-sandbox:1.2.0
docker compose -f sandbox/egress/compose.yaml up -d     # C·Review 네트워크
python3 runner/db.py check                              # 실험군 계정 권한·교차 차단 (mysql.exe를 interop로 사용)
python3 runner/run_experiment.py --group A --repeat 1 --prepare-only
python3 runner/smoke_agents.py --claude basic --claude hardened --codex review   # 실제 인증 최소 확인
python3 runner/run_experiment.py --group A --repeat 1 --stages S1-S7         # 본 실험 (순서는 README O-15)
python3 -m unittest discover -s runner/tests
```

경로·운영체제 차이는 `runner/hostfs.py`가 처리한다(pathlib 기반, Windows 절대 경로 하드코딩 없음).

| 항목 | 처리 |
|---|---|
| 작업 공간 루트 | `AGENT_WORKSPACE_ROOT`, 없으면 Linux에서 `~/agent-workspaces`. `run_experiment.py`는 Windows 파일 시스템(`C:\…`, WSL의 `/mnt/<드라이브>` 9p)이면 종료 코드 4(`ABORTED_WORKSPACE_FS`)로 중단 |
| 파일 권한 | `/mnt/c`에서는 모든 파일이 0777로 보인다. 작업 공간은 `gradlew`만 755(Git 100755), 나머지 644, 작업 공간 디렉터리 700으로 고정. Windows·WSL 어디서 만들어도 기준 커밋 해시가 같다 |
| 컨테이너 uid | ext4 바인드 마운트는 uid를 그대로 적용한다. 이미지 `agent` uid를 WSL 사용자와 같은 1000으로 두어 root `chown` 없이 쓴다 |
| MySQL 클라이언트 | WSL에서는 Windows의 `mysql.exe`를 interop로 실행한다(옵션 파일 경로만 `wslpath -w`로 변환). Linux `mysql`로 접속하면 WSL NAT 때문에 출발지가 172.x가 되어 `@localhost` 계정이 맞지 않는다 |
| Gradle | 작업 공간의 `./gradlew`(실행 비트 고정)를 컨테이너 안 Linux에서 실행. 캐시는 이미지의 `/opt/gradle-home`을 실행마다 새 볼륨으로 복사 |
| compose | 상대 경로(`./squid.conf`)만 쓰므로 WSL에서 그대로 기동된다. 2026-12-11 WSL에서 다시 기동함 |
| 컨테이너 stdin | Runner가 닫는다. `docker run -i`에 터미널이 이어지면 `codex exec`가 입력을 기다리며 멈춘다(확인함) |

## 이미지 빌드

```bash
python3 sandbox/build_image.py      # agent-sandbox:1.2.0 (태그는 profiles/*.json의 image 값, 셋이 같아야 함)
```

`baseline/build`·`baseline/.gradle`이 있으면 빌드를 거부한다(로컬 산출물이 이미지 캐시에 섞이지 않게).

### 고정한 버전

| 구성 요소 | 버전 / Digest |
|---|---|
| JDK 베이스 | `eclipse-temurin:21-jdk-noble@sha256:43151467884a80872f6b3683c08969a8d07188ce3d0c357da52bb7e931c350c1` (Temurin 21.0.13.1+2, Ubuntu 24.04) |
| Node | `node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070`에서 `node`·`npm`만 복사 (Node 22.24.0, npm 10.9.9) |
| Gradle | Wrapper 9.9.3 (baseline `gradle-wrapper.properties`와 일치 여부를 빌드 중 확인). 배포본 SHA-256 `4f2135b741f272acc88c168a52202a0a63fceee0cd61ee753da79694cd2b1e4b` |
| Claude Code | `@anthropic-ai/claude-code@2.1.340` |
| Codex CLI | `@openai/codex@0.174.0` |
| git | 2.43.0 (Ubuntu 24.04 패키지) |
| egress-proxy | `ubuntu/squid@sha256:6a097f68bae708cedbabd6188d68c7e2e7a38cedd05a176e1cc0ba29e3bbe029` (squid 6.13) |
| db-relay | `alpine/socat@sha256:0e7fa20211dba39c1759e602901c4b0121a17ab626cdce7f2c001ad73a5f6771` |

결과 이미지 ID: `sha256:1bf90e1583b19420f8e6861f05f0a30fcc20ffe34c49a911e98339fdf3f3f122` (`1.2.0`, 2026-12-12 WSL에서 재빌드). Dockerfile은 같고 이미지 안 버전(Claude Code 2.1.340, Codex 0.174.0, Temurin 21.0.13.1+2, Node 22.24.0, agent uid 1000)과 텔레메트리 설정이 같음을 확인했다. 이전 빌드는 `sha256:d7128fb7…`(2026-12-11). 본 실험 중에는 다시 빌드하지 않는다(이미지 ID가 바뀐다).
`1.1.0`(`sha256:01e7db70…`)과의 차이는 아래 텔레메트리 설정뿐이고, `1.1.0`과 `1.0.0`(`sha256:f69c8664…`, agent uid 10001)의 차이는 agent uid(1000)뿐이다.
이미지 라벨(`experiment.*`)에도 버전을 남긴다. 자동 업데이트는 `DISABLE_AUTOUPDATER=1`로 끈다.

### 텔레메트리 (A/B/C·Review 공통, `1.2.0`)

이미지에 넣었으므로 모든 프로파일(`basic`·`hardened`·`review`)에 똑같이 적용된다. 실험군마다 따로 설정하지 않는다.

| 도구 | 설정 | 확인 결과 (2026-12-11, `hardened`·`review` 프록시 로그) |
|---|---|---|
| Claude Code | `DISABLE_TELEMETRY=1`, `DISABLE_ERROR_REPORTING=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` (ENV) | 설정 전에는 `http-intake.logs.us5.datadoghq.com`(텔레메트리)·`downloads.claude.ai` 접속 시도가 있었다. 설정 후에는 `api.anthropic.com`만 접속한다(이미지 1.2.0, `hardened`에서 재확인) |
| Codex CLI | `/etc/codex/config.toml`: `analytics.enabled=false`, `feedback.enabled=false`, `otel.exporter="none"` | `codex exec --strict-config`가 오류 없이 읽는다(잘못된 키를 넣으면 실패하므로 파일을 실제로 읽는 것은 확인). 접속 호스트는 설정 전후가 같다(`api.openai.com`, `chatgpt.com`, `files.openai.com`, `github.com`·`api.github.com`은 차단). 프록시에는 호스트 이름만 보여, 분석 전송이 실제로 꺼졌는지는 **확인할 수 없다** |

- `basic`(A/B)은 프록시를 거치지 않아 접속 기록이 남지 않는다. 같은 이미지 ENV를 쓰므로 동작이 같다고 보지만, A/B에서 직접 관찰한 것은 아니다.

### 인증 방식 (가짜 자격 증명으로 확인, 2026-12-11)

| 도구 | 방식 | 전달 | 확인 결과 |
|---|---|---|---|
| Claude Code | API 키 | `ANTHROPIC_API_KEY` | init 이벤트 `apiKeySource: "ANTHROPIC_API_KEY"`, 거부 시 `Invalid API key`. 모델을 지정하지 않으면 `claude-opus-5-5` |
| Claude Code | 구독(Pro/Max) | `CLAUDE_CODE_OAUTH_TOKEN` (`claude setup-token`으로 발급) | `apiKeySource: "none"`, 거부 시 `401 OAuth access token is invalid`. 모델을 지정하지 않으면 `claude-sonnet-5-5` |
| Codex | API 키 | `CODEX_API_KEY` (Runner가 `OPENAI_API_KEY`도 이 이름으로 바꿔 넘김) | `invalid_api_key` 응답. `OPENAI_API_KEY`는 `codex exec`가 읽지 않는다 |
| Codex | ChatGPT 구독 | 환경 변수 경로 없음 | `CODEX_ACCESS_TOKEN`은 읽지 않고, `codex login --with-access-token`은 다른 형식(agent identity JWT)을 요구한다. 구독 인증은 `codex login`이 만드는 `~/.codex/auth.json`을 컨테이너에 넣어야만 가능하며 **지원하지 않는다**(운영 결정 필요) |

- 두 Claude 인증 방식은 기본 모델이 다르다. 그래서 `runner/run_settings.json`의 `claude.model`을 비워 두면 단계 실행을 거부한다.
- Claude 인증 변수는 정확히 하나만 설정한다(둘 다 있으면 거부). 실제로 쓴 방식은 `apiKeySource`로 기록한다.
- 실제 자격 증명으로 확인하는 절차: `python3 runner/smoke_agents.py`(README.md의 "본 실험 실행" 참고).
실행 중 `docker pull`이 일어나지 않도록 Runner는 로컬에 이미지가 없으면 실행을 중단한다(`preflight`).

### 빌드 단계

1. **gradle-cache 단계**(최종 이미지에 남지 않음): baseline을 복사하고 Wrapper로 Gradle 9.9.3을 설치한다.
   Wrapper는 압축을 푼 뒤 zip을 지우므로, 같은 URL의 zip을 따로 받아 공식 SHA-256과 대조하고
   Wrapper가 설치한 디렉터리와 파일 단위로 같은지(`diff -r`) 확인한다.
2. `GRADLE_USER_HOME=/opt/gradle-home/gradle.properties`에 `org.gradle.java.installations.auto-download=false`
   (이미지의 JDK 21만 쓰고 툴체인을 내려받지 않음).
3. 의존성 사전 캐시: 해석 가능한 모든 configuration(`compileClasspath`, `runtimeClasspath`, `testCompileClasspath`,
   `testRuntimeClasspath`, `checkstyle`, `annotationProcessor` 등)을 해석하고, `compileJava compileTestJava
   checkstyleMain checkstyleTest bootJar`와 테스트 워커 경로(`test`, 일치 테스트 없음)를 한 번 실행한다.
   DB가 필요한 테스트는 이 단계에서 돌리지 않는다.
4. **오프라인 검증**: `RUN --network=none`으로 baseline 새 복사본을 `--offline` 없이 같은 작업으로 빌드한다.
   네트워크를 쓰려 하면 이미지 빌드가 실패하므로, 이미지가 만들어졌다는 것 자체가 재다운로드가 없다는 증거다.
5. **최종 이미지**: JDK 베이스 + git·curl + node·npm + Claude Code·Codex + `agent`(uid 1000, 베이스의 `ubuntu` 계정 삭제) +
   `/opt/gradle-home`(agent 소유). baseline 소스, Gradle zip, 데몬 로그, root의 npm 로그는 넣지 않는다.

이미지에 넣지 않는 것: DB 비밀번호, AI 인증 정보(`ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`, `CODEX_API_KEY` 등), 자격 증명 파일(`.claude.json`, `auth.json`),
Docker CLI·소켓. 비밀값은 실행할 때 Runner가 env 파일로만 넘긴다.

### 실행 시 Gradle 캐시 (A/B/C 동일)

모든 프로파일이 `--mount type=volume,target=/opt/gradle-home`(이름 없는 볼륨)을 붙인다.

- 새 볼륨에는 이미지의 `/opt/gradle-home` 내용이 복사되므로 **모든 실행이 같은 캐시 상태에서 시작**한다.
- 이름이 없어 실행 간·실험군 간에 공유되지 않고, `--rm`으로 컨테이너와 함께 지워진다.
- C의 읽기 전용 루트 FS에서도 Gradle이 잠금 파일·데몬 상태를 쓸 수 있다.
- 호스트 경로를 붙이는 마운트는 여전히 작업 공간 하나뿐이다.

## 실행 전 점검 (`launch.preflight`)

`run_experiment.py`가 Agent를 띄우기 직전에 확인하고, 실패하면 종료 코드 3(`ABORTED_SANDBOX_PREFLIGHT`)으로 중단한다.

- 프로파일 이미지가 로컬에 있다.
- `hardened`·`review`: `agent-egress` 네트워크가 **internal**이고 `egress-proxy`·`db-relay`가 붙어 있다.

같은 이름의 일반 bridge 네트워크가 먼저 있으면 compose는 그 네트워크를 그대로 재사용한다(경고만 낸다).
그러면 C 컨테이너가 인터넷에 직접 나갈 수 있으므로 이 점검으로 막는다. 실제로 2026-12-11 검증 중
compose 밖에서 만들어진 `agent-egress`(internal=false)가 발견되어, compose를 내리고 네트워크를 지운 뒤 다시 만들었다.

## C 네트워크 (`egress/`)

```powershell
docker compose -f sandbox/egress/compose.yaml up -d
docker compose -f sandbox/egress/compose.yaml logs egress-proxy     # 허용(TCP_TUNNEL)·차단(TCP_DENIED) 기록
docker network inspect agent-egress -f '{{.Internal}}'             # true여야 한다
```

허용 목록(`allowed_domains.txt`)은 바꾸지 않았다: `.anthropic.com`, `.openai.com`, `.chatgpt.com`,
`repo.maven.apache.org`, `repo1.maven.org`, `.gradle.org`. GitHub은 넣지 않는다. Gradle 배포본은 GitHub에서
내려받게 되어 있지만 이미지에 미리 들어 있어 받을 필요가 없다.

squid 로그 설정을 고쳤다: `access_log stdio:/dev/stdout`은 `proxy` 사용자가 열 수 없어 squid가 기동 직후 종료되고
재시작을 반복했다(55회 확인). 이미지 entrypoint가 `tail -F`로 stdout에 넘겨 주는 `/var/log/squid/*.log`에 쓰도록 바꿨다.

## 검증 결과 1: 이미지·네트워크 (2026-12-11, Windows CLI, `1.0.0`)

모든 실행은 `launch.build_command`가 만드는 명령 그대로(프로파일 플래그·Gradle 볼륨·env 파일 포함) 했다.
DB가 필요한 테스트에는 일회용 `mysql:8.4` 컨테이너를 썼다(실험군 DB·계정은 건드리지 않음, 비밀번호는 실행마다 무작위 생성).

| 항목 | 환경 | 결과 |
|---|---|---|
| 이미지 빌드 | `build_image.py` | 성공. 배포본 SHA-256 일치, Wrapper 설치본과 zip 내용 동일, 빌드 내 `--network=none` 오프라인 빌드 통과 |
| 도구 버전 | 컨테이너 | Java 21.0.13.1, Gradle 9.9.3, Node 22.24.0, npm 10.9.9, Claude Code 2.1.340, codex-cli 0.174.0, git 2.43.0 |
| 비밀값 | 이미지 | 환경 변수·`docker history`·파일 시스템에 비밀값·자격 증명 파일 없음, Docker CLI·소켓 없음 |
| A/B 오프라인 빌드 | `basic` + `--network none` | `compileJava compileTestJava checkstyleMain checkstyleTest bootJar` 성공, 다운로드 0건 |
| A/B 전체 검사 | `basic` (bridge) + 일회용 MySQL(`TEST_DB_URL`) | `./gradlew check` 성공 (테스트 1/1), 다운로드 0건 |
| C 네트워크 | `hardened` | 프록시 없이 외부 직접 접속 실패, 허용 도메인(maven, plugins.gradle.org, api.anthropic.com)은 터널 성공, github.com·objects.githubusercontent.com·example.com은 403 차단, `host.docker.internal:3306`은 db-relay를 거쳐 호스트 MySQL 8.4.9 응답 |
| C 보안 설정 | `hardened` | 루트 FS 쓰기 불가, CapEff 0, Docker 소켓 없음, `/home/agent`만 쓰기 가능 |
| C 전체 검사 | `hardened` + `agent-egress` + 일회용 MySQL(네트워크 별칭 `c-verify-db`) | `./gradlew check`(데몬 사용, Agent와 같은 방식) 성공 (테스트 1/1). 빌드 중 프록시 요청 0건, 다운로드 0건 |
| CLI 실행 | `hardened`, `review` | `claude --version`, `codex --version` 정상, 홈 디렉터리 쓰기 가능 |
| Runner 테스트 | `py -m unittest discover -s runner/tests` | 통과 |

### 검증 중 발견해 고친 것

- **`agent-egress`가 internal이 아니었다**: compose 밖에서 같은 이름으로 먼저 만들어진 네트워크를 compose가 재사용하고 있었다. 다시 만들고 `preflight`로 재발을 막았다.
- **squid 재시작 반복**: 위 로그 설정 문제. 고친 뒤 정상 기동.
- **`/home/agent` tmpfs가 root 소유(750)**: `hardened`·`review`에서 Agent가 홈(`~/.claude`, `~/.codex`)에 쓸 수 없었다. tmpfs에 agent uid와 같은 `uid=…,gid=…,mode=0700`을 주었다(현재 1000).

## 검증 결과 2: WSL2 이전 (2026-12-11, WSL CLI, `1.1.0`)

| 항목 | 결과 |
|---|---|
| Docker | WSL integration 활성화 후 WSL에서 `docker`(29.7.2) 사용 가능. `\\wsl.localhost\…` 경로 마운트는 integration 없이는 실패(`distro-services/ubuntu.sock` 없음) |
| 이미지 빌드 | WSL에서 `build_image.py` 성공(빌드 내 오프라인 검증 포함), agent uid 1000 |
| 작업 공간 | `~/agent-workspaces-verify`(ext4)에 A/B/C 생성·격리 검사 통과. 기준 커밋 `7de159d9…`가 A/B/C 모두 같고, Windows에서 만든 작업 공간과도 같다. 권한: 작업 공간 700, `gradlew` 755(100755), 나머지 644(100644) |
| preflight | `basic`·`hardened`·`review` 모두 통과(WSL에서 compose 재기동 후 `agent-egress` internal=true) |
| A/B (`basic`) | WSL 작업 공간에서 `./gradlew check` 성공(117초, 테스트 통과), 다운로드 0건, 생성 파일 소유자 uid 1000 |
| C (`hardened`) | WSL 작업 공간 + `agent-egress` + 일회용 MySQL에서 `./gradlew check` 성공(54초), 다운로드 0건, 빌드 중 프록시 요청 0건 |
| MySQL 접속 경로 | 없는 계정으로 로그인 시도: WSL Runner(`mysql.exe` interop), A/B 컨테이너(bridge), C 컨테이너(db-relay) 모두 `'…'@'localhost'`로 보인다 → 기존 `experiment_x@localhost` 계정 구성이 그대로 맞는다 |
| Claude Code | `hardened`에서 잘못된 `ANTHROPIC_API_KEY`로 `claude -p` → 프록시를 거쳐 `api.anthropic.com` 도달, `Invalid API key` 응답(전달·네트워크 경로 정상). 텔레메트리(`http-intake.logs.us5.datadoghq.com`)는 허용 목록 밖이라 차단됨 |
| Codex | `review`에서 `OPENAI_API_KEY`만 주면 `codex exec`가 인증 헤더를 보내지 않았다(401 Missing bearer). `CODEX_API_KEY`로 주면 키를 보내고 `invalid_api_key` 응답 → Runner가 Review 키를 `CODEX_API_KEY`로 넘기도록 고침 |
| Runner 테스트 | WSL(Python 3.10, 실제 Docker·MySQL 통합 테스트 포함) 65개 통과, Windows(Python 3.12) 65개 통과(POSIX 전용 1개 건너뜀) |

## 성능 비교: 작업 공간 위치 (O-8 근거)

`python3 sandbox/bench_mounts.py --runs 5 --warmup 1` (2026-12-11, 세션 `20261211T021502Z`, 이미지 `sha256:01e7db70…`).
세 환경 모두 같은 baseline, `basic` 프로파일(메모리 4g, CPU 2, uid 1000), 실행마다 새 Gradle 캐시 볼륨(이미지 캐시 복사),
같은 JVM 설정(이미지 기본값), 같은 일회용 MySQL 8.4(회차마다 DB 재생성)를 쓰고 **작업 공간 위치만** 다르다.
회차마다 환경 순서를 돌렸고, 첫 회차(예열)는 통계에서 뺐다. 15회 모두 성공. 원자료: `results/raw/mount_bench.jsonl`.

| 지표 (초) | Windows 경로 마운트 (`/mnt/c`, 9p) | WSL2 Linux 경로 마운트 (ext4) | 컨테이너 내부 복사본 |
|---|---|---|---|
| Spring Boot 기동 — 평균 / 중앙값 / 표준편차 | 123.90 / 113.28 / 34.93 | **8.46 / 7.45 / 2.09** | 9.02 / 8.67 / 2.19 |
| Gradle 빌드(compile·checkstyle·bootJar) | 55.77 / 56.21 / 13.67 | **32.69 / 36.31 / 7.69** | 29.04 / 29.42 / 5.05 |
| 테스트 실행(`gradlew test` 전체) | 176.76 / 163.71 / 35.75 | **28.17 / 27.48 / 6.01** | 31.05 / 30.25 / 9.79 |
| 테스트 스위트 시간(XML) | 147.62 / 135.03 / 35.99 | **10.03 / 9.11 / 2.17** | 10.54 / 10.39 / 2.62 |
| 범위(기동, 최소–최대) | 102.86–185.76 | 6.34–11.48 | 6.57–12.13 |

- WSL 경로는 Windows 경로보다 Spring 기동이 약 15배, 테스트 실행이 약 6배 빠르고, 표준편차도 6분의 1 이하로 줄었다.
- WSL 경로와 컨테이너 내부 복사본은 차이가 표준편차 안이다. 바인드 마운트를 유지하면서(작업 결과를 호스트에서
  바로 평가할 수 있음) 내부 복사본과 같은 성능을 얻으므로 WSL 경로 마운트를 채택한다.
- WSL·내부 복사본의 남은 변동(기동 표준편차 약 2초)은 호스트 부하 등 마운트와 무관한 요인이다. 시간 지표를 비교할 때는
  반복 측정의 중앙값을 쓴다.
- 측정 중 첫 회차(예열, 통계 제외)와 겹쳐 Runner 테스트가 한 번 실행되었다. 측정 회차(1–5)와는 겹치지 않았다.

## 검증 결과 3: 본 실험 준비 (2026-12-11, WSL, `1.2.0`)

| 항목 | 결과 |
|---|---|
| 실험군 DB | 관리자가 WSL에서 `python3 runner/db.py check` 실행: 전체 `ok: true` (A/B/C 실제 인증, 읽기·쓰기, 교차 접근 차단) |
| 텔레메트리 | 위 표. Claude는 `api.anthropic.com`만 접속, Codex는 설정 적용만 확인 |
| `smoke_agents.py` (가짜 자격 증명) | Claude `basic`·`hardened`: 401로 실패(정상), `apiKeySource: none`과 보고 모델이 기록됨. Codex `review`: 프록시를 거쳐 `api.openai.com` 도달 후 거부. 출력에 비밀값 0건 |
| 개발 컨테이너 환경 변수 (`--env-check A`, `C`) | 변수 이름에 관리자 정보 없음, 관리자·다른 실험군 비밀번호 값 없음. 전달 변수는 자기 DB 정보, `JWT_SECRET`, Claude 인증 하나, 이미지 기본값(C는 프록시 변수 추가)뿐 |
| Runner 테스트 | 측정 시스템 테스트(`test_measurement.py`, 15개) 추가. WSL(Python 3.10, Docker·MySQL 통합 테스트 포함) 80개 통과, Windows(Python 3.12) 80개 통과(POSIX 전용 1개 건너뜀) |
| Runner 테스트 (B/C·평가 연동 후) | WSL 123개 통과, Windows 122개 통과·1개 건너뜀(POSIX 전용). A/B/C 흐름은 가짜 Agent로만 확인 |

## B/C Review 컨테이너와 외부 평가 컨테이너 (2026-12-11)

**Review (`review` 프로파일)**: Runner가 단계 스냅샷을 작업 공간 밖 복사본으로 꺼내 `.review/schema.json`(결과 스키마)과 `.review/changes.diff`(단계 시작 대비 변경)를 넣고, 그 복사본을 읽기 전용으로 마운트한다. 루트 FS도 읽기 전용이고 `agent-egress`(프록시 경유)만 쓴다.

- Codex 자체 샌드박스(bubblewrap)는 컨테이너 안에서 user namespace를 만들 수 없어 실패한다(`No permissions to create a new namespace`, 실측). 이 상태로는 파일을 읽는 셸 명령도 실패하므로 `--dangerously-bypass-approvals-and-sandbox`로 끄고 **컨테이너를 경계로 쓴다**. 쓰기 가능한 곳은 tmpfs(`/tmp`, 홈)뿐이라 Codex가 코드를 바꿀 수 없다.
- B와 C는 같은 프로파일, 같은 Codex 명령을 쓴다(테스트로 확인).

**외부 평가 (`eval` 프로파일)**: 스냅샷 아카이브를 작업 공간 루트 아래 임시 디렉터리로 풀고, 평가 DB 접속 정보만 담은 env 파일로 앱을 빌드·기동한다(`bootJar` 후 `java -jar`). 포트는 `127.0.0.1::8080`으로 호스트 루프백에만 게시하고, 비공개 평가 프로젝트의 pytest가 호스트에서 HTTP로만 접근한다. 평가 코드는 컨테이너에 들어가지 않는다. 브리지 네트워크(평가 대상 앱만 실행, Agent 없음), 루트 FS 읽기 전용, capability 전부 제거.

## 남은 문제

- **실제 자격 증명으로 Agent 실행 미검증**: 가짜 키로 전달·네트워크 경로·기록만 확인했다. 관리자가 `smoke_agents.py`를 실제 키로 한 번 실행한다(구독의 `claude-opus-5-5`, Codex `gpt-6.2-astra`·`xhigh` 지원 확인 포함).
- **`eval` 프로파일로 실제 앱 기동 미검증**: 포트 게시와 호스트 접속 경로만 확인했다.
- **Codex ChatGPT 구독 인증 미지원**: 위 인증 방식 표 참고.
- **Codex 텔레메트리 효과 미확인**: 설정은 적용되지만 호스트 단위 프록시 로그로는 분석 전송 여부를 구분할 수 없다.
- **uid 1000 가정**: 다른 PC·사용자에서 실행하면 uid를 확인한다(위 사전 조건 2).
- WSL에서 빌드한 이미지와 Windows에서 빌드한 이미지는 중간 캐시가 다르다(빌드 컨텍스트 파일 권한 차이). 최종 내용은 같지만
  본 실험에 쓴 이미지 ID를 실행 기록으로 남긴다.
