# Fidelity against AWS's recorded tests

AWS publishes the [AWS Emulator evaluation suite](https://github.com/aws/aws-emulator-evaluation-suite)
(CC0): about 70,000 tests recorded against real AWS accounts. A *wire* test replays a
scenario's HTTP requests and grades each answer against AWS's own: the status, the error
code and message, and the fields AWS returned. AWS scores its own AWS Emulator on the
suite with each release.

We ran the suite's wire tests for the three services oblako's nightly comparison covers
against oblako, and set the result beside AWS Emulator's published score on the same
suite version.

| Service | Wire tests | oblako passes | AWS Emulator 1.0.1338 passes |
|:---|---:|---:|---:|
| S3 | 809 | 5 (0.6%) | 521 (64%) |
| DynamoDB | 1,057 | 213 (20%) | 930 (88%) |
| SQS | 94 | 5 (5%) | 65 (69%) |

Suite commit `f50b34c`, December 2026. oblako was reached through its IAM gateway
(port 8019) with the `oblako` profile's keys, the only way to give the suite one
endpoint for every service. Four tests ran at a time against one oblako, not each
against a fresh one as the suite advises. Read the figures as a measure of the work
ahead, not as a verdict: a test passes only when every step does, so one missing setup
call fails all of a test's later steps.

## What fails, and what would fix the most

**S3.** 535 of the 804 failing tests stop in their *setup*, before the behavior they
test, on a call oblako's S3 (S3Proxy) doesn't implement:

| Setup call | Tests it stops | oblako answers |
|:---|---:|:---|
| `PutPublicAccessBlock` | 320 | 501 Not Implemented |
| `PutBucketVersioning` | 74 | 501 |
| `CreateBucket` with `x-amz-object-ownership` or `x-amz-bucket-object-lock-enabled` | ~40 | 501 |
| `CreateBucket` for a directory bucket (`Location`/`DataRedundancy`) | ~14 | 500 |
| `PutBucketLifecycleConfiguration`, `PutBucketMetricsConfiguration` | 15 | 501 |

Storing a public access block (it changes nothing on a local endpoint) would let 320
tests reach their real subject; versioning is the larger, real gap.

**DynamoDB.** 371 of the 844 failing tests differ only in an error *message*, with the
right status and code: DynamoDB Local's wording, not AWS's. 26 more differ in nothing
the runner classifies. The rest differ in error codes, statuses or fields; a few tables
(13) stop at `DescribeContinuousBackups`.

**SQS** (served by moto). `SetQueueAttributes` and `SendMessage` accept values AWS
refuses (10 and 3 tests), some refusals come back as 500, `CreateQueue` differs in
attribute validation, and `ReceiptHandleIsInvalid` has status 400, not 404.

## Since

- **S3:** oblako stores public access blocks, so the 320 tests that set one up reach
  what they test, and object writes and reads carry `x-amz-server-side-encryption`
  and `Accept-Ranges` as S3's do: 535 setup blockers became 220.
- **SQS:** a front over moto (:8025) gives AWS's refusals and codes. Measured
  against moto in the suite's account (`000000000000`, so queue ARNs and URLs
  match), SQS passes 24 of 98 tests through it, against 9 on moto alone, and 836
  of 1,129 steps, against 667.

## Run it

```sh
git clone https://github.com/aws/aws-emulator-evaluation-suite && cd aws-emulator-evaluation-suite
uv sync --locked --extra checks
oblako up s3 dynamodb moto iam-gateway
# the oblako profile's keys, in the runner's key-file format
printf 'aws_access_key_id=%s\naws_secret_access_key=%s\n' \
  "$(aws configure get aws_access_key_id --profile oblako)" \
  "$(aws configure get aws_secret_access_key --profile oblako)" > oblako_credentials
uv run fidelity-tests-runner run wire/sqs/sqs-batch-message-operations.json \
  --endpoint http://localhost:8019 --credentials-file oblako_credentials --report report.json
```

`uv run fidelity-tests-runner summarize <reports dir> --by-service` totals a directory of
reports. AWS Emulator's own per-test outcomes are each release's `scores.json.gz`.
