# SCHEMA.md — 데이터베이스 스키마

이 문서는 테이블·컬럼·제약조건·인덱스의 **유일한 정의**다. 테이블과 컬럼 이름은 API처럼 계약이다. 이름을 바꾸거나 정의되지 않은 테이블에 업무 데이터를 저장하지 않는다.

## 1. 공통

| 항목 | 값 |
|---|---|
| DBMS | MySQL 8.4 (InnoDB) |
| 문자셋 | `utf8mb4`, 정렬 `utf8mb4_0900_ai_ci` |
| 트랜잭션 격리 수준 | MySQL 기본값 `REPEATABLE READ` (변경하지 않는다) |
| 스키마 관리 | Flyway (`src/main/resources/db/migration`) |
| JPA DDL | `spring.jpa.hibernate.ddl-auto=validate` (Hibernate가 스키마를 만들거나 바꾸지 않는다) |
| 시각 | `DATETIME(6)`, UTC로 저장 |
| 금액·잔액 | `BIGINT` |

### 마이그레이션 규칙

- 각 단계에 필요한 테이블·컬럼·제약조건만 **새 마이그레이션 파일**로 추가한다. 파일 이름은 `V<번호>__<설명>.sql`이며 번호는 1부터 1씩 증가한다.
- 이미 만든 마이그레이션 파일은 수정·삭제하지 않는다. 고쳐야 하면 새 파일로 변경한다.
- 아래 정의는 S6까지 적용된 **최종 상태**다. 각 컬럼·제약에 붙은 단계보다 먼저 만들지 않는다.
- 제약조건과 인덱스 이름은 아래 표와 같게 만든다. PK 이름은 MySQL이 `PRIMARY`로 고정한다.

## 2. 테이블

### 2.1 `users` (S1)

| 컬럼 | 타입 | NULL | 설명 |
|---|---|:---:|---|
| `id` | `BIGINT AUTO_INCREMENT` | ✗ | PK |
| `username` | `VARCHAR(20)` | ✗ | 로그인 ID |
| `password_hash` | `VARCHAR(100)` | ✗ | BCrypt 해시 |
| `created_at` | `DATETIME(6)` | ✗ | 가입 시각 |

| 이름 | 종류 | 정의 |
|---|---|---|
| `PRIMARY` | PK | (`id`) |
| `uk_users_username` | UNIQUE | (`username`) |

### 2.2 `point_accounts` (S2)

| 컬럼 | 타입 | NULL | 설명 |
|---|---|:---:|---|
| `user_id` | `BIGINT` | ✗ | PK, `users.id` 참조 (사용자당 1개) |
| `balance` | `BIGINT` | ✗ | 현재 잔액, 기본값 0 |
| `updated_at` | `DATETIME(6)` | ✗ | 마지막 잔액 변경 시각 |

| 이름 | 종류 | 정의 |
|---|---|---|
| `PRIMARY` | PK | (`user_id`) |
| `fk_point_accounts_user` | FK | `user_id` → `users.id` |
| `ck_point_accounts_balance` | CHECK | `balance BETWEEN 0 AND 1000000000000` (INV-01) |

S2 마이그레이션은 기존 `users` 모두에 잔액 0인 행을 만든다(PNT-01). S2 이후 가입은 `users` 행과 같은 트랜잭션에서 `point_accounts` 행을 만든다.

### 2.3 `transfers` (S3, 컬럼 일부 S4·S6)

송금(`TRANSFER`)과 송금 취소(`CANCEL`) 기록. 행은 삽입만 하고 수정·삭제하지 않는다(INV-05).

