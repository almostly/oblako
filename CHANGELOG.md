# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Commits follow `Service(<+|~|->): description`, where `+` = **Added**, `~` =
**Changed**, `-` = **Removed**. Running `cz bump` turns those commits into the
versioned entries below.

## v0.9.0 (2026-12-30)

Redshift gets row-level security, and oblako is measured against AWS's own
recorded tests: S3 and SQS refuse and answer more as AWS does, and Athena speaks
the protocol current boto3 uses. See [Fidelity](https://oblako-sdk.almostly.ai/fidelity.html).

### Added

- **Redshift**: row-level security. `CREATE`, `ALTER`, `DROP`, `ATTACH` and `DETACH RLS POLICY` and `ALTER TABLE ... ROW LEVEL SECURITY { ON | OFF } [CONJUNCTION TYPE { AND | OR }]` keep policies, attachments and each table's setting, read back from `svv_rls_policy`, `svv_rls_attached_policy` and `svv_rls_relation`. PostgreSQL's own row-level security enforces them on SELECT, UPDATE and DELETE: a user no policy reaches sees no rows, and `GRANT IGNORE RLS TO ROLE r` lets r's members read past them. Dropping a table drops its attachments, as on Redshift
- **SQS** (8025): a front before moto's queues that refuses what AWS refuses, with AWS's codes and messages: attribute values and names, redrive and redrive-allow policies, queue policies, tags, queue names, message attributes, FIFO group and deduplication IDs, message size and batches. FIFO sends get a `SequenceNumber`, and moto's errors carry `x-amzn-query-error`. Run `oblako configure` again so a profile's SQS endpoint moves to 8025
- **S3**: public access blocks (`PutPublicAccessBlock`, `GetPublicAccessBlock`, `DeletePublicAccessBlock`), with AWS's errors for a missing configuration and a malformed document
- **S3**: object responses carry `x-amz-server-side-encryption` (`AES256`, or the encryption the request asked for) and `Accept-Ranges: bytes`, as S3's do
- **Athena**: the REST-JSON protocol that botocore 1.44 and later use, next to JSON 1.1: current boto3 got a 404 on every Athena call. `GetQueryResults` with `QueryResultType=DATA_MANIFEST` returns the files a CTAS wrote, which awswrangler 3.19 reads
- **Docs**: [Fidelity](https://oblako-sdk.almostly.ai/fidelity.html), how oblako fares on the AWS Emulator evaluation suite's S3, DynamoDB and SQS wire tests, and a nightly CI comparison of the same calls against AWS Emulator

### Changed

- **Athena**: a failed query's `StateChangeReason` starts with the error name (`SCHEMA_NOT_FOUND: line 1:15: ...`), and result columns carry `Precision`, `Scale`, `Nullable` and `CaseSensitive`, as Athena's do. dlt and PyAthena depend on both
- **S3**: errors name a bucket in `<BucketName>` and carry `<RequestId>` and `<HostId>`

## v0.8.0 (2026-12-11)

IAM is enforced and EKS is real: an opt-in IAM gateway checks signatures and
holds role sessions to their policies, and an EKS cluster is a kind cluster with
IRSA, `kubectl` sign-in through IAM, and EC2 instances as nodes for managed node
groups and Karpenter. See [IAM enforcement and IRSA](https://oblako-sdk.almostly.ai/irsa.html)
and [EKS nodes and Karpenter](https://oblako-sdk.almostly.ai/eks-nodes.html).

### Added

- **IAM gateway** (`oblako up iam-gateway`, 8019): an opt-in endpoint for every service that checks SigV4 signatures and enforces a role session's identity policies before forwarding to oblako. Its STS answers `AssumeRoleWithWebIdentity` (the token checked against an oblako OIDC issuer and the IAM provider registered for it, then the role's trust policy), `AssumeRole` and `GetCallerIdentity`. See [IAM enforcement and IRSA](https://oblako-sdk.almostly.ai/irsa.html)
- **IAM**: the policy evaluator checks `Condition` blocks (String, Arn, Bool, Null, Numeric, Date and IpAddress operators, `IfExists`, `ForAnyValue`/`ForAllValues`), `NotAction`, `NotResource` and policy variables, and evaluates trust policies for Federated and Service principals
- **EKS** (`oblako up eks`, 8023): `CreateCluster` starts a kind cluster that signs service-account tokens with its own OIDC issuer; `DescribeCluster` reports the real status, endpoint, CA and `identity.oidc.issuer`. A pod identity webhook (8024) gives pods whose service account has `eks.amazonaws.com/role-arn` their token and role, as on EKS, with `AWS_ENDPOINT_URL` at the IAM gateway
- **EKS**: a cluster tagged `oblako:oidc-issuer=local` (or every cluster, with `OBLAKO_OIDC_ISSUER=local`) gets an issuer oblako serves, `https://localhost:8024/id/<ID>`, with its discovery document and keys over HTTPS, so Terraform's `tls_certificate` and eksctl can fetch it
- **EKS**: `kubectl` signs in with IAM. `aws eks update-kubeconfig` and `aws eks get-token` work: each cluster's API server asks oblako's token webhook who signed the token (the `oblako` profile or a role session from the IAM gateway's STS), then maps the caller through access entries (`CreateAccessEntry`, `AssociateAccessPolicy` and the rest of the API, with access policies bound to Kubernetes' `cluster-admin`, `admin`, `edit` and `view`) or the `aws-auth` ConfigMap, following the cluster's `authenticationMode`
- **EKS**: EC2 instances tagged for a cluster join it as nodes (a `kindest/node` container per instance, with the AWS provider ID, the instance type and zone labels, and the labels and taints from its user data), and leave when they stop or terminate. Managed node groups launch, scale and delete their instances, and Karpenter provisions and consolidates nodes with `CreateFleet`. See [EKS nodes and Karpenter](https://oblako-sdk.almostly.ai/eks-nodes.html)
- **Redshift**: `SHA2`, `SHA1` (and `SHA`, `FUNC_SHA1`) and `CRC32` (CRC-32C), returning lowercase hex as Redshift does

### Changed

- **IAM**: resource ARNs in policies match case-sensitively, and `[` `]` are literal, as in IAM
- **Profile**: the `eks` endpoint is the EKS engine (8023), not moto
- **EKS**: the pod identity webhook also covers `kube-system` (not the control plane's own pods), where add-ons such as Karpenter run, and sets `AWS_ENDPOINT_URL_STS` beside `AWS_ENDPOINT_URL`, since the AWS SDK for Go v2 asks STS for web identity credentials before it reads `AWS_ENDPOINT_URL`
- **IAM gateway**: STS refusals are written to its log with the reason, and a role whose trust policy isn't valid JSON is refused instead of failing the request
- **IAM gateway**: a presigned URL for a service other than S3 verifies whether it was signed over `UNSIGNED-PAYLOAD` or the empty body's hash (botocore's form)

## v0.7.9 (2026-11-29)

Security fixes: other machines and web pages can no longer reach oblako's dashboard
or its engines, and inputs that name files or run SQL stay inside their folder or
database role. A new page, [Security model](https://oblako-sdk.almostly.ai/security.html),
lists what oblako protects and which AWS checks it doesn't make.

### Changed

- **Dashboard**: serves files only from its own build (an encoded `../` path returned any file the user could read). It answers only requests addressed to `localhost`, `127.0.0.1` or `::1`, which stops DNS rebinding; `OBLAKO_DASHBOARD_HOSTS` adds names for `--host`. It accepts state-changing requests only from its own page or the Vite dev server, and refuses requests a page on another site sends, so another site can no longer run Python through the Notebook API
- **Engines**: the S3 extensions (8020), Glue catalog (8486), Lambda shim (3001) and MWAA (8016) listen on `127.0.0.1` and `::1`, plus the address containers reach the host on (the docker bridge's gateway, or Apple container's vmnet gateway), not on every interface. `oblako redshift-data`, `rds-data`, `bedrock-runtime`, `cloudformation` and `agentcore run` listen on `127.0.0.1`. `OBLAKO_BIND_ADDRESS` still opens them to a network on purpose
- **Containers**: when oblako can't find the docker bridge's gateway, ports are published on `127.0.0.1` only (they were published on every interface)
- **Redshift ML**: a database user can no longer queue SQL for the agent to run as superuser. `CREATE MODEL` records a model through `pg_oblako.record_model`, which checks the caller's role, the schema and that the prediction functions are free; the agent trains logged in as the model's creator, in their role, and never replaces a function that isn't the model's own. Users drop only their own models, and every user can read `svv_ml_model_info`. Models queued before this release by a direct insert are marked failed
- **SageMaker**: `ChannelName` must match SageMaker's pattern, be unique and not be `.` or `..`, so input data can't be written outside the job's folder
- **MWAA**: environment names must match MWAA's pattern (an environment named `..` made delete remove `~/.oblako`)
- **Firehose**: the S3 location and role in Redshift `COPY` are quoted
- **Moto**: the image is pinned to 5.2.6 by digest, since it gets the Docker socket
- **CI**: every GitHub Action is pinned to a commit SHA; Dependabot proposes bumps

## v0.7.8 (2026-11-29)

Glue's Python shell library set `none` has the botocore AWS lists, and a test checks the
Feature Store against answers recorded on SageMaker.

### Changed

- **Glue**: Python shell jobs with `library-set` `none` run with botocore 1.23.5, the version AWS lists for that set (it was 1.24.21). The AWS CLI stays out of both sets, because the awscli AWS lists, 1.23.5, needs botocore 1.25.5
- **SageMaker**: a test replays 52 Feature Store cases (control-plane refusals, which write the online store keeps, ISO and `Fractional` event times, record checks) and compares every answer with SageMaker's, recorded on 2026-11-28; `python -m tests.sagemaker.featurestore_parity --profile <aws profile>` records them again
- **Docs**: the book's CI pins oblako 0.7.7

## v0.7.7 (2026-11-29)

oblako's PostgreSQL presents one certificate per machine, so clients verify it with
`sslmode=verify-full`, as they verify RDS with its CA bundle.

### Changed

- **RDS**: every PostgreSQL container, for `oblako up rds` and the DB instances and read replicas created through the RDS API, presents this machine's certificate, `~/.oblako/rds/tls/server.crt`. It names `localhost`, `127.0.0.1` and `*.<region>.rds.localhost`, so `sslmode=verify-full` with `sslrootcert` pointed at that file verifies the server at every endpoint. It is made once, again when a region in use is missing from it, and under a file lock. Containers started before this release keep their old certificate until `oblako down rds` and `oblako up rds` recreate them. `docker compose up rds` and the Kubernetes backend keep a certificate made in the container, where `sslmode=require` works

## v0.7.6 (2026-11-29)

oblako's PostgreSQL accepts TLS, as RDS does, so Feast and psycopg connect with
their default `sslmode=require`. `oblako down rds` also stops the RDS control plane.

### Changed

- **RDS**: PostgreSQL serves TLS with a self-signed certificate each container makes when it first starts, for `oblako up rds`, `docker compose up rds` and the DB instances and read replicas created through the RDS API. Clients that default to `sslmode=require`, such as psycopg and Feast's Postgres stores, connect as they are. `verify-full` is not available, since no certificate is trusted ahead of time
- **RDS**: `oblako down rds` stops the rds-control proxy that `oblako up rds` starts

## v0.7.5 (2026-11-28)

Fixes for 0.7.4. The Feature Store offline store installs what it needs, and Athena
starts the Trino engine it runs on.

### Fixed

- **SageMaker**: the `sagemaker` extra declares `pyarrow`, which the Feature Store offline store writes Parquet with. In 0.7.4 a plain install lacked it, so every `PutRecord` to a group with an offline store failed. A group with an offline store and no working pyarrow is now refused at `CreateFeatureGroup`, before any S3 location or Glue table is created
- **Athena**: `oblako up athena` starts the Iceberg REST catalog and Trino before the Glue engine. Before, queries failed with `Errno 61`. A query while Trino is down says so and names the command that starts it

## v0.7.4 (2026-11-28)

The SageMaker Feature Store behaves as SageMaker does, checked against SageMaker
itself. Its online store keeps the latest event time, its validation and errors
match, and its offline store is a Glue table that Athena runs point-in-time
queries over. Glue Python shell job output goes to the log groups Glue uses.

### Changed

- **SageMaker**: the Feature Store online store keeps the latest event time per record id, not the last write. A write at the same event time replaces the record. `DeleteRecord` takes effect at or after the stored event time and hides later writes with earlier event times
- **SageMaker**: `PutRecord`, `DeleteRecord` and `GetRecord` parse event times and values as SageMaker does:
  - ISO-8601 with `Z` or an offset up to `±18:00`, 1 to 9 fraction digits, `24:00:00` and `23:59:60`, within years 0000 to 9999 in UTC
  - Unix seconds for `Fractional` event times
  - Integral values as 64-bit integers, so `001` is `1`
  - Refusals use `ValidationError` and SageMaker's messages, for unknown groups too
- **SageMaker**: `CreateFeatureGroup` refuses invalid, reserved and duplicate feature names, unknown feature types, more than 2,500 features, and a missing or `Integral` event time, with SageMaker's messages
- **SageMaker**: the offline store uses SageMaker's S3 layout, partitioned by event time, and writes uncompressed Parquet with `write_time`, `api_invocation_time` and `is_deleted`. `DeleteRecord` adds an `is_deleted` row. `CreateFeatureGroup` registers `sagemaker_featurestore.<group>_<created>` in the Glue Data Catalog unless `DisableGlueTableCreation` is set, so Athena queries it
- **Athena**: tables read their subfolders, as Athena does, and booleans come back as `true` and `false`
- **Glue**: Python shell job output goes to `/aws-glue/python-jobs/output` and `/error`, as on Glue

## v0.7.3 (2026-11-06)

Glue Python shell jobs run as they do on AWS: plain Python 3.9 with Glue's
libraries, not in the Spark container. Two Redshift fixes to the superuser
password rule and the move to 127-byte names. The Redshift image keeps its tag,
so a machine that already has it gets these after
`docker pull public.ecr.aws/oblako/redshift-local:16` and a restart of Redshift.

### Changed

- **Glue**: a job with `Command.Name` `pythonshell` runs as Python 3.9 with no Spark, in an image built on first use with Glue's `library-set` (`analytics` pins the versions AWS lists, `none` has botocore only), instead of in `amazon/aws-glue-libs:5` on Python 3.11. `--additional-python-modules` is pip-installed, `--extra-py-files` go on the path, `awsglue.utils.getResolvedOptions` works, boto3, awswrangler and s3fs reach oblako, and redshift_connector trusts oblako's Redshift. `PythonVersion` `3` means 3.9 and `MaxCapacity` defaults to 0.0625, as on Glue

### Fixed

- **Redshift**: the superuser password rule also refuses `PASSWORD ''`, and runs for superusers only, so a non-superuser's error no longer tells whether another user has a password
- **Redshift**: the move to 127-byte names restores a superuser without a password as a superuser, and stops if it cannot tell whether a database has `ALTER` and `DROP` grants instead of leaving them out
## v0.7.2 (2026-10-25)

A connection's first Redshift `COPY` or `UNLOAD` starts three times faster, and
two Redshift fixes. The Redshift image keeps its tag, so a machine that already
has it gets these changes after `docker pull public.ecr.aws/oblako/redshift-local:16`
and a restart of Redshift.

### Added

- **Docs**: the listings of *A Data Guide to AWS on oblako*, one folder per chapter, in `docs/book`

### Changed

- **Redshift**: a connection's first `COPY` or `UNLOAD` takes about 0.17 s instead of 0.5 s, so a pipeline that connects for each run is no longer slowed by it

### Fixed

- **Redshift**: `pg_user_info.usecatupd` reads `true` for superusers, and `WHERE usecatupd` works instead of failing with a syntax error
- **Redshift**: a multi-node cluster whose leader has no certificate, as with a Docker daemon that can't see `~/.oblako`, becomes `available` instead of timing out after 300 s

## v0.7.1 (2026-10-24)

Redshift's rules and views for superuser passwords, as checked on Redshift
Serverless.

### Added

- **Redshift**: `pg_user_info` and `svv_user_info`, for superusers, with Redshift's columns; `pg_user_info.passwd` is `********` for every user, a disabled password included

### Changed

- **Redshift**: an `ALTER USER` that would leave a superuser without a password (`CREATEUSER` for a user whose password is disabled, or `PASSWORD DISABLE` for a superuser) is refused with "Superusers cannot have disabled passwords", unless the same statement also gives a password or `NOCREATEUSER`

### Fixed

- **Redshift**: a data directory from before the ALTER and DROP privileges (oblako 0.3) moves to 127-byte names instead of stopping the engine on start
- **Redshift**: a multi-node cluster reports `available` only once its endpoint serves connections, so the first connection no longer fails now and then

## v0.7.0 (2026-10-23)

oblako now needs Python 3.11 or later, and its locked dependencies are past the
open security advisories.

### Removed

- **oblako**: Python 3.10 support; Python 3.10 reaches end of life this month, and Pillow's fixes for its current advisories ship only in Pillow 13, which needs 3.11

### Changed

- **oblako**: locked dependencies upgraded past their security advisories (GitPython, MLflow, aiohttp, cryptography, Pillow and others); SQLAlchemy stays at 2.0.50, as sqlalchemy-redshift 1.0.0 fails reflection on 2.0.55
- **Dashboard**: frontend dependencies upgraded past their advisories, with one KaTeX version throughout

## v0.6.0 (2026-10-18)

Glue for an incremental sync from RDS PostgreSQL into another Postgres, such as
Supabase: job bookmarks, JDBC crawls, jobs reading and writing through Glue
connections, and Secrets Manager inside jobs.

### Added

- **Glue**: job bookmarks: with `--job-bookmark-option job-bookmark-enable`, a read that names `jobBookmarkKeys` returns only the rows past the last committed run, `job.commit()` saves the bookmark, and `GetJobBookmark` / `ResetJobBookmark` read and clear it
- **Glue**: crawlers take JDBC targets: a PostgreSQL or Redshift database's tables and views, through a Glue connection (its user or its Secrets Manager secret), cataloged as `<database>_<schema>_<table>` with Glue's types, so a job's `from_catalog` reads them through the connection
- **Glue**: jobs reach oblako's RDS instances at their endpoints (`<id>.<region>.rds.localhost`); reading and writing through Glue connections (`connectionName`, `from_jdbc_conf`) is tested end to end

### Changed

- **Glue**: job containers reach every oblako service through `AWS_ENDPOINT_URL_*`, so a job's `boto3.client("secretsmanager")` reads oblako's secrets with no endpoint in the script

## v0.5.0 (2026-10-13)

More Redshift parity from pgsesame's Serverless runs: the system permissions on users
and roles, and no superuser without a password. The image now builds on native
amd64 and arm64 runners.

### Added

- **Redshift**: the system permissions CREATE USER, ALTER USER, DROP USER and CREATE ROLE, granted to and revoked from roles (one or a list) and listed in svv_system_privileges, as on Redshift Serverless

### Changed

- **Redshift**: CREATE USER ... CREATEUSER PASSWORD DISABLE is refused with "CREATEUSER and PASSWORD DISABLE are incompatible", as on Redshift Serverless
- **CI**: the Redshift image builds on native amd64 and arm64 runners with a layer cache, in minutes rather than the 40 the emulated arm64 build took

## v0.4.1 (2026-10-11)

One more Redshift gap from pgsesame's Serverless parity run, and the Data API's
batch ids and errors as AWS reports them.

### Changed

- **Redshift**: ALTER DEFAULT PRIVILEGES FOR USER x IN SCHEMA s, GRANT or REVOKE, is refused with "permission denied for schema s" unless x can create in s (directly, through a group, role or PUBLIC, as owner or superuser), whoever runs it, as on Redshift Serverless
- **Redshift Data**: BatchExecuteStatement has its own id, its statements' ids are `<id>:1`, `<id>:2`, ..., and a failed batch's Error reads `Query #n failed with ERROR: ...`; statement errors start with `ERROR:` as on AWS

## v0.4.0 (2026-10-10)

Two more Redshift gaps from pgsesame's Serverless parity run: the ACCESS SYSTEM TABLE
system permission, and pg_group however a query names it.

### Added

- **Redshift**: the ACCESS SYSTEM TABLE system permission (GRANT/REVOKE ... TO/FROM ROLE), held through roles: its holders see every row of the SVV views without becoming superusers; svv_system_privileges; USER_IS_MEMBER_OF and ROLE_IS_MEMBER_OF, which take a superuser or that permission to ask about another user

### Changed

- **Redshift**: pg_group takes an alias and, with pg_catalog. or without, lists only groups

## v0.3.0 (2026-10-10)

Redshift parity from a run of pgsesame against Redshift Serverless: 127-byte names,
ALTER and DROP privileges, the system roles, quoted names folded as Redshift folds
them, Data API sessions; redtape compat gives way to pgsesame.

### Added

- **Redshift**: names run to 127 bytes as on Redshift, the engine built with NAMEDATALEN 128; a data directory with 63-byte names is dumped and restored on first start (kept in `oblako-names64-backup/`); the multi-node variant isn't moved
- **Redshift**: ALTER and DROP privileges on tables, views and schemas, granted, read back from the SVV views and enforced as on Redshift Serverless
- **Redshift**: the system-defined roles sys:monitor, sys:operator, sys:dba, sys:superuser and sys:secadmin; secadmin manages masking, the rest read the grant views, dba drops
- **Redshift**: DROP ROLE ... FORCE | RESTRICT; RESTRICT, the default, refuses a role still granted or holding another, as on Redshift
- **Redshift**: CREATE VIEW ... WITH NO SCHEMA BINDING, as an ordinary view: created, granted and read as on Redshift, bound underneath
- **Redshift Data**: sessions (SessionKeepAliveSeconds, SessionId) share one connection and its transaction, and BatchExecuteStatement runs as one transaction, as on AWS

### Changed

- **Redshift**: quoted object names fold to lower case unless the session sets enable_case_sensitive_identifier, as on Redshift; user names keep their case
- **Redshift**: a role attached to a masking policy at PUBLIC's priority replaces PUBLIC's attachment, as on Redshift Serverless
- **Redshift**: GRANT and REVOKE CONNECT ON DATABASE are a syntax error, as on Redshift Serverless
- **Redshift**: svv_user_grants shows a non-superuser only its own roles, and svv_role_grants the roles it has or owns, as on Redshift
- **Redshift**: a user who isn't a superuser can drop its own tables, views and schemas; the drop event triggers tidy their catalogs as their owner
- **Redshift Data**: BatchExecuteStatement refuses more than 40 statements, as AWS does
- **Docs**: access management as code with pgsesame, and its diagram; every function and class in the package has a docstring, enforced by a test; US spelling

### Removed

- **Redshift**: redtape compat; the access-management catalog checks follow pgsesame's reads

## v0.2.0 (2026-10-07)

Redshift's identities, privilege views and dynamic data masking, checked against
Redshift Serverless; the RDS Data API's arrays as on AWS.

### Added

- **Redshift**: users, groups and roles kept apart as Redshift keeps them (CREATE ROLE, GRANT ROLE, TO ROLE grantees), and the SVV views access tools read: svv_roles, svv_user_grants, svv_role_grants and svv_relation, schema, database, function and default privileges, matching Redshift Serverless row for row
- **Redshift**: GetClusterCredentialsWithIAM and Serverless GetCredentials map the caller to an IAM:/IAMR: database user; NOCREATEUSER works
- **Docs**: the companion book is served at /book/, and docs deploys leave it in place (#69)
- **Redshift**: queries read masked columns as Redshift's: each user sees what its highest-priority attachment gives it (its own, a role's, PUBLIC's), in joins, subqueries and CTEs; the table stays a plain table, and ALTER, ATTACH and DETACH take effect for the next query
- **Redshift**: dynamic data masking policies: CREATE, ALTER, DROP, ATTACH and DETACH MASKING POLICY with Redshift Serverless's rules, read back from svv_masking_policy and svv_attached_masking_policy; svv_column_privileges (queries are not masked yet)

### Changed

- **Redshift**: ACL strings leave out grants to roles, as Redshift's do
- **Docs**: the quick start, CLI reference, dashboard pages and README services match the code; the diagrams and README carry the oblako icon
- **Redshift**: masked reads as on Redshift Serverless: a superuser is masked by its own role grants only (PostgreSQL counted it a member of every role), and a user granted some columns of a masked table reads those, `*` included
- **RDS**: the RDS Data API returns PostgreSQL arrays as `arrayValue` (and as JSON arrays in `formattedRecords`), as AWS does, not as `{a,b}` text

## v0.1.0 (2026-10-05)

The first release.

### Added

- **Glue**: triggers and workflows: on-demand, scheduled and conditional triggers, workflow runs that follow the graph
- **Glue**: crawlers and classifiers: S3 targets crawled into tables with partitions and inferred schemas
- **Examples**: the Feast notebook runs on a provisioned cluster or a Redshift Serverless workgroup
- **EventBridge**: Redshift scheduled queries as on AWS: cron schedules, Serverless targets, batches, WithEvent; the proxy is oblako's EventBridge endpoint
- **Redshift**: GetClusterCredentials issues real temporary credentials; every awswrangler.redshift function is tested
- **Glue**: connections: Create, Get, GetConnections, Update, Delete and BatchDelete, so awswrangler's connect(connection=...) works
- **Redshift**: UNLOAD's PARTITION BY, MANIFEST, JSON and compression, with files named as Redshift names them
- **Redshift**: awsdatacatalog.<db>.<table> names, Redshift's auto-mounted Data Catalog; MERGE from a distributed source on Citus
- **Redshift**: ALTER TABLE on Iceberg tables: columns, type widening, compression, partition evolution
- **Redshift**: MERGE into Iceberg tables; Iceberg DDL answers with a command, not a status row
- **Redshift**: Apache Iceberg tables: CREATE EXTERNAL SCHEMA, CREATE TABLE ... USING ICEBERG, INSERT, UPDATE, DELETE
- **Release**: publish oblako to PyPI from a version tag, through trusted publishing
- **CLI**: the oblako banner, in block letters and oblako blue
- **CLI**: oblako configure writes an AWS profile whose endpoints are oblako's
- **MWAA**: environments run AWS's own Airflow image, with DAGs from S3 and InvokeRestApi
- **Redshift**: Serverless namespaces and workgroups, in the API, the Data API and CloudFormation (#52)
- **Redshift**: multi-node clusters from CreateCluster, on a native multi-arch Citus image (#48)
- **RDS**: a real PostgreSQL per DB instance, with read replicas and logical replication (#45)
- **Glue**: the Glue job API, so jobs are created and run with plain boto3 (#42)
- **Athena**: query S3 Tables through s3tablescatalog/<bucket>, as on AWS (#41)
- **S3Tables**: serve the S3 Tables Iceberg REST endpoint, so PyIceberg configured for AWS runs unchanged (#40)
- **Glue**: Parquet and Iceberg tables in the Data Catalog, queried by Athena (#38)
- **S3**: bucket policies and event notifications to Lambda, SQS, SNS and EventBridge (#37)
- **S3**: object and bucket tagging, and S3 Inventory, in front of S3Proxy (#36)
- **CLI**: oblako up starts the in-process API engines, like s3vectors (#35)
- **redshift**: accept PASSWORD DISABLE on CREATE / ALTER USER (#30)
- **redshift**: access management as code via redtape compat (#28)
- **docs**: refresh SDK landing + architecture with diagrams (#24)
- **redshift**: COPY from JSON (auto / noshred / jsonpaths) + compression (#23)
- **services**: local S3 Vectors + S3 Tables (#22)
- **services**: surface ECS + EKS control plane + ECS task metadata endpoint (#20)
- **SageMaker**: multi-model endpoints (MME)
- **EventBridge**: fire Redshift Data targets + scheduled rules
- **Bedrock**: Guardrails (create/get/list/delete + ApplyGuardrail)
- **Athena**: boto3 athena API executed via the Trino engine
- **Firehose**: local Kinesis Data Firehose (DirectPut -> S3)
- **services**: surface moto-backed services (Secrets Manager, SSM, STS, KMS, Logs, ECR, EventBridge)
- **SageMaker**: Model Registry (package groups + versioned packages + approval)
- **Bedrock**: streaming (InvokeModelWithResponseStream + ConverseStream)
- **SageMaker**: async-inference SNS notifications (NotificationConfig)
- **SageMaker**: Asynchronous Inference (InvokeEndpointAsync)
- **DynamoDB**: native vector search (SearchVectors) over DynamoDB Local
- **Bedrock**: real embeddings via invoke_model on embed models
- **Bedrock**: expand foundation-model catalog to what oblako can serve
- **SageMaker**: Model Monitor - Data Capture + monitoring schedules
- **SageMaker**: local Feature Store (online KV + offline S3 Parquet)
- **SageMaker**: serverless-MLflow training example + endpoint variant echo
- **SageMaker**: resource CRUD, tags, Stop*, and Studio domains/profiles
- **SageMaker**: Automatic Model Tuning (HPO) via Syne Tune -> AMT (increment)
- **SageMaker**: local pipeline example + training Environment passthrough
- **SageMaker**: local processing jobs (create_processing_job)
- **SageMaker**: account-free client stubs + local_gpu passthrough
- **SageMaker**: local batch transform (create_transform_job)
- **SageMaker**: local real-time endpoints + invoke_endpoint
- **SageMaker**: local control-plane engine: create_training_job runs in Docker
- **Redshift**: COPY/UNLOAD<->S3 bridge, SUPER/PartiQL, LISTAGG, PIVOT/UNPIVOT (#18)
- **Redshift**: auto-distribute DISTKEY/DISTSTYLE on the cluster (increment #2) (#16)
- **Redshift**: MPP cluster variant on Citus (increment #1) (#15)
- **Redshift**: sqlalchemy-redshift catalog reflection (unblocks Alembic) (#14)
- **Commitizen**: Service(+/~/-) commit format and Keep a Changelog (#12)

### Changed

- **SageMaker**: local pipelines read S3Prefix inputs under when_required; model package versions are never reused
- **Redshift**: each oblako certificate has its own subject, and oblako trust drops stale ones
- **Redshift**: oblako trust survives a redshift-connector reinstall; oblako trust --remove undoes it
- **Examples**: the Feast notebook uses oblako's DynamoDB endpoint, so apply re-runs; outputs refreshed
- **Redshift**: enable_case_sensitive_identifier exists, off as on Redshift, so awswrangler's to_sql(add_new_columns=True) works
- **Redshift**: selected SUPER items are named after the path's last key, cast or not, as Redshift Serverless names them
- **Glue**: a job's S3 output is the data files only, as AWS Glue 5.0 writes it, with no directory markers
- **Redshift**: a SUPER value selected through dot navigation comes back as JSON text, named after its last step, as Redshift sends it
- **CLI**: oblako configure won't drop profile settings a newer oblako wrote, unless --force
- **CloudFormation**: AWS::IAM::Role gets its inline Policies and ManagedPolicyArns, and deletes cleanly
- **S3**: CreateBucket on a bucket you already own succeeds in us-east-1, as on S3; other Regions keep BucketAlreadyOwnedByYou
- **Redshift**: UNLOAD into a non-empty prefix fails unless ALLOWOVERWRITE or CLEANPATH, and files are named after the prefix as written
- **Redshift**: VARCHAR(MAX) is VARCHAR(65535), as Redshift stores and reflects it, so a longer value is refused
- **Redshift**: oblako trust trusts this machine's certificate and any running compose container's, not one or the other
- **Redshift**: Iceberg tables behave as Redshift Serverless does: NOT NULL, plain VARCHAR, Redshift's errors and SHOW TABLE
- **Examples**: every demo notebook re-run against oblako; the fraud stream notebook generates its transactions, so it runs from a fresh clone
- **Services**: KinesisService is exported from oblako.services, like the other services
- **Examples**: the OpenSearch RAG example runs on current opensearch-py, Bedrock batch asks factual prompts; cfn-lint checks the SAM and ECS templates again
- **Examples**: the credit-risk demo notebooks are now credit-scoring
- **Docs**: the architecture diagrams carry the new oblako logo
- **Redshift**: Redshift's storage clauses are stripped only from the CREATE TABLE statements of a multi-statement query
- **Redshift**: docker compose's Redshift containers make their own TLS certificate, and oblako trust reads it while they run
- **Repo**: untrack the docs build, drop local paths from notebook outputs, add SECURITY.md and CONTRIBUTING.md
- **Redshift**: each machine makes its own TLS certificate; the image no longer ships a shared key
- **Docs**: version the README logo URLs, so GitHub's image cache fetches the new logo
- **Services**: containers publish their ports on this machine only
- **CLI**: the dashboard listens on this machine only; OBLAKO_PORT_<NAME> moves a service off a taken port
- **Redshift**: system objects live in pg_catalog, so SQLAlchemy and Alembic see only user tables
- **Docs**: new oblako logo in the README and the docs sidebar
- **ECS**: inject task secrets from SSM and Secrets Manager; refuse invalid Fargate sizes
- **ECS**: plain boto3 RunTask runs the task as a real container
- **CLI**: the oblako profile sends services it does not list to moto, never to AWS
- **CloudFormation**: default port 8017, off OpenSearch Dashboards' 5601
- **CloudFormation**: sam deploy and sam delete run end to end; stacks persist and roll back
- **Redshift**: Serverless tags, and namespaces without an admin user
- **S3**: virtual-hosted addressing, UTF-8 keys, and S3 Control's tag API for buckets
- **MWAA**: report MWAA's defaults and drop null fields, as a real environment does
- **Firehose**: a CreateDeliveryStream that fails on its Kinesis source leaves nothing behind (#51)
- **CLI**: oblako up fails when a service is not ready, with --timeout (#49)
- **Firehose**: name S3 objects, convert to Parquet and COPY into Redshift as AWS does (#47)
- **DynamoDB**: vector search follows the released API, and tables take tags (#46)
- **RDS**: pgvector in the engine, and Data API decimals as strings, as on AWS (#44)
- **Redshift**: AVG of an integer column returns BIGINT, as on Redshift (#43)
- **Kinesis**: start from the CLI and with oblako up, and fix the crash on start (#39)
- **S3**: pin S3Proxy 4.1.1 so paginating partitioned keys terminates (#34)
- **SageMaker**: align with SDK v3, plus in-engine Redshift ML and engine port checks (#32)
- **docs**: redtape's plan is not reliably empty when converged (#31)
- **redshift**: render group ACLs the way Redshift does, so redtape converges (#29)
- **docs**: uniform diagram width so fonts render consistently (#27)
- **docs**: enlarge diagram text for readability on the docs site (#26)
- **redshift**: fix flaky Citus SORTKEY-index test (#25)
- **docs**: reflect new services + license(+): Apache-2.0 open-core (#21)
- **Firehose**: Kinesis-stream source + Redshift destination
- **DynamoDB**: match AWS SearchVectors score semantics (COSINE distance)
- **DynamoDB**: match real AWS SearchVectors wire shape (parity fix)
- **SageMaker**: run training containers directly (v3-ready, no SDK dependency)
- **Redshift**: SORTKEY -> index + transactional-DDL auto-distribute (polish) (#17)
- **Redshift**: bake a fixed TLS cert so pins survive down -v / clones (#13)
