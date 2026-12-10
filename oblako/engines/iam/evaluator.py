"""A compact IAM policy evaluator: identity authorization + role-trust evaluation.

Not a full IAM engine, but it covers what the IAM gateway and IRSA need:

  * ``evaluate`` — given a principal's policy statements, decide Allow / Deny /
    ImplicitDeny for an action on a resource. Action/Resource and their Not*
    forms take ``*`` and ``?`` wildcards; explicit Deny wins.
  * ``Condition`` blocks: the String, Arn, Bool, Null, Numeric, Date and
    IpAddress operators, their ``...IfExists`` forms and the ``ForAnyValue:`` /
    ``ForAllValues:`` set qualifiers, against a request context of condition
    keys (``aws:username``, ``oidc.eks...:sub``, ``s3:prefix`` ...).
  * Policy variables (``${aws:username}``, ``${aws:PrincipalTag/team}`` ...) in
    Resource and condition values, from the same context.
  * ``can_assume`` / ``trust_allows`` — evaluate a role's trust policy for
    ``sts:AssumeRole`` (AWS principals, cross-account ``...:root``) and
    ``sts:AssumeRoleWithWebIdentity`` (a ``Federated`` OIDC provider plus the
    token's ``aud``/``sub`` conditions).

Out of scope: NotPrincipal, permissions boundaries, SCPs and session policies.
moto holds the IAM state; this decides access.
"""

from __future__ import annotations

import datetime as _dt
import ipaddress
import re

ALLOW = "Allow"
DENY = "Deny"
IMPLICIT_DENY = "ImplicitDeny"


def _as_list(value) -> list:
    """Return a policy value as a list (None becomes empty)."""
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _glob(pattern: str, value: str, case: bool = False) -> bool:
    """IAM-style wildcard match, supporting * and ? (case-insensitive unless ``case``)."""
    if pattern == "*":
        return True
    if not case:
        pattern, value = pattern.lower(), value.lower()
    # fnmatch would treat [ ] as a character class; IAM has only * and ?
    regex = "".join(
        ".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern
    )
    return re.fullmatch(regex, value, re.DOTALL) is not None


# -----------------------------------------------------------------------------------------------
# Policy variables
# -----------------------------------------------------------------------------------------------

_VARIABLE = re.compile(r"\$\{([^}]*)\}")
_ESCAPES = {"*": "*", "?": "?", "$": "$"}


def substitute(text: str, context: dict | None) -> str | None:
    """Replace ``${key}`` policy variables from the context.

    ``${*}``, ``${?}`` and ``${$}`` are the literal characters. A variable with
    no value in the context and no default (``${aws:username, 'none'}``) makes
    the whole string unmatchable, as in IAM: returns None.
    """
    if "${" not in text:
        return text
    ctx = _lower_keys(context)
    missing = False

    def replace(match: re.Match) -> str:
        """Return one variable's value (or its default)."""
        nonlocal missing
        inner = match.group(1)
        if inner in _ESCAPES:
            return _ESCAPES[inner]
        key, _, default = inner.partition(",")
        value = ctx.get(key.strip().lower())
        if isinstance(value, list):
            value = value[0] if len(value) == 1 else None
        if value is None:
            default = default.strip()
            if len(default) >= 2 and default[0] == default[-1] == "'":
                return default[1:-1]
            missing = True
            return ""
        return str(value)

    result = _VARIABLE.sub(replace, text)
    return None if missing else result


def _lower_keys(context: dict | None) -> dict:
    """Return the context with lower-cased keys (condition keys are case-insensitive)."""
    return {str(k).lower(): v for k, v in (context or {}).items()}


# -----------------------------------------------------------------------------------------------
# Action / Resource
# -----------------------------------------------------------------------------------------------


def _action_matches(statement_action, action: str) -> bool:
    """Return True if the action matches any of the statement's Action patterns."""
    return any(_glob(p, action) for p in _as_list(statement_action))


def _resource_matches(statement_resource, resource: str, context=None) -> bool:
    """Return True if the resource matches the statement's Resource (or it has none)."""
    patterns = _as_list(statement_resource)
    if not patterns:  # e.g. trust policies omit Resource
        return True
    for pattern in patterns:
        pattern = substitute(pattern, context)
        if pattern is not None and _glob(pattern, resource, case=True):
            return True
    return False


def _statement_applies(statement: dict, action: str, resource: str, context) -> bool:
    """Whether a statement's Action/NotAction, Resource/NotResource and Condition match."""
    if "NotAction" in statement:
        if _action_matches(statement["NotAction"], action):
            return False
    elif not _action_matches(statement.get("Action"), action):
        return False
    if "NotResource" in statement:
        if _resource_matches(statement["NotResource"], resource, context):
            return False
    elif not _resource_matches(statement.get("Resource"), resource, context):
        return False
    return conditions_match(statement.get("Condition"), context)


