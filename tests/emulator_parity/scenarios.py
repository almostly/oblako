"""The calls parity.py makes against oblako and AWS Emulator, service by service.

Each scenario takes a recorder (parity.Recorder), makes its calls through it, one
step name per call, and leaves cleaning up to ``cleanup``. Names carry the run's
suffix, so a scenario runs against a long-lived oblako without clashing. The error
cases are the point as much as the successes: emulators most often differ in which
error, with which status, a wrong call gets.
"""

from __future__ import annotations

from typing import Any


def _bucket(r) -> str:
    """Return this run's bucket name."""
    return f"parity-{r.suffix}"


def _table(r) -> str:
    """Return this run's table name."""
    return f"parity-{r.suffix}"


def _queue(r, fifo: bool = False) -> str:
    """Return this run's queue name."""
    return f"parity-{r.suffix}" + (".fifo" if fifo else "")


# -----------------------------------------------------------------------------------------------
# S3
# -----------------------------------------------------------------------------------------------
def s3_objects(r) -> None:
    """Buckets and objects: create, put, get, head, list, copy and delete, and misses."""
    s3, b = r.clients["s3"], _bucket(r)
    r("CreateBucket", lambda: s3.create_bucket(Bucket=b))
    r("CreateBucket again (yours, us-east-1)", lambda: s3.create_bucket(Bucket=b))
    r("HeadBucket", lambda: s3.head_bucket(Bucket=b))
    r("HeadBucket missing", lambda: s3.head_bucket(Bucket=b + "-none"))
    r(
        "GetBucketLocation",
        lambda: s3.get_bucket_location(Bucket=b),
        lambda x: {"LocationConstraint": x.get("LocationConstraint")},
    )
    for i, key in enumerate(["a/1.txt", "a/2.txt", "b/3.txt"]):
        r(
            f"PutObject {key}",
            lambda key=key, i=i: s3.put_object(
                Bucket=b,
                Key=key,
                Body=b"x" * (i + 1),
                ContentType="text/plain",
                Metadata={"origin": "parity"},
            ),
        )
    r(
        "GetObject",
        lambda: s3.get_object(Bucket=b, Key="a/2.txt"),
        lambda x: {
            "Body": x.pop("Body").read().decode(),
            "ContentLength": x["ContentLength"],
        },
    )
    r(
        "GetObject range",
        lambda: s3.get_object(Bucket=b, Key="b/3.txt", Range="bytes=1-"),
        lambda x: {
            "Body": x.pop("Body").read().decode(),
            "ContentRange": x.get("ContentRange"),
        },
    )
    r("GetObject missing", lambda: s3.get_object(Bucket=b, Key="none"))
    r("GetObject missing bucket", lambda: s3.get_object(Bucket=b + "-none", Key="a"))
    r(
        "HeadObject",
        lambda: s3.head_object(Bucket=b, Key="a/1.txt"),
        lambda x: {"Metadata": x.get("Metadata"), "ContentType": x.get("ContentType")},
    )
    r("HeadObject missing", lambda: s3.head_object(Bucket=b, Key="none"))
    r(
        "ListObjectsV2",
        lambda: s3.list_objects_v2(Bucket=b),
        lambda x: {
            "KeyCount": x.get("KeyCount"),
            "Keys": [o["Key"] for o in x.get("Contents", [])],
        },
    )
    r(
        "ListObjectsV2 prefix and delimiter",
        lambda: s3.list_objects_v2(Bucket=b, Delimiter="/"),
        lambda x: {"Prefixes": [p["Prefix"] for p in x.get("CommonPrefixes", [])]},
    )
    first = r(
        "ListObjectsV2 page 1",
        lambda: s3.list_objects_v2(Bucket=b, MaxKeys=2),
        lambda x: {"IsTruncated": x.get("IsTruncated"), "KeyCount": x.get("KeyCount")},
    )
    if first and first.get("NextContinuationToken"):
        token = first["NextContinuationToken"]
        r(
            "ListObjectsV2 page 2",
            lambda: s3.list_objects_v2(Bucket=b, MaxKeys=2, ContinuationToken=token),
            lambda x: {"Keys": [o["Key"] for o in x.get("Contents", [])]},
        )
    r(
        "ListObjects (v1)",
        lambda: s3.list_objects(Bucket=b, Prefix="a/"),
        lambda x: {"Keys": [o["Key"] for o in x.get("Contents", [])]},
    )
    r(
        "CopyObject",
        lambda: s3.copy_object(
            Bucket=b, Key="c/copy.txt", CopySource={"Bucket": b, "Key": "a/1.txt"}
        ),
    )
    r(
        "CopyObject missing source",
        lambda: s3.copy_object(
            Bucket=b, Key="c/none.txt", CopySource={"Bucket": b, "Key": "none"}
        ),
    )
    r(
        "PutObjectTagging",
        lambda: s3.put_object_tagging(
            Bucket=b,
            Key="a/1.txt",
            Tagging={"TagSet": [{"Key": "team", "Value": "data"}]},
        ),
    )
    r(
        "GetObjectTagging",
        lambda: s3.get_object_tagging(Bucket=b, Key="a/1.txt"),
        lambda x: {"TagSet": x.get("TagSet")},
    )
    r("DeleteBucket not empty", lambda: s3.delete_bucket(Bucket=b))
    r("DeleteObject missing (no error)", lambda: s3.delete_object(Bucket=b, Key="none"))
    r(
        "DeleteObjects",
        lambda: s3.delete_objects(
            Bucket=b,
            Delete={
                "Objects": [{"Key": "a/1.txt"}, {"Key": "a/2.txt"}, {"Key": "none"}]
            },
        ),
        lambda x: {"Deleted": sorted(d["Key"] for d in x.get("Deleted", []))},
    )
    r(
        "ListBuckets",
        lambda: s3.list_buckets(),
        lambda x: {"has the bucket": any(i["Name"] == b for i in x.get("Buckets", []))},
    )


