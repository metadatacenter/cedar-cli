"""The npm release route, against real Git remotes and a stand-in npm registry and GitHub."""
from __future__ import annotations

import io
import json
from pathlib import Path
import re
import subprocess
import tarfile

import pytest

from org.metadatacenter.github_ci import GithubCIProbe
from org.metadatacenter.npm_package import inspect_tarball
from org.metadatacenter.npm_release_support import route as route_module
from org.metadatacenter.npm_release_support.definitions import PACKAGES, PUBLIC_REGISTRY
from org.metadatacenter.npm_release_support.edits import (
    changelog_entry,
    insert_changelog_entry,
    published_manifest_name,
    stamp_load_trace,
)
from org.metadatacenter.npm_release_support.errors import NpmReleaseError, NpmReleaseWait
from org.metadatacenter.npm_release_support.preflight import NpmReleasePreflight
from org.metadatacenter.npm_release_support.requests import parse_run_request
from org.metadatacenter.npm_release_support.route import PACKAGE_STAGES, NpmReleaseRoute
from org.metadatacenter.npm_release_support.state import NpmReleaseState
from org.metadatacenter.npm_release_support.tools import Result, Tools


# Requests ------------------------------------------------------------------------------------


def _notes(tmp_path, text="- Fixes a thing.\n"):
    path = tmp_path / "notes.md"
    path.write_text(text)
    return str(path)


def test_a_run_orders_the_model_first_and_pins_it_in_every_consumer(tmp_path):
    notes = _notes(tmp_path)
    request = parse_run_request(
        ["cevcd@1.0.0", "cee@2.0.34", "model@1.0.28"],
        ["model@1.0.29", "cee@2.0.35", "cevcd@1.0.1"], None, None,
        [f"cee={notes}", f"cevcd={notes}"])
    assert [row.package for row in request.packages] == ["model", "cee", "cevcd"]
    assert [row.model_version for row in request.packages] == [None, "1.0.28", "1.0.28"]
    assert request.model_in_run


@pytest.mark.parametrize("specs,nexts,model,message", [
    (["cee@2.0.34"], ["cee@2.0.35"], None, "give --model-version"),
    (["cee@2.0.34"], [], "1.0.28", "give --next cee"),
    (["cee@2.0.34"], ["cee@2.0.34"], "1.0.28", "must exceed"),
    (["model@1.0.28", "cee@2.0.34"], ["model@1.0.29", "cee@2.0.35"], "1.0.27", "contradicts"),
    (["model@1.0"], ["model@1.0.1"], None, "not a MAJOR.MINOR.PATCH"),
    (["vue@1.0.0"], [], None, "unknown package"),
    (["model@1.0.28"], ["model@1.0.29"], "1.0.27", "contradicts"),
])
def test_a_request_that_leaves_a_version_to_inference_is_refused(tmp_path, specs, nexts, model, message):
    notes = [f"cee={_notes(tmp_path)}"] if any(spec.startswith("cee") for spec in specs) else []
    with pytest.raises(NpmReleaseError, match=message):
        parse_run_request(specs, nexts, model, None, notes)


def test_a_changelog_package_needs_notes_without_headings(tmp_path):
    with pytest.raises(NpmReleaseError, match="give --notes cee"):
        parse_run_request(["cee@2.0.34"], ["cee@2.0.35"], "1.0.28", None, [])
    heading = _notes(tmp_path, "## Added\n- A thing.\n")
    with pytest.raises(NpmReleaseError, match="contain a heading"):
        parse_run_request(["cee@2.0.34"], ["cee@2.0.35"], "1.0.28", None, [f"cee={heading}"])


def test_notes_may_group_their_bullets_under_changelog_subsections(tmp_path):
    text = "- First public release.\n\n### Added\n\n- A thing.\n\n### Fixed\n\n- A defect.\n"
    request = parse_run_request(["ced@0.1.0"], ["ced@0.1.1"], "1.0.27", None,
                                [f"ced={_notes(tmp_path, text)}"])
    assert request.packages[0].notes == text
    # The proof cuts the entry from its heading to the next `## [`, which a subsection never is.
    changelog = HEADER + "## [0.1.0-dev.20260916.2593d382] - 2026-09-16 (Nexus)\n\n- Old.\n"
    entry = changelog_entry("0.1.0", "2026-11-09", "1.0.27", text)
    result = insert_changelog_entry(changelog, "0.1.0", entry)
    start = result.index("## [0.1.0]")
    assert result[:start] + result[result.index("## [0.1.0-dev."):] == changelog
    for heading in ("#### Deeper\n- A thing.\n", "### added\n- A thing.\n", "# Title\n- A thing.\n"):
        with pytest.raises(NpmReleaseError, match="contain a heading"):
            parse_run_request(["ced@0.1.0"], ["ced@0.1.1"], "1.0.27", None,
                              [f"ced={_notes(tmp_path, heading)}"])


# Edits ---------------------------------------------------------------------------------------


HEADER = "# Changelog\n\nAll notable changes.\n\n"


def test_the_entry_goes_above_the_newest_release_and_leaves_unreleased_alone():
    text = HEADER + "## [Unreleased]\n\n- Pending.\n\n## [2.0.33] - 2026-11-07\n\n- Old.\n"
    entry = changelog_entry("2.0.34", "2026-11-09", "1.0.28", "- New.\n")
    result = insert_changelog_entry(text, "2.0.34", entry)
    assert result == (HEADER + "## [Unreleased]\n\n- Pending.\n\n"
                      "## [2.0.34] - 2026-11-09\n\nAligns with `cedar-model-typescript-library@1.0.28`.\n\n"
                      "- New.\n\n## [2.0.33] - 2026-11-07\n\n- Old.\n")
    # What the platform release's promotion proof checks: cutting the entry out restores the file.
    start = result.index("## [2.0.34]")
    assert result[:start] + result[result.index("## [2.0.33]"):] == text
    with pytest.raises(NpmReleaseError, match="already has an entry"):
        insert_changelog_entry(result, "2.0.34", entry)


def test_the_load_trace_and_published_name_change_one_value_each():
    source = "  private static INNER_VERSION = '2026-11-07 21:00 a1648a13';\n"
    assert stamp_load_trace(source, "2026-11-09 14:00") == "  private static INNER_VERSION = '2026-11-09 14:00';\n"
    manifest = '{\n  "name": "@org.metadatacenter/cedar-model-typescript-library",\n  "version": "1"\n}\n'
    assert published_manifest_name(manifest, "cedar-model-typescript-library") == (
        '{\n  "name": "cedar-model-typescript-library",\n  "version": "1"\n}\n')


