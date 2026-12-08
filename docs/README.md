# Canonical documentation

Novel Forge documentation is a projection of executable repository facts. Source code,
schema, migrations, runtime composition and tests outrank every sentence in this
directory.

Authors can start with [the V2.5+C quickstart](v2_quickstart.md). The Legacy V1
workflow and Authority backend procedures remain in the platform documentation.

The canonical prose set is intentionally limited to:

- `README.md` — thin repository entry point.
- `docs/README.md` — this allowlist and evidence policy.
- `docs/current-system.md` — current architecture, ownership and evidence ceiling.
- `docs/runtime-operations.md` — executable setup, migration, runtime and recovery
  procedures.
- `docs/development.md` — repository, documentation, comment and validation rules.
- `docs/v2_quickstart.md` — standalone V2 author workflow.

`architecture/reality-evidence.json` is the separately governed machine-readable
code-reality projection. It records capability topology, Authority ownership, narrative
relationships, runtime-chain edges, semantic-constraint classes and evidence ceilings.
It is checked evidence for the prose set, not an independent design Authority.

`python -m novel_forge.tools.documentation_reality --repo-root .` validates this
allowlist, referenced files and symbols, evidence status, and comment policy. Any other
file under `docs/` fails the repository gate.

## Evidence rules

Capability status uses only `CODE_EXISTS`, `WIRED`, `EXECUTABLE`, `QUALIFIED`, and
`PRODUCTION_PROVEN`. Lower states never imply higher states. A class, fixture, test, or
scripted Provider route is not production evidence.

Design candidates are not current documentation. Repository-local proposals stay outside
this directory and declare `PROPOSAL`, `NOT_RUNTIME_AUTHORITY` and their checked lifecycle
status. `NOT_IMPLEMENTED` is invalid once implementation evidence exists. The inline
lifecycle record binds the reviewed source baseline and unresolved decisions or work;
terminal proposals must be projected where applicable and deleted.

Historical audit exports are available at their frozen Git revisions or in local
evidence workspaces. Their frozen source SHA and evidence ceiling govern subsequent
use. The repository retains cited legacy evidence under `archive/v1-legacy/evidence/`
and canonical P0 reports under `architecture/evidence/`.
