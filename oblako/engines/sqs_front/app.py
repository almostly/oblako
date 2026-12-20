"""SQS in front of moto: AWS's validation, then moto's queues.

moto serves SQS's queues, but takes values AWS refuses: a visibility timeout of
99999, an unknown attribute, a FIFO send with no group, a message body with a NUL
in it. Each answer AWS gives such a request was recorded against AWS in its
evaluation suite (see ``docs/fidelity.md``); this front gives the same refusal, in AWS's JSON protocol, and passes every request it
lets through to moto unchanged. It also fills in what moto's answers leave out:
the ``SequenceNumber`` of a FIFO send, and the status (404) of a receipt handle
that isn't one.

Only the JSON protocol (``X-Amz-Target: AmazonSQS.*``), what every current AWS SDK
speaks, is checked; a query-protocol request goes to moto as it is. Where AWS's
order of checks isn't known, attributes are checked in the order they were sent.
"""

from __future__ import annotations

import json
import os
import re
import threading

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from oblako import config, ports

JSON = "application/x-amz-json-1.0"
ALLOWED_CHARS = "#x9 | #xA | #xD | [#x20-#xD7FF] | [#xE000-#xFFFD] | [#x10000-#x10FFFF]"

# attribute: (low, high) for an integer, a tuple of values, or None (checked apart)
STANDARD_ATTRIBUTES: dict[str, object] = {
    "DelaySeconds": (0, 900),
    "MaximumMessageSize": (1024, 1048576),
    "MessageRetentionPeriod": (60, 1209600),
    "ReceiveMessageWaitTimeSeconds": (0, 20),
    "VisibilityTimeout": (0, 43200),
    "KmsDataKeyReusePeriodSeconds": (60, 86400),
    "KmsMasterKeyId": None,
    "SqsManagedSseEnabled": ("true", "false"),
    "Policy": None,
    "RedrivePolicy": None,
    "RedriveAllowPolicy": None,
}
FIFO_ATTRIBUTES: dict[str, object] = {
    "FifoQueue": ("true", "false"),
    "ContentBasedDeduplication": ("true", "false"),
    "DeduplicationScope": ("messageGroup", "queue"),
    "FifoThroughputLimit": ("perQueue", "perMessageGroupId"),
}
QUEUE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
FIFO_QUEUE_NAME = re.compile(r"^[A-Za-z0-9_-]{1,75}\.fifo$")
BATCH_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
DEDUP_ID = re.compile(r"^[\x21-\x7e]{1,128}$")
# a queue URL names an account (12 digits) and a queue; anything else isn't one
QUEUE_URL = re.compile(r"^https?://[^/]+/(\d{12})/([^/?#]+)/?$")
# the code SQS's query protocol gave each error, which AWS still sends with the
# JSON protocol in x-amzn-query-error; an error not listed keeps its own name
QUERY_CODES = {
    "AccessDeniedException": "AccessDenied",
    "InvalidParameterValueException": "InvalidParameterValue",
    "MissingRequiredParameterException": "MissingParameter",
    "SerializationException": "MalformedInput",
    "QueueDoesNotExist": "AWS.SimpleQueueService.NonExistentQueue",
    "QueueNameExists": "QueueAlreadyExists",
    "BatchEntryIdsNotDistinct": "AWS.SimpleQueueService.BatchEntryIdsNotDistinct",
    "EmptyBatchRequest": "AWS.SimpleQueueService.EmptyBatchRequest",
    "InvalidBatchEntryId": "AWS.SimpleQueueService.InvalidBatchEntryId",
    "TooManyEntriesInBatchRequest": "AWS.SimpleQueueService.TooManyEntriesInBatchRequest",
    "PurgeQueueInProgress": "AWS.SimpleQueueService.PurgeQueueInProgress",
}
MAX_TAGS = 50
MAX_STATEMENTS = 20
MAX_CONDITIONS = 10


def moto_url() -> str:
    """Return the moto endpoint (OBLAKO_MOTO_ENDPOINT, else the local port)."""
    return (
        os.environ.get("OBLAKO_MOTO_ENDPOINT") or f"http://localhost:{ports.MOTO}"
    ).rstrip("/")


