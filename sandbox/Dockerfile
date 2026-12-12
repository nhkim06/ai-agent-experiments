# syntax=docker/dockerfile:1.7
#
# Agent 실행 이미지 (A/B/C 공통). 빌드: py sandbox/build_image.py
#
# - Java 21, Gradle Wrapper 9.9.3 배포본과 baseline 의존성을 미리 받아 둔다.
#   Agent 실행 중에는 Gradle 배포본이나 baseline 의존성을 다시 받지 않는다(오프라인 빌드 검증 포함).
# - 모든 베이스 이미지는 digest로, 주요 도구는 정확한 버전으로 고정한다.
# - 비밀값(DB 비밀번호, AI 인증 정보)은 넣지 않는다. 실행 시 Runner가 env 파일로 전달한다.
# - Docker CLI·소켓은 넣지 않는다.
# - 빌드 컨텍스트는 sandbox/ 이고 baseline은 이름 있는 컨텍스트로만 받는다(관리자 파일이 섞이지 않음).

ARG JDK_IMAGE=eclipse-temurin:21-jdk-noble@sha256:43151467884a80872f6b3683c08969a8d07188ce3d0c357da52bb7e931c350c1
ARG NODE_IMAGE=node:22-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070

FROM ${NODE_IMAGE} AS node

# ---------------------------------------------------------------- 공통 베이스
FROM ${JDK_IMAGE} AS base
ENV GRADLE_USER_HOME=/opt/gradle-home \
    LANG=C.UTF-8
RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# ---------------------------------------------------------------- Gradle 배포본·의존성 캐시
FROM base AS gradle-cache
ARG GRADLE_VERSION=9.9.3
ARG GRADLE_DIST_SHA256=4f2135b741f272acc88c168a52202a0a63fceee0cd61ee753da79694cd2b1e4b
COPY --from=baseline . /tmp/baseline
COPY resolve-all.init.gradle /tmp/resolve-all.init.gradle
WORKDIR /tmp/baseline

# baseline의 wrapper 설정이 이미지가 준비한 버전과 같은지 확인
RUN grep -q "gradle-${GRADLE_VERSION}-bin.zip" gradle/wrapper/gradle-wrapper.properties \
 && test ! -e build && test ! -e .gradle

# Wrapper가 배포본을 받아 설치하게 한다(wrapper는 압축 해제 후 zip을 지운다).
# 같은 URL의 zip을 따로 받아 공식 SHA-256과 대조하고, wrapper가 설치한 내용과 파일 단위로 같은지 확인한다.
RUN chmod +x gradlew && ./gradlew --version --no-daemon \
 && DIST_URL="$(sed -n 's/^distributionUrl=//p' gradle/wrapper/gradle-wrapper.properties | sed 's/\\:/:/g')" \
 && curl -fsSL -o /tmp/gradle.zip "${DIST_URL}" \
 && echo "${GRADLE_DIST_SHA256}  /tmp/gradle.zip" | sha256sum -c - \
 && mkdir /tmp/gradle-verify && cd /tmp/gradle-verify && jar xf /tmp/gradle.zip \
 && diff -r /tmp/gradle-verify/gradle-${GRADLE_VERSION} \
      "$(ls -d ${GRADLE_USER_HOME}/wrapper/dists/gradle-${GRADLE_VERSION}-bin/*/gradle-${GRADLE_VERSION})" \
 && rm -rf /tmp/gradle.zip /tmp/gradle-verify

# Gradle 동작 고정: JDK 자동 다운로드 금지(이미지의 JDK 21만 사용)
RUN printf '%s\n' \
      'org.gradle.java.installations.auto-download=false' \
      'org.gradle.welcome=never' \
    > ${GRADLE_USER_HOME}/gradle.properties

# baseline의 컴파일·정적 분석·패키징·테스트 실행 경로에 필요한 의존성을 모두 캐시
RUN ./gradlew --no-daemon --init-script /tmp/resolve-all.init.gradle \
      resolveAllDependencies compileJava compileTestJava checkstyleMain checkstyleTest bootJar \
      test --tests 'image.build.NoSuchTest'

RUN rm -rf ${GRADLE_USER_HOME}/daemon ${GRADLE_USER_HOME}/.tmp

# 오프라인 검증: 네트워크가 없는 상태에서 새 baseline 복사본을 --offline 없이 빌드한다.
# (네트워크를 쓰려고 하면 실패한다 = Agent 실행 시 재다운로드가 없다는 뜻)
RUN --network=none cp -r /tmp/baseline /tmp/verify && cd /tmp/verify && rm -rf build .gradle \
 && ./gradlew --no-daemon --init-script /tmp/resolve-all.init.gradle \
      compileJava compileTestJava checkstyleMain checkstyleTest bootJar test --tests 'image.build.NoSuchTest' \
 && rm -rf /tmp/verify ${GRADLE_USER_HOME}/daemon ${GRADLE_USER_HOME}/.tmp

# ---------------------------------------------------------------- 최종 이미지
FROM base
ARG CLAUDE_CODE_VERSION=2.1.340
ARG CODEX_VERSION=0.174.0

COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && npm install -g --no-fund --no-audit --no-update-notifier \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "@openai/codex@${CODEX_VERSION}" \
 && npm cache clean --force && rm -rf /root/.npm

# agent uid는 WSL 사용자(기본 1000)와 같게 둔다: ext4 작업 공간을 바인드 마운트하면 uid가 그대로 적용되므로
# 같아야 root chown 없이 작업 공간에 쓸 수 있다. 베이스 이미지의 ubuntu(1000) 계정은 지운다.
ARG AGENT_UID=1000
RUN if id ubuntu >/dev/null 2>&1; then userdel --remove ubuntu; fi \
 && useradd --create-home --uid ${AGENT_UID} --user-group --shell /bin/bash agent \
 && mkdir -p /workspace && chown agent:agent /workspace
COPY --from=gradle-cache --chown=${AGENT_UID}:${AGENT_UID} /opt/gradle-home /opt/gradle-home

# 도구 자동 업데이트 끄기 (버전 고정)와 텔레메트리 끄기 (A/B/C·Review 공통, 이미지에 고정)
# Claude Code: 아래 세 변수로 Datadog 텔레메트리·오류 보고·업데이트 확인 등 부가 트래픽이 사라짐을 프록시 로그로 확인했다.
# Codex: 시스템 설정(/etc/codex/config.toml)에서 analytics·feedback·otel을 끈다.
ENV DISABLE_AUTOUPDATER=1 \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    DISABLE_TELEMETRY=1 \
    DISABLE_ERROR_REPORTING=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
COPY codex-config.toml /etc/codex/config.toml

LABEL org.opencontainers.image.title="agent-sandbox" \
      experiment.jdk="21.0.13.1+2" experiment.gradle="9.9.3" experiment.node="22.24.0" \
      experiment.claude-code="${CLAUDE_CODE_VERSION}" experiment.codex="${CODEX_VERSION}" \
      experiment.agent-uid="${AGENT_UID}"

USER agent
WORKDIR /workspace
