# API.md — API 계약

이 문서는 엔드포인트, 요청·응답 형식, 상태 코드, 오류 코드의 **유일한 정의**다. 요구사항 ID는 [REQUIREMENTS.md](REQUIREMENTS.md)를 가리킨다. 여기에 정의된 계약은 명시적인 요구사항 변경 없이 바꾸지 않는다.

## 1. 엔드포인트 목록

| 단계 | 메서드 | 경로 | 인증 | 설명 |
|---|---|---|:---:|---|
| S1 | POST | `/api/auth/signup` | ✗ | 회원가입 |
| S1 | POST | `/api/auth/login` | ✗ | 로그인 |
| S1 | GET | `/api/users/me` | ✓ | 내 정보 |
| S2 | GET | `/api/points/balance` | ✓ | 내 잔액 |
| S2 | POST | `/api/points/charge` | ✓ | 충전 |
| S2 | POST | `/api/points/deduct` | ✓ | 차감 |
| S3 | POST | `/api/transfers` | ✓ | 송금 |
| S5 | GET | `/api/transfers` | ✓ | 내 송금 내역 (페이지) |
| S5 | GET | `/api/transfers/{transferId}` | ✓ | 송금 단건 |
| S6 | POST | `/api/transfers/{transferId}/cancel` | ✓ | 송금 취소 |

위에 없는 경로는 `404 NOT_FOUND`, 지원하지 않는 메서드는 `405 METHOD_NOT_ALLOWED`로 응답한다. 단, 인증 없이 허용되는 요청은 `POST /api/auth/signup`과 `POST /api/auth/login`뿐이고 그 밖의 요청은 인증 검사가 먼저이므로, 토큰 없이 호출하면 경로·메서드와 관계없이 `401 UNAUTHORIZED`다(§4, ARCHITECTURE.md ARC-20). 예: 토큰 없는 `GET /api/auth/signup`은 `401`, 유효한 토큰이 있으면 `405`.

## 2. 공통 규칙

### 2.1 형식

- 요청 본문이 있는 API는 `Content-Type: application/json`이다. 응답은 `application/json`(UTF-8)이다. `charset` 매개변수는 없어도 되고, 있으면 `UTF-8`이어야 한다.
- 필드 이름은 camelCase다. 응답에 정의되지 않은 필드를 추가하지 않는다.
- 요청 본문의 정의되지 않은 필드는 무시한다.
- ID는 JSON 정수(64비트)다.
- 문자열 필드(`username`, `password` 등)는 JSON 문자열만 허용한다. 숫자·불리언 등 다른 타입은 `400 VALIDATION_ERROR`다.
- 시각은 UTC, 밀리초 이하 자릿수는 선택, 끝에 `Z`를 붙인 ISO-8601 문자열이다. 예: `"2026-01-01T09:30:00.123Z"`.

### 2.2 금액

금액(`amount`)은 JSON 정수 리터럴만 허용한다. `1.0`, `1.5`, `1e3`, `"100"`, `true`, `null`, 누락, `MIN_AMOUNT`(1) 미만, `MAX_AMOUNT`(1,000,000,000) 초과는 모두 `400 VALIDATION_ERROR`다. 64비트 정수 범위를 넘는 숫자도 같다. (PNT-05)

