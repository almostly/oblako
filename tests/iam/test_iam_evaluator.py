"""Unit tests for the compact IAM policy evaluator."""

from oblako.engines.iam import evaluator
from oblako.engines.iam.evaluator import ALLOW, DENY, IMPLICIT_DENY


def test_allow_via_wildcard_action():
    stmts = [{"Effect": "Allow", "Action": "s3:*", "Resource": "arn:aws:s3:::bucket/*"}]
    assert evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::bucket/key") == ALLOW


def test_implicit_deny_when_no_match():
    stmts = [
        {
            "Effect": "Allow",
            "Action": "s3:GetObject",
            "Resource": "arn:aws:s3:::other/*",
        }
    ]
    assert (
        evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::bucket/key")
        == IMPLICIT_DENY
    )


def test_explicit_deny_wins_over_allow():
    stmts = [
        {"Effect": "Allow", "Action": "*", "Resource": "*"},
        {"Effect": "Deny", "Action": "s3:DeleteObject", "Resource": "*"},
    ]
    assert evaluator.evaluate(stmts, "s3:DeleteObject", "arn:aws:s3:::b/k") == DENY
    assert evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::b/k") == ALLOW


def test_action_match_is_case_insensitive():
    stmts = [{"Effect": "Allow", "Action": "dynamodb:getitem", "Resource": "*"}]
    assert evaluator.evaluate(stmts, "dynamodb:GetItem", "*") == ALLOW


def test_account_of():
    assert (
        evaluator.account_of("arn:aws:iam::111111111111:user/alice") == "111111111111"
    )
    assert evaluator.account_of("arn:aws:iam:::root") is None


def test_can_assume_same_principal():
    trust = {
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "sts:AssumeRole",
                "Principal": {"AWS": "arn:aws:iam::111111111111:user/alice"},
            }
        ]
    }
    assert evaluator.can_assume(trust, "arn:aws:iam::111111111111:user/alice") is True
    assert evaluator.can_assume(trust, "arn:aws:iam::111111111111:user/bob") is False


def test_can_assume_cross_account_root():
    # Account A's role trusts all of account B (B's root) -> any B principal may assume.
    trust = {
        "Statement": [
            {
                "Effect": "Allow",
                "Action": "sts:AssumeRole",
                "Principal": {"AWS": "arn:aws:iam::222222222222:root"},
            }
        ]
    }
    assert evaluator.can_assume(trust, "arn:aws:iam::222222222222:role/scorer") is True
    assert evaluator.can_assume(trust, "arn:aws:iam::333333333333:role/x") is False


def test_can_assume_explicit_deny():
    trust = {
        "Statement": [
            {"Effect": "Allow", "Action": "sts:AssumeRole", "Principal": {"AWS": "*"}},
            {
                "Effect": "Deny",
                "Action": "sts:AssumeRole",
                "Principal": {"AWS": "arn:aws:iam::333333333333:root"},
            },
        ]
    }
    assert evaluator.can_assume(trust, "arn:aws:iam::222222222222:user/ok") is True
    assert evaluator.can_assume(trust, "arn:aws:iam::333333333333:user/no") is False


# -----------------------------------------------------------------------------------------------
# Conditions, Not* and policy variables
# -----------------------------------------------------------------------------------------------

ISSUER = "oidc.eks.us-east-1.amazonaws.com/id/ABC123"
PROVIDER = f"arn:aws:iam::123456789012:oidc-provider/{ISSUER}"


def _irsa_trust(sub="system:serviceaccount:app:reader", op="StringEquals"):
    return {
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Federated": PROVIDER},
                "Action": "sts:AssumeRoleWithWebIdentity",
                "Condition": {
                    op: {
                        f"{ISSUER}:sub": sub,
                        f"{ISSUER}:aud": "sts.amazonaws.com",
                    }
                },
            }
        ]
    }


def _claims(sub, aud="sts.amazonaws.com"):
    return {f"{ISSUER}:sub": sub, f"{ISSUER}:aud": aud}


def test_irsa_trust_checks_provider_sub_and_aud():
    trust = _irsa_trust()
    ok = _claims("system:serviceaccount:app:reader")
    allows = evaluator.trust_allows
    assert allows(
        trust, "sts:AssumeRoleWithWebIdentity", federated=PROVIDER, context=ok
    )
    other_sa = _claims("system:serviceaccount:app:writer")
    assert not allows(
        trust, "sts:AssumeRoleWithWebIdentity", federated=PROVIDER, context=other_sa
    )
    wrong_aud = _claims("system:serviceaccount:app:reader", aud="kubernetes")
    assert not allows(
        trust, "sts:AssumeRoleWithWebIdentity", federated=PROVIDER, context=wrong_aud
    )
    other_idp = PROVIDER.replace("ABC123", "XYZ")
    assert not allows(
        trust, "sts:AssumeRoleWithWebIdentity", federated=other_idp, context=ok
    )
    # a web identity can't use plain AssumeRole on the same statement
    assert not allows(trust, "sts:AssumeRole", federated=PROVIDER, context=ok)


def test_irsa_trust_stringlike_namespace_wildcard():
    trust = _irsa_trust(sub="system:serviceaccount:app:*", op="StringLike")
    allows = evaluator.trust_allows
    action = "sts:AssumeRoleWithWebIdentity"
    assert allows(
        trust,
        action,
        federated=PROVIDER,
        context=_claims("system:serviceaccount:app:x"),
    )
    assert not allows(
        trust,
        action,
        federated=PROVIDER,
        context=_claims("system:serviceaccount:kube:x"),
    )


