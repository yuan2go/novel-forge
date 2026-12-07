"""CONSTRAINT: manifest .yaml files contain JSON syntax so standard-library JSON and YAML-aware tooling validate identical bytes."""

from __future__ import annotations

import argparse
import importlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
from typing import Any, Callable


MANIFEST_DIR = Path("architecture/manifests")


def _load(
    root: Path,
    name: str,
    *,
    schema_version: str = "architecture-manifest.v1",
) -> dict[str, Any]:
    path = root / MANIFEST_DIR / name
    if not path.is_file():
        raise ValueError(f"manifest is missing: {path.relative_to(root)}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"manifest is not valid JSON-compatible YAML: {path}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != schema_version:
        raise ValueError(f"unsupported manifest schema: {path}")
    return payload


def _tracked(root: Path) -> set[str]:
    result = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"],
        check=False,
        capture_output=True,
    )
    if result.returncode:
        raise ValueError("git tracking state is unavailable")
    return {part.decode("utf-8") for part in result.stdout.split(b"\0") if part}


def _callable_target(target: str) -> None:
    module_name, separator, attribute = target.partition(":")
    if not separator or not module_name or not attribute:
        raise ValueError(f"invalid callable target: {target}")
    module = importlib.import_module(module_name)
    value = getattr(module, attribute)
    if not callable(value):
        raise ValueError(f"entrypoint target is not callable: {target}")


def check_modules(root: Path) -> dict[str, Any]:
    manifest = _load(root, "module-manifest.yaml")
    tracked = _tracked(root)
    checked: list[str] = []
    for item in manifest.get("modules", []):
        path = str(item["path"])
        if not (root / path).is_file():
            raise ValueError(f"module path does not exist: {path}")
        if path not in tracked:
            raise ValueError(f"required module is not tracked: {path}")
        importlib.import_module(str(item["import_path"]))
        checked.append(str(item["import_path"]))
    return {"kind": "modules", "checked": len(checked), "items": checked}


def check_migrations(root: Path) -> dict[str, Any]:
    manifest = _load(root, "migration-manifest.yaml")
    from novel_forge.storage.migrations.runner import MIGRATIONS, validate_migration_chain

    validate_migration_chain()
    registered = [migration.migration_id for migration in MIGRATIONS]
    expected = [str(value) for value in manifest.get("migration_ids", [])]
    if registered != expected:
        raise ValueError("migration manifest and registry differ")
    versions = root / "src/novel_forge/storage/migrations/versions"
    files = sorted(
        path.stem for path in versions.glob("v*.py") if path.name != "__init__.py"
    )
    expected_files = ["v" + migration_id for migration_id in expected]
    if files != expected_files:
        raise ValueError("migration registry and version files differ")
    head = str(manifest.get("head") or "")
    if not registered or registered[-1] != head:
        raise ValueError(f"migration head differs: expected {head!r}")
    if len({migration.down_revision for migration in MIGRATIONS[1:]}) != len(MIGRATIONS) - 1:
        raise ValueError("migration chain has multiple children for a revision")
    bootstraps = manifest.get("standalone_schema_bootstraps", [])
    for bootstrap in bootstraps:
        path = root / bootstrap["path"]
        schema = re.escape(bootstrap["schema"])
        source = path.read_text(encoding="utf-8")
        tables = re.findall(rf'(?m)^CREATE TABLE IF NOT EXISTS "{schema}"\.(\w+)\s*\(', source)
        if (
            not re.search(rf'(?m)^CREATE SCHEMA IF NOT EXISTS "{schema}";$', source)
            or sorted(tables) != sorted(bootstrap["tables"])
        ):
            raise ValueError(f"standalone schema bootstrap differs: {bootstrap['path']}")
    return {
        "kind": "migrations", "checked": len(registered), "head": head,
        "standalone_schema_bootstraps": len(bootstraps),
    }


