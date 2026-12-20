"""Unit tests: the SQS front's refusals, as AWS recorded them (no moto needed).

Each expected code and message is AWS's own, from the AWS Emulator evaluation
suite's recordings (see docs/fidelity.md).
"""

import json

import httpx
import pytest
from starlette.testclient import TestClient

from oblako.engines.sqs_front.app import (
    Refusal,
    _finish,
    check_attributes,
    check_batch,
    check_message,
    check_queue_name,
    check_queue_url,
    check_tags,
    create_app,
)

ACCOUNT = "123456789012"
URL = f"http://localhost:8025/{ACCOUNT}/jobs"


def refused(call, *args, **kwargs) -> Refusal:
    with pytest.raises(Refusal) as err:
        call(*args, **kwargs)
    return err.value


# -----------------------------------------------------------------------------
# Queue attributes, names and tags
# -----------------------------------------------------------------------------
@pytest.mark.parametrize(
    "attributes, code, message",
    [
        (
            {"VisibilityTimeout": "99999"},
            "InvalidAttributeValue",
            "Invalid value for the parameter VisibilityTimeout.",
        ),
        (
            {"MessageRetentionPeriod": "59", "MaximumMessageSize": "1023"},
            "InvalidAttributeValue",
            "Invalid value for the parameter MessageRetentionPeriod.",
        ),
        ({"Bogus": "1"}, "InvalidAttributeName", "Unknown Attribute Bogus."),
        # a FIFO-only attribute is unknown on a standard queue
        (
            {"ContentBasedDeduplication": "true"},
            "InvalidAttributeName",
            "Unknown Attribute ContentBasedDeduplication.",
        ),
        (
            {"RedrivePolicy": "not-json"},
            "InvalidAttributeValue",
            "Invalid value for the parameter RedrivePolicy. Reason: Redrive policy is "
            "not a valid JSON map.",
        ),
        (
            {"SqsManagedSseEnabled": "maybe"},
            "InvalidAttributeValue",
            "Invalid value for the parameter SqsManagedSseEnabled.",
        ),
    ],
)
def test_standard_queue_attributes_are_refused_as_aws_does(attributes, code, message):
    err = refused(check_attributes, attributes, fifo=False, creating=True)
    assert (err.code, err.message, err.status) == (code, message, 400)


def test_valid_attributes_pass():
    check_attributes(
        {"VisibilityTimeout": "43200", "DelaySeconds": "0", "Policy": "{}"},
        fifo=False,
        creating=True,
    )
    check_attributes(
        {"FifoQueue": "true", "DeduplicationScope": "messageGroup"},
        fifo=True,
        creating=True,
    )


def test_fifo_attribute_rules():
    err = refused(
        check_attributes, {"DeduplicationScope": "group"}, fifo=True, creating=True
    )
    assert err.message.endswith("DeduplicationScope. Reason: not a supported value.")
    err = refused(check_attributes, {"FifoQueue": "false"}, fifo=True, creating=False)
    assert err.message.endswith("Reason: Modifying queue type is not supported.")
    # the queue's throughput limit is per message group: its scope can't be the queue
    err = refused(
        check_attributes,
        {"DeduplicationScope": "queue"},
        fifo=True,
        creating=False,
        current={"FifoThroughputLimit": "perMessageGroupId"},
    )
    assert "DeduplicationScope must be messageGroup" in err.message


def test_redrive_policy_needs_a_count_in_range_and_a_queue():
    arn = f"arn:aws:sqs:us-east-1:{ACCOUNT}:dlq"
    err = refused(
        check_attributes,
        {
            "RedrivePolicy": json.dumps(
                {"deadLetterTargetArn": arn, "maxReceiveCount": 0}
            )
        },
        fifo=False,
        creating=False,
    )
    assert "Invalid value for maxReceiveCount: 0" in err.message
    assert err.code == "InvalidParameterValueException"
    err = refused(
        check_attributes,
        {
            "RedrivePolicy": json.dumps(
                {"deadLetterTargetArn": arn, "maxReceiveCount": 3}
            )
        },
        fifo=False,
        creating=False,
        queue_exists=lambda _arn: False,
    )
    assert err.message.endswith("Reason: Dead letter target does not exist.")


def test_policy_limits_differ_between_create_and_set():
    policy = json.dumps({"Statement": [{"Effect": "Allow"}] * 21})
    created = refused(check_attributes, {"Policy": policy}, fifo=False, creating=True)
    updated = refused(check_attributes, {"Policy": policy}, fifo=False, creating=False)
    assert (created.code, created.status) == ("InvalidParameterValueException", 400)
    assert (updated.code, updated.status) == ("OverLimit", 403)


