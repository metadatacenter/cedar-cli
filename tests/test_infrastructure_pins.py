"""The gate must operate on train commits even on a host with different pins."""
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from org.metadatacenter import infrastructure_pins as pins
from org.metadatacenter.release_support.preflight import ReleasePreflight
from org.metadatacenter.release_support.toolchain_manifest import MANIFEST_PATH, ToolchainManifestError, parse


@pytest.fixture
def sources():
    data = json.loads(MANIFEST_PATH.read_text())
    data["servers"]["opensearch"] = version = "2.19.123"
    data["dockerImages"]["opensearchDigest"] = digest = "sha256:" + "d" * 64
    lock = parse(data)
    docker = "export IMAGE_VERSION=1-SNAPSHOT\nexport CEDAR_MAVEN_VERSION=1-SNAPSHOT\n"
    deploy = {}
    files = {pins.LOCK: json.dumps(data)}
    for key, server in pins.DOCKER_PIN_NAMES.items():
        docker += f"export {key}={lock.image_version(server)}\n"
        service = pins.SERVICES.get(server, server)
        name = "cedar-infra-" + service
        deploy[service] = {"image": "${CEDAR_IMAGE_PREFIX}/" + name + ":${CEDAR_DOCKER_VERSION}"}
        text = f"ARG {key}\n"
        if server in pins.BASE_IMAGES:
            digest_var = pins.BASE_IMAGE_DIGESTS[server]
            docker += f"export {digest_var}={digest if server == 'opensearch' else 'sha256:' + 'a' * 64}\n"
            text += f"ARG {digest_var}\nFROM " + pins.BASE_IMAGES[server]
        elif server == "mongodb":
            text += "ENV MONGO_VERSION=${MONGO_VERSION}\napt install ${MONGO_PACKAGE}-server=$MONGO_VERSION"
        else:
            text += """ENV KEYCLOAK_VERSION=${KEYCLOAK_VERSION}
ARG KEYCLOAK_SHA256
ARG KEYCLOAK_DIST=https://github.com/keycloak/keycloak/releases/download/$KEYCLOAK_VERSION/keycloak-$KEYCLOAK_VERSION.tar.gz
echo "${KEYCLOAK_SHA256}  archive" | sha256sum -c -"""
        files[f"cedar-docker-build/{name}/Dockerfile"] = text
    docker += f"export {pins.BASE_IMAGE_DIGESTS['dashboards']}=sha256:{'b' * 64}\n"
    files[lock.docker_pins] = docker + "export KEYCLOAK_SHA256=" + lock.keycloak_sha256
    files[pins.DEPLOY] = yaml.safe_dump({"services": deploy})
    files["cedar-docker-build/cedar-admin-kibana/Dockerfile"] = (
        f"ARG OPENSEARCH_VERSION\nARG {pins.BASE_IMAGE_DIGESTS['dashboards']}\nFROM " + pins.BASE_IMAGES["dashboards"])
    files["cedar-development/bin/templates/cedar-profile-native.sh"] = (
        "export CEDAR_NEO4J_HOME=${CEDAR_HOME}/neo4j/\nexport CEDAR_KEYCLOAK_HOME=${CEDAR_HOME}/keycloak/")
    for action in ("start", "stop"):
        base = "cedar-development/bin/util/services-osx/" + action
        files[base + "opensearch.sh"] = ('OS_FORMULA=opensearch\nOS_FORMULA=cedar-opensearch\n'
                                        'brew services ' + action + ' "$OS_FORMULA"')
        files[base + "mongo.sh"] = 'MONGO_FORMULA=mongodb-community@8.0\nbrew services ' + action + ' "${MONGO_FORMULA}"'
        files[base + "mysql.sh"] = 'MYSQL_FORMULA=mysql@8.4\nbrew services ' + action + ' "${MYSQL_FORMULA}"'
        files[base + "redis.sh"] = ('REDIS_FORMULA=redis\nREDIS_FORMULA=cedar-redis\n'
                                    'brew services ' + action + ' "$REDIS_FORMULA"')

    formula = "cedar-development/ops/runtime/cedar-opensearch.rb"
    files[formula] = (f'version "{version}"\n'
                      f'url "https://example.org/{version}/opensearch-min-{version}-linux-arm64.tar.gz"')
    files[pins.REDIS_FORMULA] = f'url "https://example.org/redis-{lock.servers["redis"]}.tar.gz"'
    image = f"opensearchproject/opensearch:{version}@{digest}"
    for path in pins.OPENSEARCH_CONSUMERS:
        if path == pins.LARGE:
            files[path] = yaml.safe_dump({"services": {
                "mongo": {"image": f"mongo:{lock.servers['mongodb']}"},
                "neo4j": {"image": f"neo4j:{lock.servers['neo4j']}-community"},
                "opensearch": {"image": image}}})
        elif path.endswith(".json"):
            files[path] = json.dumps({"profiles": {"opensearch": {"substitute": {
                "Start OpenSearch": {"run": "docker run " + image}}}}})
        else:
            files[path] = yaml.safe_dump({"jobs": {"test": {"steps": [
                {"name": "Start OpenSearch", "run": "docker run " + image}]}}})

    files[pins.MONGO_HELPER] = "return Mongod.instance().start(Version.Main.V8_0);"
    props = {
        "keycloak.version": "26.8.4", "org.neo4j.test.neo4j-harness.version": "5.26.35",
        "com.github.codemonstur.embedded-redis.version": "1.4.4",
        "de.flapdoodle.embed.mongo.version": "5.0.0", "ch.vorburger.mariadb4j.version": "3.3.1",
        "ch.vorburger.mariadb4j.db.version": "11.4.5",
    }
    properties = "".join(f"<{key}>{value}</{key}>" for key, value in props.items())
    deps = "".join(f"<dependency><artifactId>{artifact}</artifactId><version>${{{key}}}</version></dependency>"
                   for key, artifacts in pins.MANAGED.items() for artifact in artifacts)
    files[pins.PARENT] = f"<project><properties>{properties}</properties><dependencies>{deps}</dependencies></project>"
    return files