class Refusal(Exception):
    """An SQS error answer: status, code (short name), message."""

    NAMESPACES = {
        "InvalidParameterValueException": "com.amazon.coral.service",
        "MissingRequiredParameterException": "com.amazon.coral.service",
    }

    def __init__(self, code: str, message: str, status: int = 400):
        """Hold the parts of AWS's answer."""
        super().__init__(message)
        self.code, self.message, self.status = code, message, status

    def response(self) -> Response:
        """Return the refusal in SQS's JSON protocol."""
        namespace = self.NAMESPACES.get(self.code, "com.amazonaws.sqs")
        body = {"__type": f"{namespace}#{self.code}", "message": self.message}
        return Response(
            json.dumps(body),
            status_code=self.status,
            media_type=JSON,
            headers={
                "x-amzn-query-error": f"{QUERY_CODES.get(self.code, self.code)};Sender"
            },
        )


def _invalid(name: str, reason: str = "") -> Refusal:
    """Return InvalidAttributeValue for an attribute, with AWS's optional reason."""
    message = f"Invalid value for the parameter {name}."
    return Refusal(
        "InvalidAttributeValue", message + (f" Reason: {reason}" if reason else "")
    )


def _bad_parameter(value: object, name: str, reason: str) -> Refusal:
    """Return InvalidParameterValueException naming a value and its parameter."""
    return Refusal(
        "InvalidParameterValueException",
        f"Value {value} for parameter {name} is invalid. Reason: {reason}",
    )


def _missing(name: str) -> Refusal:
    """Return MissingRequiredParameterException for a parameter."""
    return Refusal(
        "MissingRequiredParameterException",
        f"The request must contain the parameter {name}.",
    )


def _bad_char(text: str) -> str | None:
    """Return the first character SQS refuses in a message, as ``#xN``, or None."""
    for ch in text:
        c = ord(ch)
        if not (
            c in (0x9, 0xA, 0xD)
            or 0x20 <= c <= 0xD7FF
            or 0xE000 <= c <= 0xFFFD
            or 0x10000 <= c <= 0x10FFFF
        ):
            return f"#x{c:X}"
    return None


# -----------------------------------------------------------------------------
# Queue attributes
# -----------------------------------------------------------------------------
def check_policy(value: str, creating: bool) -> None:
    """Check a queue policy: a JSON object, at most 20 statements of 10 conditions."""
    try:
        doc = json.loads(value)
    except ValueError:
        raise _invalid("Policy") from None
    if not isinstance(doc, dict):
        raise _invalid("Policy")
    statements = doc.get("Statement", [])
    statements = statements if isinstance(statements, list) else [statements]

    def over(message: str) -> Refusal:
        """Return the refusal for a policy over a limit."""
        # CreateQueue calls it a bad value, SetQueueAttributes a limit
        if creating:
            return Refusal("InvalidParameterValueException", message)
        return Refusal("OverLimit", message, 403)

    if len(statements) > MAX_STATEMENTS:
        raise over(
            f"{len(statements)} statements were found in the submitted policy, "
            f"max allowed is {MAX_STATEMENTS}"
        )
    for statement in statements:
        conditions = statement.get("Condition") if isinstance(statement, dict) else None
        if isinstance(conditions, dict):
            count = sum(
                len(c) if isinstance(c, dict) else 1 for c in conditions.values()
            )
            if count > MAX_CONDITIONS:
                raise over(
                    f"{count} conditions were found in a statement from the "
                    f"submitted policy, max allowed is {MAX_CONDITIONS}"
                )


def check_redrive_policy(value: str, queue_exists) -> None:
    """Check a redrive policy: a JSON map, a dead-letter queue that exists, 1-1000."""
    try:
        doc = json.loads(value)
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        raise _invalid("RedrivePolicy", "Redrive policy is not a valid JSON map.")
    if "maxReceiveCount" not in doc:
        raise _bad_parameter(
            value,
            "RedrivePolicy",
            "Redrive policy does not contain mandatory attribute: maxReceiveCount.",
        )
    count = doc["maxReceiveCount"]
    try:
        number = int(count)
    except (TypeError, ValueError):
        number = 0
    if not 1 <= number <= 1000:
        raise _bad_parameter(
            value,
            "RedrivePolicy",
            f"Invalid value for maxReceiveCount: {count}, valid values are from 1 "
            "to 1000 both inclusive.",
        )
    target = str(doc.get("deadLetterTargetArn", ""))
    if queue_exists is not None and not queue_exists(target):
        raise _bad_parameter(
            value, "RedrivePolicy", "Dead letter target does not exist."
        )


