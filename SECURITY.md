# Security policy

oblako runs AWS-shaped services on your own machine for development and testing.
It is not meant to face a network: services listen on this machine and its
containers only, and the dashboard answers only `localhost`. It doesn't check
credentials or IAM policies. The
[security model](https://oblako-sdk.almostly.ai/security.html) lists what oblako
protects and what it doesn't check.

## Reporting a vulnerability

Please report vulnerabilities privately through GitHub: open the repository's
**Security** tab and choose **Report a vulnerability**. Do not open a public issue.

Include what you found, how to reproduce it, and the oblako version
(`pip show oblako`). You will get a reply within a week. Fixes ship in the next
release, and the advisory credits you unless you prefer otherwise.

## Supported versions

Only the latest release receives security fixes.