def s3_multipart(r) -> None:
    """A multipart upload, and completing one with a part it never got."""
    s3, b = r.clients["s3"], _bucket(r)
    r("CreateBucket", lambda: s3.create_bucket(Bucket=b))
    up = r(
        "CreateMultipartUpload", lambda: s3.create_multipart_upload(Bucket=b, Key="big")
    )
    if not up:
        return
    uid = up["UploadId"]
    part = r(
        "UploadPart",
        lambda: s3.upload_part(
            Bucket=b,
            Key="big",
            UploadId=uid,
            PartNumber=1,
            Body=b"p" * (5 * 1024 * 1024),
        ),
    )
    r(
        "ListParts",
        lambda: s3.list_parts(Bucket=b, Key="big", UploadId=uid),
        lambda x: {"Parts": [p["PartNumber"] for p in x.get("Parts", [])]},
    )
    r(
        "ListMultipartUploads",
        lambda: s3.list_multipart_uploads(Bucket=b),
        lambda x: {"Keys": [u["Key"] for u in x.get("Uploads", [])]},
    )
    r(
        "CompleteMultipartUpload with an unknown part",
        lambda: s3.complete_multipart_upload(
            Bucket=b,
            Key="big",
            UploadId=uid,
            MultipartUpload={"Parts": [{"PartNumber": 2, "ETag": '"0"'}]},
        ),
    )
    if part:
        r(
            "CompleteMultipartUpload",
            lambda: s3.complete_multipart_upload(
                Bucket=b,
                Key="big",
                UploadId=uid,
                MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": part["ETag"]}]},
            ),
        )
        r(
            "HeadObject of the upload",
            lambda: s3.head_object(Bucket=b, Key="big"),
            lambda x: {"ContentLength": x["ContentLength"]},
        )
    r(
        "AbortMultipartUpload unknown",
        lambda: s3.abort_multipart_upload(Bucket=b, Key="big", UploadId="none"),
    )


