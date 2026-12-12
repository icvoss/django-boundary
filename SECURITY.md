# Security Policy

## Supported Versions

| Version | Supported |
|---------|-----------|
| 1.x (latest minor) | Yes |
| 1.x (earlier minors) | No: upgrade to the latest minor, which is backwards compatible under the 1.x stability commitment (ADR-116) |
| < 1.0 | No |

Only the latest `1.x` minor release receives security fixes. The
[threat model](docs/explanation/threat-model.md) lists what boundary protects,
its trust boundaries and the test that guards each control.

## Reporting a Vulnerability

Please do **not** open a public GitHub issue for security vulnerabilities.

Report vulnerabilities by email to **itsonlyme@nigelcopley.com**. Include:

- A description of the vulnerability and its potential impact.
- Steps to reproduce or a minimal proof-of-concept.
- The django-boundary version you tested against.
- Any suggested remediation if you have one.

You will receive an acknowledgement within **3 business days**. We aim to
provide an initial assessment within **7 days** of receipt.

## Disclosure Policy

django-boundary follows **coordinated disclosure** with a **90-day embargo**
period:

1. Vulnerability is reported privately to the maintainers.
2. Maintainers assess severity and develop a fix.
3. A patched release is published.
4. A security advisory is issued at the same time as the release.
5. If no fix is available after 90 days, the reporter may disclose publicly.

We will credit reporters in the advisory unless anonymity is requested.