def check_redrive_allow_policy(value: str) -> None:
    """Check a redrive allow policy: its permission and source queues agree."""
    try:
        doc = json.loads(value)
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        raise _invalid(
            "RedriveAllowPolicy",
            "Amazon SQS can't create the redrive allow policy, as it’s in an "
            "unsupported format.",
        )
    permission = doc.get("redrivePermission")
    sources = doc.get("sourceQueueArns") or []
    if permission == "byQueue" and not sources:
        raise _bad_parameter(
            value,
            "RedriveAllowPolicy",
            "Amazon SQS can't create the redrive allow policy. When you specify the "
            "byQueue permission type, you must also specify one or more "
            "sourceQueueArns values.",
        )
    if permission != "byQueue" and sources:
        raise _bad_parameter(
            value,
            "RedriveAllowPolicy",
            "Amazon SQS can't create the redrive allow policy. To specify one or more "
            "source queue ARNs, you must set redrivePermission to byQueue.",
        )
    if len(sources) > 10:
        raise _bad_parameter(
            value,
            "RedriveAllowPolicy",
            "Amazon SQS can't create the redrive allow policy. The maximum number of "
            "source queue ARNs you can specify is 10.",
        )


def check_attributes(
    attributes: dict,
    fifo: bool,
    creating: bool,
    queue_exists=None,
    current: dict | None = None,
) -> None:
    """Check queue attributes as CreateQueue or SetQueueAttributes does.

    A FIFO-only attribute on a standard queue is unknown there, as AWS says, and a
    FIFO queue's type can't change. ``current`` is the queue's attributes now, for
    SetQueueAttributes; ``queue_exists`` says whether a dead-letter ARN's queue does.
    """
    current = current or {}
    known = {**STANDARD_ATTRIBUTES, **(FIFO_ATTRIBUTES if fifo else {})}
    for name, raw in attributes.items():
        if name not in known:
            raise Refusal("InvalidAttributeName", f"Unknown Attribute {name}.")
        value = str(raw)
        rule = known[name]
        if name == "FifoQueue" and not creating:
            raise _invalid(name, "Modifying queue type is not supported.")
        if isinstance(rule, tuple) and isinstance(rule[0], int):
            if (
                not re.fullmatch(r"-?\d+", value)
                or not rule[0] <= int(value) <= rule[1]
            ):
                raise _invalid(name)
        elif isinstance(rule, tuple):
            allowed = rule if name in FIFO_ATTRIBUTES else ("true", "false")
            if (
                value.lower() if allowed == ("true", "false") else value
            ) not in allowed:
                raise _invalid(
                    name,
                    "not a supported value."
                    if name in ("DeduplicationScope", "FifoThroughputLimit")
                    else "",
                )
        elif name == "Policy":
            check_policy(value, creating)
        elif name == "RedrivePolicy":
            check_redrive_policy(value, queue_exists)
        elif name == "RedriveAllowPolicy":
            check_redrive_allow_policy(value)
    if (
        attributes.get("FifoThroughputLimit", current.get("FifoThroughputLimit"))
        == "perMessageGroupId"
        and attributes.get("DeduplicationScope") == "queue"
    ):
        raise _invalid(
            "FifoThroughputLimit",
            "To set FifoThroughputLimit to perMessageGroupId, the DeduplicationScope "
            "must be messageGroup.",
        )


def check_tags(tags: dict, queue: str, on_create: bool) -> None:
    """Check queue tags: no system tags, at most 50, keys 1-128 and values 0-256."""
    if not on_create and not tags:
        raise _missing("Tags")
    for key in tags:
        if key.startswith("aws:"):
            raise Refusal(
                "InvalidParameterValueException",
                "Caller is an end user and not allowed to mutate system tags",
            )
        if key.lower().startswith("aws:"):
            raise Refusal(
                "InvalidParameterValueException",
                f'Invalid System Tag: {key} must be prefixed with "aws:" in lowercase.',
            )
    if len(tags) > MAX_TAGS:
        raise Refusal(
            "InvalidParameterValueException", f"Too many tags added for queue {queue}."
        )
    for key, value in tags.items():
        if not 1 <= len(key) <= 128:
            raise Refusal(
                "InvalidParameterValueException",
                "Tag keys must be between 1 and 128 characters in length.",
            )
        if len(str(value)) > 256:
            raise Refusal(
                "InvalidParameterValueException",
                "Tag values must be between 0 and 256 characters in length.",
            )