| 컬럼 | 타입 | NULL | 단계 | 설명 |
|---|---|:---:|:---:|---|
| `id` | `BIGINT AUTO_INCREMENT` | ✗ | S3 | PK, API의 `transferId` |
| `type` | `VARCHAR(10)` | ✗ | S3 | `TRANSFER` 또는 `CANCEL` |
| `sender_id` | `BIGINT` | ✗ | S3 | 출금 사용자 |
| `receiver_id` | `BIGINT` | ✗ | S3 | 입금 사용자 |
| `amount` | `BIGINT` | ✗ | S3 | 금액 |
| `created_at` | `DATETIME(6)` | ✗ | S3 | 생성 시각 |
| `idempotency_key` | `VARCHAR(64)` | ✓ | S4 | `TRANSFER`의 멱등 키, `CANCEL`은 NULL |
| `request_hash` | `CHAR(64)` | ✓ | S4 | 멱등 비교용 요청 내용 해시 (§3), `CANCEL`은 NULL |
| `original_transfer_id` | `BIGINT` | ✓ | S6 | `CANCEL`이면 원 송금 ID, `TRANSFER`면 NULL |

| 이름 | 종류 | 단계 | 정의 |
|---|---|:---:|---|
| `PRIMARY` | PK | S3 | (`id`) |
| `fk_transfers_sender` | FK | S3 | `sender_id` → `users.id` |
| `fk_transfers_receiver` | FK | S3 | `receiver_id` → `users.id` |
| `ck_transfers_type` | CHECK | S3 | `type IN ('TRANSFER', 'CANCEL')` |
| `ck_transfers_amount` | CHECK | S3 | `amount BETWEEN 1 AND 1000000000` |
| `ck_transfers_not_self` | CHECK | S3 | `sender_id <> receiver_id` |
| `idx_transfers_sender` | INDEX | S3 | (`sender_id`, `id`) |
| `idx_transfers_receiver` | INDEX | S3 | (`receiver_id`, `id`) |
| `uk_transfers_sender_idem` | UNIQUE | S4 | (`sender_id`, `idempotency_key`) (INV-07) |
| `fk_transfers_original` | FK | S6 | `original_transfer_id` → `transfers.id` |
| `uk_transfers_original` | UNIQUE | S6 | (`original_transfer_id`) (INV-06) |
| `ck_transfers_cancel_ref` | CHECK | S6 | `(type = 'CANCEL') = (original_transfer_id IS NOT NULL)` |

- S3에서 `type`은 항상 `TRANSFER`다.
- S4 이전에 만들어진 `TRANSFER` 행의 `idempotency_key`·`request_hash`는 NULL이다. MySQL UNIQUE 인덱스는 NULL을 중복으로 보지 않는다.
- 취소 여부(`canceled`)는 컬럼으로 저장하지 않고 `original_transfer_id`가 해당 송금을 가리키는 `CANCEL` 행의 존재로 판단한다(CNL-03).
- 모든 FK는 `ON DELETE RESTRICT`, `ON UPDATE RESTRICT`(기본값)다.

## 3. 요청 내용 해시 (S4)

`request_hash` = `"receiverId=<receiverId>&amount=<amount>"` 문자열(정수는 10진수, 앞자리 0 없음)의 UTF-8 바이트에 대한 SHA-256, 소문자 16진수 64자.

## 4. 데이터 정합성 확인 쿼리

아래 쿼리는 언제 실행해도 결과가 0행이어야 한다(동시 요청 중이 아닌 시점 기준).

```sql
-- INV-01: 잔액 범위 (CHECK가 있으나 명시적으로 확인)
SELECT * FROM point_accounts WHERE balance < 0 OR balance > 1000000000000;

-- PNT-01: 계정 없는 사용자
SELECT u.id FROM users u LEFT JOIN point_accounts a ON a.user_id = u.id WHERE a.user_id IS NULL;

-- INV-06: 두 번 이상 취소된 송금
SELECT original_transfer_id FROM transfers WHERE type = 'CANCEL'
GROUP BY original_transfer_id HAVING COUNT(*) > 1;

-- CNL-02: 원 송금과 방향·금액이 맞지 않는 취소
SELECT c.id FROM transfers c JOIN transfers o ON o.id = c.original_transfer_id
WHERE c.type = 'CANCEL'
  AND (o.type <> 'TRANSFER' OR c.sender_id <> o.receiver_id
       OR c.receiver_id <> o.sender_id OR c.amount <> o.amount);
```
