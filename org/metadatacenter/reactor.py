"""Resolve a frontend's CEDAR dependencies from the siblings just built, not from Nexus.

`cedarcli build java` never consults a pin. It builds the repositories in dependency order,
installing each into `~/.m2`, so every consumer compiles against the sibling that came out of the
working tree a moment earlier. `-SNAPSHOT` matters only to consumers outside that walk. The local
property comes from the reactor, and this is the reactor for the frontends.

npm has no moving coordinate to borrow. Every consumer names an exact immutable version in its
package.json and again in its lock, `npm ci` reads the lock rather than a dist-tag, and a range over
these prereleases resolves back to release-time builds. So a reactor build rewrites the dependency
to a local path instead, and that path is the point of this module.

It cannot be the sibling's checkout. A published package is not its source tree: the model library
builds a `dist/` whose package.json is `package-dist.json`, the two Web Components stage under
`dist-npm/`, and the design tokens publish their root. Each repository declares which it is.

Each successful producer is packed without lifecycle scripts and stored as an immutable,
content-addressed npm tarball. Consumers install the tarball, never a shared directory link.
Every CLI development build starts with an empty selection and includes its transitive local
producers. Their current source, including uncommitted edits, supplies every CEDAR dependency;
missing producers fail instead of falling back to registry pins or earlier local artifacts.
Concurrent builds cannot change that selection. Non-CEDAR dependencies retain their pins.

A producer whose surface declares a package phase is stored as soon as that phase succeeds, so
its consumers need not wait for its checks. Such a package is provisional. It is offered only to
this build's consumers, never advertised in `refs/`, and when its checks pass it is packed again
and must come out byte for byte the same. A consumer built on a provisional package is advertised
only once every producer it resolved from this build has been, so `refs/` keeps holding only
packages whose whole chain of checks passed.
"""

from __future__ import annotations

import contextlib
from contextvars import ContextVar
import hashlib
import json
import os
import shutil
import re
import tempfile
import tarfile
import threading
from pathlib import Path

from org.metadatacenter import npm_install
from org.metadatacenter.npm_package import NpmPackageError, pack_and_inspect
from org.metadatacenter.util import atomic_file

# Beside the checkouts rather than inside one, because it belongs to no repository. The name is
# hidden so it does not read as a sibling to anything that scans $CEDAR_HOME for repositories.
STORE = ".reactor"


DEPENDENCY_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies")

SKIPPED_DIRECTORIES = {"node_modules", "dist", "dist-npm", "dist-bundle", ".angular", ".git"}


def store_root(cedar_home) -> Path:
    return Path(cedar_home) / STORE


def unscoped(name: str) -> str:
    return name.rsplit("/", 1)[-1] if name else name


def dependency_name(key, requested):
    if isinstance(requested, str) and requested.startswith('npm:'):
        key = requested[4:]
        # npm:@scope/package is valid without a version. Its leading @ is not a separator.
        version = key.find('@', 1)
        if version >= 0:
            key = key[:version]
    return unscoped(key)


def install_commands(commands):
    """The same commands, with every npm ci turned into npm install.

    npm ci installs the lock and refuses a package.json that disagrees with it, which a rewritten
    dependency always does. The copy's lock is discarded with the copy, so nothing is lost.

    Only the subcommand is replaced, because the commands here are not all `npm ci`:
    `npm --prefix visual ci` carries a flag and its value in between, and `npm run ci` would be a
    script of that name rather than the subcommand.
    """
    rewritten = []
    for command in commands:
        tokens = command.split()
        index = npm_install.subcommand_index(tokens)
        if index is not None and tokens[index] in ("ci", "clean-install"):
            tokens[index] = "install"
            command = " ".join(tokens)
        rewritten.append(command)
    return rewritten


class ReactorError(RuntimeError):
    """A reactor artifact could not be produced or safely consumed."""


_session = ContextVar("cedar_frontend_reactor", default=None)