def s3_versioning(r) -> None:
    """Versioning: two versions of a key, a delete marker, and listing versions."""
    s3, b = r.clients["s3"], _bucket(r)
    r("CreateBucket", lambda: s3.create_bucket(Bucket=b))
    r(
        "GetBucketVersioning (never set)",
        lambda: s3.get_bucket_versioning(Bucket=b),
        lambda x: {"Status": x.get("Status")},
    )
    r(
        "PutBucketVersioning",
        lambda: s3.put_bucket_versioning(
            Bucket=b, VersioningConfiguration={"Status": "Enabled"}
        ),
    )
    r("PutObject v1", lambda: s3.put_object(Bucket=b, Key="k", Body=b"1"))
    r("PutObject v2", lambda: s3.put_object(Bucket=b, Key="k", Body=b"2"))
    r(
        "DeleteObject (marker)",
        lambda: s3.delete_object(Bucket=b, Key="k"),
        lambda x: {"DeleteMarker": x.get("DeleteMarker")},
    )
    r("GetObject after delete", lambda: s3.get_object(Bucket=b, Key="k"))
    r(
        "ListObjectVersions",
        lambda: s3.list_object_versions(Bucket=b),
        lambda x: {
            "Versions": len(x.get("Versions", [])),
            "DeleteMarkers": len(x.get("DeleteMarkers", [])),
        },
    )


# -----------------------------------------------------------------------------------------------
# DynamoDB
# -----------------------------------------------------------------------------------------------
def _create_table(r) -> Any:
    """Create this run's table (pk, sk) and wait for it."""
    ddb, t = r.clients["dynamodb"], _table(r)
    made = r(
        "CreateTable",
        lambda: ddb.create_table(
            TableName=t,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "N"},
            ],
        ),
    )
    if made:
        ddb.get_waiter("table_exists").wait(
            TableName=t, WaiterConfig={"Delay": 1, "MaxAttempts": 30}
        )
    return made


def dynamodb_items(r) -> None:
    """Tables and items: create, put, get, update, query, scan, delete, and misses."""
    ddb, t = r.clients["dynamodb"], _table(r)
    if not _create_table(r):
        return
    r(
        "CreateTable again",
        lambda: ddb.create_table(
            TableName=t,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
        ),
    )
    r(
        "DescribeTable",
        lambda: ddb.describe_table(TableName=t),
        lambda x: {
            "TableStatus": x["Table"]["TableStatus"],
            "BillingMode": x["Table"].get("BillingModeSummary", {}).get("BillingMode"),
        },
    )
    r("DescribeTable missing", lambda: ddb.describe_table(TableName=t + "-none"))
    for i in range(1, 6):
        r(
            f"PutItem {i}",
            lambda i=i: ddb.put_item(
                TableName=t,
                Item={
                    "pk": {"S": "u-1" if i <= 3 else "u-2"},
                    "sk": {"N": str(i)},
                    "page": {"S": f"/p{i}"},
                    "tags": {"SS": ["a", "b"]},
                },
            ),
        )
    r(
        "GetItem",
        lambda: ddb.get_item(TableName=t, Key={"pk": {"S": "u-1"}, "sk": {"N": "2"}}),
        lambda x: {"Item": x.get("Item")},
    )
    r(
        "GetItem missing (no Item)",
        lambda: ddb.get_item(TableName=t, Key={"pk": {"S": "none"}, "sk": {"N": "1"}}),
    )
    r(
        "GetItem wrong key type",
        lambda: ddb.get_item(TableName=t, Key={"pk": {"S": "u-1"}, "sk": {"S": "2"}}),
    )
    r(
        "PutItem condition fails",
        lambda: ddb.put_item(
            TableName=t,
            Item={"pk": {"S": "u-1"}, "sk": {"N": "1"}},
            ConditionExpression="attribute_not_exists(pk)",
        ),
    )
    r(
        "UpdateItem ALL_NEW",
        lambda: ddb.update_item(
            TableName=t,
            Key={"pk": {"S": "u-1"}, "sk": {"N": "1"}},
            UpdateExpression="SET views = if_not_exists(views, :z) + :one",
            ExpressionAttributeValues={":z": {"N": "0"}, ":one": {"N": "1"}},
            ReturnValues="ALL_NEW",
        ),
        lambda x: {"views": x["Attributes"].get("views")},
    )
    r(
        "Query",
        lambda: ddb.query(
            TableName=t,
            KeyConditionExpression="pk = :p AND sk > :s",
            ExpressionAttributeValues={":p": {"S": "u-1"}, ":s": {"N": "1"}},
        ),
        lambda x: {"Count": x["Count"], "ScannedCount": x["ScannedCount"]},
    )
    r(
        "Query page",
        lambda: ddb.query(
            TableName=t,
            KeyConditionExpression="pk = :p",
            ExpressionAttributeValues={":p": {"S": "u-1"}},
            Limit=2,
        ),
        lambda x: {"Count": x["Count"], "LastEvaluatedKey": x.get("LastEvaluatedKey")},
    )
    r(
        "Query bad key condition",
        lambda: ddb.query(
            TableName=t,
            KeyConditionExpression="page = :p",
            ExpressionAttributeValues={":p": {"S": "/p1"}},
        ),
    )
    r(
        "Scan with filter",
        lambda: ddb.scan(
            TableName=t,
            FilterExpression="sk >= :s",
            ExpressionAttributeValues={":s": {"N": "4"}},
        ),
        lambda x: {"Count": x["Count"], "ScannedCount": x["ScannedCount"]},
    )
    r(
        "BatchGetItem",
        lambda: ddb.batch_get_item(
            RequestItems={
                t: {
                    "Keys": [
                        {"pk": {"S": "u-1"}, "sk": {"N": "1"}},
                        {"pk": {"S": "u-9"}, "sk": {"N": "1"}},
                    ]
                }
            }
        ),
        lambda x: {"found": len(x["Responses"].get(t, []))},
    )
    r(
        "TransactWriteItems cancelled",
        lambda: ddb.transact_write_items(
            TransactItems=[
                {
                    "Put": {
                        "TableName": t,
                        "Item": {"pk": {"S": "u-3"}, "sk": {"N": "1"}},
                    }
                },
                {
                    "ConditionCheck": {
                        "TableName": t,
                        "Key": {"pk": {"S": "u-1"}, "sk": {"N": "1"}},
                        "ConditionExpression": "attribute_not_exists(pk)",
                    }
                },
            ]
        ),
    )
    r(
        "DeleteItem ALL_OLD",
        lambda: ddb.delete_item(
            TableName=t,
            Key={"pk": {"S": "u-2"}, "sk": {"N": "5"}},
            ReturnValues="ALL_OLD",
        ),
        lambda x: {"had": "Attributes" in x},
    )
    r(
        "ListTables",
        lambda: ddb.list_tables(),
        lambda x: {"has the table": t in x.get("TableNames", [])},
    )