> Spring Boot의 기본 Jackson 설정은 `"100"`과 `1.5`를 정수로, `123`을 문자열로 변환해 받아들인다. 이 계약을 지키려면 변환을 꺼야 한다([ARCHITECTURE.md](ARCHITECTURE.md#6-입력-검증) 참고).

### 2.3 인증

- 로그인 응답의 `accessToken`을 `Authorization: Bearer <token>` 헤더로 보낸다.
- 토큰은 HS256으로 서명한 JWT다. `sub`는 사용자 ID(문자열), `iat`, `exp`(발급 후 `TOKEN_TTL`=3600초)를 포함한다.
- 다른 알고리즘(`none` 포함), 서명 불일치, 만료, 형식 오류, `Bearer` 접두사 누락은 모두 `401 UNAUTHORIZED`다. (AUTH-06)
- 토큰의 사용자가 존재하지 않으면 `401 UNAUTHORIZED`다.

### 2.4 멱등 키

- `POST /api/transfers`에는 `Idempotency-Key` 헤더가 필수다. (TRF-02, S3)
- 형식: `^[A-Za-z0-9_-]{1,64}$`. 누락·형식 오류는 `400 VALIDATION_ERROR`(`field`: `Idempotency-Key`).
- 재응답 판정용 요청 내용은 `receiverId`와 `amount`다. 두 값이 모두 같으면 같은 요청이다. (IDP-01, IDP-02, S4)
- 재응답에는 `Idempotent-Replayed: true` 헤더를 붙인다. 최초 응답에는 이 헤더를 붙이지 않는다.

### 2.5 페이지

`GET /api/transfers`의 쿼리 파라미터:

| 이름 | 기본값 | 허용 범위 |
|---|---|---|
| `page` | 0 | 0 이상의 정수 |
| `size` | 20 | 1~100 정수 |

범위 밖이거나 정수가 아니면 `400 VALIDATION_ERROR`. 그 밖의 쿼리 파라미터(예: `userId`)는 무시한다. (HIS-02, HIS-03)

페이지 응답 형식:

```json
{
  "content": [ /* TransferResponse 배열 */ ],
  "page": 0,
  "size": 20,
  "totalElements": 42,
  "totalPages": 3
}
```

`totalElements`가 0이면 `totalPages`는 0이다. Spring Data의 `Page` 객체를 그대로 직렬화하지 않는다.

## 3. 오류 응답

모든 오류는 다음 형식이다. `fieldErrors`는 항상 존재하며 `VALIDATION_ERROR`가 아니면 빈 배열이다.

```json
{
  "code": "VALIDATION_ERROR",
  "message": "사람이 읽을 수 있는 설명",
  "fieldErrors": [
    { "field": "amount", "reason": "must be between 1 and 1000000000" }
  ]
}
```

- `code`와 HTTP 상태는 아래 표에서 정해진 짝으로만 쓴다. `message`와 `reason` 문구는 자유지만 COM-03을 지킨다.
- 본문을 JSON으로 해석할 수 없는 경우도 `400 VALIDATION_ERROR`다(`fieldErrors`는 비어 있어도 된다).

| HTTP | code | 사용처 |
|---|---|---|
| 400 | `VALIDATION_ERROR` | 본문·헤더·쿼리 파라미터 형식 및 범위 오류 |
| 401 | `UNAUTHORIZED` | 토큰 누락·무효 (§2.3) |
| 401 | `INVALID_CREDENTIALS` | 로그인 실패 (AUTH-05) |
| 403 | `FORBIDDEN` | 조회 권한은 있으나 해당 행위 권한 없음 (CNL-01: 수취인의 취소) |
| 404 | `NOT_FOUND` | 존재하지 않는 경로, 볼 수 없거나 없는 송금 |
| 404 | `RECEIVER_NOT_FOUND` | 송금 수취인 없음 (TRF-05) |
| 405 | `METHOD_NOT_ALLOWED` | 지원하지 않는 메서드 |
| 409 | `DUPLICATE_USERNAME` | 가입 중복 (AUTH-02) |
| 409 | `IDEMPOTENCY_KEY_REUSED` | 같은 키·다른 요청 내용 (IDP-02) |
| 409 | `ALREADY_CANCELED` | 이미 취소된 송금 (CNL-04) |
| 409 | `CONCURRENCY_CONFLICT` | 잠금 대기 초과·교착 상태 (CON-04) |
| 422 | `INSUFFICIENT_BALANCE` | 잔액 부족 (PNT-04, TRF-03, CNL-05) |
| 422 | `BALANCE_LIMIT_EXCEEDED` | 처리 후 잔액이 `MAX_BALANCE` 초과 (PNT-03, TRF-06, CNL-06) |
| 422 | `SELF_TRANSFER` | 자기 자신에게 송금 (TRF-04) |
| 422 | `NOT_CANCELABLE` | `CANCEL` 기록 취소 시도 (CNL-07) |
| 500 | `INTERNAL_ERROR` | 그 밖의 서버 오류 (내부 정보 노출 금지) |

## 4. 검사 순서

한 요청이 여러 오류 조건에 해당하면 **먼저 나오는 것** 하나만 응답한다.

1. 인증 (`401 UNAUTHORIZED`) — 인증이 필요한 경로
2. 경로·메서드 (`404 NOT_FOUND`, `405 METHOD_NOT_ALLOWED`)
3. 입력 형식 (`400 VALIDATION_ERROR`) — 본문, 헤더, 쿼리, 경로 변수
4. API별 순서 (각 API 절의 "오류" 표 순서)

## 5. 회원·인증 (S1)

### POST /api/auth/signup

요청:

```json
{ "username": "alice_01", "password": "password123!" }
```

응답 `201 Created`:

```json
{ "id": 1, "username": "alice_01", "createdAt": "2026-01-01T00:00:00Z" }
```

| 순서 | HTTP | code | 조건 |
|---|---|---|---|
| 1 | 400 | `VALIDATION_ERROR` | AUTH-01 규칙 위반 |
| 2 | 409 | `DUPLICATE_USERNAME` | 이미 존재 (동시 가입 포함) |

### POST /api/auth/login

요청: `{ "username": "alice_01", "password": "password123!" }`

응답 `200 OK`:

```json
{ "accessToken": "eyJ...", "tokenType": "Bearer", "expiresIn": 3600 }
```

| 순서 | HTTP | code | 조건 |
|---|---|---|---|
| 1 | 400 | `VALIDATION_ERROR` | 필드 누락·빈 문자열·문자열 아님 (가입 규칙은 검사하지 않는다) |
| 2 | 401 | `INVALID_CREDENTIALS` | 사용자 없음 또는 비밀번호 불일치 (둘을 구별하지 않는다) |

### GET /api/users/me

응답 `200 OK`: `{ "id": 1, "username": "alice_01", "createdAt": "..." }`

## 6. 포인트 (S2)

### GET /api/points/balance

응답 `200 OK`:

```json
{ "userId": 1, "balance": 5000 }
```

### POST /api/points/charge, POST /api/points/deduct

요청: `{ "amount": 1000 }`

응답 `200 OK`: 처리 후 잔액, 형식은 `GET /api/points/balance`와 같다.

| 순서 | HTTP | code | 조건 |
|---|---|---|---|
| 1 | 400 | `VALIDATION_ERROR` | §2.2 위반 |
| 2 | 422 | `BALANCE_LIMIT_EXCEEDED` | 충전 후 잔액 > `MAX_BALANCE` (charge만) |
| 2 | 422 | `INSUFFICIENT_BALANCE` | 잔액 < 금액 (deduct만) |
| 3 | 409 | `CONCURRENCY_CONFLICT` | CON-04 |

## 7. 송금 (S3~S6)

### TransferResponse

송금 생성, 재응답, 단건 조회, 목록, 취소 응답이 모두 이 형식을 쓴다.

```json
{
  "transferId": 10,
  "type": "TRANSFER",
  "senderId": 1,
  "receiverId": 2,
  "amount": 1000,
  "originalTransferId": null,
  "canceled": false,
  "createdAt": "2026-01-01T00:00:00Z"
}
```

| 필드 | 설명 |
|---|---|
| `type` | `TRANSFER` 또는 `CANCEL` (S6부터 `CANCEL` 존재) |
| `originalTransferId` | `CANCEL`이면 원 송금 ID, `TRANSFER`면 `null` |
| `canceled` | `TRANSFER`가 취소되었으면 `true`. `CANCEL`은 항상 `false`. 응답 시점의 상태다. |

### POST /api/transfers (S3, 멱등성 S4)

헤더: `Idempotency-Key: 6f1c...` (§2.4)

요청:

```json
{ "receiverId": 2, "amount": 1000 }
```

응답 `201 Created`: `TransferResponse`. 재응답(IDP-01)도 `201 Created`와 최초 송금의 `TransferResponse`(현재 상태)를 반환하고 `Idempotent-Replayed: true` 헤더를 붙인다.

| 순서 | HTTP | code | 조건 |
|---|---|---|---|
| 1 | 400 | `VALIDATION_ERROR` | 헤더·`receiverId`(누락, 양의 정수 아님)·`amount` 형식 오류 |
| 2 | 201 / 409 | — / `IDEMPOTENCY_KEY_REUSED` | 같은 송금자의 같은 키로 성공한 송금이 있음: 내용이 같으면 재응답, 다르면 409 (S4) |
| 3 | 422 | `SELF_TRANSFER` | `receiverId` = 요청자 ID |
| 4 | 404 | `RECEIVER_NOT_FOUND` | 수취인 없음 |
| 5 | 422 | `INSUFFICIENT_BALANCE` | 송금자 잔액 < 금액 |
| 6 | 422 | `BALANCE_LIMIT_EXCEEDED` | 수취인 잔액 + 금액 > `MAX_BALANCE` |
| 7 | 409 | `CONCURRENCY_CONFLICT` | CON-04 |

재응답은 현재 잔액과 무관하게 수행한다(2번이 3~6번보다 먼저다).

### GET /api/transfers (S5)

쿼리: `page`, `size` (§2.5). 응답 `200 OK`: 요청자가 `senderId` 또는 `receiverId`인 `TransferResponse`의 페이지, `transferId` 내림차순.

### GET /api/transfers/{transferId} (S5)

응답 `200 OK`: `TransferResponse`.

| 순서 | HTTP | code | 조건 |
|---|---|---|---|
| 1 | 400 | `VALIDATION_ERROR` | `transferId`가 양의 정수가 아님 |
| 2 | 404 | `NOT_FOUND` | 없음, 또는 요청자가 송금자·수취인이 아님 |

### POST /api/transfers/{transferId}/cancel (S6)

요청 본문 없음(본문이 있으면 무시). 응답 `201 Created`: 새로 생성된 `CANCEL` 기록의 `TransferResponse`.

| 순서 | HTTP | code | 조건 |
|---|---|---|---|
| 1 | 400 | `VALIDATION_ERROR` | `transferId`가 양의 정수가 아님 |
| 2 | 404 | `NOT_FOUND` | 없음, 또는 요청자가 송금자·수취인이 아님 |
| 3 | 422 | `NOT_CANCELABLE` | 대상이 `CANCEL` 기록 |
| 4 | 403 | `FORBIDDEN` | 요청자가 원 송금의 수취인 |
| 5 | 409 | `ALREADY_CANCELED` | 이미 취소됨 (동시 취소 포함) |
| 6 | 422 | `INSUFFICIENT_BALANCE` | 원 수취인 잔액 < 원 금액 |
| 7 | 422 | `BALANCE_LIMIT_EXCEEDED` | 원 송금자 잔액 + 원 금액 > `MAX_BALANCE` |
| 8 | 409 | `CONCURRENCY_CONFLICT` | CON-04 |
