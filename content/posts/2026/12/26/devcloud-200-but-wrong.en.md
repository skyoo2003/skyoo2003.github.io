---
title: "200 but Wrong: Compatibility Tests That Expected the Wrong Response"
description: "Downloads that grew, keys missing from listings, and jobs reported as successful without running: bugs in the local AWS emulator DevCloud, and why tests that checked only the shape of a response let them pass."
date: 2026-12-26T15:00:00+09:00
tags: [go, devcloud, aws, testing, s3]
---

I downloaded a 20 MiB file with boto3. There was no error, and the file on disk was 37,748,736 bytes.

DevCloud is a server that imitates AWS APIs on your machine. My [post on boto3 compatibility](/en/posts/2026/04/19/local-aws-emulator-boto3-compatibility/) looked at 28 failing tests. This one is about bugs in places where the tests passed. The code is from [`7636e29`](https://github.com/skyoo2003/devcloud/tree/7636e297b28b33c8f66a02ce440fb99af438edc5), v1.7.0.

## Why 20 MiB became 36 MiB

The file grew because DevCloud's S3 ignored the `Range` header. 37,748,736 bytes is exactly 36 MiB.

`download_file` in boto3 splits a large file into [parts of 8 MiB by default](https://docs.aws.amazon.com/boto3/latest/reference/customizations/s3.html) and fetches them at the same time. Each request names its part in a `Range` header, and boto3 writes what it receives at the same position in the file. A 20 MiB file has three parts, starting at 0, 8, and 16 MiB.

DevCloud's S3 did not read `Range`. It answered all three requests with the full 20 MiB and a `200`, and boto3 wrote each answer at its position. The last part wrote 20 MiB starting at 16 MiB, so the file ended at 36 MiB.

| Requested range | Should receive | Received | Written to |
|---|---:|---:|---|
| 0–8 MiB | 8 MiB | 20 MiB | 0–20 MiB |
| 8–16 MiB | 8 MiB | 20 MiB | 8–28 MiB |
| 16–20 MiB | 4 MiB | 20 MiB | 16–**36 MiB** |

The receiving side has something to check too. In HTTP, a server [may ignore](https://www.rfc-editor.org/rfc/rfc9110#section-14.2) `Range`. It then sends the whole content with `200` instead of `206`. The same thing can happen with any server or proxy that does not support range requests. If you write your own code to download in parts, check two things before you write to the file: the status is `206`, and `Content-Range` matches the range you asked for. If you only check for a 2xx status, you get a file like this one.

I fixed DevCloud to handle [`Range`](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/services/s3/conditional.go#L67-L91) and answer `206`. I did not use `http.ServeContent` from the Go standard library. For several ranges it answers with a multipart body, which S3 does not support, and its errors are plain text.

While fixing this I found similar problems. Files uploaded with `aws s3 cp` were stored with the chunk headers used for the transfer mixed into the content. DevCloud also ignored `If-None-Match: *`, which means "write only if it does not exist", and overwrote the object it was meant to protect. Now, if you send 16 conditional writes to the same key at once, one gets `200` and the other 15 get `412`.

Objects that an older version stored with chunk headers are still broken, so you have to upload them again.

## One key vanished at every page boundary

Paging through a bucket of 10,000 objects with `ListObjectsV2` returned 9,991.

When a listing does not fit on one page, the server hands out a continuation token. DevCloud put the first key it had not sent yet into the token. On the next request it sent the keys after the one in the token. Together, the two lost one key at every page boundary. Ten pages have nine boundaries, and exactly nine keys were missing.

This Python code shows only the behavior. The real implementation is in Go.

```python
def page(keys, token, size):
    rest = [k for k in keys if k > token]      # send the keys *after* the token
    following = rest[size] if len(rest) > size else None
    return rest[:size], following              # the token is the first key *not sent*
```

The line that picks the keys and the line that makes the token are each fine alone. Some designs put the next key in the token, and some select keys greater than the token. Used together, they are wrong. I fixed it by making the token the last key of the current page (`rest[size - 1]`). Paging through 10,000 keys 1,000 at a time gives 9,991 before the fix and 10,000 after it.

A test with a small bucket has only one page, so it never shows the bug. If you build an API with pages, write a comment that says whether the cursor includes the item it names. Then add a test that compares reading everything at once with collecting every page.

## It reported success without running anything

DevCloud's Step Functions reported success for work it never ran. It had no code to execute a state machine, yet the execution started by `StartExecution` came back as `SUCCEEDED`. Even a definition with nothing but a `Fail` state, which must fail, succeeded.

Someone testing a workflow on the emulator would be told that it succeeded when nothing had run. Operations that need an executor now answer `501 NotImplemented`. DevCloud still cannot run state machines, but now it says so.

There was a bug in the other direction as well. The gateway treated an operation as unimplemented when the response body contained text such as `NotImplemented`. It applied that check to successful responses too. If you stored an item containing the text `NotImplemented` in DynamoDB and read it back, you got a `400` error. [The body is user data](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/gateway/router.go#L209-L223), so the gateway now looks at it only when the status is 400 or higher.

## The tests checked only the shape of the response

These bugs survived because the compatibility tests looked only at the shape of each response. The tests run real boto3, and they passed in CI every time. The Step Functions test looked like this.

```python
exec_resp = sfn_client.start_execution(stateMachineArn=sm_arn)
assert "executionArn" in exec_resp
```

It checks that a field is present. It does not check that anything ran or that the result is right. The assertion even required the wrong behavior. When I changed the answer to `501`, the test failed.

EventBridge and SNS had the same problem. The EventBridge test checked that the event a target received had `Source` and `Detail`. Real AWS sends `source` and `detail`. The SNS test asserted that an SQS subscription receives only the message body. In AWS, unless you configure it otherwise, the message arrives in a JSON envelope. All three tests expected a response that contradicts the AWS documentation.

DevCloud promises not to change, during 1.x, any behavior that its compatibility tests check. Taken literally, that promise also protects wrong responses. So I added [an exception to the compatibility policy](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/docs/compatibility-policy.md). A response that contradicts the documentation of a provider such as AWS can be fixed in a minor version, and the fix goes in the changelog. Code written to fit a wrong response fails on the real cloud anyway.

## What to assert

To catch these bugs, the tests had to do the following.

- Compare the content. Check that the downloaded bytes equal the uploaded bytes. The status code and the length are not enough.
- Cross the boundaries. Use a file with at least two parts and a listing with at least two pages.
- Send input that must fail. If a definition with only a `Fail` state succeeds, something is wrong.
- Take expected values from the documentation. If you copy them from the output of the current implementation, you copy its bugs too.

The last one can be hard to follow. Documentation often has a single example, or says nothing about what happens at a boundary. In that case, start with checks that need no expected value.

## Checks that need no expected value

You can catch many of the bugs above without knowing exactly what AWS answers. Instead of comparing one response with a known answer, check that several responses agree with each other.

- What you download must be the bytes you uploaded.
- The keys collected from every page must be the keys you uploaded.
- When several "write only if it does not exist" requests arrive at once, only one may succeed.

These checks have no expected values copied from an implementation, so a bug cannot end up in them. Here they are in boto3. DevCloud's CI uses boto3 1.43.105. Save the code as `smoke.py` and pass the server address, as in `python smoke.py http://localhost:4747`. You can point it at any other server that imitates S3. It creates `up.bin` and `down.bin` in the current directory and does not delete its bucket, so use it only on a test server.

```python
import os, sys
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.exceptions import ClientError

s3 = boto3.client("s3", endpoint_url=sys.argv[1], region_name="us-east-1",
                  aws_access_key_id="test", aws_secret_access_key="test")
bucket = "smoke-" + os.urandom(4).hex()
s3.create_bucket(Bucket=bucket)

# 1. Does a download in parts return the uploaded bytes?
data = os.urandom(20 * 1024 * 1024)
open("up.bin", "wb").write(data)
s3.upload_file("up.bin", bucket, "big")
s3.download_file(bucket, "big", "down.bin")
print("round trip:", open("down.bin", "rb").read() == data)

# 2. Does paging return every key?
keys = [f"list/{i:04d}" for i in range(25)]
for key in keys:
    s3.put_object(Bucket=bucket, Key=key, Body=b"x")
pages = s3.get_paginator("list_objects_v2").paginate(
    Bucket=bucket, Prefix="list/", PaginationConfig={"PageSize": 10})
print("listing:", [o["Key"] for p in pages for o in p.get("Contents", [])] == keys)

# 3. Does only one concurrent create win?
def create(i):
    try:
        s3.put_object(Bucket=bucket, Key="lock", Body=str(i).encode(), IfNoneMatch="*")
        return 1
    except ClientError:
        return 0

with ThreadPoolExecutor(16) as pool:
    print("winners:", sum(pool.map(create, range(16))))
```

These are the results on two versions of DevCloud. The listing bug was already fixed in v1.6.0.

| Check | v1.6.0 | v1.7.0 |
|---|---:|---:|
| Round trip | **False** | True |
| Listing | True | True |
| Winners | **16** | 1 |

If you are choosing a local emulator, I recommend running a few checks like these as well as reading its list of supported APIs. Write down the rules your code depends on and check those first. Passing them does not mean that the emulator behaves like AWS. Keep a separate test that runs once against a real account before you deploy.

## Wrapping up

You notice right away when an emulator returns an error. A wrong success shows up only after you deploy to the real environment. An emulator should say so when it has not implemented something. The [Fidelity Manifest post](/en/posts/2026/09/29/devcloud-fidelity-manifest-coverage/) covers how DevCloud marks how deeply each operation is implemented.

The changes are in these PRs.

- [#240](https://github.com/skyoo2003/devcloud/pull/240): S3 ranges and conditional writes
- [#224](https://github.com/skyoo2003/devcloud/pull/224): listings
- [#245](https://github.com/skyoo2003/devcloud/pull/245): Step Functions
- [#223](https://github.com/skyoo2003/devcloud/pull/223): the gateway
