---
title: "네트워크를 껐는데 요청이 나갔다: TLA+로 찾은 경쟁 조건"
description: "네트워크를 차단하는 Air-Gap 스위치를 TLA+로 모델링해, 켜짐이 표시된 뒤에도 요청이 나가는 경쟁 조건을 찾고 요청 취소와 대기로 고친 과정을 정리한다."
date: 2026-12-24T13:00:00+09:00
tags: [tla-plus, concurrency, rust, security, locite]
---

[Locite](https://github.com/skyoo2003/locite)에는 Air-Gap이라는 스위치가 있고, 켜져 있으면 앱은 네트워크 요청을 하나도 보내지 않는다. 기본값은 켜짐이고, 모델을 내려받거나 업데이트를 확인할 때만 잠시 풀린다. 문서를 다루는 앱이라 가장 엄격하게 지켜야 하는 약속이다.

요청을 보내기 전에 스위치를 확인하면 되니 구현은 간단해 보였고 단위 테스트도 있었다. 그런데 이 동작을 TLA+로 모델링하자 화면에 켜짐이 표시된 뒤에 요청이 나가는 경로가 나왔다.

## 확인과 전송 사이

처음 코드에서 설명에 필요한 부분만 남기면 다음과 같다.

```rust
pub async fn get(&self, purpose: NetPurpose, url: &str) -> Result<Response, NetError> {
    // ...
    self.guard.check(purpose, host)?;   // 스위치 확인
    self.http.get(url).send().await     // DNS 조회, 연결, TLS, 전송
}

pub fn set_enabled(&self, db: &Db, on: bool) -> Result<(), StorageError> {
    db.set_setting(SETTING, if on { "1" } else { "0" })?;
    self.enabled.store(on, Ordering::SeqCst);
    Ok(())
}
```

각 함수만 보면 틀린 곳이 없지만 `check`가 끝난 뒤 `send`가 실제로 요청을 내보내기까지는 시간이 걸린다. DNS를 조회하고 연결을 맺는 사이에 사용자가 스위치를 켜면 어떻게 될까.

이런 버그는 단위 테스트로 잡기 어렵다. 스위치가 켜졌을 때 요청이 막히는지는 시험하기 쉽지만 두 동작이 어떤 순서로 섞이는지는 경우가 너무 많다.

## 모델로 옮기기

[TLA+](https://lamport.azurewebsites.net/tla/tla.html)는 시스템의 상태와 상태를 바꾸는 동작을 적는 명세 언어다. 함께 쓰는 TLC라는 도구는 정해진 범위에서 가능한 모든 순서를 실행해 보고 조건을 어기는 순서를 찾아 준다.

모델에는 코드 전체가 아니라 순서에 따라 결과가 달라지는 부분만 담는다. 스위치를 켜는 일은 DB 저장과 메모리 변경으로 나누고, 요청을 보내는 일은 확인과 전송으로 나눈다. 아래는 처음 모델에서 전송에 해당하는 부분을 간추린 것이다.

```text
RequestSend(r) ==
    /\ rpc[r] = "checked"
    /\ rpc' = [rpc EXCEPT ![r] = "sent"]
    /\ sentAfterOnAck' = (sentAfterOnAck \/ UserExpectsOn)

NoSendAfterOnAck == ~sentAfterOnAck
```

`UserExpectsOn`은 화면에 켜짐이 보이고 끄는 요청도 진행 중이 아닌 상태다. 이 상태에서 요청이 나가면 `sentAfterOnAck`가 참이 되어 조건이 깨진다. 검사 기준은 **사용자가 본 화면**이다. 화면에 켜짐이 보이면 사용자는 요청이 나가지 않는다고 믿기 때문이다.

스위치 전환 3개, 요청 2개, 앱 재시작 2번으로 범위를 정하고 돌렸다.

## 여섯 상태짜리 반례

TLC는 바로 반례를 내놓았다. 이 글을 쓰면서 [처음 커밋](https://github.com/skyoo2003/locite/tree/1ed4f4b41cb006eb2dc06cd6902748770a4c7ba0/verification/airgap)의 모델을 다시 실행해 얻은 결과를 표로 옮겼다.

| 상태 | 일어난 일 | DB | 메모리 | 화면 | 요청 |
|---:|---|---|---|---|---|
| 1 | 시작 | 꺼짐 | 꺼짐 | 꺼짐 | 대기 |
| 2 | 사용자가 스위치를 켜기 시작 | 꺼짐 | 꺼짐 | 꺼짐 | 대기 |
| 3 | DB에 켜짐을 저장 | 켜짐 | 꺼짐 | 꺼짐 | 대기 |
| 4 | 요청이 확인을 통과 | 켜짐 | 꺼짐 | 꺼짐 | 확인됨 |
| 5 | 메모리를 바꾸고 성공을 반환 | 켜짐 | 켜짐 | 켜짐 | 확인됨 |
| 6 | 요청이 나감 | 켜짐 | 켜짐 | **켜짐** | **전송됨** |

4번에서 요청이 확인을 통과할 때는 아직 꺼진 상태이므로 `check`는 제대로 동작했다. 6번에서 나가는 요청을 다시 확인하는 코드가 없을 뿐이다.

## 저장된 값과 메모리가 어긋나는 경우

모델은 스위치 전환 두 개가 겹칠 때 DB와 메모리의 값이 달라지는 문제도 찾았다.

| 순서 | 켜기 | 끄기 | DB | 메모리 |
|---:|---|---|---|---|
| 1 | DB에 켜짐 저장 | | 켜짐 | 꺼짐 |
| 2 | | DB에 꺼짐 저장 | 꺼짐 | 꺼짐 |
| 3 | | 메모리를 꺼짐으로 | 꺼짐 | 꺼짐 |
| 4 | 메모리를 켜짐으로 | | 꺼짐 | 켜짐 |

화면에는 켜짐이 보이지만 앱을 다시 시작하면 꺼진 채로 뜬다.

스위치를 바꾸는 명령이 동기 함수라 한 번에 하나씩만 실행됐기 때문에 당시 앱에서는 일어나지 않는 일이었다. 모델에서도 전환이 겹친다고 가정한 설정에서만 나왔다. 실제 코드에서도 가능한지 보려고 저장과 메모리 변경 사이에 2ms 지연을 넣고 두 전환을 동시에 실행했더니 300쌍 중 8쌍에서 값이 어긋났다. 그 명령을 비동기로 바꾸면 앱에서도 생길 버그였다.

## 취소하고, 다 끝날 때까지 기다리기

가장 단순한 해결책은 요청이 끝날 때까지 잠금을 잡는 것이다. 하지만 모델 파일은 몇 GB나 되어서, 내려받는 동안 스위치를 켜면 내려받기가 끝날 때까지 앱이 멈춘다.

그래서 켜는 쪽이 진행 중인 요청을 취소하고 모두 끝난 것을 확인한 뒤 돌아오게 했다. 수정은 세 부분으로 나뉜다.

첫째, 요청은 [자신을 먼저 등록하고 나서](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/security/airgap.rs#L169) 스위치를 확인한다.

```rust
*lock(&self.in_flight) += 1;
let req = InFlight(self);
self.check(purpose, host, hop)?;
Ok(req)
```

순서가 반대면 확인과 등록 사이에 같은 틈이 다시 생겨, 켜는 쪽이 진행 중인 요청을 0개로 보고 돌아간 뒤에 이미 확인을 통과한 요청이 나간다.

둘째, 요청을 보내는 동안 스위치가 켜지는지 함께 지켜본다.

```rust
let resp = tokio::select! {
    biased;
    () = self.guard.turned_on() => return Err(SecurityError::AirGapEnabled.into()),
    r = get.send() => r.map_err(|e| NetError::Http(e.without_url()))?,
};
```

스위치가 켜지면 전송 중이던 작업은 버려진다. 응답 본문을 받는 [`Body::chunk`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/net.rs)에도 같은 처리를 더했다.

셋째, 켜는 쪽은 메모리를 바꾼 뒤 진행 중인 요청이 0이 될 때까지 기다린다.

```rust
self.on.send_replace(on);
if on {
    let mut n = lock(&self.in_flight);
    while *n > 0 {
        n = self.drained.wait(n).unwrap_or_else(PoisonError::into_inner);
    }
}
```

이 함수가 돌아와야 화면에 켜짐이 표시된다. 전환 전체를 뮤텍스로 감싸 두 번째 문제도 함께 막았다.

## 멈춰 버려도 통과하는 검사

고친 모델은 모든 조건을 통과했지만 이 조건들은 "나쁜 일이 일어나지 않는다"만 확인한다. 켜기가 영원히 돌아오지 않으면 화면에 켜짐이 표시되지 않으므로 조건을 어길 일도 없고, 앱이 멈췄는데도 검사는 통과한다.

이 틈을 막으려고 켜기가 반드시 끝난다는 조건을 더했다.

```text
OnReturns ==
    /\ \A t \in Toggles : tpc[t] = "drain" ~> tpc[t] /= "drain"
    /\ \A l \in Lifts : lpc[l] = "drain" ~> lpc[l] /= "drain"
```

`P ~> Q`는 P가 참이 되면 언젠가 Q도 참이 된다고 읽는다. 서버가 응답을 끝없이 끌어도 켜기는 끝나야 하므로 모델은 응답이 언젠가 끝난다고 가정하지 않는다. 본문을 받는 동안 스위치를 지켜보는 처리를 모델에서 빼면 기존 조건 네 개는 그대로 통과하고 `OnReturns`만 실패한다.

현재 모델은 네트워크 작업 중에 Air-Gap을 잠시 푸는 동작까지 포함한다. 이 글을 쓰면서 [`tests/airgap/run.sh`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/tests/airgap/run.sh)를 다시 실행했고, 다섯 조건 모두 453,243개 상태에서 통과했다.

## 모델 밖에 있던 문제

모델은 DB에 저장하면 값이 남는다고 가정한다. macOS에서는 이 가정이 맞지 않을 수 있다. `fsync`가 끝나도 데이터가 디스크 장치의 캐시에만 있을 수 있어, [Apple 문서](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/fsync.2.html)는 더 강한 보장이 필요하면 `F_FULLFSYNC`를 쓰라고 안내한다. SQLite에서는 [`fullfsync`](https://www.sqlite.org/pragma.html)로 켤 수 있고 기본값은 꺼짐이다.

스위치를 켠 직후 전원이 끊기면 다음 실행 때 꺼진 상태로 뜰 수 있으므로 이 설정을 저장할 때만 `fullfsync`를 켠다. 저장 한 번이 0.04ms에서 3.95ms가 됐지만 스위치를 누를 때 한 번뿐이다. 모든 쓰기에 적용하면 문서 커밋이 0.3ms에서 16ms가 되어 범위를 좁혔다.

## 무엇을 확인했고 무엇을 확인하지 않았나

- 모델은 유한하다. 전환 3개, 요청 2개, 잠시 풀기 2개, 재시작 2번 안에서 가능한 순서를 모두 확인했다. 모든 경우를 증명한 것은 아니다.
- 코드와 모델이 일치하는지는 사람이 확인해야 한다. 모델의 각 동작이 어느 함수에 대응하는지 주석으로 적어 두었다.
- 이 검사는 CI에서 자동으로 돌지 않는다. 관련 코드를 고칠 때 직접 실행한다.
- 앱의 네트워크 모듈을 거치지 않는 요청은 모델에 들어 있지 않다. 이 부분은 별도 검사로 막는다.
- 실제로 전원을 끊는 시험은 하지 않았다.

## 정리

권한을 확인하고 나서 일을 하는 코드에는 그 사이에 권한이 바뀔 틈이 있어서, 이번 버그는 다른 앱에서도 흔히 나오는 형태다. 취소할 수 있는 작업이라면 먼저 등록하고 그다음에 확인하면 되고, 끄는 쪽은 등록된 작업을 모두 정리한 뒤 돌아와야 한다.

처음 모델은 요청과 스위치만 담은 작은 파일이었고 전체 검사에 6초쯤 걸렸다. 앱 전체를 명세로 옮기지 않아도 사용자에게 한 약속 하나를 골라 순서가 문제 되는 부분만 적어 보면 쓸모가 있다. 그때는 "나쁜 일이 없다"와 함께 "언젠가 끝난다"도 적어 두는 것이 좋겠다.

모델과 코드는 [github.com/skyoo2003/locite](https://github.com/skyoo2003/locite)의 [`tests/airgap`](https://github.com/skyoo2003/locite/tree/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/tests/airgap)과 [`airgap.rs`](https://github.com/skyoo2003/locite/blob/ad45ac6a6a17a1c0b70917cfbd3ada9a63d9b4b5/src-tauri/src/security/airgap.rs)에서 확인할 수 있다.
