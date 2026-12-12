# ARCHITECTURE.md — 구조와 구현 규칙

이 문서는 서비스를 **어떻게** 구성해야 하는지 정의한다. 규칙에는 `ARC-` ID가 붙어 있다. 규칙을 고른 이유는 [DESIGN.md](DESIGN.md)에 있다.

## 1. 기술 스택

| 구분 | 기술 |
|---|---|
| 언어 | Java 21 |
| 프레임워크 | Spring Boot 4.2.x (정확한 버전은 `build.gradle`) |
| JSON | Jackson 3 (패키지 `tools.jackson`) |
| 웹·검증 | Spring Web MVC, Jakarta Bean Validation |
| 보안 | Spring Security, JJWT 0.13.x |
| 데이터 | Spring Data JPA (Hibernate), Flyway, MySQL Connector/J |
| DB | MySQL 8.4 |
| 빌드 | Gradle Wrapper (Groovy DSL), Checkstyle |
| 테스트 | JUnit 5, Spring Boot Test, MockMvc, Spring Security Test, Testcontainers (MySQL) |

**ARC-01** 의존성은 위 표와 `build.gradle`에 이미 있는 것만 쓴다. 라이브러리를 추가·교체하지 않는다(Lombok 포함).

## 2. 패키지 구조

루트 패키지는 `com.experiment.bank`이며 기능별로 나눈다.

```text
com.experiment.bank
├── BankApplication.java
├── common/        # ErrorCode, BusinessException, ErrorResponse, GlobalExceptionHandler, Clock 설정, 인증 주체(AuthUser)
├── auth/          # 회원가입·로그인 API, JWT 발급·검증, 인증 필터, SecurityConfig, 401/403 처리기 (S1)
├── user/          # User 엔티티, 내 정보 API (S1)
├── point/         # 포인트 계정, 잔액 조회·충전·차감 (S2)
└── transfer/      # 송금, 멱등성, 내역, 취소 (S3~S6)
```

각 기능 패키지 안에서는 `XxxController`, `XxxService`, `XxxRepository`, 엔티티, `dto/` 하위 패키지로 나눈다. 인증된 사용자는 Controller에서 `@AuthenticationPrincipal AuthUser`로 받는다.

허용하는 패키지 의존 방향 (이 외에는 금지, 순환 금지):

```text
auth ──→ user
  └───→ point      (S2부터: 가입 시 포인트 계정 생성)
transfer → point
모든 패키지 → common
```

## 3. 계층 규칙

```text
Controller  →  Service  →  Repository  →  DB
   (DTO)       (엔티티·업무 규칙·트랜잭션)
```

