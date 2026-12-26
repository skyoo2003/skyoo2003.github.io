---
title: "200인데 틀렸다: 틀린 응답을 기댓값으로 삼은 호환성 테스트"
description: "내려받은 파일이 커지고, 목록에서 키가 빠지고, 실행하지 않은 작업이 성공으로 나온 로컬 AWS 에뮬레이터 DevCloud의 버그와, 응답의 형식만 보는 테스트가 이를 통과시킨 이유를 정리한다."
date: 2026-12-26T15:00:00+09:00
tags: [go, devcloud, aws, testing, s3]
---

boto3로 20MiB 파일을 내려받았다. 오류는 없었고 디스크에는 37,748,736바이트짜리 파일이 생겼다.

DevCloud는 로컬에서 AWS API를 흉내 내는 서버다. [boto3 호환성을 다룬 글](/ko/posts/2026/04/19/local-aws-emulator-boto3-compatibility/)에서는 테스트가 실패한 28건을 분석했다. 이번에는 테스트가 통과한 버그를 다룬다. 코드는 v1.7.0의 [`7636e29`](https://github.com/skyoo2003/devcloud/tree/7636e297b28b33c8f66a02ce440fb99af438edc5)를 기준으로 한다.

## 20MiB가 36MiB가 된 이유

파일이 커진 이유는 DevCloud의 S3가 `Range` 헤더를 무시했기 때문이다. 37,748,736바이트는 정확히 36MiB다.

boto3의 `download_file`은 큰 파일을 [기본 8MiB 조각](https://docs.aws.amazon.com/boto3/latest/reference/customizations/s3.html)으로 나눠 동시에 받는다. 조각마다 `Range` 헤더로 범위를 지정하고 받은 내용을 파일의 같은 위치에 쓴다. 20MiB라면 0, 8, 16MiB 위치에서 시작하는 조각이 셋이다.

DevCloud의 S3는 `Range`를 읽지 않았다. 세 요청 모두에 전체 20MiB를 `200`으로 돌려줬고 boto3는 받은 것을 그대로 각 위치에 썼다. 마지막 조각이 16MiB 위치에서 20MiB를 썼으니 파일의 끝은 36MiB가 된다.

| 요청한 범위 | 받아야 할 것 | 실제로 받은 것 | 파일에 쓴 위치 |
|---|---:|---:|---|
| 0~8MiB | 8MiB | 20MiB | 0~20MiB |
| 8~16MiB | 8MiB | 20MiB | 8~28MiB |
| 16~20MiB | 4MiB | 20MiB | 16~**36MiB** |

받는 쪽에서도 확인할 것이 있다. HTTP에서 서버는 `Range`를 [무시해도 된다](https://www.rfc-editor.org/rfc/rfc9110#section-14.2). 그때는 `206`이 아니라 `200`으로 전체를 보낸다. 범위 요청을 지원하지 않는 서버나 중간의 프록시를 만나면 같은 일이 생길 수 있다. 나눠 받는 코드를 직접 짠다면 쓰기 전에 두 가지를 확인한다. 상태 코드가 `206`인지, `Content-Range`가 요청한 범위와 같은지다. 2xx인지만 보면 이 파일처럼 된다.

[`Range`](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/services/s3/conditional.go#L67-L91)를 처리하고 `206`으로 답하도록 고쳤다. Go 표준 라이브러리의 `http.ServeContent`는 쓰지 않았다. 범위가 여럿이면 S3가 지원하지 않는 multipart 본문으로 답하고 오류도 일반 텍스트이기 때문이다.

고치면서 비슷한 문제를 더 찾았다. `aws s3 cp`로 올린 파일은 전송용 청크 헤더가 본문에 섞여 저장됐다. "없을 때만 쓰기"를 뜻하는 `If-None-Match: *`도 무시해서 보호하려던 객체를 덮어썼다. 지금은 같은 키에 조건부 쓰기 16개를 동시에 보내면 하나만 `200`이고 나머지 15개는 `412`다.

이전 버전에서 청크 헤더와 함께 저장된 객체는 여전히 깨져 있으므로 다시 올려야 한다.

## 페이지마다 키가 하나씩 사라졌다

객체 10,000개가 든 버킷을 `ListObjectsV2`로 끝까지 넘기면 9,991개가 나왔다.

한 페이지에 다 담지 못하면 서버는 이어받기 토큰을 준다. DevCloud는 이 토큰에 아직 보내지 않은 첫 키를 넣었다. 다음 요청에서는 토큰의 키 다음부터 보냈다. 두 동작이 겹치면서 페이지 경계마다 키가 하나씩 빠졌다. 페이지 10개면 경계가 9개이고 정확히 9개가 사라졌다.

동작만 짧게 옮긴 Python 코드다. 실제 구현은 Go다.

```python
def page(keys, token, size):
    rest = [k for k in keys if k > token]      # 토큰 "다음"부터 보낸다
    following = rest[size] if len(rest) > size else None
    return rest[:size], following              # 토큰은 "아직 보내지 않은" 첫 키
```

키를 고르는 줄과 토큰을 만드는 줄은 따로 보면 각각 맞다. 토큰에 다음 키를 담는 설계도, 토큰보다 큰 키를 고르는 설계도 있다. 함께 쓰면 틀린다. 토큰을 이번 페이지의 마지막 키(`rest[size - 1]`)로 바꿔 고쳤다. 10,000개를 1,000개씩 넘기면 고치기 전에는 9,991개, 고친 뒤에는 10,000개가 나온다.

작은 버킷으로 시험하면 페이지가 하나뿐이라 드러나지 않는다. 페이지를 나누는 API를 만든다면 커서가 그 항목을 포함하는지 주석으로 적어 둔다. 그리고 전체를 한 번에 읽은 결과와 끝까지 넘겨 모은 결과를 비교하는 테스트를 둔다.

## 실행하지 않고 성공했다고 답했다

DevCloud의 Step Functions는 실행하지 않은 작업을 성공으로 답했다. 상태 기계를 실행하는 코드가 없는데도 `StartExecution`의 실행 결과가 `SUCCEEDED`로 나왔다. `Fail` 상태 하나만 있는, 반드시 실패해야 하는 정의도 성공했다.

에뮬레이터로 워크플로를 시험하는 사람은 아무것도 실행하지 않은 채 성공했다는 결과를 받는다. 지금은 실행기가 필요한 작업에 `501 NotImplemented`로 답한다. 실행 기능은 여전히 없지만 이제는 없다고 답한다.

반대 방향의 버그도 있었다. 게이트웨이는 응답 본문에 `NotImplemented` 같은 글자가 있으면 구현하지 않은 작업으로 판단했다. 그런데 성공한 응답까지 검사했다. DynamoDB에 `NotImplemented`라는 글자가 든 항목을 저장하고 읽으면 `400` 오류가 나왔다. [본문은 사용자 데이터](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/gateway/router.go#L209-L223)이므로 이제 상태 코드가 400 이상일 때만 본다.

## 테스트는 응답의 형식만 확인했다

이 버그들이 남아 있던 이유는 호환성 테스트가 응답의 형식만 봤기 때문이다. 실제 boto3로 돌리는 이 테스트는 CI에서 매번 통과했다. Step Functions 테스트는 이런 모양이었다.

```python
exec_resp = sfn_client.start_execution(stateMachineArn=sm_arn)
assert "executionArn" in exec_resp
```

이 테스트는 응답에 필드가 있는지만 본다. 실행했는지, 결과가 맞는지는 확인하지 않는다. 게다가 이 단언은 틀린 동작을 요구하고 있었다. `501`로 바꾸자 테스트가 실패했다.

EventBridge와 SNS도 같았다. EventBridge 테스트는 대상이 받은 이벤트에 `Source`와 `Detail`이 있는지 확인했다. 실제 AWS는 `source`와 `detail`로 보낸다. SNS 테스트는 SQS 구독이 본문만 받는다고 단언했다. AWS에서는 따로 설정하지 않으면 메시지가 JSON 봉투에 담겨 온다. 세 테스트 모두 AWS 문서와 어긋나는 응답을 기댓값으로 삼고 있었다.

DevCloud는 호환성 테스트가 확인하는 동작을 1.x 동안 바꾸지 않겠다고 약속했다. 약속대로라면 틀린 응답도 바꿀 수 없다. 그래서 [호환성 정책에 예외](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/docs/compatibility-policy.md)를 추가했다. AWS 같은 제공자의 문서와 어긋나는 응답은 마이너 버전에서 고칠 수 있고 변경 기록에 적는다. 틀린 응답에 맞춰 짠 코드는 어차피 실제 클라우드에서 실패한다.

## 무엇을 단언해야 하나

이 버그들을 잡으려면 테스트가 다음을 확인해야 했다.

- 내용을 비교한다. 내려받은 바이트가 올린 바이트와 같은지 본다. 상태 코드와 길이만으로는 부족하다.
- 경계를 넘긴다. 조각이 둘 이상인 파일, 페이지가 둘 이상인 목록을 쓴다.
- 실패해야 하는 입력을 넣는다. `Fail` 상태뿐인 정의가 성공하면 무언가 잘못된 것이다.
- 기댓값은 문서에서 가져온다. 지금 구현의 출력을 복사해 기댓값으로 삼으면 버그도 함께 복사된다.

마지막 항목은 지키기 어려울 때가 있다. 문서에는 예시가 하나뿐이거나 경계의 동작이 적혀 있지 않은 경우가 많다. 그럴 때는 기댓값 없이도 할 수 있는 검사부터 넣는다.

## 기댓값이 필요 없는 검사

앞의 버그 가운데 상당수는 AWS가 정확히 뭐라고 답하는지 몰라도 잡힌다. 응답 하나를 정답과 비교하는 대신 여러 응답이 서로 맞는지 보면 된다.

- 올린 것을 받으면 같은 바이트여야 한다.
- 페이지를 끝까지 넘겨 모은 키는 올린 키와 같아야 한다.
- "없을 때만 쓰기"를 동시에 여럿 보내면 하나만 성공해야 한다.

이런 검사에는 구현의 출력을 옮겨 적은 기댓값이 없으므로 버그가 기댓값에 함께 들어갈 일도 없다. boto3로 옮기면 다음과 같다. DevCloud의 CI는 boto3 1.43.105를 쓴다. `smoke.py`로 저장하고 `python smoke.py http://localhost:4747`처럼 서버 주소를 넘겨 실행한다. S3를 흉내 내는 다른 서버에도 주소만 바꿔 돌려 볼 수 있다. 현재 디렉터리에 `up.bin`과 `down.bin`을 만들고 버킷은 지우지 않으므로 시험용 서버에만 쓴다.

```python
import os, sys
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.exceptions import ClientError

s3 = boto3.client("s3", endpoint_url=sys.argv[1], region_name="us-east-1",
                  aws_access_key_id="test", aws_secret_access_key="test")
bucket = "smoke-" + os.urandom(4).hex()
s3.create_bucket(Bucket=bucket)

# 1. 조각으로 나눠 받아도 올린 바이트와 같은가
data = os.urandom(20 * 1024 * 1024)
open("up.bin", "wb").write(data)
s3.upload_file("up.bin", bucket, "big")
s3.download_file(bucket, "big", "down.bin")
print("왕복:", open("down.bin", "rb").read() == data)

# 2. 페이지를 넘겨도 키가 모두 나오는가
keys = [f"list/{i:04d}" for i in range(25)]
for key in keys:
    s3.put_object(Bucket=bucket, Key=key, Body=b"x")
pages = s3.get_paginator("list_objects_v2").paginate(
    Bucket=bucket, Prefix="list/", PaginationConfig={"PageSize": 10})
print("목록:", [o["Key"] for p in pages for o in p.get("Contents", [])] == keys)

# 3. 동시에 만들면 하나만 이기는가
def create(i):
    try:
        s3.put_object(Bucket=bucket, Key="lock", Body=str(i).encode(), IfNoneMatch="*")
        return 1
    except ClientError:
        return 0

with ThreadPoolExecutor(16) as pool:
    print("승자:", sum(pool.map(create, range(16))))
```

DevCloud의 두 버전에서 돌린 결과다. 목록 버그는 v1.6.0에서 이미 고쳐져 있었다.

| 검사 | v1.6.0 | v1.7.0 |
|---|---:|---:|
| 왕복 | **False** | True |
| 목록 | True | True |
| 승자 | **16** | 1 |

로컬 에뮬레이터를 고르는 중이라면 지원하는 API 목록과 함께 이런 검사를 몇 개 돌려 보길 권한다. 내 코드에 필요한 규칙을 적고 그것부터 확인하면 된다. 이 검사를 통과한다고 실제 AWS와 같다는 뜻은 아니다. 배포 전에 실제 계정에서 한 번 도는 테스트는 따로 남겨 둬야 한다.

## 정리

에뮬레이터가 오류를 내면 바로 눈에 띄지만 틀린 성공은 실제 환경에 배포한 뒤에야 드러난다. 구현하지 않은 것은 구현하지 않았다고 답해야 한다. DevCloud가 작업마다 구현 깊이를 표시하는 방법은 [Fidelity Manifest 글](/ko/posts/2026/09/29/devcloud-fidelity-manifest-coverage/)에서 다뤘다.

변경 내용은 다음 PR에 있다.

- [#240](https://github.com/skyoo2003/devcloud/pull/240): S3 범위와 조건부 쓰기
- [#224](https://github.com/skyoo2003/devcloud/pull/224): 목록
- [#245](https://github.com/skyoo2003/devcloud/pull/245): Step Functions
- [#223](https://github.com/skyoo2003/devcloud/pull/223): 게이트웨이