def preflight(tmp_path, sources):
    repos = sorted({path.split("/")[0] for path in sources})
    revisions = {repo: f"{i:040x}" for i, repo in enumerate(repos, 1)}

    def git(args, **kwargs):
        assert args[:2] == ["git", "-C"] and args[3] in ("show", "grep")
        repo = Path(args[2]).name
        if args[3] == "grep":
            assert args[args.index("--") - 1] == revisions[repo]
            paths = [revisions[repo] + ":" + path.split("/", 1)[1] for path in sources
                     if path.startswith(repo + "/") and path.endswith(("pom.xml", ".java", ".yml", ".sh"))]
            return subprocess.CompletedProcess(args, 0, "\n".join(paths), "")
        sha, relative = args[4].split(":", 1)
        assert sha == revisions[repo]
        content = sources.get(f"{repo}/{relative}")
        return subprocess.CompletedProcess(args, int(content is None), content or "", "")

    return ReleasePreflight(
        {"sourceRepositories": revisions, "releaseRepositories": ["cedar-docker-build"],
         "sourceVersion": "1-SNAPSHOT", "frontendSurfaces": []},
        environment={"CEDAR_HOME": str(tmp_path)}, command_runner=git,
    )


def test_captured_contract_and_missing_inputs(tmp_path, sources):
    gate = preflight(tmp_path, sources)
    assert gate.check_source_contract() == []
    for path in sources:
        original = sources[path]
        sources[path] = None
        assert any(f.fatal and path in f.message for f in gate.check_source_contract()), path
        sources[path] = original


@pytest.mark.parametrize("variable", pins.DOCKER_PIN_NAMES)
def test_every_docker_pin_is_exact_and_unique(tmp_path, sources, variable):
    path = parse(json.loads(sources[pins.LOCK])).docker_pins
    content = sources[path]
    export = next(line for line in content.splitlines() if line.startswith(f"export {variable}="))
    for replacement in ("", export + ".1", export + "\n" + export, f"export {variable}=latest"):
        sources[path] = content.replace(export, replacement)
        assert any(f.fatal and variable in f.message for f in preflight(tmp_path, sources).check_source_contract())


@pytest.mark.parametrize("path,before,after", [
    *((path, "2.19.123", "2.19.122") for path in pins.OPENSEARCH_CONSUMERS),
    (pins.LARGE, "sha256:", "sha512:"),
    (pins.LARGE, "8.0.40", "5.0.31"), (pins.LARGE, "5.26.35", "5.26.0"),
    ("cedar-development/ops/runtime/cedar-opensearch.rb", "min-2.19.123", "min-2.19.0"),
    ("cedar-development/bin/util/services-osx/stopmysql.sh", "mysql@8.4", "mysql@9.0"),
    ("cedar-development/bin/util/services-osx/startmongo.sh", "@8.0", "@7.0"),
    ("cedar-development/bin/util/services-osx/startredis.sh", "=redis", "=redis@6"),
    ("cedar-development/ops/runtime/cedar-redis.rb", "redis-7", "redis-6"),
    (pins.PARENT, "1.4.4", "1.4.5"), (pins.PARENT, "5.0.0", "5.0.1"),
    (pins.PARENT, "26.8.4", "22.0.4"), (pins.PARENT, "5.26.35", "5.26.0"),
    (pins.PARENT, "11.4.5", "11.4.6"), (pins.PARENT, "3.3.1", "3.4.0"),
    (pins.PARENT, "${keycloak.version}", "22.0.4"),
    (pins.MONGO_HELPER, "V8_0", "V5_0"),
    (pins.DEPLOY, "cedar-infra-redis-persistent", "redis"),
    ("cedar-docker-build/cedar-infra-mysql/Dockerfile", "${MYSQL_VERSION}", "8.4.12"),
    ("cedar-docker-build/cedar-infra-keycloak/Dockerfile", "sha256sum", "echo"),
    ("cedar-docker-build/cedar-infra-mongo/Dockerfile", "=$MONGO_VERSION", "=5.0.31"),
])
def test_one_consumer_cannot_borrow_an_exception(tmp_path, sources, path, before, after):
    assert before in sources[path]
    sources[path] = sources[path].replace(before, after)
    assert any(f.fatal and path in f.message for f in preflight(tmp_path, sources).check_source_contract())


