"""Resolve tools inside a release's captured checkout, including older ops layouts."""

from pathlib import Path


def development_tool(workspace: Path, group: str, name: str) -> Path:
    ops = workspace / "cedar-development" / "ops"
    current = ops / group / name
    legacy = ops / name
    return legacy if not current.exists() and legacy.is_file() else current
