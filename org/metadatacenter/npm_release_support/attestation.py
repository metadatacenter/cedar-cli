"""Recognize a development advance from its committed inputs, including restored model locks."""
from __future__ import annotations

import json
from pathlib import Path
import re

from org.metadatacenter.npm_release_support.definitions import MODEL_DEV_NAME, MODEL_PUBLIC_NAME
from org.metadatacenter.npm_release_support.edits import stamp_load_trace


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("ambiguous manifest")
    return result


def matches_advance(definition, record, git, version: str, short: str) -> bool:
    """Reconstruct each allowed edit against the exact release merge. Uncertainty means full CI."""
    evidence = record["evidence"]
    develop = evidence["develop"]
    merge, commit = evidence["merge"]["commit"], develop["commit"]
    if (commit != record.get("advanceCommit") or merge != develop["base"]
            or version != develop["version"] or git("show", "-s", "--format=%P", commit) != merge):
        return False
    paths = set(develop["paths"])
    if (not {"package.json", "package-lock.json"} <= paths
            or git("diff", "--no-renames", "--summary", merge, commit)
            or set(git("diff", "--no-renames", "--name-only", merge, commit).splitlines()) != paths):
        return False
    model_files = set()
    if definition.consumes_model:
        model = develop["modelPin"]
        pin = f"npm:{MODEL_DEV_NAME}@{model}"
        if not model or set(evidence["prepare"]["previousModelPins"]) != {pin}:
            return False
        for directory in definition.model_manifests:
            model_files.update(str(Path(directory) / name) for name in ("package.json", "package-lock.json"))
        if not model_files <= paths:
            return False
    expected_paths = {"package.json", "package-lock.json"} | model_files
    expected_paths.update(path for path in (definition.load_trace, definition.published_manifest) if path)
    if paths != expected_paths:
        return False
    for path in sorted(paths):
        old = git("show", f"{merge}:{path}")
        new = git("show", f"{commit}:{path}")
        if path == definition.load_trace:
            stamps = re.findall(r"INNER_VERSION\s*=\s*'([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} "
                                + re.escape(short) + r")'", new)
            if len(stamps) != 1 or stamp_load_trace(old, stamps[0]) != new:
                return False
            continue
        expected = json.loads(old, object_pairs_hook=_unique)
        actual = json.loads(new, object_pairs_hook=_unique)
        if path in ("package.json", "package-lock.json", definition.published_manifest):
            stamped = [expected]
            if path == "package-lock.json":
                stamped.append(expected["packages"][""])
            for obj in stamped:
                if obj["version"] != record["version"]:
                    return False
                obj["version"] = version
        if path == definition.published_manifest:
            if expected["name"] != definition.public_name:
                return False
            expected["name"] = definition.dev_name
        if path in model_files:
            prior = json.loads(git("show", f"{record['baseCommit']}:{path}"), object_pairs_hook=_unique)
            if path.endswith("package-lock.json"):
                key = f"node_modules/{MODEL_PUBLIC_NAME}"
                entry = prior["packages"][key]
                if entry["version"] != model or not entry.get("integrity"):
                    return False
                expected["packages"][key] = entry
                root, original = expected["packages"][""], prior["packages"][""]
            else:
                root, original = expected, prior
            if not path.endswith("package-lock.json") or MODEL_PUBLIC_NAME in root.get("dependencies", {}):
                if (original["dependencies"][MODEL_PUBLIC_NAME] != pin
                        or root["dependencies"][MODEL_PUBLIC_NAME] != record["modelVersion"]):
                    return False
                root["dependencies"][MODEL_PUBLIC_NAME] = pin
        if json.dumps(expected, sort_keys=True) != json.dumps(actual, sort_keys=True):
            return False
    return True