class _Build:
    """One reactor build's view of the store, shared by the tasks it runs concurrently."""

    def __init__(self, home, available, scheduled, source_only=False):
        self.home = home
        self.source_only = source_only
        # Packages this build's consumers resolve, by name: the snapshot and this build's own.
        self.available = available
        # Producers scheduled in this build that have not yet stored a package.
        self.pending = set(scheduled)
        self.scheduled = set(scheduled)
        # Provisional packages, by name and digest, whose checks have not yet passed.
        self.unverified = {}
        # The names each build copy resolved from this build's own producers.
        self.producers = {}
        # Producers in this build whose package is advertised in refs/.
        self.advertised = set()
        # References waiting for their producers: (name, digest, producers).
        self.deferred = []
        self.lock = threading.Lock()
        # What reactor_results.tooling() found, computed by whichever task asks first.
        self.tooling = None
        self.tooling_lock = threading.Lock()


def _available(cedar_home):
    refs = store_root(cedar_home) / "refs"
    available = {}
    try:
        for ref in sorted(refs.glob("*.json")):
            digest = json.loads(ref.read_text())["sha256"]
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError(f"invalid artifact digest in {ref}")
            target = store_root(cedar_home) / "artifacts" / f"{digest}.tgz"
            if not target.is_file():
                raise ValueError(f"missing artifact {target}")
            available[ref.stem] = target.resolve()
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ReactorError(f"Cannot read reactor store: {error}") from error
    return available


@contextlib.contextmanager
def session(cedar_home, producers=(), *, source_only=False):
    """Freeze external selections and require this walk's producers to finish first."""
    available = {} if source_only else _available(cedar_home)
    for name in producers:
        available.pop(name, None)
    token = _session.set(_Build(Path(cedar_home).resolve(), available, producers, source_only))
    try:
        yield
    finally:
        _session.reset(token)


def _build(cedar_home):
    build = _session.get()
    if build is not None and build.home == Path(cedar_home).resolve():
        return build
    return None


def _state(cedar_home):
    """The packages a consumer may resolve and the producers still to come, as they stand now.

    Copies, because the build's other tasks go on publishing while the caller reads them.
    """
    build = _build(cedar_home)
    if build is not None:
        with build.lock:
            return dict(build.available), set(build.pending)
    return _available(cedar_home), set()


def runtime_selection(cedar_home):
    """Snapshot this build's exact packages, never another concurrent build's refs."""
    build = _build(cedar_home)
    if build is None:
        available, unfinished = _available(cedar_home), False
    else:
        with build.lock:
            available = dict(build.available)
            unfinished = bool(build.pending or build.unverified or build.deferred)
    if unfinished:
        raise ReactorError("Cannot activate an unfinished reactor build")
    return {name: path.stem for name, path in available.items()}


def activate_runtime(cedar_home, selection):
    """Record a successful full build for subsequent local frontend starts."""
    root = store_root(cedar_home)
    root.mkdir(parents=True, exist_ok=True)
    value = {'packages': selection}
    if getattr(selection, 'evidence', None):
        value['build'] = selection.evidence
    atomic_file.write_json(root / 'runtime.json', value, sort_keys=True)


def session_for_plan(cedar_home, plan):
    """Only isolated frontend tasks participate; other plans never read the store."""
    repos = []

    def visit(task):
        if getattr(task, "parameters", {}).get("isolated_frontend_build") is True:
            repos.append(task.repo)
        for child in task.tasks:
            visit(child)

    visit(plan)
    if not repos:
        return contextlib.nullcontext()
    return session(cedar_home, {repo.name for repo in repos if repo.published_package_path}, source_only=True)


# The key under which a stored package's package.json names the source it was built from.
BUILD_STAMP = "cedarBuildInfo"


def stamp(package: dict, source) -> dict:
    """The package manifest with the build stamp of `source`, the identity the reactor recorded.

    The copy the reactor builds in has no Git directory, so the package cannot learn its commit
    itself. The stamp names the commit, whether the tree held uncommitted changes, and the digest
    of the content built, since a later build of identical content reuses this package under
    another commit.
    """
    revision, dirty, content = (source.get(key) for key in ("revision", "dirty", "sourceSha256"))
    if (not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision)
            or not isinstance(dirty, bool)
            or not isinstance(content, str) or not re.fullmatch(r"[0-9a-f]{64}", content)):
        raise ValueError("the build's source identity names no commit, dirty state and content digest")
    return {**package, BUILD_STAMP: {"sourceCommit": revision, "sourceDirty": dirty, "sourceSha256": content}}


