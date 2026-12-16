# Security policy

Please report vulnerabilities privately through GitHub:
**Security → Report a vulnerability** on this repository
(https://github.com/fahimjahingir-arch/autonomous-biomedical-rd/security/advisories/new).
Do not open public issues for security problems.

In scope: escapes from the computational-experiment sandbox; ways to invoke a model provider outside the
gateway or past its budgets; ways for retrieved content or model output to cause an external action without
an approval, or to be stored as verified evidence without passing the checks; secret leakage.

The security model and its limits are described in [docs/security.md](docs/security.md).
This is a single-maintainer project; reports are answered on a best-effort basis.
