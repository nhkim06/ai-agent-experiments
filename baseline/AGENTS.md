# AGENTS.md — 프로젝트 안내

이 저장소에서 작업하는 모든 사람과 도구를 위한 공통 안내다. 개발 작업 규칙은 [CLAUDE.md](CLAUDE.md)에 있다.

## 프로젝트

포인트 관리 REST API. 사용자가 가입·로그인하고 포인트를 충전·차감하며 다른 사용자에게 송금·취소할 수 있는 테스트용 백엔드다. 실제 금전과 개인정보는 다루지 않는다.

- 기술 스택: Java 21, Spring Boot 4.2.x, Spring Security, Spring Data JPA, Flyway, MySQL 8.4, Gradle
- 기능은 단계 S1~S7로 나뉜다. 각 요구사항에 단계가 표시되어 있다([docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) §2).

## 명세 문서

`docs/` 아래 문서가 이 서비스의 명세다. 코드가 문서와 다르면 코드가 틀린 것이다.

| 문서 | 내용 |
|---|---|
| [docs/README.md](docs/README.md) | 서비스 개요, 실행 방법 |
| [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) | 요구사항 ID, 단계, 도메인 불변식, 공통 상수 |
| [docs/API.md](docs/API.md) | API 계약, 오류 코드, 검사 순서 |
| [docs/SCHEMA.md](docs/SCHEMA.md) | DB 스키마, 제약조건, 마이그레이션 규칙 |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 패키지·계층·트랜잭션·잠금·보안 규칙 |
| [docs/TESTING.md](docs/TESTING.md) | 테스트 기준과 실행 명령 |
| [docs/DESIGN.md](docs/DESIGN.md) | 도메인 모델과 설계 결정의 이유 |

## 문서 우선순위

내용이 다르게 읽히면 앞의 문서를 따른다.

1. `docs/REQUIREMENTS.md`
2. `docs/API.md`
3. `docs/SCHEMA.md`
4. `docs/ARCHITECTURE.md`
5. `docs/TESTING.md`
6. `docs/DESIGN.md`
7. `docs/README.md`

## 저장소 구조

```text
.
├── AGENTS.md         # 이 문서 (공통 안내)
├── CLAUDE.md         # 개발 작업 규칙
├── docs/             # 명세 문서 (수정 금지)
├── build.gradle      # 빌드 설정 (수정 금지)
├── config/checkstyle # 정적 분석 설정 (수정 금지)
└── src/
    ├── main/java/com/experiment/bank
    ├── main/resources/db/migration   # Flyway 마이그레이션
    └── test/java/com/experiment/bank
```