def _unpacked(output, package):
    """A copytree filter for what npm never packs from a package's root.

    The design tokens publish their checkout's root, where the installed dependencies are most of
    the tree. npm packs those only for a package that bundles them.
    """
    bundles = package.get("bundleDependencies") or package.get("bundledDependencies")
    skipped = {".git"} if bundles else {".git", "node_modules"}
    return lambda directory, names: skipped.intersection(names) if Path(directory) == output else ()


def publish(repo, build_root, cedar_home, environment=None, *, provisional=False, source=None) -> str | None:
    """Pack verified output and atomically advertise its immutable artifact.

    Declaring a package makes storage part of build success. Never accept absent output,
    keep a partially written artifact, or report a failed store operation as success.

    `provisional` stores the package for this build's consumers before its checks have run and
    advertises nothing; outside a reactor build it does nothing. The call after the checks must
    then pack the same bytes. Either way a package is advertised only once every producer it
    resolved from this build has been.

    `source` is the identity the build recorded for the repository. When it is given, the package
    is packed from a copy whose package.json carries its stamp, so every host that installs the
    package can say which commit it serves; the build output itself is left as the checks read it.
    """
    if not repo.published_package_path:
        return None
    build = _build(cedar_home)
    if provisional and build is None:
        return None
    stamped_by = source
    output = (Path(build_root) / repo.published_package_path).resolve()
    try:
        package = json.loads((output / "package.json").read_text(encoding="utf-8"))
        name = unscoped(package.get("name") or "")
        if name != repo.name or not isinstance(package.get("version"), str) or not package["version"]:
            raise ValueError(f"expected named, versioned package for {repo.name}")
        store = store_root(cedar_home).resolve()
        artifacts = store / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        (store / "refs").mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="pack-", dir=store) as temporary:
            scratch = Path(temporary)
            if stamped_by is not None:
                copy = scratch / "package"
                shutil.copytree(output, copy, symlinks=True, ignore=_unpacked(output, package))
                (copy / "package.json").write_text(
                    json.dumps(stamp(package, stamped_by), indent=2) + "\n", encoding="utf-8")
                output = copy
            packed, inspection = pack_and_inspect(
                output, scratch / "packed", environment=environment, cache=scratch / "cache")
            digest = inspection.sha256
            destination = artifacts / f"{digest}.tgz"
            # An exclusive link makes a complete artifact visible in one operation. The
            # same digest can be published concurrently without replacing either reader's file.
            try:
                os.link(packed, destination)
            except FileExistsError:
                if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
                    raise ValueError(f"corrupt existing artifact {destination}")
        if build is None:
            _advertise(store, name, digest)
            return name
        with build.lock:
            if provisional:
                build.available[name] = destination
                build.pending.discard(name)
                build.unverified[name] = digest
                return name
            expected = build.unverified.get(name)
            if expected is not None and expected != digest:
                raise ValueError(f"its package changed while its checks ran, from {expected} to {digest}")
            build.unverified.pop(name, None)
            build.available[name] = destination
            build.pending.discard(name)
            build.deferred.append((name, digest, build.producers.get(str(Path(build_root).resolve()), set())))
            _advertise_settled(build, store)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, NpmPackageError) as error:
        raise ReactorError(f"Cannot store {repo.name}: {error}") from error
    return name


def reuse(repo, build_root, cedar_home, digest) -> str | None:
    """Accept the package an earlier build stored and verified for exactly these inputs.

    The package joins this build as if the repository had just published it, so it is advertised
    under the same rule: only once every producer it resolved from this build has been.
    """
    if not repo.published_package_path:
        return None
    store = store_root(cedar_home).resolve()
    artifact = store / "artifacts" / f"{digest}.tgz"
    try:
        if hashlib.sha256(artifact.read_bytes()).hexdigest() != digest:
            raise ValueError(f"artifact {artifact} no longer has its digest")
        (store / "refs").mkdir(parents=True, exist_ok=True)
        build = _build(cedar_home)
        if build is None:
            _advertise(store, repo.name, digest)
            return repo.name
        with build.lock:
            build.available[repo.name] = artifact
            build.pending.discard(repo.name)
            build.deferred.append(
                (repo.name, digest, build.producers.get(str(Path(build_root).resolve()), set())))
            _advertise_settled(build, store)
    except (OSError, ValueError) as error:
        raise ReactorError(f"Cannot reuse {repo.name}: {error}") from error
    return repo.name