# The world -----------------------------------------------------------------------------------


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n")


def _make_repository(home: Path, origins: Path, definition, files: dict[str, str]) -> Path:
    origin = origins / f"{definition.repository}.git"
    git(origins, "init", "--bare", "-b", "main", str(origin))
    checkout = home / definition.repository
    git(home, "clone", str(origin), str(checkout))
    git(checkout, "config", "user.email", "release@example.org")
    git(checkout, "config", "user.name", "Release")
    git(checkout, "checkout", "-b", "main")
    for name, content in files.items():
        path = checkout / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    git(checkout, "add", "-A")
    git(checkout, "commit", "-m", "Initial")
    git(checkout, "push", "origin", "main")
    git(checkout, "checkout", "-b", "develop")
    git(checkout, "push", "origin", "develop")
    git(checkout, "branch", "--set-upstream-to=origin/develop", "develop")
    return checkout


def _model_files() -> dict[str, str]:
    version = "1.0.28-dev.20261106.95d31b9"
    return {
        ".gitignore": "dist/\nnode_modules/\n",
        "README.md": "# CEDAR Model TypeScript Library\n\nText.\n",
        "package.json": json.dumps({"name": "cedar-model-typescript-library", "version": version}, indent=2) + "\n",
        "package-lock.json": json.dumps({"name": "cedar-model-typescript-library", "version": version,
                                         "packages": {"": {"version": version}}}, indent=2) + "\n",
        "package-dist.json": json.dumps({"name": "@org.metadatacenter/cedar-model-typescript-library",
                                         "version": version}, indent=2) + "\n",
    }


def _cee_files() -> dict[str, str]:
    dev_model = "1.0.28-dev.20261107.g06be587cca8c.t1858"
    pin = f"npm:@org.metadatacenter/cedar-model-typescript-library@{dev_model}"
    lock_entry = {"version": dev_model, "resolved": route_module.nexus_tarball_url(
        "@org.metadatacenter/cedar-model-typescript-library", dev_model), "integrity": "sha512-dev"}
    manifest = lambda name: json.dumps(  # noqa: E731
        {"name": name, "version": "2.0.34-dev.20261107.a1648a13",
         "dependencies": {"cedar-model-typescript-library": pin}}, indent=2) + "\n"
    lock = json.dumps({"packages": {"": {}, "node_modules/cedar-model-typescript-library": lock_entry}},
                      indent=2) + "\n"
    return {
        ".gitignore": "dist-npm/\nnode_modules/\n",
        "README.md": "# CEDAR Embeddable Editor (CEE)\n\nText.\n",
        "CHANGELOG.md": HEADER + "## [2.0.33] - 2026-11-07\n\n- Old.\n",
        "package.json": manifest("cedar-embeddable-editor"),
        "package-lock.json": lock,
        "visual/package.json": manifest("visual"),
        "visual/package-lock.json": lock,
        PACKAGES["cee"].load_trace: "  private static INNER_VERSION = '2026-11-07 21:00 a1648a13';\n",
    }


def _component_files(name: str) -> dict[str, str]:
    """A CED or CEVCD checkout: one manifest that pins the model, and a browser test package."""
    files = {key: value for key, value in _cee_files().items()
             if not key.startswith("visual/") and key != PACKAGES["cee"].load_trace}
    files["README.md"] = f"# {name}\n\nText.\n"
    files["CHANGELOG.md"] = HEADER + "## [0.1.0-dev.20260916.2593d382] - 2026-09-16 (Nexus)\n\n- Old.\n"
    manifest = json.loads(files["package.json"])
    manifest.update(name=name, version="0.1.0-dev.20261002.8bca7f71")
    files["package.json"] = json.dumps(manifest, indent=2) + "\n"
    files["browser/package.json"] = json.dumps({"name": f"{name}-browser"}, indent=2) + "\n"
    return files


