"""Independent Java consumers share the platform's library version, never its project version."""
from dataclasses import dataclass
from pathlib import Path
import re
from xml.etree import ElementTree as ET

# Only these clients track development by default. Other standalone consumers can opt in for a build.
CLIENTS = ('cedar-adapters', 'mcp/cedar-artifact-mcp', 'mcp/cedar-cee-mcp')
VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+(?:-SNAPSHOT)?')
PROPERTY = re.compile(rb'(<cedar\.version>\s*)([^<\s]+)(\s*</cedar\.version>)')


def platform_version(home: Path) -> str:
    pom = home / 'cedar-parent/pom.xml'
    root = ET.parse(pom).getroot()
    version = root.findtext('{*}version', '').strip()
    if not VERSION.fullmatch(version) or root.findtext('{*}properties/{*}cedar.version', '').strip() != version:
        raise ValueError(f'{pom} must declare matching project and cedar.version values')
    return version


@dataclass(frozen=True)
class Client:
    name: str
    pom: Path
    pinned: str

    def replacement(self, version: str) -> bytes:
        original = self.pom.read_bytes()
        matches = list(PROPERTY.finditer(original))
        if len(matches) != 1 or matches[0][2].decode() != self.pinned:
            raise ValueError(f'{self.pom} needs a single literal cedar.version property')
        start, end = matches[0].span(2)
        return original[:start] + version.encode() + original[end:]


def _check_dependencies(pom: Path, root: ET.Element):
    """A module can inherit a managed platform version, but cannot pin its own."""
    projects = {pom.resolve(): root}
    pending = list(projects)
    while pending:
        parent = pending.pop()
        for module in projects[parent].iterfind('{*}modules/{*}module'):
            child = (parent.parent / (module.text or '').strip() / 'pom.xml').resolve()
            if not child.is_relative_to(pom.parent.resolve()) or child in projects:
                raise ValueError(f'Invalid or duplicate module {child} in {parent}')
            projects[child] = ET.parse(child).getroot()
            pending.append(child)

    local = {project.findtext('{*}artifactId') for project in projects.values()}
    managed = {dep.findtext('{*}artifactId') for dep in root.iterfind(
        '{*}dependencyManagement/{*}dependencies/{*}dependency')
        if dep.findtext('{*}groupId') == 'org.metadatacenter'
        and dep.findtext('{*}version', '').strip() == '${cedar.version}'}
    found = False
    for path, project in projects.items():
        properties = project.findall('.//{*}properties/{*}cedar.version')
        if len(properties) != (1 if project is root else 0):
            raise ValueError(f'Declare cedar.version only once in {pom}, check {path}')
        for dep in project.iterfind('.//{*}dependency'):
            artifact = dep.findtext('{*}artifactId')
            if dep.findtext('{*}groupId') != 'org.metadatacenter' or artifact in local:
                continue
            found = True
            version = dep.findtext('{*}version', '').strip()
            if artifact in managed and dep.find('{*}version') is None:
                continue
            if version != '${cedar.version}':
                raise ValueError(f'Use ${{cedar.version}} for each platform dependency in {path} ({artifact})')
    if not found:
        raise ValueError(f'No platform dependencies in {pom}')


def clients(home: Path, requested=()) -> list[Client]:
    """Inspect only cloned consumers. An explicitly requested checkout must exist under CEDAR_HOME."""
    result = []
    for name in dict.fromkeys(requested or CLIENTS):
        pom = home / name / 'pom.xml'
        if not requested and not pom.exists():
            continue
        if not re.fullmatch(r'[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*', name) or not pom.resolve().is_relative_to(home.resolve()):
            raise ValueError(f'Invalid Java client path {name!r}')
        root = ET.parse(pom).getroot()
        pinned = root.findtext('{*}properties/{*}cedar.version', '').strip()
        if not VERSION.fullmatch(pinned) or root.findtext('{*}artifactId') == 'cedar-parent':
            raise ValueError(f'{pom} needs a client cedar.version property')
        _check_dependencies(pom, root)
        result.append(Client(name, pom, pinned))
    return result


def differences(home: Path, *, apply=False) -> list[str]:
    """Validate the entire selection before editing any POM. Preserve comments, whitespace and client versions."""
    selected = clients(home)
    if not selected:
        return []
    version = platform_version(home)
    stale = [c for c in selected if c.pinned != version]
    if apply:
        replacements = [(c.pom, c.replacement(version)) for c in stale]
        for pom, content in replacements:
            pom.write_bytes(content)
    return [f'{c.name}  {c.pinned} -> {version}' for c in stale]