def check_workers(root: Path) -> dict[str, Any]:
    manifest = _load(root, "worker-manifest.yaml")
    tracked = _tracked(root)
    checked: list[str] = []
    names: set[str] = set()
    for item in manifest.get("workers", []):
        name = str(item["name"])
        if name in names:
            raise ValueError(f"duplicate worker manifest name: {name}")
        names.add(name)
        required = ("path", "entrypoint", "deployment_unit", "execution_class", "queue", "health")
        missing = [key for key in required if not str(item.get(key) or "").strip()]
        if missing:
            raise ValueError(f"worker {name} lacks fields: {', '.join(missing)}")
        path = str(item["path"])
        if not (root / path).is_file() or path not in tracked:
            raise ValueError(f"worker target is missing or untracked: {path}")
        _callable_target(str(item["entrypoint"]))
        checked.append(name)
    return {"kind": "workers", "checked": len(checked), "items": checked}


def check_tests(root: Path) -> dict[str, Any]:
    manifest = _load(
        root,
        "test-manifest.yaml",
        schema_version="novel-forge.test-reality-manifest.v1",
    )
    from novel_forge.tools.test_reality import check_test_reality

    reality = check_test_reality(root)
    if reality["status"] != "PASS":
        raise ValueError(
            "test reality inventory failed: " + "; ".join(reality["errors"])
        )
    collections = [str(item) for item in manifest.get("collections", [])]
    qualification = _load(
        root,
        "backend-qualification-manifest.yaml",
        schema_version="novel-forge.backend-qualification-manifest.v2",
    )
    qualification_collections = {
        str(path): item
        for item in qualification.get("pytest_collections", [])
        for path in item.get("paths", [])
    }
    if set(collections) != set(qualification_collections):
        raise ValueError("test reality and backend qualification collections differ")
    collection_paths: list[str] = []
    for relative in collections:
        start = root / relative
        if not start.is_dir():
            raise ValueError(f"test directory does not exist: {start.relative_to(root)}")
        collection_paths.append(relative)

    with tempfile.TemporaryDirectory(prefix="novel-forge-test-manifest-") as temporary:
        collection_report = Path(temporary) / "collection.json"
        discovery = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--collect-only",
                "-q",
                "--disable-warnings",
                "-p",
                "novel_forge.tools.pytest_collection_evidence",
                f"--novel-forge-collection-report={collection_report}",
                *collection_paths,
            ],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
        )
        if discovery.returncode:
            detail = discovery.stderr.strip() or discovery.stdout.strip()
            raise ValueError(f"required pytest collection cannot be discovered: {detail}")
        try:
            collection_payload = json.loads(
                collection_report.read_text(encoding="utf-8")
            )
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(
                "required pytest collection did not emit machine-readable evidence"
            ) from exc
    if (
        collection_payload.get("schema_version")
        != "novel-forge.pytest-collection.v1"
        or collection_payload.get("collection_errors") != []
    ):
        raise ValueError("required pytest collection evidence is invalid")
    raw_node_ids = collection_payload.get("node_ids")
    if not isinstance(raw_node_ids, list) or not all(
        isinstance(node_id, str) and "::" in node_id for node_id in raw_node_ids
    ):
        raise ValueError("required pytest collection node IDs are invalid")
    node_ids = tuple(raw_node_ids)

    results: list[dict[str, Any]] = []
    for relative in collections:
        contract = qualification_collections[relative]
        name = str(contract.get("name") or Path(relative).name)
        prefix = relative.rstrip("/") + "/"
        collection_node_ids = tuple(
            node_id for node_id in node_ids if node_id.startswith(prefix)
        )
        count = len(collection_node_ids)
        if count < 1:
            raise ValueError(
                f"required test collection {name} found {count}; minimum is 1"
            )
        source_files = {
            path.relative_to(root).as_posix()
            for path in (root / relative).rglob("test_*.py")
            if path.is_file()
        }
        collected_files = {
            node_id.partition("::")[0] for node_id in collection_node_ids
        }
        if contract.get("complete_collection") is True and source_files != collected_files:
            missing = sorted(source_files - collected_files)
            unexpected = sorted(collected_files - source_files)
            raise ValueError(
                f"complete test collection {name} differs: "
                f"missing={missing}, unexpected={unexpected}"
            )
        results.append(
            {
                "name": name,
                "count": count,
                "qualification_class": str(contract.get("classification") or ""),
                "complete_collection": bool(contract.get("complete_collection", False)),
                "source_file_count": len(source_files),
                "collected_file_count": len(collected_files),
            }
        )
    return {
        "kind": "tests",
        "checked": len(results),
        "collections": results,
        "reality": {
            "test_file_count": reality["test_file_count"],
            "test_definition_count": reality["test_definition_count"],
            "classification_file_counts": reality["classification_file_counts"],
            "classification_test_counts": reality["classification_test_counts"],
        },
    }