def _tarball(stage: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(stage.rglob("*")):
            if path.is_file():
                archive.add(path, arcname=f"package/{path.relative_to(stage)}")
    return buffer.getvalue()


class World(Tools):
    """Real Git; npm, GitHub and the long commands answered from memory."""

    def __init__(self, home: Path):
        super().__init__({}, sleeper=lambda seconds: None, clock=self._tick, reporter=lambda line: None)
        self.home = home
        self.time = 0.0
        self.registry: dict[str, bytes] = {}
        self.pulls: dict[str, dict] = {}
        self.releases: dict[tuple[str, str], dict] = {}
        self.commands: list[tuple[str, ...]] = []
        self.fail_publish_after_upload = False
        self.publish_needs_otp = False
        self.failing_ci: set[str] = set()
        self.unreachable: set[str] = set()
        self.unstarted_ci: set[str] = set()
        self.reruns: list[str] = []

    def _tick(self):
        self.time += 1
        return self.time

    # npm and the long commands

    def logged(self, argv, cwd, log):
        self.commands.append(tuple(argv))
        cwd = Path(cwd)
        if argv[:2] == ["npm", "version"]:
            version = argv[2]
            for name in ("package.json", "package-lock.json"):
                path = cwd / name
                value = json.loads(path.read_text())
                value["version"] = version
                if name == "package-lock.json":
                    value.setdefault("packages", {}).setdefault("", {})["version"] = version
                _write_json(path, value)
            if (cwd / "package-dist.json").exists():
                value = json.loads((cwd / "package-dist.json").read_text())
                value["version"] = version
                _write_json(cwd / "package-dist.json", value)
        elif argv[:3] == ["npm", "install", "--save-exact"]:
            spec = argv[3]
            name, _, rest = spec.partition("@")
            pin = rest
            version = rest.rsplit("@", 1)[-1]
            manifest = json.loads((cwd / "package.json").read_text())
            manifest["dependencies"][name] = pin
            _write_json(cwd / "package.json", manifest)
            lock = json.loads((cwd / "package-lock.json").read_text())
            resolved = (f"{PUBLIC_REGISTRY}{name}/-/{name}-{version}.tgz" if not pin.startswith("npm:")
                        else route_module.nexus_tarball_url(f"@org.metadatacenter/{name}", version))
            lock["packages"][f"node_modules/{name}"] = {"version": version, "resolved": resolved,
                                                        "integrity": f"sha512-{version}"}
            _write_json(cwd / "package-lock.json", lock)
        elif argv[:3] in (
            ["npm", "run", "test:package"],
            ["npm", "run", "dist"],
            ["npm", "run", "package:npm:prebuilt"],
            ["node", "scripts/test-gate.mjs", "prepare"],
        ):
            root = json.loads((cwd / "package.json").read_text())
            definition = next(row for row in PACKAGES.values() if (self.home / row.repository) == cwd)
            stage = cwd / definition.stage_directory
            stage.mkdir(parents=True, exist_ok=True)
            dev = "-dev." in root["version"]
            _write_json(stage / "package.json", {
                "name": definition.dev_name if dev else definition.public_name, "version": root["version"]})
            (stage / "README.md").write_bytes((cwd / "README.md").read_bytes())

    def npm(self, cwd, *args, check=True):
        self.commands.append(("npm", *args))
        if args[0] == "whoami":
            return Result(0, "metadatacenter\n", "")
        if args[0] == "publish":
            content = Path(args[1]).read_bytes()
            identity = inspect_tarball(content, "tarball").package
            key = f"{identity['name']}@{identity['version']}"
            if "--dry-run" in args:
                return Result(0, "", f"npm notice Publishing to {PUBLIC_REGISTRY} with tag latest "
                                     f"and public access (dry-run)\n+ {key}\n")
            if self.publish_needs_otp:
                return Result(1, "", "npm error code EOTP\n"
                                     "npm error This operation requires a one-time password.\n"
                                     "npm error A complete log of this run can be found in: x.log")
            if key in self.registry:
                return Result(1, "", "npm error code EPUBLISHCONFLICT")
            self.registry[key] = content
            if self.fail_publish_after_upload:
                self.fail_publish_after_upload = False
                return Result(1, "", "npm error network socket hang up")
            return Result(0, f"+ {key}\n", "")
        if args[0] == "view" and args[2] == "readme":
            content = self.registry.get(args[1])
            if not content:
                return Result(1, "", "E404")
            with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
                return Result(0, archive.extractfile("package/README.md").read().decode(), "")
        raise AssertionError(f"unexpected npm {args}")

    def npm_view(self, spec, registry):
        if "@" in spec[1:]:
            content = self.registry.get(spec)
            if not content:
                return None
            inspection = inspect_tarball(content, spec)
            return {"dist": {"integrity": inspection.integrity, "tarball": f"memory://{spec}"}}
        versions = [key.rsplit("@", 1)[1] for key in self.registry if key.rsplit("@", 1)[0] == spec]
        if not versions:
            return None
        latest = max(versions, key=lambda value: tuple(int(part) for part in value.split(".")))
        return {"dist-tags": {"latest": latest}}

    def download(self, url):
        return self.registry[url.removeprefix("memory://")]

    def reachable(self, url):
        return url not in self.unreachable

    # GitHub

    def gh(self, *args, check=True):
        self.commands.append(("gh", *args))
        repository = args[args.index("--repo") + 1].split("/")[1] if "--repo" in args else None
        origin = self.home.parent / "origins" / f"{repository}.git"
        if args[:2] == ("pr", "list"):
            rows = [pull for pull in self.pulls.values() if pull["repository"] == repository and pull["state"] == "OPEN"]
            return Result(0, json.dumps([{"number": pull["number"], "url": pull["url"],
                                          "headRefOid": git(origin, "rev-parse", "develop")} for pull in rows]), "")
        if args[:2] == ("pr", "create"):
            number = len(self.pulls) + 1
            self.pulls[str(number)] = {"repository": repository, "number": number, "state": "OPEN",
                                       "url": f"https://github.com/metadatacenter/{repository}/pull/{number}"}
            return Result(0, self.pulls[str(number)]["url"] + "\n", "")
        if args[:2] == ("pr", "view"):
            pull = self.pulls[args[2]]
            head = pull.get("head") or git(origin, "rev-parse", "develop")
            return Result(0, json.dumps({
                "state": pull["state"], "headRefOid": head,
                "mergeCommit": {"oid": pull["merge"]} if pull.get("merge") else None,
                "statusCheckRollup": [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED",
                                       "conclusion": "SUCCESS"}]}), "")
        if args[:2] == ("pr", "merge"):
            pull = self.pulls[args[2]]
            head = git(origin, "rev-parse", "develop")
            assert args[args.index("--match-head-commit") + 1] == head
            work = self.home.parent / f"merge-{repository}-{pull['number']}"
            git(self.home.parent, "clone", "-b", "main", str(origin), str(work))
            git(work, "config", "user.email", "github@example.org")
            git(work, "config", "user.name", "GitHub")
            git(work, "merge", "--no-ff", "-m", f"Merge pull request #{pull['number']}", head)
            git(work, "push", "origin", "main")
            pull.update(state="MERGED", merge=git(work, "rev-parse", "HEAD"), head=head)
            return Result(0, "", "")
        if args[0] == "api" and "/jobs?" in args[1]:
            run_id = args[1].split("/runs/")[1].split("/")[0]
            started = run_id not in {f"unstarted-{revision}" for revision in self.unstarted_ci}
            jobs = [{"name": "test", "conclusion": "failure" if started else "skipped"}]
            return Result(0, json.dumps({"jobs": jobs}), "")
        if args[:2] == ("run", "rerun"):
            self.reruns.append(args[2])
            self.unstarted_ci = {revision for revision in self.unstarted_ci
                                 if args[2] != f"unstarted-{revision}"}
            return Result(0, "", "")
        if args[:2] == ("release", "view"):
            key = (repository, args[2])
            if key not in self.releases:
                return Result(1, "", "release not found")
            return Result(0, json.dumps(self.releases[key]), "")
        if args[:2] == ("release", "create"):
            self.releases[(repository, args[2])] = {"url": f"https://github.com/r/{args[2]}", "isDraft": True}
            return Result(0, "", "")
        raise AssertionError(f"unexpected gh {args}")

    def probe(self, repository, revision, **_):
        if revision in self.unstarted_ci:
            return GithubCIProbe(repository, revision, tuple(
                {"id": f"unstarted-{revision}", "name": "Test", "event": event, "head_sha": revision,
                 "status": "completed", "conclusion": "failure", "html_url": "https://ci/u"}
                for event in ("push", "pull_request")), 1)
        conclusion = "failure" if revision in self.failing_ci else "success"
        return GithubCIProbe(repository, revision, (
            {"id": 1, "name": "Test", "event": "push", "head_sha": revision, "status": "completed",
             "conclusion": conclusion, "html_url": "https://ci/1"},
            {"id": 2, "name": "Test", "event": "pull_request", "head_sha": revision, "status": "completed",
             "conclusion": conclusion, "html_url": "https://ci/2"},
        ), 1)


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    origins = tmp_path / "origins"
    home.mkdir()
    origins.mkdir()

    def pack(stage, destination, environment=None):
        destination.mkdir(parents=True, exist_ok=True)
        content = _tarball(Path(stage))
        tarball = destination / "package.tgz"
        tarball.write_bytes(content)
        return tarball, inspect_tarball(content, str(stage))

    monkeypatch.setattr(route_module, "pack_and_inspect", pack)
    world = World(home)
    world.origins = origins
    return world