# -----------------------------------------------------------------------------------------------
# SQS
# -----------------------------------------------------------------------------------------------
def sqs_messages(r) -> None:
    """Standard queues: create, send, receive, change visibility, delete, and misses."""
    sqs = r.clients["sqs"]
    made = r(
        "CreateQueue",
        lambda: sqs.create_queue(
            QueueName=_queue(r), Attributes={"VisibilityTimeout": "30"}
        ),
    )
    if not made:
        return
    url = made["QueueUrl"]
    r(
        "CreateQueue again, other attributes",
        lambda: sqs.create_queue(
            QueueName=_queue(r), Attributes={"VisibilityTimeout": "60"}
        ),
    )
    r("GetQueueUrl", lambda: sqs.get_queue_url(QueueName=_queue(r)))
    r("GetQueueUrl missing", lambda: sqs.get_queue_url(QueueName=_queue(r) + "-none"))
    r(
        "SendMessage",
        lambda: sqs.send_message(
            QueueUrl=url,
            MessageBody="hello",
            MessageAttributes={
                "kind": {"DataType": "String", "StringValue": "greeting"}
            },
        ),
    )
    r(
        "SendMessageBatch, one too long",
        lambda: sqs.send_message_batch(
            QueueUrl=url,
            Entries=[
                {"Id": "1", "MessageBody": "one"},
                {"Id": "2", "MessageBody": "x" * 262145},
            ],
        ),
    )
    r(
        "SendMessageBatch",
        lambda: sqs.send_message_batch(
            QueueUrl=url,
            Entries=[
                {"Id": "1", "MessageBody": "one"},
                {"Id": "2", "MessageBody": "two"},
            ],
        ),
        lambda x: {
            "Successful": len(x.get("Successful", [])),
            "Failed": len(x.get("Failed", [])),
        },
    )
    got = r(
        "ReceiveMessage",
        lambda: sqs.receive_message(
            QueueUrl=url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=1,
            MessageAttributeNames=["All"],
            MessageSystemAttributeNames=["All"],
        ),
        lambda x: {"Bodies": sorted(m["Body"] for m in x.get("Messages", []))},
    )
    messages = (got or {}).get("Messages", [])
    if messages:
        handle = messages[0]["ReceiptHandle"]
        r(
            "ChangeMessageVisibility",
            lambda: sqs.change_message_visibility(
                QueueUrl=url, ReceiptHandle=handle, VisibilityTimeout=0
            ),
        )
        r(
            "DeleteMessage",
            lambda: sqs.delete_message(QueueUrl=url, ReceiptHandle=handle),
        )
    r(
        "DeleteMessage bad handle",
        lambda: sqs.delete_message(QueueUrl=url, ReceiptHandle="none"),
    )
    r(
        "GetQueueAttributes",
        lambda: sqs.get_queue_attributes(
            QueueUrl=url,
            AttributeNames=["VisibilityTimeout", "DelaySeconds", "QueueArn"],
        ),
        lambda x: {"VisibilityTimeout": x["Attributes"].get("VisibilityTimeout")},
    )
    r(
        "SetQueueAttributes bad value",
        lambda: sqs.set_queue_attributes(
            QueueUrl=url, Attributes={"VisibilityTimeout": "99999"}
        ),
    )
    r(
        "ListQueues prefix",
        lambda: sqs.list_queues(QueueNamePrefix=_queue(r)),
        lambda x: {"count": len(x.get("QueueUrls", []))},
    )
    r("PurgeQueue", lambda: sqs.purge_queue(QueueUrl=url))