def test_queue_names_and_tags():
    assert refused(check_queue_name, {"QueueName": "a!b"}).message.startswith(
        "Can only include alphanumeric"
    )
    fifo = refused(
        check_queue_name, {"QueueName": "q", "Attributes": {"FifoQueue": "true"}}
    )
    assert fifo.message.startswith("The name of a FIFO queue")
    check_queue_name({"QueueName": "jobs.fifo"})
    assert refused(check_tags, {"aws:owner": "x"}, "q", True).message == (
        "Caller is an end user and not allowed to mutate system tags"
    )
    assert "in lowercase" in refused(check_tags, {"Aws:team": "x"}, "q", False).message
    many = {f"k{i}": "v" for i in range(51)}
    assert (
        refused(check_tags, many, "q", True).message
        == "Too many tags added for queue q."
    )
    assert (
        refused(check_tags, {}, "q", False).code == "MissingRequiredParameterException"
    )


def test_queue_urls_that_name_no_queue_here():
    check_queue_url(URL, "us-east-1", ACCOUNT)
    check_queue_url("jobs", "us-east-1", ACCOUNT)  # left for the lookup to answer
    for url in (
        "https://sqs.us-east-1.amazonaws.com/not-an-account-id/jobs",
        "https://sqs.us-east-1.amazonaws.com/111122223333/jobs",
    ):
        err = refused(check_queue_url, url, "us-east-1", ACCOUNT)
        assert (err.code, err.status) == ("InvalidAddress", 404)
    arn = f"arn:aws:sqs:us-east-1:{ACCOUNT}:jobs"
    assert arn in refused(check_queue_url, arn, "us-east-1", ACCOUNT).message


# -----------------------------------------------------------------------------
# Messages and batches
# -----------------------------------------------------------------------------
def test_messages():
    def no_attributes():
        return {}

    assert refused(
        check_message, {"MessageBody": "a\x00b"}, False, no_attributes
    ).code == ("InvalidMessageContents")
    err = refused(check_message, {"MessageBody": "x"}, True, no_attributes)
    assert err.message == "The request must contain the parameter MessageGroupId."
    err = refused(
        check_message, {"MessageBody": "x", "MessageGroupId": "g"}, True, no_attributes
    )
    assert "ContentBasedDeduplication" in err.message
    check_message(
        {"MessageBody": "x", "MessageGroupId": "g"},
        True,
        lambda: {"ContentBasedDeduplication": "true"},
    )
    err = refused(
        check_message,
        {
            "MessageBody": "x",
            "MessageAttributes": {"n": {"DataType": "Number", "StringValue": "abc"}},
        },
        False,
        no_attributes,
    )
    assert (
        err.message
        == "Can't cast the value of message (user) attribute 'n' to a number."
    )
    err = refused(
        check_message,
        {"MessageBody": "y" * 2000},
        False,
        lambda: {"MaximumMessageSize": "1024"},
    )
    assert err.message.endswith("Message must be shorter than 1024 bytes.")


def test_batches():
    assert (
        refused(check_batch, [], "SendMessageBatchRequestEntry").code
        == "EmptyBatchRequest"
    )
    eleven = [{"Id": f"e{i}"} for i in range(11)]
    assert refused(check_batch, eleven, "x").message.endswith("You have sent 11.")
    assert (
        refused(check_batch, [{"Id": "a"}, {"Id": "a"}], "x").message
        == "Id a repeated."
    )
    assert (
        refused(check_batch, [{"Id": "has space"}], "x").code == "InvalidBatchEntryId"
    )


# -----------------------------------------------------------------------------
# The front's answers
# -----------------------------------------------------------------------------
def test_a_refusal_is_answered_in_the_json_protocol_without_asking_moto():
    # the backend is a port nothing listens on: a refusal must not need it
    client = TestClient(create_app("http://127.0.0.1:9"))
    resp = client.post(
        "/",
        content=json.dumps(
            {"QueueName": "jobs", "Attributes": {"VisibilityTimeout": "99999"}}
        ),
        headers={
            "x-amz-target": "AmazonSQS.CreateQueue",
            "content-type": "application/x-amz-json-1.0",
        },
    )
    assert resp.status_code == 400
    assert resp.json() == {
        "__type": "com.amazonaws.sqs#InvalidAttributeValue",
        "message": "Invalid value for the parameter VisibilityTimeout.",
    }
    assert resp.headers["x-amzn-query-error"] == "InvalidAttributeValue;Sender"


def test_moto_answers_gain_what_aws_adds():
    sent = httpx.Response(200, json={"MessageId": "m", "MD5OfMessageBody": "d"})
    answer = json.loads(_finish("SendMessage", {"QueueUrl": URL + ".fifo"}, sent).body)
    assert len(answer["SequenceNumber"]) == 20
    standard = json.loads(_finish("SendMessage", {"QueueUrl": URL}, sent).body)
    assert "SequenceNumber" not in standard
    missing = httpx.Response(
        400, json={"__type": "com.amazonaws.sqs#QueueDoesNotExist", "message": "m"}
    )
    resp = _finish("GetQueueAttributes", {"QueueUrl": URL}, missing)
    assert resp.headers["x-amzn-query-error"] == (
        "AWS.SimpleQueueService.NonExistentQueue;Sender"
    )
    forged = httpx.Response(
        400, json={"__type": "com.amazonaws.sqs#ReceiptHandleIsInvalid", "message": "m"}
    )
    assert _finish("DeleteMessage", {"QueueUrl": URL}, forged).status_code == 404