def evaluate(
    statements, action: str, resource: str, context: dict | None = None
) -> str:
    """Return Allow, Deny, or ImplicitDeny for ``action`` on ``resource``.

    Explicit Deny always wins; otherwise a matching Allow grants; with neither it
    is an implicit deny (AWS default-deny). ``context`` holds the request's
    condition keys and policy-variable values.
    """
    decision = IMPLICIT_DENY
    for statement in statements:
        if not _statement_applies(statement, action, resource, context):
            continue
        effect = statement.get("Effect")
        if effect == "Deny":
            return DENY
        if effect == "Allow":
            decision = ALLOW
    return decision


# -----------------------------------------------------------------------------------------------
# Condition
# -----------------------------------------------------------------------------------------------


def _string_eq(policy: str, value: str) -> bool:
    """StringEquals: exact, case-sensitive."""
    return policy == value


def _string_eq_ic(policy: str, value: str) -> bool:
    """StringEqualsIgnoreCase."""
    return policy.lower() == value.lower()


def _string_like(policy: str, value: str) -> bool:
    """StringLike: case-sensitive, with * and ? wildcards."""
    return _glob(policy, value, case=True)


def _arn_like(policy: str, value: str) -> bool:
    """ArnLike/ArnEquals: compare the six ARN parts, each with wildcards."""
    p_parts, v_parts = policy.split(":", 5), value.split(":", 5)
    if len(p_parts) != 6 or len(v_parts) != 6:
        return False
    return all(_glob(p, v, case=True) for p, v in zip(p_parts, v_parts))


def _bool(policy: str, value: str) -> bool:
    """Bool: 'true'/'false', case-insensitive."""
    return policy.lower() == value.lower()


def _number(text: str) -> float:
    """Parse a numeric condition value."""
    return float(text)


def _date(text: str) -> float:
    """Parse a date condition value (ISO 8601 or epoch seconds) to epoch seconds."""
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return float(text)
    parsed = _dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.timestamp()


def _compare(parse, op):
    """Build a comparison operator that parses both sides first (False if unparsable)."""

    def check(policy: str, value: str) -> bool:
        """Compare the context value with the policy value."""
        try:
            return op(parse(value), parse(policy))
        except (ValueError, TypeError):
            return False

    return check


def _ip(policy: str, value: str) -> bool:
    """IpAddress: the value is inside the policy's CIDR."""
    try:
        return ipaddress.ip_address(value) in ipaddress.ip_network(policy, strict=False)
    except ValueError:
        return False


# operator -> (match function, negated)
_OPERATORS = {
    "stringequals": (_string_eq, False),
    "stringnotequals": (_string_eq, True),
    "stringequalsignorecase": (_string_eq_ic, False),
    "stringnotequalsignorecase": (_string_eq_ic, True),
    "stringlike": (_string_like, False),
    "stringnotlike": (_string_like, True),
    "arnequals": (_arn_like, False),
    "arnlike": (_arn_like, False),
    "arnnotequals": (_arn_like, True),
    "arnnotlike": (_arn_like, True),
    "bool": (_bool, False),
    "numericequals": (_compare(_number, lambda v, p: v == p), False),
    "numericnotequals": (_compare(_number, lambda v, p: v == p), True),
    "numericlessthan": (_compare(_number, lambda v, p: v < p), False),
    "numericlessthanequals": (_compare(_number, lambda v, p: v <= p), False),
    "numericgreaterthan": (_compare(_number, lambda v, p: v > p), False),
    "numericgreaterthanequals": (_compare(_number, lambda v, p: v >= p), False),
    "dateequals": (_compare(_date, lambda v, p: v == p), False),
    "datenotequals": (_compare(_date, lambda v, p: v == p), True),
    "datelessthan": (_compare(_date, lambda v, p: v < p), False),
    "datelessthanequals": (_compare(_date, lambda v, p: v <= p), False),
    "dategreaterthan": (_compare(_date, lambda v, p: v > p), False),
    "dategreaterthanequals": (_compare(_date, lambda v, p: v >= p), False),
    "ipaddress": (_ip, False),
    "notipaddress": (_ip, True),
}