def selected_digest(repo, cedar_home) -> str | None:
    """The digest of the package this build selected for `repo`, if it publishes one."""
    if not repo.published_package_path:
        return None
    available, _pending = _state(cedar_home)
    artifact = available.get(repo.name)
    return artifact.stem if artifact is not None else None


def _advertise(store, name, digest):
    atomic_file.write_json(store / "refs" / f"{name}.json", {"sha256": digest})


def _advertise_settled(build, store):
    """Advertise each waiting package whose producers in this build are all advertised.

    One advertisement can settle another's last producer, so this repeats until nothing changes.
    A producer whose checks fail is never advertised, and nor is anything built on it.
    """
    settled = True
    while settled:
        settled = False
        for entry in list(build.deferred):
            name, digest, producers = entry
            if (producers & build.scheduled) - build.advertised:
                continue
            _advertise(store, name, digest)
            build.advertised.add(name)
            build.deferred.remove(entry)
            settled = True


def _deny_install_scripts(package, spec, manifest):
    """Record in a rewritten manifest that npm must not run the local package's scripts.

    npm counts a file dependency's `prepare` script as an install script, although a registry
    install of the same package never runs it, and a strict install refuses a package the
    `allowScripts` policy has no verdict on. The design tokens declare `prepare: npm run build`,
    which needs a source tree their tarball does not carry. npm keys a file dependency's verdict by
    its spec, here the content-addressed tarball path, so the verdict covers this package alone.
    """
    policy = package.setdefault("allowScripts", {})
    if not isinstance(policy, dict):
        raise ReactorError(f"{manifest}: allowScripts must be an object")
    policy[spec] = False


def manifests(root) -> list[Path]:
    """Every package.json under `root`, leaving out installed dependencies and build output.

    The excluded names count only beneath `root`. A workspace that itself sits under a directory
    called `dist` still has all its manifests.
    """
    found = []
    for directory, children, files in os.walk(root):
        children[:] = [name for name in children if name not in SKIPPED_DIRECTORIES]
        if "package.json" in files:
            found.append(Path(directory) / "package.json")
    return sorted(found)


def resolve(build_root, cedar_home) -> list[str]:
    """Point every dependency the store holds at the store, in this copy only.

    Every manifest in the copy is rewritten, because a repository can carry several: CEE has one
    under visual/, and each multi-repository has one per sub-project.
    """
    available, pending = _state(cedar_home)
    build = _build(cedar_home)
    source_only = build is not None and build.source_only
    if not available and not pending and not source_only:
        return []
    notes = []
    resolved = set()
    for manifest in manifests(build_root):
        try:
            package = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            if source_only:
                raise ReactorError(f'Cannot read SNAPSHOT dependency manifest {manifest}: {error}') from error
            continue
        if not isinstance(package, dict):
            if source_only:
                raise ReactorError(f'SNAPSHOT dependency manifest must be an object: {manifest}')
            continue
        rewritten = False
        for section in DEPENDENCY_SECTIONS:
            declared = package.get(section)
            if not isinstance(declared, dict):
                if source_only and section in package:
                    raise ReactorError(f'{manifest}: {section} must be an object')
                continue
            for key, requested in list(declared.items()):
                name = dependency_name(key, requested)
                # A repository never resolves itself from the store.
                if unscoped(name) == unscoped(package.get("name") or ""):
                    continue
                if unscoped(name) in pending:
                    raise ReactorError(f"{manifest}: producer {unscoped(name)} has not succeeded in this build")
                target = available.get(unscoped(name))
                if target is None:
                    if source_only and unscoped(name).startswith('cedar-'):
                        raise ReactorError(
                            f'{manifest}: no current-source SNAPSHOT for {unscoped(name)} in this build; '
                            'registry pins and earlier local artifacts cannot substitute for its producer.')
                    continue
                if source_only and hashlib.sha256(target.read_bytes()).hexdigest() != target.stem:
                    raise ReactorError(f'Local SNAPSHOT artifact no longer matches its digest: {target}')
                declared[key] = f"file:{target}"
                _deny_install_scripts(package, declared[key], manifest)
                rewritten = True
                resolved.add(unscoped(name))
                notes.append(f"{manifest.parent.name}/{key} -> {target.name}")
        if rewritten:
            manifest.write_text(json.dumps(package, indent=2) + "\n", encoding="utf-8")
    if build is not None:
        # What this copy's package, if it publishes one, waits on before it is advertised.
        with build.lock:
            build.producers[str(Path(build_root).resolve())] = resolved
    return notes


