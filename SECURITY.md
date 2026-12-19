# Security and support

Agentostat is a pre-release. Use the current main branch to reproduce issues with synthetic fixtures. There is no published maintenance window, guaranteed response time or supported public service.

## Report privately

Check the [Security page](https://github.com/BatuhanYilmaz26/agentostat/security) for a private reporting option. If available, use [GitHub private reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability). If unavailable, open a [public issue](https://github.com/BatuhanYilmaz26/agentostat/issues/new) asking the maintainer to establish a private channel. Include only that request. Keep the affected component, reproduction, traces and contact details private until the channel is established.

Over the private channel, include the commit, Python version, affected component, deployment boundary and impact. Use synthetic data. Never send credentials, real transcripts, tenant names or raw database exports. If credentials may have been exposed, follow the operator's incident process immediately.

## Deployment boundaries

- Use the offline CLI with minimized evidence. Treat every input, grader output and link as untrusted data.
- Keep the optional CX lab isolated from external traffic and untrusted input. See the [dependency review](docs/verification.md#dependency-review). Its packages are outside the server extra.
- Network deployments require a trusted identity issuer, encrypted transport, quotas and independent authorization for effects. Review [service access](docs/server.md), [host controls](docs/production.md) and [operational checks](docs/deployment.md).
- On suspected loss of isolation, suspend new writes and exports. Preserve minimized audit receipts. Revoke affected credentials, reconcile downstream effects and verify deletions in quarantine before restoring traffic.
