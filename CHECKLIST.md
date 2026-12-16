# Production-readiness checklist

The security gates from the identity, tenancy and isolation readiness plan
(umbrella `docs/plans/identity-tenancy-production-readiness.md`, section 3
Phase 3 and section 4), applied to django-boundary. A gate is ticked only
with evidence a reader can open: a file in this repository or a job in
`.github/workflows/ci.yml` (job names as GitHub shows them).

Verified against 1.5.0.

| Gate | Status | Evidence |
|---|---|---|
| G1 Threat model | Done | [docs/explanation/threat-model.md](docs/explanation/threat-model.md): assets, trust boundaries, attacker capabilities, and controls C1 to C18, each with the test that fails if the control is removed. Covers cross-tenant reads, RLS bypass roles and resolver trust, as the plan requires for boundary. |
| G2 Security tests | Done | Every control in G1 names its falsifying test under `tests/`. The RLS tests run as the non-superuser `icv_app` role (`NOSUPERUSER NOBYPASSRLS`) provisioned by the "Provision the non-superuser icv_app role for RLS enforcement tests" step of every PostgreSQL leg, and BR-ENV-006 fails a leg on any skipped test, so a missing role cannot pass as green. Findings in the plan's section 2 that touch boundary: SEC-02's boundary half `tests/test_atomic_requests_session_variable.py`; SEC-11 `tests/test_resolver_cache_shared.py`; SEC-14 is hygiene rather than a vulnerability: the downstream middleware paths are deprecated in `src/boundary/checks.py` with removal in the next major, and their current recognition by E004 and W002 stays covered in `tests/test_checks.py`. |
| G3 Supply chain | Done | `pip-audit` on the installed dev environment: ci.yml job "Dependency audit (pip-audit)". Static security analysis: Ruff's `S` (flake8-bandit) rules in `pyproject.toml`, run by ci.yml job "Lint (ruff)". Dependabot for Actions and pip: [.github/dependabot.yml](.github/dependabot.yml). Secret scanning: enabled on the public GitHub repository (repository security settings). Publishing runs on GitHub-hosted runners with OIDC trusted publishing and no stored credential ([.github/workflows/publish.yml](.github/workflows/publish.yml)), so the self-hosted runner concern in step 0.1 does not apply to this package. |
| G4 Disclosure | Done | [SECURITY.md](SECURITY.md): private reporting route, supported-versions table, coordinated disclosure with a 90-day embargo. |
| G5 Coverage and speed | Done | Coverage floor of 90% on the full PostgreSQL leg: ci.yml job "Test (Python 3.12, Django 5.2)" and the rest of that matrix run `--cov-fail-under=90` (94% at 1.5.0). The whole PostgreSQL suite runs in under a minute locally; no slow password hashing is involved. |
| G6 Docs | Done | Tutorial: [docs/tutorial/first-multi-tenant-app.md](docs/tutorial/first-multi-tenant-app.md). How-to for a secure configuration: [docs/how-to/configure-boundary-securely.md](docs/how-to/configure-boundary-securely.md) (non-superuser role, FORCE RLS, `BOUNDARY_STRICT_MODE`, shared resolver cache, `ATOMIC_REQUESTS`). Reference: [docs/reference/settings.md](docs/reference/settings.md) and the README's API, check and signal tables. [RELEASING.md](RELEASING.md) exists. All pages are in the [mkdocs.yml](mkdocs.yml) nav. |
| G7 Consumer proof | **Passed 2026-12-16** | Install 1.5.0 by name on vendablyconnect.com with RLS forced and `ATOMIC_REQUESTS` both on and off, and run the cross-tenant read and the selection spoof as acceptance checks. Not something this repository can evidence; the coordinator records the result in the umbrella. Result: passed on vendablyconnect.com on 2026-12-16 (icvlocal.com bbf6f9b, release 20261216T113104Z); evidence in the umbrella [readiness plan](https://github.com/icvoss/icv-oss-umbrella/blob/main/docs/plans/identity-tenancy-production-readiness.md), section 0. |

## Definition of production ready (plan section 4)

1. No open Critical or High finding against boundary: SEC-11 (Low) and SEC-14
   (Low) are closed by 1.4.0; no finding in section 2 is Critical or High
   for boundary.
2. G1 to G6: ticked above.
3. G7: passed on 2026-12-16 on vendablyconnect.com (see above and the
   umbrella [readiness plan](https://github.com/icvoss/icv-oss-umbrella/blob/main/docs/plans/identity-tenancy-production-readiness.md), section 0).
4. Scope: boundary's overlap O11 is deprecated with removal in the next major
   (`src/boundary/checks.py`, `_EXTERNAL_TENANT_CONTEXT_MIDDLEWARE`).
5. ROADMAP.md and PACKAGES.md: umbrella documents, updated by the coordinator.
