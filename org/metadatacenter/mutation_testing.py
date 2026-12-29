"""Scratch-copy diff-scoped mutation testing for Java (PIT) and TypeScript (Stryker).

Follows CEDAR's mutation-testing policy (TESTING-RUNBOOK.md, BACKEND-RUNBOOK.md, FRONTEND-RUNBOOK.md):
- Never mutates dependencies, POMs, or lockfiles in any repository checkout; archives a known
  commit via ``git archive`` into a scratch directory.
- Mirrors Surefire JVM properties and environment variables directly from ``cedar-parent/pom.xml``
  so PIT child JVMs never drift from Surefire's test-isolation baseline.
- Cleans up orphaned ``.embedmongo`` processes after a PIT run without disturbing running tests.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
from typing import Callable, Optional
import xml.etree.ElementTree as ET
from xml.dom import minidom
from xml.sax.saxutils import escape

from org.metadatacenter.util.BuildSafety import (
    BuildSafetyError, embedded_mongo_processes, frontend_npm_cache, stop_embedded_mongo_processes,
)
from org.metadatacenter.util.InvocationContext import invocation_environment


PIT_MAVEN_VERSION = "1.30.2"
PIT_JUNIT5_VERSION = "1.2.3"
STRYKER_VERSION = "10.1.1"
VALID_MUTATORS = ("DEFAULTS", "STRONGER", "ALL")
# The builder behind `ng test`. It compiles the specs and starts Angular's test environment itself,
# so Stryker's Vitest runner, which starts Vitest directly, finds neither done.
ANGULAR_TEST_BUILDER = "@angular/build:unit-test"
# Stryker names the active mutant in an environment variable, which the page of a browser suite cannot
# read. This Vitest configuration hands it over in a script that runs before any of the page's modules.
BROWSER_MUTANT_CONFIG = """\
const mutant = process.env.__STRYKER_ACTIVE_MUTANT__;
const script = `globalThis.__stryker__ = { activeMutant: ${JSON.stringify(mutant)} };`;
export default {
  plugins: mutant === undefined ? [] : [{
    name: 'stryker-active-mutant',
    transformIndexHtml: () => [{ tag: 'script', children: script, injectTo: 'head-prepend' }],
  }],
};
"""

# The classes Failsafe takes as integration tests, and those nested in them. PIT matches a pattern
# against the whole class name.
INTEGRATION_TESTS = ("*IT", "*IT$*", "*ITCase", "*ITCase$*", "*.IT*")

_MVN_NS = {"m": "http://maven.apache.org/POM/4.0.0"}
_PROP_REF = re.compile(r"\$\{([^}]+)\}")


@dataclass(frozen=True)
class SurefireConfig:
    jvm_args: tuple[str, ...]
    env_vars: dict[str, str]


@dataclass(frozen=True)
class MutationPlan:
    repo_name: str
    repo_path: Path
    kind: str  # "java" or "typescript"
    tool: str  # "pit" or "stryker"
    revision: str
    short_sha: str
    targets: tuple[str, ...]
    modules: tuple[str, ...]
    report_dir: Path
    threads: int
    mutators: str = "DEFAULTS"
    ts_runner: Optional[str] = None  # "jest", "vitest" or "angular"
    specs: tuple[str, ...] = ()  # the spec files each Angular mutant runs; empty runs the whole suite
    unimported: tuple[str, ...] = ()  # the targets no spec imports, which is why the whole suite runs
    since: Optional[str] = None
    surefire: Optional[SurefireConfig] = None
    command: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        data = {
            "repository": self.repo_name,
            "kind": self.kind,
            "tool": self.tool,
            "revision": self.revision,
            "commit": self.short_sha,
            "targets": list(self.targets),
            "modules": list(self.modules),
            "threads": self.threads,
            "reportDir": str(self.report_dir),
            "since": self.since,
            "command": list(self.command),
        }
        if self.kind == "java":
            data["mutators"] = self.mutators
            data["pitVersion"] = PIT_MAVEN_VERSION
            if self.surefire is not None:
                data["surefireJvmArgs"] = list(self.surefire.jvm_args)
                data["surefireEnvVars"] = dict(self.surefire.env_vars)
        else:
            data["strykerVersion"] = STRYKER_VERSION
            data["testRunner"] = self.ts_runner
            if self.ts_runner == "angular":
                data["specs"] = list(self.specs) or "whole suite"
                if self.unimported:
                    data["targetsNoSpecImports"] = list(self.unimported)
        return data


@dataclass(frozen=True)
class MutationSummary:
    total: int
    killed: int
    survived: int
    timed_out: int
    no_coverage: int
    other: int
    untestable: int = 0  # mutants that did not compile or run, or that Stryker was told to ignore

    @property
    def detected(self) -> int:
        return self.killed + self.timed_out

    @property
    def score_percent(self) -> float:
        return 0.0 if self.total == 0 else round((self.detected * 100.0) / self.total, 2)


def default_threads(kind: str, ts_runner: Optional[str] = None, specs: tuple[str, ...] = ()) -> int:
    cpus = os.cpu_count() or 4
    if kind == "java":
        return min(8, max(2, cpus // 2))
    if ts_runner == "angular":
        # Each mutant is a build and a Vitest run of its own, and a whole suite fills the machine.
        return min(6, max(1, cpus // 2)) if specs else max(1, cpus // 8)
    return min(14, max(1, cpus - 2))


def detect_repo_kind(repo_path: Path) -> tuple[str, Optional[str]]:
    """Return ``('java', None)`` or ``('typescript', 'jest'|'vitest'|'angular')``."""
    if (repo_path / "pom.xml").is_file():
        return ("java", None)
    pkg_json = repo_path / "package.json"
    if pkg_json.is_file():
        data = json.loads(pkg_json.read_text(encoding="utf-8"))
        deps = {}
        deps.update(data.get("dependencies") or {})
        deps.update(data.get("devDependencies") or {})
        if angular_suite(repo_path) is not None:
            return ("typescript", "angular")
        if "vitest" in deps:
            return ("typescript", "vitest")
        if "jest" in deps:
            return ("typescript", "jest")
        raise ValueError(
            f"{repo_path.name} has package.json but neither vitest nor jest in dependencies; "
            "Stryker supports CEDAR's Jest and Vitest suites."
        )
    raise ValueError(f"{repo_path} contains neither pom.xml nor package.json.")


@dataclass(frozen=True)
class AngularSuite:
    source: str  # the directory that holds the specs `ng test` runs
    in_browser: bool  # whether they run in a real browser, not in Node


def angular_suite(repo_path: Path) -> Optional[AngularSuite]:
    """The unit suite `ng test` runs through Angular's builder, or None without one."""
    workspace = repo_path / "angular.json"
    if not workspace.is_file():
        return None
    projects = json.loads(workspace.read_text(encoding="utf-8")).get("projects") or {}
    for project in projects.values():
        test = (project.get("architect") or project.get("targets") or {}).get("test") or {}
        if test.get("builder") == ANGULAR_TEST_BUILDER:
            source = project.get("sourceRoot") or posixpath.join(project.get("root") or "", "src")
            return AngularSuite(source, bool((test.get("options") or {}).get("browsers")))
    return None