def check_console_scripts(root: Path) -> dict[str, Any]:
    manifest = _load(root, "console-script-manifest.yaml")
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    actual = dict(pyproject.get("project", {}).get("scripts", {}))
    expected = {
        str(item["name"]): str(item["target"])
        for item in manifest.get("console_scripts", [])
    }
    if actual != expected:
        raise ValueError("console script manifest and pyproject.toml differ")
    for target in expected.values():
        _callable_target(target)
    entries = _load(root, "production-entry-manifest.yaml")
    standalone = {item["name"]: item for item in entries.get("standalone_console_entries", [])}
    expected_standalone = {
        item["name"]: item["target"]
        for item in manifest["console_scripts"]
        if item["authority_mode"] == "standalone-postgresql"
    }
    if expected_standalone != {name: item["target"] for name, item in standalone.items()}:
        raise ValueError("standalone production console entries differ")
    for item in standalone.values():
        module = item["target"].partition(":")[0]
        if (
            item["source"] != "src/" + module.replace(".", "/") + ".py"
            or item["classification"] != "standalone-postgresql"
            or item["dispatch"] != "local_cli"
            or not (root / item["source"]).is_file()
            or not (root / item["application_source"]).is_file()
        ):
            raise ValueError(f"invalid standalone console entry: {item['name']}")
    return {"kind": "console_scripts", "checked": len(expected), "items": sorted(expected)}


def check_reachability(root: Path) -> dict[str, Any]:
    from novel_forge.tools.production_reachability import (
        build_production_reachability_manifest,
    )

    manifest = build_production_reachability_manifest(root)
    capabilities = list(manifest["capabilities"])
    if not capabilities:
        raise ValueError("production reachability manifest has no capabilities")
    invalid = [
        item["name"]
        for item in capabilities
        if item["runtime_reachable"]
        and not all(
            item[field]
            for field in (
                "code_exists",
                "composed",
                "deployed",
                "authority_backed",
            )
        )
    ]
    if invalid:
        raise ValueError(
            "production reachability overclaims capabilities: " + ", ".join(invalid)
        )
    return {
        "kind": "reachability",
        "checked": len(capabilities),
        "runtime_reachable": sum(
            1 for item in capabilities if item["runtime_reachable"]
        ),
        "proof_sha": manifest["proof_sha"],
    }


CHECKERS: dict[str, Callable[[Path], dict[str, Any]]] = {
    "modules": check_modules,
    "migrations": check_migrations,
    "workers": check_workers,
    "tests": check_tests,
    "console-scripts": check_console_scripts,
    "reachability": check_reachability,
}


def run(kind: str, repo_root: str | Path = ".") -> dict[str, Any]:
    root = Path(repo_root).resolve()
    checker = CHECKERS[kind]
    try:
        result = checker(root)
    except (ImportError, AttributeError, KeyError, TypeError, ValueError) as exc:
        return {"status": "FAIL", "kind": kind, "error": str(exc)}
    return {"status": "PASS", **result}


def main(argv: list[str] | None = None, *, forced_kind: str | None = None) -> int:
    parser = argparse.ArgumentParser()
    if forced_kind is None:
        parser.add_argument("kind", choices=sorted(CHECKERS))
    parser.add_argument("--repo-root", default=".")
    args = parser.parse_args(argv)
    kind = forced_kind or args.kind
    report = run(kind, args.repo_root)
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["CHECKERS", "main", "run"]