def test_condition_key_absent():
    stmt = {
        "Effect": "Allow",
        "Action": "s3:ListBucket",
        "Resource": "*",
        "Condition": {"StringEquals": {"s3:prefix": "home/"}},
    }
    assert (
        evaluator.evaluate([stmt], "s3:ListBucket", "arn:aws:s3:::b") == IMPLICIT_DENY
    )
    stmt["Condition"] = {"StringEqualsIfExists": {"s3:prefix": "home/"}}
    assert evaluator.evaluate([stmt], "s3:ListBucket", "arn:aws:s3:::b") == ALLOW
    stmt["Condition"] = {"Null": {"s3:prefix": "true"}}
    assert evaluator.evaluate([stmt], "s3:ListBucket", "arn:aws:s3:::b") == ALLOW
    ctx = {"s3:prefix": "x/"}
    assert (
        evaluator.evaluate([stmt], "s3:ListBucket", "arn:aws:s3:::b", ctx)
        == IMPLICIT_DENY
    )


def test_negated_and_set_operators():
    deny = {
        "Effect": "Deny",
        "Action": "*",
        "Resource": "*",
        "Condition": {
            "StringNotEquals": {"aws:RequestedRegion": ["us-east-1", "eu-west-1"]}
        },
    }
    allow = {"Effect": "Allow", "Action": "*", "Resource": "*"}
    stmts = [allow, deny]
    assert (
        evaluator.evaluate(
            stmts, "s3:GetObject", "*", {"aws:RequestedRegion": "us-east-1"}
        )
        == ALLOW
    )
    assert (
        evaluator.evaluate(
            stmts, "s3:GetObject", "*", {"aws:RequestedRegion": "ap-south-1"}
        )
        == DENY
    )
    tags = {
        "Effect": "Allow",
        "Action": "*",
        "Resource": "*",
        "Condition": {"ForAllValues:StringEquals": {"aws:TagKeys": ["team", "env"]}},
    }
    assert evaluator.evaluate([tags], "x:Y", "*", {"aws:TagKeys": ["team"]}) == ALLOW
    assert (
        evaluator.evaluate([tags], "x:Y", "*", {"aws:TagKeys": ["team", "owner"]})
        == IMPLICIT_DENY
    )
    tags["Condition"] = {"ForAnyValue:StringEquals": {"aws:TagKeys": ["owner"]}}
    assert (
        evaluator.evaluate([tags], "x:Y", "*", {"aws:TagKeys": ["team", "owner"]})
        == ALLOW
    )


def test_numeric_bool_date_ip_arn():
    def check(cond, ctx):
        stmt = {"Effect": "Allow", "Action": "*", "Resource": "*", "Condition": cond}
        return evaluator.evaluate([stmt], "a:B", "*", ctx) == ALLOW

    assert check({"NumericLessThan": {"s3:max-keys": "10"}}, {"s3:max-keys": "5"})
    assert not check({"NumericLessThan": {"s3:max-keys": "10"}}, {"s3:max-keys": "50"})
    assert check(
        {"Bool": {"aws:SecureTransport": "false"}}, {"aws:SecureTransport": False}
    )
    assert check(
        {"DateLessThan": {"aws:CurrentTime": "2030-01-01T00:00:00Z"}},
        {"aws:CurrentTime": "2026-12-10T12:00:00Z"},
    )
    assert check(
        {"IpAddress": {"aws:SourceIp": "10.0.0.0/8"}}, {"aws:SourceIp": "10.1.2.3"}
    )
    assert not check(
        {"NotIpAddress": {"aws:SourceIp": "10.0.0.0/8"}}, {"aws:SourceIp": "10.1.2.3"}
    )
    assert check(
        {"ArnLike": {"aws:PrincipalArn": "arn:aws:iam::*:role/app-*"}},
        {"aws:PrincipalArn": "arn:aws:iam::123456789012:role/app-reader"},
    )


def test_not_action_not_resource():
    stmts = [
        {
            "Effect": "Allow",
            "NotAction": "iam:*",
            "NotResource": "arn:aws:s3:::secret/*",
        }
    ]
    assert evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::public/k") == ALLOW
    assert (
        evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::secret/k")
        == IMPLICIT_DENY
    )
    assert evaluator.evaluate(stmts, "iam:ListRoles", "*") == IMPLICIT_DENY


def test_policy_variables_in_resource():
    stmts = [
        {
            "Effect": "Allow",
            "Action": "s3:GetObject",
            "Resource": "arn:aws:s3:::home/${aws:username}/*",
        }
    ]
    ctx = {"aws:username": "alice"}
    assert (
        evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::home/alice/f", ctx)
        == ALLOW
    )
    assert (
        evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::home/bob/f", ctx)
        == IMPLICIT_DENY
    )
    # no value for the variable: the statement matches nothing
    assert (
        evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::home//f")
        == IMPLICIT_DENY
    )
    assert evaluator.substitute("a${*}b${aws:x, 'dflt'}", {}) == "a*bdflt"


def test_resource_match_is_case_sensitive_and_brackets_are_literal():
    stmts = [
        {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::b/[a]*"}
    ]
    assert evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::b/[a]x") == ALLOW
    assert (
        evaluator.evaluate(stmts, "s3:GetObject", "arn:aws:s3:::b/ax") == IMPLICIT_DENY
    )
    upper = [
        {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::B/*"}
    ]
    assert (
        evaluator.evaluate(upper, "s3:GetObject", "arn:aws:s3:::b/x") == IMPLICIT_DENY
    )
