# Security model

oblako runs AWS's data engines on your machine for development and tests. Its
endpoints don't authenticate or authorize requests, so a test that expects
`AccessDenied` passes against AWS and fails against oblako. The exception is
the opt-in IAM gateway (see [IAM enforcement and IRSA](irsa.md)), which checks
signatures and identity policies for the credentials its STS issues. For
anything it doesn't check, test permissions against an AWS account.

## What oblako protects

oblako assumes that everyone who can reach it is you. Its job is to keep other
machines and other web pages from reaching it:

- **Network.** Services and engines listen on `127.0.0.1`. On Docker engines
  other than Docker Desktop, the ones containers call also listen on the docker
  bridge's gateway, which only the machine's containers reach. If oblako can't
  find that gateway, they listen on `127.0.0.1` only. `OBLAKO_BIND_ADDRESS`
  opens them to a network on purpose (see Network exposure in
  [the quickstart](quickstart.md)).
- **Dashboard.** It listens on `127.0.0.1`. It answers only requests addressed
  to `localhost`, `127.0.0.1` or `::1`, which stops a web page from reaching it
  through DNS rebinding, and it refuses requests that a page on another site
  sends. It serves files only from its own build. With `--host`, other machines
  can reach it: the Host check doesn't stop a caller who sends
  `Host: localhost`, and `OBLAKO_DASHBOARD_HOSTS` adds names it answers.
- **Inputs that name files or run SQL.** SageMaker channel names and MWAA
  environment names must match AWS's patterns, so they can't name a folder
  outside their own. Redshift ML trains each model logged in as the user who
  created it.

## What oblako doesn't check

| Area | On AWS | On oblako |
|---|---|---|
| Credentials | Requests must be signed (SigV4) with valid keys. | Any keys are accepted; signatures aren't checked. Through the IAM gateway (8019), only its STS sessions and the `oblako` profile's keys are accepted, and signatures are checked. |
| IAM policies | Every request is checked against identity and resource policies. | Not checked. Through the IAM gateway, a role session's identity policies are enforced, with `Condition`, `NotAction`, `NotResource` and policy variables; resource policies, permissions boundaries, SCPs and session policies are not. |
| S3 bucket policies | Enforced. | Stored and returned, not enforced. |
| KMS, Secrets Manager | Key policies and IAM control `Decrypt` and `GetSecretValue`. | Served by moto without authorization. |
| RDS Data API | `secretArn` and `resourceArn` select the credentials and cluster, and IAM controls the call. | Both are ignored; statements run with oblako's database login. |
| Execution roles | A Lambda function, Glue job or ECS task gets only its role's permissions. | They run with shared local credentials, and every service accepts them. |
| VPCs and security groups | Control which network paths are open. | Not enforced. RDS and Redshift ports are open to the machine. |
| Database passwords | Set by you. | Default to `oblako`. They protect nothing beyond the machine. |

## Reporting a vulnerability

A way for another machine or another web page to reach oblako, or for input to
escape the folder or database role it belongs to, is a vulnerability. Report it
privately through the repository's **Security** tab (**Report a
vulnerability**), as [SECURITY.md](https://github.com/almostly/oblako/blob/main/SECURITY.md)
describes.