def _resolve_props(text: str, props: dict[str, str]) -> str:
    return _PROP_REF.sub(lambda m: props.get(m.group(1), m.group(0)), text.strip())


def read_surefire_config(cedar_home: Path) -> SurefireConfig:
    """Mirror Surefire's system properties and environment variables from cedar-parent/pom.xml."""
    parent_pom = cedar_home / "cedar-parent" / "pom.xml"
    jvm_args: list[str] = []
    env_vars: dict[str, str] = {}

    if parent_pom.is_file():
        root = ET.parse(parent_pom).getroot()
        props: dict[str, str] = {}
        props_el = root.find("m:properties", _MVN_NS)
        if props_el is not None:
            for child in props_el:
                tag = child.tag.split("}", 1)[-1]
                if child.text is not None:
                    props[tag] = child.text.strip()

        for plugin in root.findall(".//m:pluginManagement/m:plugins/m:plugin", _MVN_NS):
            artifact = plugin.findtext("m:artifactId", default="", namespaces=_MVN_NS).strip()
            if artifact != "maven-surefire-plugin":
                continue
            sys_props = plugin.find("m:configuration/m:systemPropertyVariables", _MVN_NS)
            if sys_props is not None:
                for child in sys_props:
                    key = child.tag.split("}", 1)[-1]
                    val = _resolve_props(child.text or "", props)
                    jvm_args.append(f"-D{key}={val}")
            env_el = plugin.find("m:configuration/m:environmentVariables", _MVN_NS)
            if env_el is not None:
                for child in env_el:
                    key = child.tag.split("}", 1)[-1]
                    env_vars[key] = _resolve_props(child.text or "", props)
            break

    if not any(arg.startswith("-Dcedar.test.embedded.keepAcrossSessions=") for arg in jvm_args):
        jvm_args.append("-Dcedar.test.embedded.keepAcrossSessions=true")

    return SurefireConfig(jvm_args=tuple(jvm_args), env_vars=env_vars)


