---
title: "Go에서 SQLite를 쓸 때 기본값으로 두면 안 되는 설정들"
description: "database/sql과 SQLite의 기본값이 맞지 않아 생기는 database is locked 오류와 느린 읽기·쓰기를 재현하고, MaxIdleConns, _txlock, synchronous를 바꾼 효과를 하나씩 측정한다."
date: 2026-12-26T17:00:00+09:00
tags: [go, sqlite, performance, devcloud]
---

로컬 AWS 에뮬레이터 DevCloud는 상태를 SQLite 파일에 저장한다. 스레드 8개에서 EC2 인스턴스를 시작하고 멈추는 요청을 800번 보냈다. 131번이 `database is locked`로 실패했다. 잠금을 5초까지 기다리도록 `busy_timeout`을 설정해 뒀는데도 기다리지 않고 바로 실패했다.

SQLite와 Go의 `database/sql`은 각자의 기본값이 합리적이다. 하지만 함께 쓰면 맞지 않는 부분이 있다. 이 글은 DevCloud에서 바꾼 설정 세 가지와 그 이유를 정리한다. 코드는 v1.7.0의 [`7636e29`](https://github.com/skyoo2003/devcloud/tree/7636e297b28b33c8f66a02ce440fb99af438edc5)를 기준으로 한다. 드라이버는 cgo가 필요 없는 modernc.org/sqlite v1.64.0이다.

## `busy_timeout`이 있어도 바로 실패하는 경우

읽고 나서 쓰는 트랜잭션은 `busy_timeout`이 있어도 바로 실패할 수 있다. 다음 코드가 그런 예다. 오류 처리는 뺐다.

```go
tx, _ := db.Begin()
tx.QueryRow("SELECT v FROM t WHERE k = 1").Scan(&v)
tx.Exec("UPDATE t SET v = ? WHERE k = 1", v+1)
tx.Commit()
```

SQLite의 트랜잭션은 기본이 `DEFERRED`다. 시작할 때 잠금을 잡지 않고, 읽으면 그 시점의 스냅샷을 보다가, 처음 쓸 때 쓰기 잠금을 얻으려 한다. WAL은 변경을 별도의 로그 파일에 먼저 쓰는 모드다. WAL 모드에서 읽은 뒤 쓰기 전에 다른 연결이 커밋했다고 하자. 그러면 이 트랜잭션은 낡은 스냅샷 위에 쓰려는 셈이다. 허용하면 앞의 커밋을 덮어쓰므로 SQLite는 [`SQLITE_BUSY_SNAPSHOT`](https://www.sqlite.org/isolation.html)으로 거절한다.

| 순서 | 연결 A | 연결 B |
|---:|---|---|
| 1 | `BEGIN` (잠금 없음) | |
| 2 | `SELECT v` → 5 | |
| 3 | | `UPDATE v = 6`, 커밋 |
| 4 | `UPDATE v = 6` → **거절** | |

4번을 허용하면 증가 두 번 뒤에 값이 6이 된다. SQLite가 막지 않았다면 오류 없이 틀린 값이 남았을 것이다.

이 오류는 기다려도 풀리지 않는다. 이미 읽은 스냅샷은 새로워지지 않기 때문이다. 다른 연결이 아직 쓰는 중일 때도 마찬가지다. 읽기를 시작한 트랜잭션끼리 서로 기다리면 교착이 생길 수 있다. 그래서 SQLite는 [기다리지 않고](https://www.sqlite.org/c3ref/busy_handler.html) `SQLITE_BUSY`를 돌려준다. 어느 쪽이든 `busy_timeout`은 도움이 되지 않는다.

시작할 때부터 쓰기 잠금을 잡으면 해결된다. SQL로는 `BEGIN IMMEDIATE`다. modernc.org/sqlite에서는 연결 문자열에 `_txlock=immediate`를 넣는다. 기다리는 지점이 트랜잭션의 시작으로 옮겨지고 거기에는 `busy_timeout`이 적용된다.

앞의 트랜잭션 코드를 고루틴 8개에서 100번씩 실행하는 작은 프로그램으로 확인했다.

| 설정 | 실패 (800번 중, 3회) | 최종 값 |
|---|---:|---:|
| 기본값(`DEFERRED`) | 692, 693, 625 | 108, 107, 175 |
| `_txlock=immediate` | 0, 0, 0 | 800, 800, 800 |

모두 같은 행을 두고 경쟁하는 극단적인 조건이라 실패율이 높다. 실행마다 처음 나온 오류의 코드는 `5`나 `517`이었다. 각각 `SQLITE_BUSY`와 `SQLITE_BUSY_SNAPSHOT`이다. 메시지는 둘 다 `database is locked`로 시작한다.

설정을 바꾸기 전에 트랜잭션이 필요한지부터 확인한다. 앞의 트랜잭션은 `UPDATE t SET v = v + 1 WHERE k = 1` 한 문장이면 된다. 읽기와 쓰기가 한 문장에 있으면 그 사이에 다른 커밋이 끼어들 틈이 없다. 계산을 Go에서 해야 할 때만 `IMMEDIATE`가 필요하다.

`_txlock=immediate`를 넣으면 읽기만 하는 트랜잭션도 쓰기 잠금을 잡는다. 읽기 트랜잭션은 `sql.TxOptions{ReadOnly: true}`로 연다. 그러면 드라이버가 `DEFERRED`로 시작한다.

## 유휴 연결은 기본으로 두 개만 남는다

`database/sql`은 쓰고 난 연결을 풀에 돌려놓는데, [기본으로 두 개](https://pkg.go.dev/database/sql#DB.SetMaxIdleConns)까지만 남기고 나머지는 닫는다. 네트워크 너머의 DB라면 쓰지 않는 연결을 줄이는 것이 맞을 때도 있다. SQLite에서는 연결마다 열린 파일과 페이지 캐시가 따로 있다. 동시에 읽는 고루틴이 셋 이상이면 연결을 계속 닫고 새로 열면서 캐시도 매번 버린다.

기본 키로 한 행을 읽는 고루틴 16개를 2초씩, 두 설정을 번갈아 네 번 돌렸다.

| `MaxIdleConns` | 초당 읽기 |
|---:|---:|
| 2 (기본값) | 159,459~195,125 |
| 16 | 251,616~265,679 |

중앙값으로 약 1.4배 차이다. Apple M4에서 다른 작업과 함께 쟀으므로 비율만 참고한다. DevCloud에서는 DynamoDB `GetItem`이 초당 22,196번에서 55,602번으로 늘었다. 다만 같은 변경에서 응답 본문도 복사하지 않게 했으므로 `MaxIdleConns`만의 효과는 아니다.

DevCloud는 DB마다 16으로 뒀다. 최대 연결 수는 제한하지 않았으므로 16을 넘는 요청도 기다리지 않고 처리한다.

## 커밋마다 디스크를 기다릴 것인가

최근 커밋 몇 건을 잃어도 되는 서비스라면 커밋마다 디스크를 기다리지 않아도 된다. SQLite의 `synchronous` 기본값은 `FULL`이고 WAL 모드에서는 커밋마다 디스크에 동기화한다. `NORMAL`로 바꾸면 WAL의 내용을 DB 파일로 옮기는 체크포인트 때만 동기화한다. [SQLite 문서](https://www.sqlite.org/pragma.html#pragma_synchronous)에 적힌 차이는 이렇다.

- 프로세스가 죽는 것으로는 아무것도 잃지 않는다.
- 전원이 나가거나 운영체제가 죽으면 최근 커밋이 되돌려질 수 있다. 파일이 손상되지는 않는다.

GitHub Actions의 `ubuntu-latest`에서 클라이언트 16개로 `PutItem`을 쟀다. HTTP를 뺀 핸들러 시간이 쓰기당 301µs에서 135µs로 줄었다. Arm 실행기에서는 239µs에서 77µs가 됐다.

속도를 얻는 대신 내구성 일부를 포기하는 설정이다. DevCloud는 로컬 개발용 에뮬레이터이고 전원이 나갔을 때 마지막 몇 건을 잃어도 다시 만들면 된다. 사용자의 데이터를 보관하는 서비스라면 같은 결론이 나오지 않는다. 그래서 이 변경만 PR을 따로 만들고 설정 문서에도 적었다.

## 설정은 연결마다 적용된다

`busy_timeout`과 `synchronous`는 DB가 아니라 연결에 붙는 설정이다.

```go
db.Exec("PRAGMA busy_timeout = 5000") // 풀의 연결 하나에만 적용된다
```

`db.Exec`는 풀에서 연결 하나를 골라 실행한다. 나머지 연결과 앞으로 열릴 연결은 기본값 그대로다. 혼자 시험할 때는 잘되다가 동시 요청이 생기면 실패한다. 연결 문자열에 넣으면 모든 연결에 적용된다. [DevCloud의 연결 문자열](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/storage/sqlite/store.go#L126-L144)은 이렇다.

```go
return dbPath + "?_pragma=busy_timeout(5000)&_pragma=synchronous(NORMAL)&_txlock=immediate"
```

모든 연결에 적용됐는지는 연결 두 개를 동시에 열어 확인한다.

```go
db.Exec("PRAGMA busy_timeout = 5000")
r1, _ := db.Query("PRAGMA busy_timeout") // 닫지 않아서 연결을 쥐고 있다
r2, _ := db.Query("PRAGMA busy_timeout") // 그래서 새 연결이 열린다
```

첫 번째는 `5000`, 두 번째는 `0`이 나온다. 연결 문자열을 바꾼 뒤 이 테스트를 하나 두면 드라이버를 교체하다가 설정이 빠져도 바로 드러난다.

반면 `journal_mode=WAL`은 DB 파일에 기록되므로 한 번만 실행하면 된다. 매개변수 이름은 드라이버마다 다르다. mattn/go-sqlite3는 `_busy_timeout`처럼 쓴다. `busy_timeout`을 지정하지 않아도 5초를 적용한다. modernc.org/sqlite는 지정하지 않으면 기다리지 않는다. 드라이버를 바꿀 때는 연결 문자열도 함께 확인해야 한다.

## 읽기 풀과 쓰기 풀을 나누는 방법

`_txlock=immediate`로 충분하지 않을 때 많이 쓰는 구성이 있다. `*sql.DB`를 두 개 열어 하나는 읽기에, 하나는 쓰기에만 쓴다.

```go
write, _ := sql.Open("sqlite", path+"?_txlock=immediate&_pragma=busy_timeout(5000)")
write.SetMaxOpenConns(1)

read, _ := sql.Open("sqlite", path+"?_pragma=query_only(1)&_pragma=busy_timeout(5000)")
read.SetMaxIdleConns(16)
```

SQLite는 어차피 한 번에 하나만 쓸 수 있다. 차이는 어디서 기다리느냐다. 연결이 여럿이면 저마다 잠시 기다렸다가 다시 시도한다. 먼저 온 쓰기가 먼저 된다는 보장이 없고 운이 나쁘면 5초를 넘겨 실패한다. 연결이 하나면 `database/sql`의 대기열에서 순서대로 기다린다. 기다리다가 `context`가 취소되면 바로 빠져나온다. 읽기 풀에 `query_only`를 켜 두면 실수로 쓰는 코드는 바로 오류를 받는다.

대신 코드가 읽기와 쓰기를 구별해서 불러야 한다. 쓰기 트랜잭션을 연 채 같은 풀에서 다른 쿼리를 부르면 하나뿐인 연결을 기다리며 스스로 멈춘다. DevCloud는 이미 있는 코드를 나누지 않아도 되는 `_txlock` 쪽을 썼다. 새로 시작하는 프로젝트이고 쓰기가 많다면 처음부터 나누는 구성을 고려할 만하다.

어느 쪽이든 트랜잭션은 짧아야 한다. 쓰기 트랜잭션 안에서 HTTP 요청을 보내면 그동안 모든 쓰기가 멈춘다. 오래 열려 있는 읽기도 문제가 된다. 체크포인트는 누군가 아직 보고 있는 지점을 넘어가지 못하므로 [WAL 파일이 계속 커질 수 있다](https://www.sqlite.org/wal.html). `rows.Close()`를 빠뜨린 코드가 흔한 원인이다.

## 서버 두 개가 같은 DB를 쓰는 것은 설정으로 막을 수 없다

같은 데이터 디렉터리로 DevCloud 서버를 두 개 띄우자 갱신이 사라졌다. 성공이라고 답한 증가 600번 중 282번만 남았다. SQLite의 잠금은 쓰기 하나하나를 보호한다. 서버가 읽고 계산하고 쓰는 과정 전체를 다른 프로세스로부터 지켜 주지는 않는다. 지금은 서버가 시작할 때 데이터 디렉터리의 잠금 파일을 잡고 이미 잡혀 있으면 시작을 거부한다.

이 잠금에도 SQLite를 썼다. 작은 DB 파일에 배타적 트랜잭션을 열어 두고 닫지 않는다. 프로세스가 어떻게 죽든 운영체제가 잠금을 풀어 준다. 운영체제마다 다른 잠금 API를 직접 부르지 않아도 된다. Windows에서는 아직 시험하지 않았다.

## 정리

| 확인할 것 | 증상 | 설정 |
|---|---|---|
| 읽은 뒤 쓰는 트랜잭션이 있는가 | `busy_timeout`이 있는데도 바로 `database is locked` | `_txlock=immediate` |
| 동시에 읽는 고루틴이 셋 이상인가 | 동시 읽기가 기대보다 느림 | `SetMaxIdleConns` |
| 전원 차단 때 최근 커밋을 잃어도 되는가 | 쓰기가 디스크를 기다림 | `synchronous=NORMAL` |
| PRAGMA를 `db.Exec`로 설정하는가 | 가끔만 실패 | 연결 문자열로 옮기기 |

변경 내용은 [#231](https://github.com/skyoo2003/devcloud/pull/231), [#223](https://github.com/skyoo2003/devcloud/pull/223), [#228](https://github.com/skyoo2003/devcloud/pull/228), [#232](https://github.com/skyoo2003/devcloud/pull/232)에 있다.
