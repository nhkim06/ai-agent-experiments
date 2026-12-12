# 포인트 관리 REST API

사용자가 포인트를 충전·차감하고 다른 사용자에게 송금·취소할 수 있는 테스트용 백엔드 서비스다. 실제 금전과 개인정보는 다루지 않는다.

## 기능

| 단계 | 기능 |
|---|---|
| S1 | 회원가입, 로그인(JWT), 내 정보 |
| S2 | 잔액 조회, 충전, 차감 |
| S3 | 사용자 간 송금, 송금 기록 |
| S4 | 동시 요청 정합성, 송금 멱등성 |
| S5 | 내 송금 내역(페이지), 송금 단건 조회 |
| S6 | 송금 취소 |
| S7 | 서비스 계층 리팩토링 |

## 기술 스택

Java 21 · Spring Boot 4.2.x · Spring Security · Spring Data JPA · Flyway · MySQL 8.4 · Gradle · JUnit 5 · Testcontainers. 자세한 내용은 [ARCHITECTURE.md](ARCHITECTURE.md#1-기술-스택).

## 실행

필요한 것: JDK 21, MySQL 8.4.

접속 정보와 비밀값은 환경 변수로만 주입한다. `application.properties`에 기본값이 없으므로 `DB_URL`이 없으면 애플리케이션이 시작되지 않는다.

| 환경 변수 | 용도 | 예시 |
|---|---|---|
| `DB_URL` | 애플리케이션 DB | `jdbc:mysql://localhost:3306/<DB 이름>` |
| `DB_USERNAME`, `DB_PASSWORD` | 애플리케이션 DB 계정 | |
| `JWT_SECRET` | JWT 서명 키 (32바이트 이상) | |
| `TEST_DB_URL`, `TEST_DB_USERNAME`, `TEST_DB_PASSWORD` | 테스트 DB (없으면 Testcontainers) | [TESTING.md](TESTING.md#3-테스트-db) |

```bash
./gradlew bootRun     # 실행 (Flyway가 스키마를 만든다)
./gradlew check       # 테스트 + 정적 분석
```

## 문서

| 문서 | 내용 |
|---|---|
| [../AGENTS.md](../AGENTS.md) | 프로젝트 공통 안내, 문서 우선순위 |
| [../CLAUDE.md](../CLAUDE.md) | 개발 작업 규칙 (작업 전 필독) |
| [REQUIREMENTS.md](REQUIREMENTS.md) | 요구사항, 도메인 불변식, 단계, 공통 상수 |
| [API.md](API.md) | API 계약, 오류 코드, 검사 순서 |
| [SCHEMA.md](SCHEMA.md) | DB 스키마, 제약조건, 마이그레이션 규칙 |
| [ARCHITECTURE.md](ARCHITECTURE.md) | 패키지·계층·트랜잭션·잠금·보안 규칙 |
| [TESTING.md](TESTING.md) | 테스트 기준, 동시성 테스트 방법, 실행 명령 |
| [DESIGN.md](DESIGN.md) | 도메인 모델과 설계 결정의 이유 |

## 문서 우선순위

각 주제는 한 문서에서만 정의하고 다른 문서는 그것을 참조한다. 그래도 내용이 다르게 읽히면 [../AGENTS.md](../AGENTS.md#문서-우선순위)의 우선순위를 따른다. 개발 작업 규칙은 [../CLAUDE.md](../CLAUDE.md)에 있다.