def resolve_commit(repo_path: Path, revision: str, runner=None) -> tuple[str, str]:
    run = runner or subprocess.run
    proc = run(
        ["git", "-C", str(repo_path), "rev-parse", "--verify", f"{revision}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(f"Cannot resolve revision {revision!r} in {repo_path.name}: {proc.stderr.strip()}")
    full_sha = proc.stdout.strip()
    return full_sha, full_sha[:10]


def changed_files_since(repo_path: Path, since: str, revision: str, runner=None) -> list[str]:
    run = runner or subprocess.run
    proc = run(
        ["git", "-C", str(repo_path), "diff", "--name-only", "--relative", "--diff-filter=ACMR", f"{since}..{revision}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError(f"git diff {since}..{revision} failed in {repo_path.name}: {proc.stderr.strip()}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def java_targets_from_paths(paths: list[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Map changed Java paths under ``src/main/java`` to ``(target_classes, modules)``."""
    classes: list[str] = []
    modules: list[str] = []
    marker = "src/main/java/"
    for raw in paths:
        norm = raw.replace("\\", "/")
        if not norm.endswith(".java") or norm.endswith("package-info.java") or norm.endswith("module-info.java"):
            continue
        if marker not in norm:
            continue
        prefix, rest = norm.split(marker, 1)
        fqcn = rest[:-5].replace("/", ".")
        if fqcn not in classes:
            classes.append(fqcn)
        mod = prefix.rstrip("/")
        if mod and mod not in modules:
            modules.append(mod)
    return tuple(classes), tuple(modules)


def ts_targets_from_paths(paths: list[str]) -> tuple[str, ...]:
    """Select changed TypeScript production source files for Stryker."""
    selected: list[str] = []
    for raw in paths:
        norm = raw.replace("\\", "/")
        if not norm.endswith(".ts"):
            continue
        if norm.endswith((".spec.ts", ".test.ts", ".testing.ts", ".d.ts")):
            continue
        if not (norm.startswith("src/") or "/src/" in norm):
            continue
        if norm not in selected:
            selected.append(norm)
    return tuple(selected)


_RELATIVE_IMPORT = r"""(from|import)[[:space:]]*[(]?[[:space:]]*['"][.]{1,2}/[^'"]+['"]"""
_IMPORTED_PATH = re.compile(r"""(?:from|import)\s*\(?\s*['"](\.{1,2}/[^'"]+)['"]""")
_LINE_RANGE = re.compile(r":\d+(?::\d+)?-\d+(?::\d+)?$")


def angular_specs(repo_path: Path, revision: str, targets: list[str],
                  runner=None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The specs that import a target at a commit, and the targets that no spec imports.

    Only a direct import counts, or one through an index file that re-exports the target. Following
    imports further reaches most of an application's suite through its top-level component. A target
    can be a glob or carry Stryker's line range, and one that starts with ! takes files back out.
    """
    run = runner or subprocess.run

    def grep(*arguments: str) -> list[str]:
        proc = run(["git", "-C", str(repo_path), "grep", *arguments], capture_output=True, text=True, check=False)
        if proc.returncode > 1:  # 1 says that nothing matched
            raise ValueError(f"Could not search {repo_path.name} at {revision}: {proc.stderr.strip()}")
        return [line.removeprefix(f"{revision}:") for line in proc.stdout.splitlines()]

    def imports(pattern: str) -> list[tuple[str, str]]:
        """Each file the glob matches with each module it names, both without an extension."""
        found = []
        for line in grep("--no-line-number", "-E", "-e", _RELATIVE_IMPORT, revision, "--", f":(glob){pattern}"):
            file, _, text = line.partition(":")
            for imported in _IMPORTED_PATH.findall(text):
                path = posixpath.normpath(posixpath.join(posixpath.dirname(file), imported))
                found.append((file, path.removesuffix(".js").removesuffix(".ts")))
        return found

    source = suite.source if (suite := angular_suite(repo_path)) else ""
    reexports: dict[str, list[str]] = {}
    for file, module in imports(posixpath.join(source, "**", "index.ts")):
        reexports.setdefault(file.removesuffix(".ts"), []).append(module)

    importers: dict[str, set[str]] = {}
    for spec, imported in imports(posixpath.join(source, "**", "*.spec.ts")):
        waiting, seen = [imported], set()
        while waiting:
            module = waiting.pop()
            if module in seen:
                continue
            seen.add(module)
            importers.setdefault(module, set()).add(spec)
            index = module if posixpath.basename(module) == "index" else f"{module}/index"
            if index in reexports:
                waiting += [index, *reexports[index]]

    def matching(target: str) -> list[str]:
        return grep("--files-with-matches", "-e", "", revision, "--", f":(glob){_LINE_RANGE.sub('', target)}")

    excluded = {file for target in targets if target.startswith("!") for file in matching(target[1:])}
    chosen: set[str] = set()
    unimported: list[str] = []
    for target in targets:
        if target.startswith("!"):
            continue
        files = matching(target)
        if not files:
            raise ValueError(f"Target {target} matches no file in {repo_path.name} at {revision[:10]}.")
        for file in files:
            if file in excluded:
                continue
            found = importers.get(file.removesuffix(".ts"), set())
            chosen |= found
            if not found and not file.endswith((".spec.ts", ".d.ts")):
                unimported.append(file)
    return tuple(sorted(chosen)), tuple(unimported)


def build_plan(
    cedar_home: Path,
    repo: str,
    *,
    revision: str = "HEAD",
    since: Optional[str] = None,
    targets: Optional[list[str]] = None,
    modules: Optional[list[str]] = None,
    specs: Optional[list[str]] = None,
    mutators: str = "DEFAULTS",
    threads: Optional[int] = None,
    output_dir: Optional[Path] = None,
    runner=None,
) -> MutationPlan:
    repo_path = Path(repo)
    if not repo_path.is_absolute():
        repo_path = cedar_home / repo
    if not repo_path.is_dir():
        raise ValueError(f"Repository directory does not exist: {repo_path}")
    # OpenView, Monitoring and Bridging keep the application one directory down, beside its built copy.
    nested = repo_path / f"{repo_path.name}-src"
    if (nested / "package.json").is_file():
        repo_path = nested

    mutators_upper = mutators.upper()
    if mutators_upper not in VALID_MUTATORS:
        raise ValueError(f"Unsupported mutators {mutators!r}; choose one of {', '.join(VALID_MUTATORS)}")

    kind, ts_runner = detect_repo_kind(repo_path)
    full_sha, short_sha = resolve_commit(repo_path, revision, runner=runner)

    resolved_targets: list[str] = list(targets or [])
    resolved_modules: list[str] = list(modules or [])

    if since:
        changed = changed_files_since(repo_path, since, full_sha, runner=runner)
        if kind == "java":
            diff_classes, diff_modules = java_targets_from_paths(changed)
            for cls in diff_classes:
                if cls not in resolved_targets:
                    resolved_targets.append(cls)
            for mod in diff_modules:
                if mod not in resolved_modules:
                    resolved_modules.append(mod)
        else:
            for ts_file in ts_targets_from_paths(changed):
                if ts_file not in resolved_targets:
                    resolved_targets.append(ts_file)

    if not resolved_targets:
        if since:
            raise ValueError(
                f"No mutable {kind} production source files changed between {since} and {revision} "
                f"in {repo_path.name}."
            )
        raise ValueError(
            "Specify --since <git-ref> to mutate changed files or at least one --target "
            "(Java class/glob or TypeScript source path/glob)."
        )

    if specs and ts_runner != "angular":
        raise ValueError("--spec applies only to a repository whose unit suite runs through `ng test`; "
                         "elsewhere the runner itself picks the tests that cover each mutant.")
    resolved_specs, unimported = tuple(specs or ()), ()
    if ts_runner == "angular" and not specs:
        resolved_specs, unimported = angular_specs(repo_path, full_sha, resolved_targets, runner=runner)
        if unimported:
            # Scoping to the other targets' specs would report every mutant in these as surviving.
            resolved_specs = ()

    worker_count = threads if threads is not None else default_threads(kind, ts_runner, resolved_specs)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report_dir = (
        output_dir
        if output_dir is not None
        else cedar_home / ".cedar" / "reports" / "mutation" / repo_path.name / f"{stamp}-{short_sha}"
    )

    surefire = read_surefire_config(cedar_home) if kind == "java" else None
    if kind == "java":
        cmd = ["./mvnw", "-B", "-Djacoco.skip=true"]
        if resolved_modules:
            cmd.extend(["-pl", ",".join(resolved_modules), "-am"])
        # An explicit Maven goal also runs on every upstream project selected by -am.
        # Bind PIT only to the projects whose scratch POMs receive the plugin.
        cmd.append("process-test-classes")
        return MutationPlan(
            repo_name=repo_path.name,
            repo_path=repo_path,
            kind=kind,
            tool="pit",
            revision=full_sha,
            short_sha=short_sha,
            targets=tuple(resolved_targets),
            modules=tuple(resolved_modules),
            report_dir=report_dir,
            threads=worker_count,
            mutators=mutators_upper,
            since=since,
            surefire=surefire,
            command=tuple(cmd),
        )

    # Diff-scoping is already resolved into stryker.config.json's `mutate` list above because
    # git-archive scratch copies intentionally omit .git metadata.
    cmd = ["npx", "stryker", "run"]
    return MutationPlan(
        repo_name=repo_path.name,
        repo_path=repo_path,
        kind=kind,
        tool="stryker",
        revision=full_sha,
        short_sha=short_sha,
        targets=tuple(resolved_targets),
        modules=(),
        report_dir=report_dir,
        threads=worker_count,
        ts_runner=ts_runner,
        specs=resolved_specs,
        unimported=unimported,
        since=since,
        command=tuple(cmd),
    )


def render_pit_plugin_xml(plan: MutationPlan) -> str:
    """Build the temporary PIT ``<plugin>`` XML block injected only into the scratch POM."""
    target_classes = "\n".join(f"            <param>{escape(t)}</param>" for t in plan.targets)
    jvm_args = "\n".join(
        f"            <value>{escape(arg)}</value>" for arg in (plan.surefire.jvm_args if plan.surefire else ())
    )
    env_entries = "\n".join(
        f"            <{k}>{escape(v)}</{k}>" for k, v in (plan.surefire.env_vars.items() if plan.surefire else ())
    )
    excluded_tests = "".join(f"<param>{pattern}</param>" for pattern in INTEGRATION_TESTS)
    return (
        "      <plugin>\n"
        "        <groupId>org.pitest</groupId>\n"
        "        <artifactId>pitest-maven</artifactId>\n"
        f"        <version>{PIT_MAVEN_VERSION}</version>\n"
        "        <inherited>false</inherited>\n"
        "        <executions><execution><id>cedar-mutation</id><phase>process-test-classes</phase>\n"
        "          <goals><goal>mutationCoverage</goal></goals></execution></executions>\n"
        "        <dependencies>\n"
        "          <dependency>\n"
        "            <groupId>org.pitest</groupId>\n"
        "            <artifactId>pitest-junit5-plugin</artifactId>\n"
        f"            <version>{PIT_JUNIT5_VERSION}</version>\n"
        "          </dependency>\n"
        "        </dependencies>\n"
        "        <configuration>\n"
        f"          <targetClasses>\n{target_classes}\n          </targetClasses>\n"
        "          <targetTests><param>org.metadatacenter.*</param></targetTests>\n"
        # Surefire leaves the integration tests to a profile that expects an OpenSearch of its own. PIT would run
        # them against whatever answers on port 9200, which on a workstation is the running stack.
        f"          <excludedTestClasses>{excluded_tests}</excludedTestClasses>\n"
        f"          <mutators><mutator>{plan.mutators}</mutator></mutators>\n"
        f"          <threads>{plan.threads}</threads>\n"
        "          <timestampedReports>false</timestampedReports>\n"
        "          <outputFormats><param>XML</param><param>HTML</param></outputFormats>\n"
        f"          <jvmArgs>\n{jvm_args}\n          </jvmArgs>\n"
        f"          <environmentVariables>\n{env_entries}\n          </environmentVariables>\n"
        "        </configuration>\n"
        "      </plugin>\n"
    )


def inject_pit_into_pom(pom_path: Path, plugin_xml: str) -> None:
    """Inject PIT plugin into a scratch copy's POM without touching the real checkout."""
    # A profile or pluginManagement block can contain the first <plugins> in the file.
    # Only project/build/plugins is active unconditionally.
    with minidom.parse(str(pom_path)) as document, minidom.parseString(plugin_xml) as plugin:
        parent = document.documentElement
        for name in ("build", "plugins"):
            child = next((node for node in parent.childNodes if node.localName == name), None)
            if child is None:
                child = document.createElement(name)
                parent.appendChild(child)
            parent = child
        parent.appendChild(document.importNode(plugin.documentElement, deep=True))
        pom_path.write_bytes(document.toxml(encoding="utf-8"))


def angular_test_command(specs: tuple[str, ...], runner_config: Optional[str] = None) -> str:
    """The command line that runs the given specs, or the whole suite, for one mutant.

    Naming the reporter replaces the ones in angular.json, which write a report for each run.
    """
    return shlex.join(["npx", "ng", "test", "--watch=false", "--reporters=default",
                       *([f"--runner-config={runner_config}"] if runner_config else []),
                       *(f"--include={spec}" for spec in specs)])


def write_stryker_scratch_configs(scratch: Path, plan: MutationPlan) -> None:
    """Write ``stryker.config.json`` (and Jest wrapper if needed) inside the scratch copy."""
    config: dict = {
        "testRunner": plan.ts_runner,
        "mutate": list(plan.targets),
        "coverageAnalysis": "perTest",
        "ignoreStatic": True,
        "incremental": True,
        "incrementalFile": "reports/stryker-incremental.json",
        "concurrency": plan.threads,
        "timeoutMS": 30000,
        "reporters": ["json", "html", "clear-text", "progress-append-only"],
    }
    if plan.ts_runner == "angular":
        # Stryker learns only whether the command passed. It cannot tell which tests cover a mutant,
        # so nothing that depends on that coverage applies.
        for option in ("ignoreStatic", "incremental", "incrementalFile"):
            del config[option]
        runner_config = None
        suite = angular_suite(scratch)
        if suite is not None and suite.in_browser:
            # Without this every run tests the original code, and each mutant is reported as surviving.
            runner_config = "vitest.stryker.config.mjs"
            (scratch / runner_config).write_text(BROWSER_MUTANT_CONFIG, encoding="utf-8")
        config |= {
            "testRunner": "command",
            "commandRunner": {"command": angular_test_command(plan.specs, runner_config)},
            "coverageAnalysis": "off",
            "ignorers": ["angular"],
        }
    if plan.ts_runner == "jest":
        jest_base = next((name for name in ("jest.config.js", "jest.config.cjs") if (scratch / name).is_file()), None)
        if jest_base is None:
            raise ValueError(f"{plan.repo_name} has no jest.config.js or jest.config.cjs for Stryker to build on")
        (scratch / "jest.stryker.config.js").write_text(
            f"const base = require('./{jest_base}');\n"
            "module.exports = { ...base, reporters: ['default'], maxWorkers: 1 };\n",
            encoding="utf-8",
        )
        config["jest"] = {"projectType": "custom", "configFile": "jest.stryker.config.js"}

    (scratch / "stryker.config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def parse_pit_summary(mutations_xml: Path) -> MutationSummary:
    root = ET.parse(mutations_xml).getroot()
    killed = survived = timed_out = no_coverage = other = 0
    for mut in root.findall("mutation"):
        status = mut.attrib.get("status", "")
        if status == "KILLED":
            killed += 1
        elif status == "SURVIVED":
            survived += 1
        elif status == "TIMED_OUT":
            timed_out += 1
        elif status == "NO_COVERAGE":
            no_coverage += 1
        else:
            other += 1
    total = killed + survived + timed_out + no_coverage + other
    return MutationSummary(total, killed, survived, timed_out, no_coverage, other)


def parse_stryker_summary(mutation_json: Path) -> MutationSummary:
    data = json.loads(mutation_json.read_text(encoding="utf-8"))
    killed = survived = timed_out = no_coverage = other = untestable = 0
    for file_entry in (data.get("files") or {}).values():
        for mut in file_entry.get("mutants") or []:
            status = mut.get("status", "")
            if status == "Killed":
                killed += 1
            elif status == "Survived":
                survived += 1
            elif status == "Timeout":
                timed_out += 1
            elif status == "NoCoverage":
                no_coverage += 1
            elif status in ("Ignored", "CompileError", "RuntimeError"):
                untestable += 1
            else:
                other += 1
    total = killed + survived + timed_out + no_coverage + other
    return MutationSummary(total, killed, survived, timed_out, no_coverage, other, untestable)


def cleanup_orphaned_embedmongo(printer: Callable[[str], None] = print) -> int:
    """Terminate orphaned ``.embedmongo`` processes left behind by killed PIT JVMs."""
    orphans = [proc for proc in embedded_mongo_processes() if proc.orphaned]
    if not orphans:
        return 0
    for proc in orphans:
        printer(f"Cleaning up orphaned embedded Mongo: {proc.describe()}")
    remaining = stop_embedded_mongo_processes(orphans)
    for proc in remaining:
        printer(f"Embedded Mongo did not stop: {proc.describe()}")
    return len(orphans) - len(remaining)


def archive_commit(repo_path: Path, revision: str, dest: Path) -> None:
    environment = invocation_environment()
    # git's messages go to a file. Left in a pipe nobody reads yet, enough of them would stop it.
    with tempfile.TemporaryFile() as git_errors:
        archive = subprocess.Popen(
            ["git", "-C", str(repo_path), "archive", revision],
            stdout=subprocess.PIPE, stderr=git_errors, env=environment,
        )
        extracted = subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive.stdout,
                                   stderr=subprocess.PIPE, env=environment)
        archive.stdout.close()
        if archive.wait() != 0 or extracted.returncode != 0:
            git_errors.seek(0)
            raise RuntimeError(
                f"Failed to archive {repo_path.name}@{revision}: "
                f"{git_errors.read().decode(errors='replace')} {extracted.stderr.decode(errors='replace')}"
            )


def describe_angular_specs(plan: MutationPlan) -> str:
    """Say which specs each mutant runs, because the score means nothing without them."""
    if plan.specs:
        return (f"Each mutant runs {', '.join(plan.specs)}. "
                "A mutant that survives these could still be caught by another spec.")
    if plan.unimported:
        return (f"Each mutant runs the whole suite, because no spec imports {', '.join(plan.unimported)}. "
                "Pass --spec to choose the specs.")
    return "Each mutant runs the whole suite."


def run_mutation(
    plan: MutationPlan,
    *,
    keep_scratch: bool = False,
    printer: Callable[[str], None] = print,
) -> int:
    """Execute the planned PIT or Stryker run in a fresh scratch archive and retain its reports."""
    scratch = Path(tempfile.mkdtemp(prefix=f"cedar-mutate-{plan.repo_name}-"))
    plan.report_dir.mkdir(parents=True, exist_ok=True)
    (plan.report_dir / "plan.json").write_text(json.dumps(plan.to_dict(), indent=2) + "\n", encoding="utf-8")
    log_path = plan.report_dir / f"{plan.tool}.log"
    environment = dict(invocation_environment())

    try:
        printer(f"Archiving {plan.repo_name}@{plan.short_sha} into scratch copy {scratch}")
        archive_commit(plan.repo_path, plan.revision, scratch)

        if plan.kind == "java":
            plugin_xml = render_pit_plugin_xml(plan)
            if plan.modules:
                for mod in plan.modules:
                    inject_pit_into_pom(scratch / mod / "pom.xml", plugin_xml)
            else:
                inject_pit_into_pom(scratch / "pom.xml", plugin_xml)

            printer(f"Running PIT ({plan.mutators}, {plan.threads} threads) on {len(plan.targets)} target(s)...")
            with log_path.open("w", encoding="utf-8") as log_file:
                proc = subprocess.run(list(plan.command), cwd=scratch, stdout=log_file, stderr=subprocess.STDOUT,
                                      env=environment)

            summaries: list[tuple[str, MutationSummary]] = []
            for pit_dir in sorted(scratch.rglob("target/pit-reports")):
                rel_mod = pit_dir.parent.parent.relative_to(scratch)
                dest = plan.report_dir / ("pit-reports" if str(rel_mod) == "." else f"pit-reports-{rel_mod}")
                shutil.copytree(pit_dir, dest, dirs_exist_ok=True)
                xml_file = pit_dir / "mutations.xml"
                if xml_file.is_file():
                    summaries.append((str(rel_mod), parse_pit_summary(xml_file)))

            for mod_name, summary in summaries:
                printer(
                    f"PIT [{mod_name}]: score={summary.score_percent}% "
                    f"(killed={summary.killed}, timed_out={summary.timed_out}, "
                    f"survived={summary.survived}, no_coverage={summary.no_coverage}, total={summary.total})"
                )
            printer(f"Reports saved to {plan.report_dir}")
            if proc.returncode == 0:
                reported = {mod for mod, summary in summaries if summary.total > 0}
                missing = {str(Path(mod)) for mod in (plan.modules or (".",))} - reported
                if missing:
                    printer("PIT produced no mutations report for " + ", ".join(sorted(missing)))
                    return 1
            return proc.returncode

        # TypeScript (Stryker)
        packages = [f"@stryker-mutator/core@{STRYKER_VERSION}"]
        if plan.ts_runner != "angular":
            packages.append(f"@stryker-mutator/{plan.ts_runner}-runner@{STRYKER_VERSION}")
        write_stryker_scratch_configs(scratch, plan)
        printer(f"Installing dependencies + Stryker {STRYKER_VERSION} in scratch copy...")
        # The download cache the frontend builds share, so a run fetches only what no build has.
        environment["npm_config_cache"] = str(frontend_npm_cache(environment, scratch))
        with log_path.open("w", encoding="utf-8") as log_file:
            install_ci = subprocess.run(["npm", "ci"], cwd=scratch, stdout=log_file, stderr=subprocess.STDOUT,
                                        env=environment)
            if install_ci.returncode != 0:
                printer(f"npm ci failed in scratch copy; see {log_path}")
                return install_ci.returncode
            install_stryker = subprocess.run(
                ["npm", "install", "--no-save", *packages],
                cwd=scratch,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                env=environment,
            )
            if install_stryker.returncode != 0:
                printer(f"Installing Stryker failed; see {log_path}")
                return install_stryker.returncode
            if plan.ts_runner == "angular":
                printer(describe_angular_specs(plan))
            printer(f"Running Stryker ({plan.ts_runner}, concurrency={plan.threads}) on {len(plan.targets)} target(s)...")
            proc = subprocess.run(list(plan.command), cwd=scratch, stdout=log_file, stderr=subprocess.STDOUT,
                                  env=environment)

        inconclusive = None
        # Read from the scratch copy: a chosen report directory can still hold an earlier run's report.
        written = scratch / "reports" / "mutation"
        if written.is_dir():
            shutil.copytree(written, plan.report_dir / "mutation", dirs_exist_ok=True)
        if (written / "mutation.json").is_file():
            summary = parse_stryker_summary(written / "mutation.json")
            printer(
                f"Stryker: score={summary.score_percent}% "
                f"(killed={summary.killed}, timed_out={summary.timed_out}, "
                f"survived={summary.survived}, no_coverage={summary.no_coverage}, total={summary.total})"
            )
            if not summary.total:
                inconclusive = (f"No mutant was tested, so this run is inconclusive: {summary.untestable} did not "
                                "compile, did not run or were ignored.")
            elif not summary.detected:
                inconclusive = ("No mutant was caught, so this run is inconclusive: either these tests check nothing "
                                "in the targets, or they never ran the changed code.")
        elif proc.returncode == 0:
            inconclusive = f"Stryker wrote no mutation report, so this run is inconclusive; see {log_path}"
        if inconclusive:
            printer(inconclusive)
        printer(f"Reports saved to {plan.report_dir}")
        return proc.returncode or (1 if inconclusive else 0)
    finally:
        try:
            if plan.kind == "java":
                cleanup_orphaned_embedmongo(printer=printer)
        except BuildSafetyError as error:
            printer(str(error))
        finally:
            if not keep_scratch:
                shutil.rmtree(scratch, ignore_errors=True)
            else:
                printer(f"Kept scratch copy at {scratch}")