def check_queue_name(body: dict) -> None:
    """Check CreateQueue's QueueName for the queue type it asks for."""
    if "QueueName" not in body:
        raise Refusal(
            "InvalidParameterValueException",
            "Value for parameter QueueName is invalid. Reason: Must specify a queue name.",
        )
    name = body["QueueName"]
    if name == "":
        raise Refusal("InvalidParameterValueException", "Queue name cannot be empty")
    fifo = str((body.get("Attributes") or {}).get("FifoQueue", "")).lower() == "true"
    if fifo or name.endswith(".fifo"):
        if not FIFO_QUEUE_NAME.match(name):
            raise Refusal(
                "InvalidParameterValueException",
                "The name of a FIFO queue can only include alphanumeric characters, "
                "hyphens, or underscores, must end with .fifo suffix and be 1 to 80 "
                "in length.",
            )
    elif not QUEUE_NAME.match(name):
        raise Refusal(
            "InvalidParameterValueException",
            "Can only include alphanumeric characters, hyphens, or underscores. 1 to "
            "80 in length",
        )


# -----------------------------------------------------------------------------
# Messages
# -----------------------------------------------------------------------------
def check_message_attributes(attributes: dict, system: bool) -> None:
    """Check user or system message attributes: names, types and characters."""
    for name, attribute in attributes.items():
        kind = "system" if system else "(user)"
        if system and name != "AWSTraceHeader":
            raise Refusal(
                "InvalidParameterValueException",
                f"Message system attribute name '{name}' is invalid.",
            )
        if not system and (name.startswith("AWS.") or name.startswith("Amazon")):
            raise Refusal(
                "InvalidParameterValueException",
                "You can't use message attribute names beginning with 'AWS.' or "
                "'Amazon'. These strings are reserved for internal use.",
            )
        attribute = attribute if isinstance(attribute, dict) else {}
        data_type = str(attribute.get("DataType", ""))
        value = attribute.get("StringValue")
        if data_type.split(".")[0] == "Number" and value is not None:
            try:
                float(value)
            except ValueError:
                raise Refusal(
                    "InvalidParameterValueException",
                    f"Can't cast the value of message {kind} attribute '{name}' to a "
                    "number.",
                ) from None
        if isinstance(value, str) and (bad := _bad_char(value)):
            raise Refusal(
                "InvalidParameterValueException",
                f"Message {kind} attribute '{name}' value contains invalid binary "
                f"character '{bad}'. You must use only the following supported "
                f"characters: {ALLOWED_CHARS}.",
            )


def check_message(entry: dict, fifo: bool, queue_attributes) -> None:
    """Check one message of SendMessage or SendMessageBatch for its queue."""
    body = entry.get("MessageBody")
    if body is None:
        raise _missing("MessageBody")
    if bad := _bad_char(body):
        raise Refusal(
            "InvalidMessageContents",
            f"Invalid binary character '{bad}' was found in the message body, the set "
            f"of allowed characters is {ALLOWED_CHARS}.",
        )
    check_message_attributes(entry.get("MessageAttributes") or {}, system=False)
    check_message_attributes(entry.get("MessageSystemAttributes") or {}, system=True)
    if fifo:
        if not entry.get("MessageGroupId"):
            raise _missing("MessageGroupId")
        if entry.get("DelaySeconds") not in (None, 0):
            raise _bad_parameter(
                entry["DelaySeconds"],
                "DelaySeconds",
                "The request include parameter that is not valid for this queue type.",
            )
        dedup = entry.get("MessageDeduplicationId")
        if dedup is not None and not DEDUP_ID.match(dedup):
            raise _bad_parameter(
                dedup,
                "MessageDeduplicationId",
                "MessageDeduplicationId can only include alphanumeric and punctuation "
                "characters. 1 to 128 in length.",
            )
        if (
            dedup is None
            and queue_attributes().get("ContentBasedDeduplication") != "true"
        ):
            raise Refusal(
                "InvalidParameterValueException",
                "The queue should either have ContentBasedDeduplication enabled or "
                "MessageDeduplicationId provided explicitly",
            )
    size = len(body.encode()) + sum(
        len(k.encode())
        + len(str(v.get("DataType", "")).encode())
        + len(str(v.get("StringValue", "")).encode())
        for k, v in (entry.get("MessageAttributes") or {}).items()
        if isinstance(v, dict)
    )
    if size > 1024:  # the smallest MaximumMessageSize a queue can have
        limit = int(queue_attributes().get("MaximumMessageSize", 1048576))
        if size > limit:
            raise Refusal(
                "InvalidParameterValueException",
                "One or more parameters are invalid. Reason: Message must be shorter "
                f"than {limit} bytes.",
            )