def _route(world, state, **kwargs):
    return NpmReleaseRoute(world.home, world, state, reporter=lambda line: None, ci_probe=world.probe,
                           registry_delays=(0, 0), **kwargs)


def _run(world, state, packages, *, defer=True):
    records = []
    for request in packages:
        definition = PACKAGES[request.package]
        repository = world.home / definition.repository
        records.append({**request.as_record(), "repository": definition.repository, "completed": [],
                        "evidence": {}, "stage": None, "baseCommit": git(repository, "rev-parse", "HEAD")})
    run = {"id": "run-1", "packages": records, "completed": [], "evidence": {}, "deferBaselines": defer}
    state.start(run)
    return run


# The route -----------------------------------------------------------------------------------


def test_the_model_release_publishes_the_gated_bytes_tags_main_and_advances_develop(world, tmp_path):
    checkout = _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)

    finished = _route(world, state).drive(run)

    assert finished["conclusion"] == "released"
    record = finished["packages"][0]
    content = world.registry["cedar-model-typescript-library@1.0.28"]
    assert inspect_tarball(content, "x").integrity == record["evidence"]["build-main"]["integrity"]
    origin = world.origins / "cedar-model-typescript-library.git"
    merge = record["evidence"]["merge"]["commit"]
    assert git(origin, "rev-parse", "release-1.0.28^{commit}") == merge
    assert git(origin, "rev-parse", "main") == merge
    advanced = json.loads(git(origin, "show", "develop:package-dist.json"))
    assert advanced["name"] == "@org.metadatacenter/cedar-model-typescript-library"
    assert re.fullmatch(r"1\.0\.29-dev\.\d{8}\.[0-9a-f]{7,}", advanced["version"])
    assert git(origin, "merge-base", "--is-ancestor", merge, "develop") == ""
    released = json.loads(git(origin, "show", f"{merge}:package-dist.json"))
    assert released == {"name": "cedar-model-typescript-library", "version": "1.0.28"}
    assert git(checkout, "log", "-1", "--format=%s", "origin/develop") == (
        "Advance TypeScript model library to the next development version")


def test_a_consumer_pins_the_public_model_and_returns_to_its_development_pin(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["cee"], _cee_files())
    state = NpmReleaseState(tmp_path / "state")
    notes = _notes(tmp_path, "- Adds a thing.\n")
    request = parse_run_request(["cee@2.0.34"], ["cee@2.0.35"], "1.0.28", None, [f"cee={notes}"])
    run = _run(world, state, request.packages)

    finished = _route(world, state).drive(run)

    record = finished["packages"][0]
    origin = world.origins / "cedar-embeddable-editor.git"
    merge = record["evidence"]["merge"]["commit"]
    for manifest in ("package.json", "visual/package.json"):
        released = json.loads(git(origin, "show", f"{merge}:{manifest}"))
        assert released["dependencies"]["cedar-model-typescript-library"] == "1.0.28"
        advanced = json.loads(git(origin, "show", f"develop:{manifest}"))
        assert advanced["dependencies"]["cedar-model-typescript-library"] == (
            "npm:@org.metadatacenter/cedar-model-typescript-library@1.0.28-dev.20261107.g06be587cca8c.t1858")
    changelog = git(origin, "show", f"{merge}:CHANGELOG.md")
    assert "## [2.0.34] - " in changelog and "Aligns with `cedar-model-typescript-library@1.0.28`." in changelog
    trace = git(origin, "show", f"{merge}:{PACKAGES['cee'].load_trace}")
    assert re.search(r"INNER_VERSION = '\d{4}-\d\d-\d\d \d\d:\d\d';", trace)
    assert ("cedar-embeddable-editor", "release-2.0.34") in world.releases
    demos = [command for command in world.commands if "cee-demos" in command]
    assert len(demos) == 1 and demos[0][-1].endswith(".tgz")


