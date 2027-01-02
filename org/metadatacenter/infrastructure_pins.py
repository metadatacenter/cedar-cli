"""Offline infrastructure contract shared by local checkouts and immutable train sources."""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
from xml.etree import ElementTree as ET

import yaml

from org.metadatacenter.release_support import toolchain_manifest
from org.metadatacenter.release_support.toolchain_check import DOCKER_PIN_NAMES, OPENSEARCH_CONSUMERS, opensearch_source_pins
from org.metadatacenter.util.InvocationContext import invocation_environment

LOCK = "cedar-cli/org/metadatacenter/release_support/toolchain.json"
PARENT = "cedar-parent/pom.xml"
DEPLOY = "cedar-docker-deploy/cedar-infrastructure/docker-compose.yml"
LARGE = "cedar-development/ops/e2e/rest-perf/large-store/compose.yml"
REDIS_FORMULA = "cedar-development/ops/runtime/cedar-redis.rb"
MONGO_HELPER = ("cedar-microservice-libraries/cedar-test-support-library/src/main/java/"
                "org/metadatacenter/util/test/EmbeddedCedarMongo.java")
SERVICES = {"mongodb": "mongo", "redis": "redis-persistent"}
BASE_IMAGE_DIGESTS = {
    "mysql": "MYSQL_DIGEST", "redis": "REDIS_DIGEST", "neo4j": "NEO4J_DIGEST",
    "opensearch": "OPENSEARCH_DIGEST", "dashboards": "OPENSEARCH_DASHBOARDS_DIGEST",
}
BASE_IMAGES = {
    "mysql": "mysql:${MYSQL_VERSION}@${MYSQL_DIGEST}",
    "redis": "redis:${REDIS_VERSION}@${REDIS_DIGEST}",
    "neo4j": "neo4j:${NEO4J_VERSION}-community@${NEO4J_DIGEST}",
    "opensearch": "opensearchproject/opensearch:${OPENSEARCH_VERSION}@${OPENSEARCH_DIGEST}",
    "dashboards": "opensearchproject/opensearch-dashboards:${OPENSEARCH_VERSION}@${OPENSEARCH_DASHBOARDS_DIGEST}",
}
DIGEST_EXPORT = re.compile(r"^export [A-Z0-9_]+_DIGEST=sha256:[0-9a-f]{64}$")
MANAGED = {
    "keycloak.version": ("keycloak-server-spi", "keycloak-server-spi-private", "keycloak-services", "keycloak-parent"),
    "org.neo4j.test.neo4j-harness.version": ("neo4j-harness", "neo4j-configuration", "neo4j-graphdb-api"),
    "com.github.codemonstur.embedded-redis.version": ("embedded-redis",),
    "de.flapdoodle.embed.mongo.version": ("de.flapdoodle.embed.mongo",),
    "ch.vorburger.mariadb4j.version": ("mariaDB4j", "mariaDB4j-core"),
    "ch.vorburger.mariadb4j.db.version": ("mariaDB4j-db-linux64", "mariaDB4j-db-macos-arm64", "mariaDB4j-db-winx64"),
}

# Search the train as well as requiring each known consumer. A new independent pin
# needs a reviewed rule, even if it happens to agree with today's version.
IMAGE = r"(^|[^a-zA-Z0-9_.-])(mongo|mysql|redis|neo4j|keycloak|opensearchproject/opensearch(-dashboards)?):[a-zA-Z0-9$]"
FORMULA = r"(mongodb-community|mysql|redis|neo4j|keycloak|opensearch)@[0-9]"
ASSIGN = r"(MONGO|MYSQL|REDIS|NEO4J|KEYCLOAK|OPENSEARCH)_VERSION="
CANDIDATE = "|".join([IMAGE, FORMULA, ASSIGN, r"Mongod|Version[.](Main[.])?V[0-9]+_", *MANAGED,
                      *(name for names in MANAGED.values() for name in names)])
PATTERNS = ["*.java", "*pom.xml", "*.yml", "*.yaml", "*.sh", "*.rb", "*Dockerfile*"]


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key}")
        result[key] = value
    return result


class SourceLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return unique(self.construct_pairs(node, deep=deep))


def field(data, *keys):
    for key in keys:
        data = data.get(key) if isinstance(data, dict) else None
    return data


class Audit:
    def __init__(self, read):
        self.read = read
        self.errors = []
        self.files = {}

    def source(self, path):
        if path not in self.files:
            self.files[path] = self.read(path) or ""
            if not self.files[path].strip():
                self.errors.append(f"{path} missing or empty")
        return self.files[path]

    def check(self, path, key, actual, expected):
        if actual != expected:
            self.errors.append(f"{path} requires {key} {expected!r}, found {actual!r}")

    def document(self, path):
        try:
            text = self.source(path)
            if path.endswith(".json"):
                obj = json.loads(text, object_pairs_hook=unique)
            else:
                obj = yaml.load(text, Loader=SourceLoader)
            if not isinstance(obj, dict):
                raise ValueError("expected a mapping")
            return obj
        except (ValueError, TypeError, yaml.YAMLError) as exc:
            self.errors.append(f"{path} invalid document: {exc}")
            return {}

    def docker(self, lock):
        pins = lock.docker_pins
        exports = {key: lock.image_version(server) for key, server in DOCKER_PIN_NAMES.items()}
        exports["KEYCLOAK_SHA256"] = lock.keycloak_sha256
        exports["OPENSEARCH_DIGEST"] = lock.opensearch_digest
        for key, expected in exports.items():
            values = re.findall(rf"(?m)^[ \t]*((?:export\s+)?{key}=.*)$", self.source(pins))
            self.check(pins, key, values, [f"export {key}={expected}"])
        for digest_key in BASE_IMAGE_DIGESTS.values():
            if digest_key in exports:
                continue
            values = re.findall(rf"(?m)^[ \t]*((?:export\s+)?{digest_key}=.*)$", self.source(pins))
            if len(values) != 1 or not DIGEST_EXPORT.fullmatch(values[0]):
                self.errors.append(
                    f"{pins} requires {digest_key} 'export {digest_key}=sha256:<64 hex chars>', found {values!r}")

        deploy = self.document(DEPLOY)
        for key, server in [*DOCKER_PIN_NAMES.items(), ("OPENSEARCH_VERSION", "dashboards")]:
            service = SERVICES.get(server, server)
            directory = "cedar-admin-kibana" if server == "dashboards" else f"cedar-infra-{service}"
            if server != "dashboards":
                self.check(DEPLOY, service, field(deploy, "services", service, "image"),
                      "${CEDAR_IMAGE_PREFIX}/" + directory + ":${CEDAR_DOCKER_VERSION}")
            path = f"cedar-docker-build/{directory}/Dockerfile"
            lines = [line.strip() for line in self.source(path).splitlines() if not line.lstrip().startswith("#")]
            if server == "keycloak":
                args = [key, "KEYCLOAK_SHA256"]
            elif server in BASE_IMAGE_DIGESTS:
                args = [key, BASE_IMAGE_DIGESTS[server]]
            else:
                args = [key]
            for arg in args:
                self.check(path, arg, [s for s in lines if re.match(rf"ARG\s+{arg}\b", s)], ["ARG " + arg])
            if server in BASE_IMAGES:
                self.check(path, "FROM", [s for s in lines if s.startswith("FROM ")], ["FROM " + BASE_IMAGES[server]])
            else:
                self.check(path, "ENV", [s for s in lines if s.startswith("ENV " + key)], [f"ENV {key}=${{{key}}}"])
                if server == "mongodb":
                    self.check(path, "server package", re.findall(r"\$\{MONGO_PACKAGE\}-server=(\S+)", self.source(path)),
                          ["$MONGO_VERSION"])
                else:
                    self.check(path, "archive", [s for s in lines if s.startswith("ARG KEYCLOAK_DIST")],
                          ["ARG KEYCLOAK_DIST=https://github.com/keycloak/keycloak/releases/download/"
                           "$KEYCLOAK_VERSION/keycloak-$KEYCLOAK_VERSION.tar.gz"])
                    if not any('${KEYCLOAK_SHA256}' in s and 'sha256sum -c' in s for s in lines):
                        self.errors.append(f"{path} must verify KEYCLOAK_SHA256")

    def native(self, lock):
        for action in ("start", "stop"):
            for server, variable in (("opensearch", "OS_FORMULA"), ("redis", "REDIS_FORMULA")):
                script = f"cedar-development/bin/util/services-osx/{action}{server}.sh"
                self.check(script, variable, re.findall(rf"(?m)^[ \t]*{variable}=(\S+)", self.source(script)),
                      [server, "cedar-" + server])
                self.check(script, "brew formula", re.findall(rf"(?m)^brew services {action} (\S+)", self.source(script)),
                      ['"$' + variable + '"'])
            for server, formula in (("mongodb", "mongodb-community"), ("mysql", "mysql")):
                service = "mongo" if server == "mongodb" else server
                path = f"cedar-development/bin/util/services-osx/{action}{service}.sh"
                variable = service.upper() + "_FORMULA"
                series = ".".join(lock.servers[server].split(".")[:2])
                self.check(path, variable, re.findall(rf"(?m)^[ \t]*{variable}=(\S+)", self.source(path)),
                           [formula + "@" + series])
                arg = '"${' + variable + '}"'
                self.check(path, "brew formula", re.findall(rf"(?m)^[^#\n]*?brew services {action} (\S+)", self.source(path)), [arg])
        self.check(REDIS_FORMULA, "archive", re.findall(r'(?m)^[ \t]*url "[^"]*/([^/"]+)"', self.source(REDIS_FORMULA)),
              [f"redis-{lock.servers['redis']}.tar.gz"])
        profile = "cedar-development/bin/templates/cedar-profile-native.sh"
        for server in ("keycloak", "neo4j"):
            key = f"CEDAR_{server.upper()}_HOME"
            self.check(profile, key, re.findall(rf"(?m)^[ \t]*(?:export )?{key}=(\S+)", self.source(profile)),
                       ["${CEDAR_HOME}/" + server + "/"])

    def ci(self, lock):
        tests = lock.test_differences
        large = self.document(LARGE)
        for server, image in (("mongodb", "mongo"), ("neo4j", "neo4j")):
            version = tests.get("large-store." + server, {}).get("version", lock.servers[server])
            self.check(LARGE, image, field(large, "services", image, "image"),
                  f"{image}:{version}" + ("-community" if server == "neo4j" else ""))
        for path in OPENSEARCH_CONSUMERS:
            images = [match.group(2) for line in self.source(path).splitlines() if not line.lstrip().startswith("#")
                      for match in re.finditer(IMAGE, line)]
            allowed = ["opensearchproject/opensearch"]
            if path == LARGE:
                allowed += ["mongo", "neo4j"]
            self.check(path, "image references", sorted(images), sorted(allowed))

        # Read the executable CI step, so an old reference in a note cannot satisfy the gate.
        def opensearch_input(path):
            if path == LARGE:
                value = field(large, "services", "opensearch", "image")
            elif path.endswith(".json"):
                value = field(self.document(path), "profiles", "opensearch", "substitute", "Start OpenSearch", "run")
            elif path.endswith(".yml"):
                steps = field(self.document(path), "jobs", "test", "steps")
                if not isinstance(steps, list):
                    return ""
                runs = [step.get("run") for step in steps if field(step, "name") == "Start OpenSearch"]
                value = runs[0] if len(runs) == 1 else None
            else:
                return self.source(path)
            return value if isinstance(value, str) else ""

        for row in opensearch_source_pins(opensearch_input, lock):
            if not row.ok:
                expected = row.declared if row.name.endswith("formula") else row.declared + "@" + lock.opensearch_digest
                self.errors.append(f"{row.where} requires OpenSearch {expected}, found {row.found or 'no pin'}")

    def scan(self, lock, repositories, root, capture):
        tests = lock.test_differences
        versions = {
            "keycloak.version": lock.servers["keycloak"],
            "org.neo4j.test.neo4j-harness.version": lock.servers["neo4j"],
            "com.github.codemonstur.embedded-redis.version": tests["embedded.redis"]["packageVersion"],
            "de.flapdoodle.embed.mongo.version": tests["embedded.mongodb"]["packageVersion"],
            "ch.vorburger.mariadb4j.version": tests["embedded.mysql"]["packageVersion"],
            "ch.vorburger.mariadb4j.db.version": tests["embedded.mysql"]["version"],
        }

        def pom(path):
            try:
                project = ET.fromstring(self.source(path))
            except ET.ParseError as exc:
                self.errors.append(f"{path} invalid XML: {exc}")
                return
            for element in project.iter():
                element.tag = element.tag.split("}")[-1]
            for prop, expected in versions.items():
                values = [e.text for e in project.findall(f".//properties/{prop}")]
                self.check(path, prop, values, [expected] if path == PARENT else [])
                for artifact in MANAGED[prop]:
                    deps = project.findall(f".//dependency[artifactId='{artifact}']")
                    refs = [v.text for dep in deps for v in dep.findall("version")]
                    self.check(path, artifact, refs, ["${" + prop + "}"] if path == PARENT else [])

        pom(PARENT)
        selector = "Version.Main.V" + tests["embedded.mongodb"]["selector"].replace(".", "_")

        def mongo(path):
            code = re.sub(r"/\*.*?\*/|//[^\n]*", "", self.source(path), flags=re.S)
            starts = re.findall(r"Mongod\s*\.\s*instance\(\)\s*\.\s*start\(([^)]*)\)", code)
            if not starts or len(starts) != len(re.findall(r"Mongod\s*\.\s*instance\s*\(", code)) or any(
                    s.strip() != selector for s in starts):
                self.errors.append(f"{path} requires Mongod.instance().start({selector}), found {starts}")

        mongo(MONGO_HELPER)
        for repo, revision in sorted(repositories.items()):
            args = ["git", "-C", str(root(repo)), "grep", "--no-color", "-IlE", "-e", CANDIDATE]
            args += ["--untracked"] if revision is None else [revision]
            code, output, stderr = capture([*args, "--", *PATTERNS])
            if code not in (0, 1):
                self.errors.append(f"{repo} cannot inventory infrastructure pins: {stderr}")
                continue
            for relative in output.splitlines():
                path = repo + "/" + relative.removeprefix(f"{revision}:")
                if path in self.files:
                    continue
                if path.endswith("pom.xml"):
                    pom(path)
                elif path.endswith(".java"):
                    code = self.source(path)
                    if re.search(r"Mongod\s*\.\s*instance\s*\(", code) or (
                            "de.flapdoodle.embed.mongo.distribution.Version" in code):
                        mongo(path)
                else:
                    for line in self.source(path).splitlines():
                        if not line.lstrip().startswith("#") and re.search("|".join((IMAGE, FORMULA, ASSIGN)), line):
                            self.errors.append(f"{path} has an unreviewed infrastructure pin")
                            break


def findings(read, repositories, root, capture):
    """The file reader and Git inventory must use the same revisions."""
    audit = Audit(read)
    try:
        lock = toolchain_manifest.parse(audit.document(LOCK))
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        return audit.errors + [f"invalid {LOCK}: {exc}"]
    audit.docker(lock)
    audit.native(lock)
    audit.ci(lock)
    audit.scan(lock, repositories, root, capture)
    return audit.errors


def working_tree(home: Path):
    def read(path):
        try:
            return (home / path).read_text()
        except OSError:
            return None

    def capture(args):
        result = subprocess.run(args, capture_output=True, text=True, check=False, env=invocation_environment())
        return result.returncode, result.stdout, result.stderr

    train = "cedar-development/ops/build/build-train.json"
    try:
        repos = json.loads(read(train) or "{}")["repositories"]
        if not isinstance(repos, list) or not repos or not all(
                isinstance(repo, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", repo) for repo in repos):
            raise ValueError("expected repository names")
    except (ValueError, KeyError, TypeError) as exc:
        return [f"cannot read {train}: {exc}"]
    return findings(read, dict.fromkeys(repos), lambda name: home / name, capture)
