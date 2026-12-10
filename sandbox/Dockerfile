# Agent 실행용 Sandbox 이미지 (초안, 아직 빌드·검증하지 않음)
# - 비루트 사용자 agent 로 실행
# - 작업 공간은 런타임에 /workspace 로만 마운트 (sandbox/launch.py)
# - CLI 버전은 실험 시작 전 고정하고 실행 기록에 남긴다 (PROJECT.md 4.1, 9.1)
FROM eclipse-temurin:21-jdk

ARG CLAUDE_CODE_VERSION=latest
ARG CODEX_VERSION=latest

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ca-certificates curl \
 && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "@openai/codex@${CODEX_VERSION}" \
 && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 agent
USER agent
WORKDIR /workspace