def sqs_fifo(r) -> None:
    """FIFO queues: a missing group id, deduplication, and order."""
    sqs = r.clients["sqs"]
    made = r(
        "CreateQueue FIFO",
        lambda: sqs.create_queue(
            QueueName=_queue(r, fifo=True),
            Attributes={"FifoQueue": "true", "ContentBasedDeduplication": "true"},
        ),
    )
    r(
        "CreateQueue FIFO without the suffix",
        lambda: sqs.create_queue(
            QueueName=_queue(r) + "-plain", Attributes={"FifoQueue": "true"}
        ),
    )
    if not made:
        return
    url = made["QueueUrl"]
    r(
        "SendMessage without MessageGroupId",
        lambda: sqs.send_message(QueueUrl=url, MessageBody="a"),
    )
    for body in ["1", "2", "2", "3"]:
        r(
            f"SendMessage {body}",
            lambda body=body: sqs.send_message(
                QueueUrl=url, MessageBody=body, MessageGroupId="g"
            ),
        )
    r(
        "ReceiveMessage",
        lambda: sqs.receive_message(
            QueueUrl=url, MaxNumberOfMessages=10, WaitTimeSeconds=1
        ),
        lambda x: {"Bodies": [m["Body"] for m in x.get("Messages", [])]},
    )


SCENARIOS = {
    "s3": [
        ("objects", s3_objects),
        ("multipart", s3_multipart),
        ("versioning", s3_versioning),
    ],
    "dynamodb": [("items", dynamodb_items)],
    "sqs": [("messages", sqs_messages), ("fifo", sqs_fifo)],
}


# -----------------------------------------------------------------------------------------------
# Cleaning up
# -----------------------------------------------------------------------------------------------
def cleanup(service: str, r) -> None:
    """Delete what a scenario made, quietly: it isn't part of the comparison."""
    try:
        if service == "s3":
            s3, b = r.clients["s3"], _bucket(r)
            for page in s3.get_paginator("list_object_versions").paginate(Bucket=b):
                for v in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]:
                    s3.delete_object(Bucket=b, Key=v["Key"], VersionId=v["VersionId"])
            for u in s3.list_multipart_uploads(Bucket=b).get("Uploads", []):
                s3.abort_multipart_upload(
                    Bucket=b, Key=u["Key"], UploadId=u["UploadId"]
                )
            s3.delete_bucket(Bucket=b)
        elif service == "dynamodb":
            r.clients["dynamodb"].delete_table(TableName=_table(r))
        elif service == "sqs":
            sqs = r.clients["sqs"]
            for name in (_queue(r), _queue(r, fifo=True)):
                try:
                    sqs.delete_queue(
                        QueueUrl=sqs.get_queue_url(QueueName=name)["QueueUrl"]
                    )
                except Exception:
                    pass
    except Exception:
        pass