def test_a_publish_interrupted_after_upload_resumes_by_proving_the_bytes(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    world.fail_publish_after_upload = True

    with pytest.raises(NpmReleaseError, match="socket hang up"):
        _route(world, state).drive(run)
    stopped, _ = state.read()
    assert stopped["failure"]["stage"] == "publish"
    assert "publish" not in stopped["packages"][0]["completed"]

    finished = _route(world, state).drive(stopped)
    assert finished["packages"][0]["evidence"]["publish"]["published"] == "already"
    assert finished["conclusion"] == "released"


def test_a_token_that_needs_a_one_time_password_stops_with_the_token_to_place(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    world.publish_needs_otp = True

    with pytest.raises(NpmReleaseError, match="bypasses two-factor authentication"):
        _route(world, state).drive(run)
    stopped, _ = state.read()
    assert stopped["failure"]["stage"] == "publish"
    assert not world.registry

    world.publish_needs_otp = False
    finished = _route(world, state).drive(stopped)
    assert finished["packages"][0]["evidence"]["publish"]["published"] == "now"


def test_red_ci_stops_before_merge_and_the_run_can_still_be_abandoned(world, tmp_path):
    checkout = _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    original_commit = route_module.NpmReleaseRoute._commit

    def commit_and_fail_ci(self, definition, record, run):
        evidence = original_commit(self, definition, record, run)
        world.failing_ci.add(evidence["commit"])
        return evidence

    route = _route(world, state)
    route._commit = lambda definition, record, run: commit_and_fail_ci(route, definition, record, run)
    with pytest.raises(NpmReleaseError, match="failed CI"):
        route.drive(run)
    stopped, _ = state.read()
    assert stopped["failure"]["stage"] == "checks"
    assert git(world.origins / "cedar-model-typescript-library.git", "rev-parse", "main") == git(
        checkout, "rev-parse", "origin/main")
    assert not world.registry


def _stop_on_red_preparation(world, state, files, specs, nexts, model=None, notes=()):
    """Run until the preparation commit's CI fails; return the stopped run and the checkout."""
    definition = PACKAGES[specs[0].split("@")[0]]
    checkout = _make_repository(world.home, world.origins, definition, files)
    request = parse_run_request(specs, nexts, model, None, list(notes))
    run = _run(world, state, request.packages)
    original_commit = route_module.NpmReleaseRoute._commit

    def commit_and_fail_ci(self, definition, record, run):
        evidence = original_commit(self, definition, record, run)
        world.failing_ci.add(evidence["commit"])
        return evidence

    route = _route(world, state)
    route._commit = lambda definition, record, run: commit_and_fail_ci(route, definition, record, run)
    with pytest.raises(NpmReleaseError, match="failed CI"):
        route.drive(run)
    stopped, _ = state.read()
    return stopped, checkout


def _push_fix(checkout, path="ci.yml", content="fixed\n"):
    (checkout / path).write_text(content)
    git(checkout, "add", path)
    git(checkout, "commit", "-m", "Fix the check")
    git(checkout, "push", "origin", "develop")
    return git(checkout, "rev-parse", "HEAD")


def test_a_red_preparation_releases_the_fix_develop_takes_after_gating_it_again(world, tmp_path):
    state = NpmReleaseState(tmp_path / "state")
    notes = _notes(tmp_path, "- Adds a thing.\n")
    stopped, checkout = _stop_on_red_preparation(
        world, state, _component_files("cedar-embeddable-designer"), ["ced@0.1.3"], ["ced@0.1.4"], "1.0.28",
        [f"ced={notes}"])
    record = stopped["packages"][0]
    prepared = record["evidence"]["commit"]["commit"]
    assert stopped["failure"]["stage"] == "checks"
    fix = _push_fix(checkout)
    gates_before = sum(
        1 for command in world.commands if command == ("node", "scripts/test-gate.mjs", "prepare")
    )

    route = _route(world, state)
    lines = route.reprepare(stopped, "ced")
    state.save(stopped)

    assert lines[0].startswith(f"cedar-embeddable-designer: releases develop {fix[:8]}")
    assert sum(
        1 for command in world.commands if command == ("node", "scripts/test-gate.mjs", "prepare")
    ) == gates_before + 1
    record = stopped["packages"][0]
    assert record["completed"] == ["prepare", "gate", "commit", "push"]
    assert record["evidence"]["commit"]["commit"] == fix
    assert record["evidence"]["gate"]["tree"] == git(checkout, "rev-parse", f"{fix}^{{tree}}")
    [history] = record["repreparations"]
    assert history["from"] == prepared and history["to"] == fix
    assert set(history["superseded"]) == {"gate", "commit", "push", "pull-request"}
    assert stopped["failure"] is None

    finished = _route(world, state).drive(stopped)

    assert finished["conclusion"] == "released"
    origin = world.origins / "cedar-embeddable-designer.git"
    merge = finished["packages"][0]["evidence"]["merge"]["commit"]
    assert fix in git(origin, "rev-list", "--parents", "-n", "1", merge).split()[1:]
    assert git(origin, "show", f"{merge}:ci.yml") == "fixed"
    assert json.loads(git(origin, "show", f"{merge}:package.json"))["version"] == "0.1.3"
    assert "cedar-embeddable-designer@0.1.3" in world.registry


def test_re_preparation_refuses_a_fix_that_changes_what_the_release_prepared(world, tmp_path):
    state = NpmReleaseState(tmp_path / "state")
    stopped, checkout = _stop_on_red_preparation(
        world, state, _model_files(), ["model@1.0.28"], ["model@1.0.29"])
    route = _route(world, state)

    with pytest.raises(NpmReleaseError, match="still heads the preparation commit"):
        route.reprepare(stopped, "model")
    _push_fix(checkout, "package.json", json.dumps({"name": "cedar-model-typescript-library",
                                                     "version": "9.9.9"}) + "\n")
    with pytest.raises(NpmReleaseError, match="changed paths the release prepared .*package.json"):
        route.reprepare(stopped, "model")
    with pytest.raises(NpmReleaseError, match="cee is not a package of this run"):
        route.reprepare(stopped, "cee")
    assert stopped["packages"][0]["completed"][-1] == "pull-request"
    assert "repreparations" not in stopped["packages"][0]


def test_re_preparation_refuses_a_package_before_its_push_and_after_its_merge(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    route = _route(world, state)

    with pytest.raises(NpmReleaseError, match="has not pushed its preparation commit"):
        route.reprepare(run, "model")
    finished = route.drive(run)
    with pytest.raises(NpmReleaseError, match="already merged to main"):
        route.reprepare(finished, "model")


def test_a_package_whose_develop_moved_before_it_started_is_planned_again(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    cee = _make_repository(world.home, world.origins, PACKAGES["cee"], _cee_files())
    state = NpmReleaseState(tmp_path / "state")
    notes = _notes(tmp_path, "- Adds a thing.\n")
    request = parse_run_request(["model@1.0.28", "cee@2.0.34"], ["model@1.0.29", "cee@2.0.35"],
                                None, None, [f"cee={notes}"])
    run = _run(world, state, request.packages)
    # While the model is released, someone pushes to CEE's develop.
    (cee / "src.txt").write_text("new work\n")
    git(cee, "add", "src.txt")
    git(cee, "commit", "-m", "New work")
    git(cee, "push", "origin", "develop")
    with pytest.raises(NpmReleaseError, match="not develop .* as planned"):
        _route(world, state).drive(run)
    run, _ = state.read()

    with pytest.raises(NpmReleaseError, match="model is not a package this run has yet to start"):
        NpmReleasePreflight(world.home, world).rebase(run, {"model": "- Late.\n"})
    lines = NpmReleasePreflight(world.home, world).rebase(run, {"cee": "- Adds a thing.\n- And new work.\n"})
    state.save(run)
    assert lines and lines[0].startswith("cedar-embeddable-editor: develop ")
    cee_record = next(record for record in run["packages"] if record["package"] == "cee")
    assert cee_record["baseCommit"] == git(cee, "rev-parse", "HEAD")
    finished = _route(world, state).drive(run)
    assert finished["conclusion"] == "released"
    merge = finished["packages"][1]["evidence"]["merge"]["commit"]
    changelog = git(world.origins / "cedar-embeddable-editor.git", "show", f"{merge}:CHANGELOG.md")
    assert "- And new work." in changelog
    assert git(world.origins / "cedar-embeddable-editor.git", "show", f"{merge}:src.txt") == "new work"


def test_a_run_github_failed_to_start_is_rerun_rather_than_reported_red(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    original_commit = route_module.NpmReleaseRoute._commit

    def commit_without_starting_ci(self, definition, record, run):
        evidence = original_commit(self, definition, record, run)
        world.unstarted_ci.add(evidence["commit"])
        return evidence

    route = _route(world, state)
    route._commit = lambda definition, record, run: commit_without_starting_ci(route, definition, record, run)
    finished = route.drive(run)
    assert finished["conclusion"] == "released"
    assert len(world.reruns) == 1 and world.reruns[0].startswith("unstarted-")


def test_local_ci_answers_for_a_covered_repository_without_waiting_for_github(world, tmp_path):
    from org.metadatacenter.local_ci.run import RepositoryOutcome
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    asked = []
    probes = []

    def local_ci(repository, commit):
        asked.append(commit)
        return RepositoryOutcome(repository, commit, "passed", "3 job(s) passed", "/records/x.json",
                                 {"context": "cedar/local-ci", "state": "success"})

    def single_check_no_runs(repository, commit, delays=None, **kwargs):
        # Pre-check may inspect Actions once without delay; it must never sleep/poll while local CI handles it.
        assert delays == ()
        probes.append(commit)
        return GithubCIProbe(repository, commit, (), 1)

    route = NpmReleaseRoute(world.home, world, state, reporter=lambda line: None, ci_probe=single_check_no_runs,
                            registry_delays=(0, 0), local_ci=local_ci)
    finished = route.drive(run)
    record = finished["packages"][0]
    assert finished["conclusion"] == "released" and len(asked) == 2 and len(probes) == 2
    assert record["evidence"]["checks"]["localCI"]["record"] == "/records/x.json"
    assert record["evidence"]["development-checks"]["localCI"]["status"]["state"] == "success"

    failing = parse_run_request(["model@1.0.29"], ["model@1.0.30"], None, None, [])
    state2 = NpmReleaseState(tmp_path / "state2")
    run2 = _run(world, state2, failing.packages)
    route = NpmReleaseRoute(world.home, world, state2, reporter=lambda line: None, ci_probe=single_check_no_runs,
                            registry_delays=(0, 0),
                            local_ci=lambda repository, commit: RepositoryOutcome(
                                repository, commit, "failed", "1 job(s); failed: ci.yml:test", "/r.json"))
    with pytest.raises(NpmReleaseError, match="failed local CI"):
        route.drive(run2)


def test_wait_for_runs_skips_local_ci_when_exact_sha_github_actions_already_green(world, tmp_path):
    from org.metadatacenter.local_ci.run import RepositoryOutcome
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    local_ci_calls = []

    def local_ci(repository, commit):
        local_ci_calls.append((repository, commit))
        return RepositoryOutcome(repository, commit, "passed", "ran locally", "/records/local.json")

    def green_actions(repository, commit, **kwargs):
        return GithubCIProbe(repository, commit, (
            {"id": 101, "name": "CI", "head_sha": commit, "event": "push",
             "status": "completed", "conclusion": "success", "html_url": "https://example/101"},
        ), 1)

    route = NpmReleaseRoute(world.home, world, state, reporter=lambda line: None, ci_probe=green_actions,
                            registry_delays=(0, 0), local_ci=local_ci)
    finished = route.drive(run)
    record = finished["packages"][0]
    assert finished["conclusion"] == "released"
    assert local_ci_calls == []
    assert record["evidence"]["checks"]["runs"][0]["id"] == 101


def test_develop_publishes_dev_package_for_model_when_nexus_credentials_set(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    world.environment["BMIR_NEXUS_USERNAME"] = "releaser"
    world.environment["BMIR_NEXUS_PASSWORD"] = "secret"
    published_calls = []
    original_npm = world.npm

    def wrapped_npm(cwd, *args, check=True):
        if args[0] == "publish" and args[1] == "./dist":
            published_calls.append((cwd, args, json.loads((Path(cwd) / "dist" / "package.json").read_text())))
            return Result(0, "+ @org.metadatacenter/cedar-model-typescript-library\n", "")
        return original_npm(cwd, *args, check=check)

    world.npm = wrapped_npm
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    finished = _route(world, state).drive(run)

    assert finished["conclusion"] == "released"
    assert len(published_calls) == 1
    cwd, args, manifest = published_calls[0]
    advance = finished["packages"][0]["evidence"]["develop"]["commit"]
    assert git(cwd, "rev-parse", "HEAD") == advance
    assert "--tag" in args and "dev" in args
    assert manifest["name"] == "@org.metadatacenter/cedar-model-typescript-library"
    assert manifest["version"].startswith("1.0.29-dev.")
    assert manifest["version"].endswith(git(cwd, "rev-parse", "--short=7", advance))
    assert finished["packages"][0]["evidence"]["develop"]["devPublished"] is True


def test_ci_still_running_at_the_deadline_waits_rather_than_fails(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)

    def pending(repository, revision, **_):
        return GithubCIProbe(repository, revision, (
            {"id": 1, "name": "Test", "event": "push", "head_sha": revision, "status": "in_progress"},), 1)

    route = NpmReleaseRoute(world.home, world, state, reporter=lambda line: None, ci_probe=pending,
                            registry_delays=(0,), ci_timeout_seconds=10)
    with pytest.raises(NpmReleaseWait, match="still running"):
        route.drive(run)
    stopped, _ = state.read()
    assert stopped["waiting"]["stage"] == "checks" and not stopped["failure"]


def test_the_baseline_refresh_commits_only_its_file_and_waits_for_a_platform_release(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    development = world.home / "cedar-development"
    origin = world.origins / "cedar-development.git"
    git(world.origins, "init", "--bare", "-b", "develop", str(origin))
    git(world.home, "clone", str(origin), str(development))
    git(development, "config", "user.email", "release@example.org")
    git(development, "config", "user.name", "Release")
    git(development, "checkout", "-b", "develop")
    _write_json(development / "ops/build/frontend-train.json", {"auditBaselines": []})
    (development / "other.md").write_text("one\n")
    git(development, "add", "-A")
    git(development, "commit", "-m", "Initial")
    git(development, "push", "origin", "develop")
    (development / "other.md").write_text("another session's edit\n")

    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages, defer=False)
    active = {"value": True}

    def refresh(repositories):
        _write_json(development / "ops/build/frontend-train.json", {"auditBaselines": repositories})
        return 0

    route = _route(world, state, baseline_refresher=refresh, platform_release_active=lambda: active["value"])
    with pytest.raises(NpmReleaseWait, match="platform release is active"):
        route.drive(run)
    active["value"] = False
    waiting, _ = state.read()
    finished = route.drive(waiting)

    assert finished["evidence"]["baselines"]["changed"]
    assert json.loads(git(origin, "show", "develop:ops/build/frontend-train.json")) == {
        "auditBaselines": ["cedar-model-typescript-library"]}
    assert git(origin, "show", "develop:other.md") == "one"
    assert (development / "other.md").read_text() == "another session's edit\n"


# Preflight -----------------------------------------------------------------------------------


def _tokens_lock(files: dict[str, str]) -> tuple[dict[str, str], str]:
    url = route_module.nexus_tarball_url("@org.metadatacenter/cedar-design-tokens", "0.1.0-dev.20261106.5294fab4")
    lock = json.loads(files["package-lock.json"])
    lock["packages"]["node_modules/@org.metadatacenter/cedar-design-tokens"] = {
        "version": "0.1.0-dev.20261106.5294fab4", "resolved": url}
    return {**files, "package-lock.json": json.dumps(lock, indent=2) + "\n"}, url


def test_preflight_refuses_a_lock_naming_a_package_nexus_has_deleted(world, tmp_path):
    files, url = _tokens_lock(_cee_files())
    _make_repository(world.home, world.origins, PACKAGES["cee"], files)
    notes = _notes(tmp_path)
    request = parse_run_request(["cee@2.0.34"], ["cee@2.0.35"], "1.0.28", None, [f"cee={notes}"])
    world.registry["cedar-model-typescript-library@1.0.28"] = _tarball_of("cedar-model-typescript-library", "1.0.28", tmp_path)
    preflight = NpmReleasePreflight(world.home, world)

    _, findings = preflight._package(request.packages[0], request)
    assert findings == []

    world.unreachable.add(url)
    _, findings = preflight._package(request.packages[0], request)
    assert len(findings) == 1 and "cedar-design-tokens 0.1.0-dev.20261106.5294fab4, which Nexus no longer serves" in findings[0]


def _tarball_of(name: str, version: str, tmp_path: Path) -> bytes:
    stage = tmp_path / f"stage-{name}-{version}"
    _write_json(stage / "package.json", {"name": name, "version": version})
    return _tarball(stage)


def test_preflight_refuses_a_published_or_older_version_and_an_unreleased_model(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["cee"], _cee_files())
    notes = _notes(tmp_path)
    world.registry["cedar-embeddable-editor@2.0.34"] = _tarball_of("cedar-embeddable-editor", "2.0.34", tmp_path)
    preflight = NpmReleasePreflight(world.home, world)
    for version, expected in (("2.0.34", "already on npmjs"), ("2.0.33", "would not be newer")):
        request = parse_run_request([f"cee@{version}"], ["cee@2.0.40"], "1.0.99", None, [f"cee={notes}"])
        _, findings = preflight._package(request.packages[0], request)
        assert any(expected in finding for finding in findings), findings
        assert any("cedar-model-typescript-library@1.0.99 is not on npmjs" in finding for finding in findings)


def test_preflight_refuses_notes_left_under_unreleased(world, tmp_path):
    # The route leaves ## [Unreleased] above the entry it writes, so notes there would read as
    # unreleased after the release that shipped them. CED and CETP 0.1.1 each needed them moved.
    files = _cee_files()
    files["CHANGELOG.md"] = files["CHANGELOG.md"].replace(
        "## [2.0.33]", "## [Unreleased]\n\n### Fixed\n\n- A fix.\n\n## [2.0.33]")
    _make_repository(world.home, world.origins, PACKAGES["cee"], files)
    notes = _notes(tmp_path)
    request = parse_run_request(["cee@2.0.34"], ["cee@2.0.35"], "1.0.28", None, [f"cee={notes}"])
    world.registry["cedar-model-typescript-library@1.0.28"] = _tarball_of("cedar-model-typescript-library", "1.0.28", tmp_path)

    _, findings = NpmReleasePreflight(world.home, world)._package(request.packages[0], request)
    assert findings == ["cedar-embeddable-editor CHANGELOG.md holds notes under ## [Unreleased], which "
                        "would stay above the release entry; move them into --notes cee=<file> and "
                        "remove the section on develop first"]


def test_preflight_accepts_unreleased_notes_below_a_released_entry(world, tmp_path):
    # CEE's changelog holds such a section under 2.0.17. The route writes above the newest
    # release, so the section stays below the entry and the remedy would rewrite history.
    files = _cee_files()
    files["CHANGELOG.md"] += "\n## [Unreleased]\n\n### Added\n\n- Shipped long ago.\n\n## [2.0.32] - 2026-11-06\n\n- Older.\n"
    _make_repository(world.home, world.origins, PACKAGES["cee"], files)
    notes = _notes(tmp_path)
    request = parse_run_request(["cee@2.0.34"], ["cee@2.0.35"], "1.0.28", None, [f"cee={notes}"])
    world.registry["cedar-model-typescript-library@1.0.28"] = _tarball_of("cedar-model-typescript-library", "1.0.28", tmp_path)

    _, findings = NpmReleasePreflight(world.home, world)._package(request.packages[0], request)
    assert findings == []


def test_preflight_accepts_an_empty_unreleased_section(world, tmp_path):
    files = _cee_files()
    files["CHANGELOG.md"] = files["CHANGELOG.md"].replace("## [2.0.33]", "## [Unreleased]\n\n## [2.0.33]")
    _make_repository(world.home, world.origins, PACKAGES["cee"], files)
    notes = _notes(tmp_path)
    request = parse_run_request(["cee@2.0.34"], ["cee@2.0.35"], "1.0.28", None, [f"cee={notes}"])
    world.registry["cedar-model-typescript-library@1.0.28"] = _tarball_of("cedar-model-typescript-library", "1.0.28", tmp_path)

    _, findings = NpmReleasePreflight(world.home, world)._package(request.packages[0], request)
    assert findings == []


def test_preflight_refuses_a_dirty_tree_and_a_diverged_main(world, tmp_path):
    checkout = _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    git(checkout, "checkout", "main")
    (checkout / "hotfix.txt").write_text("fix\n")
    git(checkout, "add", "hotfix.txt")
    git(checkout, "commit", "-m", "Hotfix")
    git(checkout, "push", "origin", "main")
    git(checkout, "checkout", "develop")
    (checkout / "scratch.txt").write_text("x\n")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    _, findings = NpmReleasePreflight(world.home, world)._package(request.packages[0], request)
    assert any("uncommitted or untracked" in finding for finding in findings)
    assert any("main has commits develop lacks" in finding for finding in findings)


def test_a_logged_command_keeps_its_output_and_names_its_log_on_failure(tmp_path):
    lines = []
    tools = Tools({"PATH": "/usr/bin:/bin"}, reporter=lines.append)
    log = tmp_path / "logs" / "gate.log"
    tools.logged(["sh", "-c", "echo hello"], tmp_path, log)
    with pytest.raises(NpmReleaseError, match=re.escape(str(log))):
        tools.logged(["sh", "-c", "echo broken >&2; exit 3"], tmp_path, log)
    text = log.read_text()
    assert "hello" in text and "broken" in text
    assert any(line.startswith("  passed in") for line in lines)


# The commands --------------------------------------------------------------------------------


def test_the_commands_refuse_an_incomplete_request_and_an_abandon_after_merge(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from org.metadatacenter import npm_release

    monkeypatch.setenv("CEDAR_NPM_RELEASE_STATE_DIR", str(tmp_path / "state"))
    runner = CliRunner()
    result = runner.invoke(npm_release.app, ["plan", "cee@2.0.34", "--next", "cee@2.0.35"])
    assert result.exit_code == 1 and "give --model-version" in result.output

    result = runner.invoke(npm_release.app, ["status"])
    assert result.exit_code == 1 and "there is no npm release run" in result.output

    state = NpmReleaseState(tmp_path / "state")
    state.start({"id": "run-1", "completed": [], "evidence": {}, "packages": [
        {"package": "model", "version": "1.0.28", "completed": ["prepare", "merge"], "evidence": {}}]})
    result = runner.invoke(npm_release.app, ["abandon", "--reason", "wrong version"])
    assert result.exit_code == 1 and "already merged to main" in result.output
    assert state.active()


def test_a_run_whose_merged_packages_are_complete_can_be_abandoned(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from org.metadatacenter import npm_release

    monkeypatch.setenv("CEDAR_NPM_RELEASE_STATE_DIR", str(tmp_path / "state"))
    state = NpmReleaseState(tmp_path / "state")
    state.start({"id": "run-2", "completed": [], "evidence": {}, "packages": [
        {"package": "model", "version": "1.0.28", "completed": list(PACKAGE_STAGES), "evidence": {}},
        {"package": "cee", "version": "2.0.34", "completed": ["prepare", "gate", "commit", "push", "pull-request"],
         "evidence": {"commit": {"commit": "a" * 40}, "pull-request": {"url": "https://example.test/pull/1"}}}]})
    result = CliRunner().invoke(npm_release.app, ["abandon", "--reason", "the model needs a fix"])
    assert result.exit_code == 0, result.output
    assert "stays released" in result.output
    assert "revert it on develop" in result.output and "close https://example.test/pull/1" in result.output
    assert not state.active()
    run, _ = state.read(include_concluded=True)
    assert run["conclusion"] == "abandoned" and run["abandonment"]["released"] == ["model"]


def test_the_release_command_group_offers_npm():
    from typer.testing import CliRunner

    from org.metadatacenter import release_train

    result = CliRunner().invoke(release_train.app, ["npm", "--help"])
    assert result.exit_code == 0
    for command in ("plan", "start", "resume", "status", "abandon"):
        assert command in result.output


def test_a_ced_release_publishes_the_public_package_and_returns_develop_to_its_pin(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["ced"], _component_files("cedar-embeddable-designer"))
    state = NpmReleaseState(tmp_path / "state")
    notes = _notes(tmp_path, "- First public release.\n")
    request = parse_run_request(["ced@0.1.0"], ["ced@0.1.1"], "1.0.28", None, [f"ced={notes}"])
    run = _run(world, state, request.packages)

    finished = _route(world, state).drive(run)

    assert finished["conclusion"] == "released"
    published = inspect_tarball(world.registry["cedar-embeddable-designer@0.1.0"], "x").package
    assert published == {"name": "cedar-embeddable-designer", "version": "0.1.0"}
    origin = world.origins / "cedar-embeddable-designer.git"
    merge = finished["packages"][0]["evidence"]["merge"]["commit"]
    assert git(origin, "rev-parse", "release-0.1.0^{commit}") == merge
    released = json.loads(git(origin, "show", f"{merge}:package.json"))
    assert released["dependencies"]["cedar-model-typescript-library"] == "1.0.28"
    advanced = json.loads(git(origin, "show", "develop:package.json"))
    assert re.fullmatch(r"0\.1\.1-dev\.\d{8}\.[0-9a-f]{7,}", advanced["version"])
    assert advanced["dependencies"]["cedar-model-typescript-library"].startswith(
        "npm:@org.metadatacenter/cedar-model-typescript-library@1.0.28-dev.")
    changelog = git(origin, "show", f"{merge}:CHANGELOG.md")
    assert "## [0.1.0] - " in changelog and "- First public release." in changelog
    assert ("cedar-embeddable-designer", "release-0.1.0") in world.releases


def test_packages_advancing_in_parallel_run_their_local_ci_one_at_a_time(world, tmp_path):
    import threading
    import time

    from org.metadatacenter.local_ci.run import RepositoryOutcome
    _make_repository(world.home, world.origins, PACKAGES["ced"], _component_files("cedar-embeddable-designer"))
    _make_repository(world.home, world.origins, PACKAGES["cevcd"], _component_files("cedar-embeddable-value-constraint-designer"))
    state = NpmReleaseState(tmp_path / "state")
    ced_notes = _notes(tmp_path, "- Designer notes.\n")
    cevcd_notes = tmp_path / "cevcd-notes.md"
    cevcd_notes.write_text("- Value constraint designer notes.\n")
    request = parse_run_request(["ced@0.1.0", "cevcd@1.0.0"], ["ced@0.1.1", "cevcd@1.0.1"], "1.0.28", None,
                                [f"ced={ced_notes}", f"cevcd={cevcd_notes}"])
    run = _run(world, state, request.packages)
    guard = threading.Lock()
    active = []
    overlapped = []

    def local_ci(repository, commit):
        with guard:
            active.append(repository)
            if len(active) > 1:
                overlapped.append(tuple(active))
        time.sleep(0.05)
        with guard:
            active.remove(repository)
        return RepositoryOutcome(repository, commit, "passed", "ran locally", "/records/x.json")

    def no_runs(repository, commit, **kwargs):
        return GithubCIProbe(repository, commit, (), 1)

    route = NpmReleaseRoute(world.home, world, state, reporter=lambda line: None, ci_probe=no_runs,
                            registry_delays=(0, 0), local_ci=local_ci)
    finished = route.drive(run)

    assert finished["conclusion"] == "released"
    assert overlapped == []


def test_verify_retries_a_404_tarball_until_npmjs_serves_it(world, tmp_path):
    _make_repository(world.home, world.origins, PACKAGES["model"], _model_files())
    state = NpmReleaseState(tmp_path / "state")
    request = parse_run_request(["model@1.0.28"], ["model@1.0.29"], None, None, [])
    run = _run(world, state, request.packages)
    real_download = world.download
    attempts = {"count": 0}

    def flaky_download(url):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise NpmReleaseError(f"cannot download {url}: HTTP Error 404: Not Found")
        return real_download(url)

    world.download = flaky_download
    finished = _route(world, state).drive(run)

    assert finished["conclusion"] == "released"
    assert attempts["count"] == 2