def check_batch(entries: list, entry_name: str) -> None:
    """Check a batch's entries: 1 to 10, with distinct, well-formed ids."""
    if not entries:
        raise Refusal(
            "EmptyBatchRequest",
            f"There should be at least one {entry_name} in the request.",
        )
    if len(entries) > 10:
        raise Refusal(
            "TooManyEntriesInBatchRequest",
            f"Maximum number of entries per request are 10. You have sent {len(entries)}.",
        )
    seen = set()
    for entry in entries:
        entry_id = str(entry.get("Id", ""))
        if not BATCH_ID.match(entry_id):
            raise Refusal(
                "InvalidBatchEntryId",
                "A batch entry id can only contain alphanumeric characters, hyphens "
                "and underscores. It can be at most 80 letters long.",
            )
        if entry_id in seen:
            raise Refusal("BatchEntryIdsNotDistinct", f"Id {entry_id} repeated.")
        seen.add(entry_id)


def check_queue_url(url: str, region: str, account: str) -> None:
    """Refuse a QueueUrl that is an ARN, or a URL not naming this account and a queue.

    AWS answers those InvalidAddress; any other string (a bare name, say) is left
    for the queue lookup to answer.
    """
    if url.startswith("arn:"):
        shown = url
    elif url.startswith(("http://", "https://")):
        match = QUEUE_URL.match(url)
        if match and match.group(1) == account:
            return
        shown = f"https://sqs.{region}.amazonaws.com/"
    else:
        return
    raise Refusal(
        "InvalidAddress", f"The address {shown} is not valid for this endpoint.", 404
    )


# -----------------------------------------------------------------------------
# The front
# -----------------------------------------------------------------------------
_HOP = {"host", "content-length", "connection", "transfer-encoding", "keep-alive"}
_sequence_lock = threading.Lock()
_sequence = [0]


def _next_sequence() -> str:
    """Return a FIFO message's sequence number: 20 digits, always increasing."""
    with _sequence_lock:
        _sequence[0] += 1
        return f"{18_000_000_000_000_000_000 + _sequence[0]:020d}"


def _region(request: Request) -> str:
    """Return the region from the request's SigV4 credential scope."""
    match = re.search(
        r"Credential=[^/]+/\d+/([^/]+)/", request.headers.get("authorization", "")
    )
    return match.group(1) if match else "us-east-1"


def create_app(backend_url: str | None = None) -> Starlette:
    """Build the SQS front for moto at ``backend_url`` (default: oblako's moto)."""
    backend = (backend_url or moto_url()).rstrip("/")

    async def handle(request: Request) -> Response:
        """Check a JSON-protocol request, then forward it to moto."""
        raw = await request.body()
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
        target = request.headers.get("x-amz-target", "")
        async with httpx.AsyncClient(timeout=None) as client:

            async def call(operation: str, payload: dict) -> dict:
                """Ask moto (unsigned, as moto allows) and return its JSON answer."""
                resp = await client.post(
                    backend + "/",
                    content=json.dumps(payload),
                    headers={
                        "content-type": JSON,
                        "x-amz-target": f"AmazonSQS.{operation}",
                        "authorization": request.headers.get("authorization", ""),
                    },
                )
                return resp.json() if resp.status_code == 200 else {}

            async def forward() -> httpx.Response:
                """Send the request to moto as it came, for its queue URLs' host."""
                url = backend + request.url.path
                if request.url.query:
                    url += "?" + request.url.query
                headers["host"] = request.headers.get("host", "")
                return await client.request(
                    request.method, url, content=raw, headers=headers
                )

            if not target.startswith("AmazonSQS."):
                return _relay(await forward())
            operation = target.split(".", 1)[1]
            try:
                body = json.loads(raw or b"{}")
            except ValueError:
                return _relay(await forward())
            try:
                await _check(operation, body, call, _region(request))
            except Refusal as refusal:
                return refusal.response()
            resp = await forward()
            return _finish(operation, body, resp)

    return Starlette(
        routes=[Route("/{path:path}", handle, methods=["GET", "POST", "PUT", "DELETE"])]
    )