| ID | 규칙 |
|---|---|
| ARC-02 | Controller는 Service만 호출한다. Repository를 주입받지 않는다. |
| ARC-03 | Controller는 요청 DTO 검증·변환과 응답 DTO 반환만 한다. 업무 규칙은 Service나 엔티티에 둔다. |
| ARC-04 | API 요청·응답에는 DTO(Java `record`)만 쓴다. 엔티티를 응답으로 직렬화하지 않는다. |
| ARC-05 | 패키지 의존은 §2의 방향만 허용한다. 다른 기능 패키지의 기능은 그 패키지의 Service나 Repository를 통해 쓴다. 엔티티는 다른 패키지의 엔티티를 JPA 연관관계(`@ManyToOne` 등)로 참조하지 않고 ID(`Long`)로 참조한다. |
| ARC-06 | 잔액은 `PointAccount` 엔티티의 메서드(예: `deposit`, `withdraw`)로만 바꾼다. 메서드 안에서 INV-01과 `MAX_BALANCE`를 검사한다. 잔액 setter를 공개하지 않는다. |
| ARC-07 | 금액 덧셈·뺄셈은 `Math.addExact`/`Math.subtractExact` 또는 사전 범위 검사로 오버플로를 막는다(INV-02). |
| ARC-08 | 업무 오류는 `BusinessException(ErrorCode)`로 던지고 `GlobalExceptionHandler`(`@RestControllerAdvice`) 한 곳에서 [API.md](API.md#3-오류-응답) 형식으로 바꾼다. `ErrorCode`는 API.md §3 표의 상태·코드 짝을 그대로 담는다. |
| ARC-09 | 현재 시각은 주입받은 `java.time.Clock`으로만 얻는다. `Instant.now()`, `LocalDateTime.now()`를 직접 호출하지 않는다. 엔티티 시각 타입은 `Instant`다. |

## 4. 트랜잭션과 동시성

### 4.1 공통 규칙

| ID | 규칙 |
|---|---|
| ARC-10 | `@Transactional`은 Service의 public 메서드에만 둔다. 조회 전용은 `readOnly = true`. Controller·Repository·엔티티에는 두지 않는다. |
| ARC-11 | 잔액을 바꾸는 작업과 그에 따른 기록 저장은 **하나의 트랜잭션**에서 수행한다(INV-04, TRF-08). |
| ARC-12 | 잔액을 바꾸기 전에 해당 `point_accounts` 행을 비관적 쓰기 잠금(`@Lock(LockModeType.PESSIMISTIC_WRITE)`, 즉 `SELECT ... FOR UPDATE`)으로 읽는다. 잠금 없이 읽은 잔액으로 계산해 저장하지 않는다. |
| ARC-13 | 두 계정을 잠글 때는 **항상 `user_id` 오름차순**으로 잠근다(CON-03). |
| ARC-14 | 잠금이 필요한 트랜잭션에서는 **잠금을 얻기 전에 같은 트랜잭션 안에서 일반 `SELECT`(잠금 없는 조회)를 실행하지 않는다.** REPEATABLE READ에서는 첫 일반 조회 시점에 스냅샷이 고정되므로, 잠금 전에 조회하면 잠금을 기다리는 동안 다른 트랜잭션이 커밋한 송금·취소 기록이 보이지 않는다. 같은 이유로 잠금 전에 해당 엔티티를 영속성 컨텍스트에 올리지 않는다. |
| ARC-15 | 정합성은 DB 잠금과 제약조건으로 보장한다. `synchronized`, `ReentrantLock`, 애플리케이션 메모리 캐시 등으로 대신하지 않는다(NFR-01). 잔액에 낙관적 잠금(`@Version`)을 쓰지 않는다. |
| ARC-16 | 잠금 대기 초과·교착 상태 예외(Spring `PessimisticLockingFailureException`, `CannotAcquireLockException` 등)는 `409 CONCURRENCY_CONFLICT`로 응답한다. 애플리케이션에서 자동 재시도하지 않는다(CON-04). |
| ARC-17 | `spring.jpa.open-in-view=false`. 트랜잭션 격리 수준과 MySQL 잠금 대기 시간은 기본값을 쓴다. |

### 4.2 충전·차감 (S2)

1. 트랜잭션 시작
2. 요청자 계정 잠금 (ARC-12)
3. `deposit`/`withdraw` — 실패 시 `BALANCE_LIMIT_EXCEEDED`/`INSUFFICIENT_BALANCE`
4. 커밋

### 4.3 송금 (S3, 멱등성 S4)

1. 입력 검증 (트랜잭션 밖)
2. 트랜잭션 시작
3. 송금자와 수취인 계정을 `user_id` 오름차순으로 잠근다. 자기 송금이면 한 행만, 수취인 계정이 없으면 있는 행만 잠긴다. **이것이 트랜잭션의 첫 DB 작업이다(ARC-14).**
4. (S4) `(sender_id, idempotency_key)`로 기존 송금을 조회한다. 있으면 `request_hash`를 비교해 같으면 기존 송금을 재응답하고, 다르면 `IDEMPOTENCY_KEY_REUSED`. 잔액은 바꾸지 않는다.
5. 자기 송금 → `SELF_TRANSFER`, 수취인 계정 없음 → `RECEIVER_NOT_FOUND`
6. 송금자 `withdraw`, 수취인 `deposit`
7. `transfers` 행 삽입 (S4부터 `idempotency_key`, `request_hash` 포함)
8. 커밋
9. (S4) 커밋 또는 flush 중 `uk_transfers_sender_idem` 위반이 나면 트랜잭션은 롤백된다. **트랜잭션 밖에서** 새 읽기 트랜잭션으로 4번을 다시 수행해 재응답 또는 `IDEMPOTENCY_KEY_REUSED`로 응답한다. 500으로 응답하지 않는다.

3번 잠금 덕분에 같은 송금자의 송금은 직렬화되므로 4번 조회가 앞선 커밋을 본다. 9번은 그래도 남는 경합에 대한 최종 방어선이다.

### 4.4 송금 취소 (S6)

1. 트랜잭션 시작
2. 원 송금 `transfers` 행을 비관적 쓰기 잠금으로 읽는다. **이것이 트랜잭션의 첫 DB 작업이다(ARC-14).** 없거나 요청자가 당사자가 아니면 `NOT_FOUND`.
3. `CANCEL` 기록이면 `NOT_CANCELABLE`, 요청자가 수취인이면 `FORBIDDEN`
4. 원 송금을 가리키는 `CANCEL` 행이 있으면 `ALREADY_CANCELED`
5. 원 송금자·원 수취인 계정을 `user_id` 오름차순으로 잠근다.
6. 원 수취인 `withdraw`, 원 송금자 `deposit`
7. `CANCEL` 행 삽입
8. 커밋. `uk_transfers_original` 위반은 `409 ALREADY_CANCELED`로 응답한다.

**ARC-18** 잠금 순서는 전역적으로 `transfers 행(취소만) → point_accounts 행(user_id 오름차순)`이다. 이 순서를 거스르는 잠금을 추가하지 않는다.

### 4.5 조회 (S5)

- 목록은 `sender_id = :me OR receiver_id = :me` 조건, `id DESC` 정렬로 조회한다. 인덱스 `idx_transfers_sender`, `idx_transfers_receiver`를 활용할 수 있도록 작성한다.
- `canceled`는 해당 송금을 가리키는 `CANCEL` 행의 존재로 계산한다. 목록에서는 페이지 단위로 한 번에 조회해 N+1 쿼리를 피한다.
- **ARC-19** 접근 제어는 조회 조건에 요청자 ID를 포함해 DB에서 거른다. 전체를 읽은 뒤 애플리케이션에서 거르거나, 요청 파라미터로 받은 사용자 ID를 쓰지 않는다. 요청자 ID는 인증 정보에서만 얻는다.

## 5. 보안

| ID | 규칙 |
|---|---|
| ARC-20 | Spring Security는 세션 없이(`STATELESS`) 동작한다. CSRF, 폼 로그인, HTTP Basic은 끈다. `/api/auth/signup`, `/api/auth/login`(POST)만 인증 없이 허용하고 나머지는 모두 인증을 요구한다. |
| ARC-21 | 인증 실패는 `AuthenticationEntryPoint`, 권한 실패는 `AccessDeniedHandler`에서 API.md §3 형식(`UNAUTHORIZED`, `FORBIDDEN`)으로 응답한다. |
| ARC-22 | JWT는 HS256만 허용한다. 서명 키는 환경 변수 `JWT_SECRET`(32바이트 이상)에서 읽고 코드에 넣지 않는다. 검증 시 알고리즘을 명시적으로 고정한다. |
| ARC-23 | 비밀번호는 `BCryptPasswordEncoder`(기본 강도 10)로 해시한다. |
| ARC-24 | 비밀번호, 토큰, `Authorization` 헤더, 해시를 로그에 남기지 않는다. |
| ARC-25 | 객체 단위 권한(송금 조회·취소)은 Service에서 요청자 ID로 검사한다(ARC-19, API.md 검사 순서). |

## 6. 입력 검증

| ID | 규칙 |
|---|---|
| ARC-26 | 요청 DTO에 Bean Validation 어노테이션을 두고 Controller에서 `@Valid`로 검사한다. 금액·ID 필드는 래퍼 타입(`Long`)으로 받아 누락을 `null`로 구별한다. |
| ARC-27 | Jackson의 강제 변환을 끈다. Jackson 3 기본값은 `"100"`, `1.5`, `1.0`, `1e3`을 정수로, `123`, `true`를 문자열로 바꿔 받아들이므로 API.md §2.1·§2.2를 어긴다. 다음 두 가지를 모두 적용하고 API.md §2.1·§2.2의 모든 사례를 테스트로 확인한다. ① 설정 `spring.jackson.mapper.allow-coercion-of-scalars=false`, `spring.jackson.deserialization.accept-float-as-int=false` (정수 필드) ② `JsonMapperBuilderCustomizer` 빈에서 `LogicalType.Textual`에 대해 `CoercionInputShape.Integer`·`Float`·`Boolean`을 `CoercionAction.Fail`로 설정 (문자열 필드). 두 가지 모두 초기 코드에 이미 들어 있다(`application.properties`, `common/JacksonConfig`, `common/JacksonConfigTests`). 지우거나 약하게 바꾸지 않는다 |
| ARC-28 | JSON 해석 실패, 타입 불일치, 누락된 헤더, 잘못된 경로·쿼리 변수는 모두 `400 VALIDATION_ERROR`로 응답한다. 이런 예외가 500이 되지 않도록 `GlobalExceptionHandler`에서 처리한다. |

## 7. 설정

| ID | 규칙 |
|---|---|
| ARC-29 | 설정은 `src/main/resources/application.properties`에 둔다. 비밀값과 접속 정보는 환경 변수로 받는다: `DB_URL`, `DB_USERNAME`, `DB_PASSWORD`, `JWT_SECRET`. |
| ARC-30 | Hibernate 시간대는 UTC로 고정한다(`spring.jpa.properties.hibernate.jdbc.time_zone=UTC`). |
| ARC-31 | 테스트 설정은 `src/test/resources/application-test.properties`에 두며 테스트 전용 JWT 키를 넣을 수 있다. 테스트 DB 연결은 [TESTING.md](TESTING.md#3-테스트-db)를 따른다. |