JAVA_DEFAULTS_CORE = 'src/main/java/org/metadatacenter/artifacts/model/core'


def java_defaults_sources(cedar_home):
    """The Java declarations read by the TypeScript defaults parity check."""
    root = Path(cedar_home) / 'cedar-artifact-library' / JAVA_DEFAULTS_CORE
    files = {path.relative_to(root).as_posix(): path.read_bytes()
             for path in sorted(root.rglob('*.java'))}
    if not files:
        raise ReactorError(f'Java defaults verification requires sources under {root}')
    digest = hashlib.sha256()
    for name, content in files.items():
        digest.update(name.encode() + b'\0' + hashlib.sha256(content).digest())
    return files, digest.hexdigest()


def verify_check_sources(checks, cedar_home):
    for item in checks:
        if item.get('kind') == 'java-defaults-source':
            if java_defaults_sources(cedar_home)[1] != item['sha256']:
                raise ReactorError('Java defaults sources changed during frontend verification')


def prepare_checks(repo, build_root, cedar_home, environment, commands):
    """Bind verification to the isolated inputs built by this reactor."""
    if repo.name == "cedar-model-typescript-library":
        # pretest enumerates the vendored corpus relative to cwd. Its readers must
        # use that same corpus, never an unrelated or absent host sibling checkout.
        environment["CEDAR_HOME"] = str(build_root)
        # The corpus is vendored; the defaults check also reads the Java implementation.
        # Snapshot those bytes beside the corpus instead of redirecting its readers to the host.
        files, digest = java_defaults_sources(cedar_home)
        target = Path(build_root) / 'cedar-artifact-library' / JAVA_DEFAULTS_CORE
        if target.exists():
            shutil.rmtree(target)
        for name, content in files.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        return [{'kind': 'java-defaults-source', 'repository': 'cedar-artifact-library',
                 'path': JAVA_DEFAULTS_CORE, 'sha256': digest}]
    if repo.name != 'cedar-embeddable-designer' or not any(cmd in commands for cmd in ('npm run test:ci', 'npm run test:ci:prebuilt')):
        return []
    available, pending = _state(cedar_home)
    inputs = []
    from org.metadatacenter.frontend_inventory import integration_inputs
    for item in integration_inputs(repo.name):
        variable, name = item['variable'], item['repository']
        if name in pending or name not in available:
            raise ReactorError(f'Designer integration checks require a completed {name} build')
        artifact = available[name]
        if hashlib.sha256(artifact.read_bytes()).hexdigest() != artifact.stem:
            raise ReactorError(f'Corrupt integration artifact: {artifact}')
        # Keep test bundles outside the source tree, so a sibling's bundle never
        # becomes one of the designer's build inputs.
        target = Path(build_root).parent / '.reactor-checks' / (name + '.js')
        target.parent.mkdir(exist_ok=True)
        with tarfile.open(artifact) as archive:
            bundle = archive.extractfile('package/' + name + '.js')
            if bundle is None:
                raise ReactorError(f'Missing integration bundle in {artifact}')
            target.write_bytes(bundle.read())
        environment[variable] = str(target)
        inputs.append({'variable': variable, 'package': name, 'sha256': artifact.stem,
                       'bundleSha256': hashlib.sha256(target.read_bytes()).hexdigest()})
    return inputs