async def _check(operation: str, body: dict, call, region: str) -> None:
    """Raise AWS's refusal for a request it would refuse; return if it's acceptable."""
    url = str(body.get("QueueUrl", ""))
    fifo = url.rstrip("/").endswith(".fifo")
    cache: dict = {}

    async def attributes() -> dict:
        """Return the queue's attributes now, asked of moto once."""
        if "a" not in cache:
            answer = await call(
                "GetQueueAttributes", {"QueueUrl": url, "AttributeNames": ["All"]}
            )
            cache["a"] = answer.get("Attributes", {})
        return cache["a"]

    async def exists(arn: str) -> bool:
        """Return True if a queue with the ARN's name exists."""
        name = arn.rsplit(":", 1)[-1]
        return bool(name) and "QueueUrl" in await call(
            "GetQueueUrl", {"QueueName": name}
        )

    if "QueueUrl" in body:
        check_queue_url(url, region, config.account_id())
    if operation == "CreateQueue":
        check_queue_name(body)
        name = body["QueueName"]
        attrs = body.get("Attributes") or {}
        fifo = name.endswith(".fifo")
        targets = {}
        if "RedrivePolicy" in attrs:
            try:
                arn = json.loads(attrs["RedrivePolicy"]).get("deadLetterTargetArn", "")
                targets[arn] = await exists(arn)
            except (ValueError, AttributeError):
                pass
        check_attributes(attrs, fifo, True, lambda arn: targets.get(arn, True))
        check_tags(body.get("tags") or {}, name, on_create=True)
    elif operation == "SetQueueAttributes":
        attrs = body.get("Attributes") or {}
        if not attrs:
            raise _missing("Attribute.Name")
        targets = {}
        if "RedrivePolicy" in attrs:
            try:
                arn = json.loads(attrs["RedrivePolicy"]).get("deadLetterTargetArn", "")
                targets[arn] = await exists(arn)
            except (ValueError, AttributeError):
                pass
        now = await attributes() if fifo and "DeduplicationScope" in attrs else {}
        check_attributes(
            attrs, fifo, False, lambda arn: targets.get(arn, True), current=now
        )
    elif operation == "TagQueue":
        check_tags(body.get("Tags") or {}, url.rstrip("/").rsplit("/", 1)[-1], False)
    elif operation in ("SendMessage", "SendMessageBatch"):
        entries = body.get("Entries") if operation == "SendMessageBatch" else [body]
        if operation == "SendMessageBatch":
            check_batch(entries or [], "SendMessageBatchRequestEntry")
        needs = fifo or any(
            len(str(e.get("MessageBody", "")).encode()) > 1024 for e in entries or []
        )
        known = await attributes() if needs else {}
        for entry in entries or []:
            check_message(entry, fifo, lambda: known)
    elif operation in ("DeleteMessageBatch", "ChangeMessageVisibilityBatch"):
        check_batch(body.get("Entries") or [], f"{operation}RequestEntry")
    elif operation == "DeleteMessage" and body.get("ReceiptHandle") == "":
        raise _missing("ReceiptHandle")
    elif operation == "ChangeMessageVisibility":
        timeout = body.get("VisibilityTimeout")
        if isinstance(timeout, int) and not 0 <= timeout <= 43200:
            raise _bad_parameter(
                timeout,
                "VisibilityTimeout",
                "VisibilityTimeout must be an integer between 0 and 43200.",
            )


def _finish(operation: str, body: dict, resp: httpx.Response) -> Response:
    """Return moto's answer, with what AWS's has and moto's doesn't."""
    content = resp.content
    status = resp.status_code
    headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP}
    fifo = str(body.get("QueueUrl", "")).rstrip("/").endswith(".fifo")
    if status == 200 and fifo and operation in ("SendMessage", "SendMessageBatch"):
        try:
            answer = json.loads(content)
        except ValueError:
            answer = None
        if isinstance(answer, dict):
            for sent in (
                [answer] if operation == "SendMessage" else answer.get("Successful", [])
            ):
                sent.setdefault("SequenceNumber", _next_sequence())
            content = json.dumps(answer).encode()
    if status >= 400:
        try:
            error = json.loads(content)
        except ValueError:
            error = None
        code = str((error or {}).get("__type", "")).rsplit("#", 1)[-1]
        if code:
            headers["x-amzn-query-error"] = f"{QUERY_CODES.get(code, code)};Sender"
        if operation == "DeleteMessage" and code == "ReceiptHandleIsInvalid":
            # AWS answers a receipt handle that isn't one with 404
            status = 404
    return Response(content, status_code=status, headers=headers)


def _relay(resp: httpx.Response) -> Response:
    """Return moto's answer as it is."""
    headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP}
    return Response(resp.content, status_code=resp.status_code, headers=headers)
