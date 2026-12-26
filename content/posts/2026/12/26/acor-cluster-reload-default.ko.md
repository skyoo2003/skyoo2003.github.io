---
title: "의존성을 올렸더니 장애가 10초에서 60초가 됐다: go-redis의 기본값 하나"
description: "go-redis v9.22.0에서 Redis Cluster 상태를 다시 읽는 주기의 기본값이 10초에서 60초로 바뀌며 마스터 장애 뒤 쓰기 중단이 길어진 과정과, 실제 장애 조치를 CI에 넣어 확인한 방법을 정리한다."
date: 2026-12-26T13:00:00+09:00
tags: [go, redis, valkey, acor, testing]
---

Redis Cluster에서 마스터 하나가 죽으면 복제본이 새 마스터로 승격된다. 로컬에서 시험해 보니 승격까지 약 7초가 걸렸다. 그런데 [ACOR](https://github.com/skyoo2003/acor)의 쓰기는 60초가 지나서야 다시 성공했다. ACOR는 Redis에 사전을 저장하는 Go 키워드 검색 라이브러리다. 새 마스터가 생긴 뒤에도 클라이언트는 53초 동안 죽은 마스터로 쓰기를 보냈다.

원인은 넉 달 전에 병합한 의존성 업데이트였다. 이 글의 코드는 ACOR v1.10.0 태그 바로 다음 커밋인 [`9773d9e`](https://github.com/skyoo2003/acor/tree/9773d9ec7edd953eaf0254e28fbac340e06a9e80)를 기준으로 한다. 라이브러리 코드는 v1.10.0과 같고 go-redis는 v9.23.0을 쓴다.

## 테스트를 통과한 의존성 업데이트

쓰기 중단을 늘린 기본값 변경은 컴파일도 테스트도 막지 못했다. 8월에 Dependabot이 go-redis [업데이트 PR](https://github.com/skyoo2003/acor/pull/233)을 만들었다. v9.21.0을 v9.22.0으로 올리는 PR이었다. 테스트가 통과했고 병합했다.

[v9.22.0 릴리스 노트](https://github.com/redis/go-redis/releases/tag/v9.22.0)의 맨 앞에는 기본 설정값이 바뀌었다는 안내가 있다. 여러 언어의 Redis 클라이언트 기본값을 맞추려고 [기본값 변경 PR](https://github.com/redis/go-redis/pull/3918)에서 바꾼 것이다.

| 설정 | 이전 | 이후 |
|---|---:|---:|
| 재시도 간격(최소/최대) | 8ms / 512ms | 10ms / 1초 |
| 읽기·쓰기 제한 시간 | 3초 | 5초 |
| **Cluster 상태를 다시 읽는 주기** | **10초** | **60초** |

TCP keep-alive 기본값도 바뀌었지만 이 글과 관련이 없어 표에서 뺐다.

이 안내는 PR 본문에도 그대로 실려 있었다. 하지만 API는 그대로라 컴파일이 됐고 테스트도 모두 통과했다.

## 마스터가 죽으면 다음 주기를 기다린다

마스터가 죽으면 클라이언트는 다음 주기가 되어야 새 마스터를 찾는다. Cluster 상태에는 어느 슬롯이 어느 노드에 있는지가 들어 있다. 클라이언트는 이 슬롯 배치를 표로 저장해 둔다. 표가 낡으면 노드가 `MOVED` 응답으로 새 위치를 알려 준다. go-redis는 `MOVED`나 `ASK`를 받으면 주기와 상관없이 바로 표를 다시 읽는다. 슬롯을 옮기는 평소 상황에서는 60초여도 문제가 없다.

마스터가 죽었을 때는 다르다. **죽은 노드는 `MOVED`를 보내지 못한다.** 연결을 거부할 뿐이다. 클라이언트는 그 슬롯의 쓰기를 계속 죽은 주소로 보낸다. 다음 주기에 표를 다시 읽고 나서야 새 마스터를 찾는다. 그래서 승격이 7초 만에 끝나도 쓰기는 다음 주기까지 멈춘다.

### 재시도해도 새 마스터를 찾지 못하는 이유

go-redis는 연결 오류가 나면 재시도한다. 그런데도 새 마스터를 찾지 못한 이유는 [`ClusterClient.process`](https://github.com/redis/go-redis/blob/v9.23.0/osscluster.go)를 보면 알 수 있다. go-redis v9.23.0의 `osscluster.go`에서 관련된 부분만 줄여서 옮겼다.

```go
for attempt := 0; attempt <= c.opt.MaxRedirects; attempt++ {
	// 명령을 보낸다. 실패하면 lastErr에 담긴다.
	if moved || ask {
		c.state.LazyReload() // 뒤에서 표를 다시 읽는다
		// 응답에 적힌 노드로 다시 보낸다
		continue
	}
	if shouldRetry(lastErr, ...) {
		if attempt == 0 {
			continue // 같은 노드에 한 번 더
		}
		node.MarkAsFailing()
		node = nil // 표에서 노드를 다시 고른다
		continue
	}
	return lastErr
}
```

연결이 거부되면 아래쪽 분기로 간다. 두 번째 시도까지 실패하면 노드에 장애 표시를 하고 노드를 다시 고른다. 하지만 이때 보는 표는 여전히 낡은 표다. 쓰기는 마스터로 보내야 하고 표에서 그 슬롯의 마스터는 죽은 노드이므로 같은 곳을 다시 고른다. 이 경로에는 `LazyReload`가 없다. 재시도 횟수를 늘려도 죽은 주소로 몇 번 더 보낼 뿐이다.

클라이언트가 라우팅 정보를 저장해 두는 구조에서는 그 정보가 틀렸다는 것을 누가 알려 주는지 봐야 한다. 상대가 살아서 알려 주는 방식이라면 상대가 죽었을 때 쓸 다른 수단이 필요하다. 그 수단이 주기적으로 다시 읽기라면 쓰기가 멈추는 시간은 최대 한 주기만큼 길어진다. DNS의 TTL이나 서비스 디스커버리의 캐시도 마찬가지다.

## 다시 읽는 주기를 직접 적었다

[고친 코드](https://github.com/skyoo2003/acor/blob/9773d9ec7edd953eaf0254e28fbac340e06a9e80/pkg/acor/client.go#L14-L19)에서는 그동안 기본값으로 쓰던 10초를 직접 적었다.

```go
// A dead master refuses connections instead of answering MOVED, so only this
// reload finds its replacement. The go-redis default of 60s blocks writes that long.
redisClusterStateReloadInterval = 10 * time.Second
```

go-redis를 직접 쓴다면 `ClusterOptions`에 넣으면 된다.

```go
client := redis.NewClusterClient(&redis.ClusterOptions{
	Addrs:                      addrs,
	ClusterStateReloadInterval: 10 * time.Second,
})
```

`UniversalOptions`를 쓴다면 ACOR처럼 `opts.Cluster()`로 `ClusterOptions`를 얻는다. 거기서 값을 바꾼 뒤 `NewClusterClient`에 넘긴다.

ACOR는 이 주기를 사용자 옵션으로 열지 않았다. 10초가 맞지 않는 사례를 아직 모르기 때문이다.

비용은 클라이언트마다 많아야 10초에 한 번 부르는 `CLUSTER SLOTS`다. go-redis는 타이머를 돌리지 않고, 명령을 보낼 때 표를 읽은 지 얼마나 됐는지 확인한다. 그래서 쉬고 있는 클라이언트는 `CLUSTER SLOTS`를 부르지 않는다. 클라이언트가 500개라도 Cluster 전체에 초당 50번이고 v9.22.0 전까지 계속 내던 비용이다.

## 다시 읽는 주기는 얼마가 알맞은가

쓰기가 멈추는 시간은 두 구간의 합이다.

| 구간 | 누가 정하나 | 이 시험에서 |
|---|---|---:|
| 장애를 감지하고 복제본을 승격할 때까지 | 서버의 `cluster-node-timeout` | 약 7초 |
| 클라이언트가 새 마스터를 알 때까지 | 클라이언트의 다시 읽는 주기 | 0초~주기 |

[Redis Cluster 명세](https://redis.io/docs/latest/operate/oss_and_stack/reference/cluster-spec/)에 따르면 승격에는 대개 `NODE_TIMEOUT`에 1~2초를 더한 시간이 걸린다. 시험에서는 이 값을 3초로 줄여 뒀다. Redis의 기본값은 15초이므로 운영 환경에서는 앞 구간이 더 길다.

뒤 구간은 표를 마지막으로 읽은 때에 달렸다. 승격 직전에 읽었다면 옛 표를 새로 받은 셈이라 한 주기를 꼬박 기다린다. 그래서 쓰기가 가장 오래 멈추면 승격 시간에 주기를 더한 만큼이다. 이 시험의 조건으로 계산하면 10초일 때 약 17초, 60초일 때 약 67초다.

주기를 무작정 줄일 이유는 없다. 앞 구간이 16초인 환경에서 주기를 10초에서 1초로 줄인다고 하자. 최대 중단 시간은 26초에서 17초가 된다. 그 대신 모든 클라이언트가 평소에 열 배 자주 물어본다. 중단 시간을 더 줄여야 한다면 `cluster-node-timeout`부터 봐야 한다. 다만 이 값을 줄이면 잠깐 느려진 마스터까지 죽은 것으로 볼 수 있다.

## 장애 조치를 CI에서 시험하기

수정에 이어 장애 조치(failover) 테스트도 CI에 넣었다. 그때까지 CI에는 단일 노드 Redis만 있었다. Cluster를 지원한다고 문서에 적어 두고 장애 조치는 [미검증으로 남겨 둔](/ko/posts/2026/10/02/acor-v3-versioned-dictionaries/) 상태였다.

이제 [테스트 스크립트](https://github.com/skyoo2003/acor/pull/302)가 노드 6개짜리 Cluster와 Sentinel 구성을 띄운다. 그리고 사전을 가진 마스터를 두 가지 방법으로 없앤다. 한 번은 프로세스를 종료하고 한 번은 25초 동안 응답하지 않게 멈춰 둔다. 멈췄던 마스터는 새 마스터가 생긴 것을 모른 채 다시 응답하기 시작한다. 쓰기는 45초 안에 재개돼야 하고 성공이라고 답한 쓰기는 모두 남아 있어야 한다.

macOS에서 Redis 8.12.2로 잰 결과다. 다른 작업이 많은 기계였다.

| 상황 | 10초로 설정 (3회) | 기본값 60초 (1회) |
|---|---:|---:|
| Cluster, 마스터 종료 | 10.0~10.9초 | 60.1초 |
| Cluster, 마스터 무응답 | 16.3초 | 25.1초 |
| Sentinel, 마스터 종료 | 4.1~4.4초 | 영향 없음 |
| Sentinel, 마스터 무응답 | 4.6~4.7초 | 영향 없음 |

무응답 상황의 25.1초는 멈춰 둔 이전 마스터가 깨어나면서 쓰기가 다시 된 시간이다. 새 마스터는 그때까지 찾지 못했다. 45초 제한은 느린 CI 장비를 감안해 여유를 둔 값이다. 기본값 60초에서는 마스터 종료 시험이 이 제한을 넘겨 실패한다.

설명하지 못한 결과도 있다. 앞선 실행 중 하나에서는 두 설정 모두 마스터를 종료한 뒤 22~24초가 걸렸다. 기계에 부하가 컸다는 것 말고는 원인을 확인하지 못했다.

### 장애가 났는지 먼저 확인하기

장애 조치 테스트는 장애가 일어나지 않아도 통과할 때가 있다. 종료 명령이 실패했거나 다른 노드가 죽었다면 쓰기는 멈추지 않고 테스트는 회복이 빨랐다고 보고한다. 그래서 [장애 조치 테스트](https://github.com/skyoo2003/acor/blob/9773d9ec7edd953eaf0254e28fbac340e06a9e80/pkg/acor/cluster_integration_test.go)는 사전을 가진 마스터의 포트를 전후로 비교한다.

```go
if masterInfo(t, ctx, v, "tcp_port") == before {
	t.Fatalf("the node on port %s is still the master, so nothing was tested", before)
}
```

시작하기 전에는 복제본이 따라잡았는지도 확인한다. 동기화되지 않은 복제본은 승격될 수 없으므로 이 확인을 빠뜨리면 테스트가 가끔 실패한다.

## 쓰기가 빨리 재개돼도 이미 받은 쓰기를 잃을 수 있다

이번 수정은 쓰기가 멈추는 시간을 줄인다. 성공이라고 답한 쓰기가 남아 있는지는 다른 문제다.

Redis는 클라이언트에게 답한 뒤에 복제한다. 마스터가 복제본과 끊긴 채 쓰기를 받다가 복제본이 승격될 수 있다. 그러면 끊긴 동안 받은 쓰기는 성공했다고 답했는데도 사라진다. 앞의 장애 조치 시험에서 잃은 쓰기가 없던 것은 마스터가 죽기 전까지 복제가 잘되고 있었기 때문으로 보인다. 같은 PR에는 복제를 일부러 끊고 승격시켜 쓰기를 잃게 만드는 테스트도 있다. 쓰기를 잃은 뒤에 모든 인스턴스가 새 마스터의 사전으로 옮겨 가는지 확인하는 테스트다.

잃는 양을 줄이려면 복제본이 없는 마스터가 쓰기를 거절하게 한다. 서버 설정 `min-replicas-to-write 1`과 `min-replicas-max-lag`가 그 역할을 한다. 쓰기마다 [`WAIT`](https://redis.io/docs/latest/commands/wait/)로 복제를 기다리는 방법도 있다. 문서에 적혀 있듯 이렇게 해도 Redis가 강한 일관성을 갖게 되지는 않는다. 잃을 가능성이 줄어들 뿐이다.

## 다음 기본값 변경을 알아채려면

장애 조치까지 시험하기 어려운 프로젝트라도 기본값이 바뀐 사실은 쉽게 알 수 있다. 빈 옵션으로 클라이언트를 만들면 go-redis가 기본값을 채워 준다. 채워진 옵션을 출력해서 파일로 저장해 둔다. `main` 함수에 넣고 `fmt`, `reflect`, `time`, go-redis v9를 임포트하면 된다.

```go
opts := reflect.ValueOf(*redis.NewClusterClient(&redis.ClusterOptions{}).Options())
for i := range opts.NumField() {
	switch v := opts.Field(i).Interface().(type) {
	case time.Duration, int, bool:
		fmt.Println(opts.Type().Field(i).Name, v)
	}
}
```

v9.21.0과 v9.22.0에서 각각 실행해 `diff`로 비교하면 바뀐 줄이 나온다. 새로 생긴 필드 세 개는 뺐다.

```diff
-MinRetryBackoff 8ms
-MaxRetryBackoff 512ms
+MinRetryBackoff 10ms
+MaxRetryBackoff 1s
-ReadTimeout 3s
-WriteTimeout 3s
+ReadTimeout 5s
+WriteTimeout 5s
-ClusterStateReloadInterval 10s
+ClusterStateReloadInterval 1m0s
```

이 출력을 저장소에 커밋하고 CI에서 비교하면 의존성 업데이트 PR이 실패하면서 바뀐 줄을 보여 준다. ACOR에는 아직 넣지 않았고 중요한 값 하나만 직접 적었다. 어떤 기본값을 쓰고 있는지 모른다면 이 목록부터 뽑아 보길 권한다. `PoolSize`처럼 CPU 수에 따라 달라지는 값은 비교에서 빼야 한다.

## 정리

대부분의 설정은 기본값을 써도 된다. 하지만 장애가 났을 때 얼마나 멈추는지를 정하는 값이라면 직접 적어 두는 편이 낫다. 적어 두면 업데이트해도 바뀌지 않고 왜 그 값인지 주석으로도 남는다.

의존성 업데이트를 자동으로 병합하고 있다면 두 가지를 권한다. 하나는 릴리스 노트에서 "default"를 찾아보는 것이다. 다른 하나는 장애 때의 동작 가운데 테스트가 한 번도 실행하지 않는 것을 적어 보는 것이다. ACOR에서는 Cluster 장애 조치가 그런 동작이었다.

수정은 [#300](https://github.com/skyoo2003/acor/pull/300), 테스트는 [#302](https://github.com/skyoo2003/acor/pull/302)에 있다.