def _as_text(value) -> str:
    """Render a context or policy value as the string IAM compares."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _condition_holds(operator: str, key: str, policy_values, context: dict) -> bool:
    """Evaluate one ``operator: {key: values}`` entry against the context."""
    op = operator.lower()
    qualifier = None
    for prefix in ("foranyvalue:", "forallvalues:"):
        if op.startswith(prefix):
            qualifier, op = prefix[:-1], op[len(prefix) :]
    if_exists = op.endswith("ifexists") and op != "ifexists"
    if if_exists:
        op = op[: -len("ifexists")]
    present = key.lower() in context
    raw = context.get(key.lower())

    if op == "null":
        want_absent = _as_text(_as_list(policy_values)[0]).lower() == "true"
        absent = not present or raw in (None, "", [])
        return absent == want_absent
    if op not in _OPERATORS:
        return False  # an operator IAM would have refused at policy creation
    match, negated = _OPERATORS[op]
    wanted = []
    for value in _as_list(policy_values):
        value = substitute(_as_text(value), context)
        if value is not None:
            wanted.append(value)

    if not present or raw is None:
        if qualifier == "forallvalues":
            return True  # vacuously true over an empty set
        return if_exists or (negated and qualifier is None)

    values = [_as_text(v) for v in _as_list(raw)]

    def one(value: str) -> bool:
        """Whether a single context value satisfies the operator."""
        hit = any(match(p, value) for p in wanted)
        return not hit if negated else hit

    if qualifier == "forallvalues":
        return all(one(v) for v in values)
    if qualifier == "foranyvalue" or len(values) == 1:
        return any(one(v) for v in values)
    # a multivalued key under a single-valued operator: AWS compares the set as
    # one value, which matches nothing; negated operators then hold
    return negated


def conditions_match(condition: dict | None, context: dict | None) -> bool:
    """Return True if every operator and key in a Condition block holds (AND of all)."""
    if not condition:
        return True
    ctx = _lower_keys(context)
    for operator, entries in condition.items():
        if not isinstance(entries, dict):
            return False
        for key, values in entries.items():
            if not _condition_holds(operator, key, values, ctx):
                return False
    return True


# -----------------------------------------------------------------------------------------------
# Trust policies
# -----------------------------------------------------------------------------------------------


def account_of(arn: str) -> str | None:
    """Extract the account id from an ARN (arn:aws:service:region:ACCOUNT:resource)."""
    parts = arn.split(":")
    return parts[4] if len(parts) > 4 and parts[4] else None


def _principal_matches(principal, principal_arn: str) -> bool:
    """Whether a trust-policy Principal block includes the principal or its account root."""
    if principal == "*":
        return True
    aws = principal.get("AWS") if isinstance(principal, dict) else None
    account = account_of(principal_arn)
    root = f"arn:aws:iam::{account}:root" if account else None
    for entry in _as_list(aws):
        if entry in ("*", principal_arn, account) or (root and entry == root):
            return True
    return False


def _typed_principal_matches(principal, kind: str, value: str) -> bool:
    """Whether a Principal block names ``value`` under ``kind`` (Federated, Service)."""
    if principal == "*":
        return True
    if not isinstance(principal, dict):
        return False
    return any(entry in ("*", value) for entry in _as_list(principal.get(kind)))


def trust_allows(
    trust_policy: dict,
    action: str,
    *,
    principal_arn: str | None = None,
    federated: str | None = None,
    service: str | None = None,
    context: dict | None = None,
) -> bool:
    """Evaluate a role trust policy for ``action`` by one kind of principal.

    Give ``principal_arn`` for an IAM user or role (``sts:AssumeRole``),
    ``federated`` for an identity provider ARN (``sts:AssumeRoleWithWebIdentity``
    from an OIDC provider), or ``service`` for a service principal. Conditions
    are checked against ``context``; an explicit Deny wins.
    """
    allowed = False
    for statement in _as_list(trust_policy.get("Statement")):
        if not _action_matches(statement.get("Action"), action):
            continue
        principal = statement.get("Principal")
        if principal_arn is not None:
            hit = _principal_matches(principal, principal_arn)
        elif federated is not None:
            hit = _typed_principal_matches(principal, "Federated", federated)
        elif service is not None:
            hit = _typed_principal_matches(principal, "Service", service)
        else:
            hit = False
        if not hit or not conditions_match(statement.get("Condition"), context):
            continue
        if statement.get("Effect") == "Deny":
            return False
        if statement.get("Effect") == "Allow":
            allowed = True
    return allowed


def can_assume(
    trust_policy: dict, principal_arn: str, context: dict | None = None
) -> bool:
    """Evaluate a role's trust policy for whether principal_arn may sts:AssumeRole it."""
    return trust_allows(
        trust_policy, "sts:AssumeRole", principal_arn=principal_arn, context=context
    )