@pytest.mark.parametrize("change", [
    lambda d: d["dockerImages"]["differences"]["keycloak"].update(reason="  "),
    lambda d: d["dockerImages"]["differences"]["keycloak"].update(version="22"),
    lambda d: d["testDifferences"]["embedded.redis"].pop("reason"),
    lambda d: d["testDifferences"].update({"large-store.mongodb": {"native": "5.0.31", "version": "5.0.31", "reason": "Test"}}),
    lambda d: d["testDifferences"].update({"*": {}}),
    lambda d: d["testDifferences"].pop("embedded.mysql"),
    lambda d: d["dockerImages"].update(mysqlVersion="8.0.34"),
    lambda d: d["servers"].update(opensearch="2.19"),
])
def test_exceptions_are_scoped_reviewed_and_exact(change):
    data = json.loads(MANIFEST_PATH.read_text())
    data["dockerImages"]["differences"]["keycloak"] = {
        "native": data["servers"]["keycloak"], "version": "22.0.4", "reason": "Test fixture",
    }
    change(data)
    with pytest.raises(ToolchainManifestError):
        parse(data)


def test_new_consumers_are_checked_in_local_git(tmp_path, sources):
    sources["cedar-development/ops/build/build-train.json"] = json.dumps(
        {"repositories": sorted({path.split("/")[0] for path in sources})})
    for path, text in sources.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    for repo in tmp_path.iterdir():
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
    assert pins.working_tree(tmp_path) == []
    extras = {
        "cedar-parent/child/pom.xml": "<project><dependencies><dependency><artifactId>embedded-redis</artifactId>"
                                      "<version>0.0.1</version></dependency></dependencies></project>",
        "cedar-parent/Other.java": "Mongod.instance().start(Version.Main.V5_0);",
        "cedar-parent/.github/workflows/other.yml": "image: mysql:8.0.34",
    }
    for path, text in extras.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    errors = pins.working_tree(tmp_path)
    for path in extras:
        assert any(path in error for error in errors), errors


def test_cannot_hide_an_extra_pin_or_duplicate_service_in_a_known_workflow(tmp_path, sources):
    path = pins.OPENSEARCH_CONSUMERS[0]
    sources[path] += "\nextra: mysql:5.7\n"
    sources[pins.LARGE] += "\nservices: {}\n"
    findings = preflight(tmp_path, sources).check_source_contract()
    assert any(f.fatal and path in f.message for f in findings)
    assert any(f.fatal and "duplicate key services" in f.message for f in findings)


def test_a_large_store_can_converge_by_removing_its_exception(tmp_path, sources):
    data = json.loads(sources[pins.LOCK])
    data["testDifferences"]["large-store.mongodb"] = {
        "native": data["servers"]["mongodb"], "version": "5.0.31", "reason": "Temporary benchmark exception",
    }
    sources[pins.LOCK] = json.dumps(data)
    sources[pins.LARGE] = sources[pins.LARGE].replace(data["servers"]["mongodb"], "5.0.31")
    assert preflight(tmp_path, sources).check_source_contract() == []

    previous = data["testDifferences"].pop("large-store.mongodb")
    sources[pins.LOCK] = json.dumps(data)
    gate = preflight(tmp_path, sources)
    assert any(f.fatal and pins.LARGE in f.message for f in gate.check_source_contract())
    sources[pins.LARGE] = sources[pins.LARGE].replace(previous["version"], data["servers"]["mongodb"])
    assert gate.check_source_contract() == []


def test_unavailable_inventory_and_unpinned_revisions_block_release(tmp_path, sources):
    gate = preflight(tmp_path, sources)
    git = gate.command_runner

    def unavailable(args, **kwargs):
        if args[3] == "grep":
            return subprocess.CompletedProcess(args, 128, "", "unavailable")
        return git(args, **kwargs)

    gate.command_runner = unavailable
    assert any(f.fatal and "cannot inventory" in f.message for f in gate.check_source_contract())
    gate.manifest["sourceRepositories"]["cedar-parent"] = "HEAD"
    assert any(f.fatal and "invalid train source revision" in f.message for f in gate.check_source_contract())
