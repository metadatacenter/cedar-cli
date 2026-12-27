from org.metadatacenter.util.InvocationContext import invocation_environment
from contextlib import contextmanager
from contextvars import ContextVar
import datetime as dt
import http.client
import json
from pathlib import Path
import re
import urllib.error
import urllib.request

from org.metadatacenter.util.Util import Util
from org.metadatacenter.util.DockerImages import DockerImages


class TrainStateNotFound(ValueError):
    """The state server confirmed a missing record with HTTP 404."""


class BuildTrain:
    """Names and resolves immutable development trains."""

    STATE_BASE_URL = (
        "https://raw.githubusercontent.com/metadatacenter/cedar-development/"
        "build-trains"
    )
    STATE_BROWSE_URL = (
        "https://github.com/metadatacenter/cedar-development/tree/build-trains"
    )
    VERSION_RE = re.compile(r"^\d+\.\d+\.\d+-dev\.\d{8}\.\d{4}$")

    @classmethod
    def validate(cls, version):
        if not isinstance(version, str) or not cls.VERSION_RE.fullmatch(version):
            raise ValueError(
                f'invalid train {version!r}; expected 2.9.3-dev.YYYYMMDD.HHMM'
            )
        return version

    @staticmethod
    def development_base_version():
        cedar_home = Util.cedar_home or invocation_environment().get('CEDAR_HOME')
        if not cedar_home:
            raise ValueError('CEDAR_HOME is not set')
        pom = Path(cedar_home) / 'cedar-parent' / 'pom.xml'
        match = re.search(
            r'<artifactId>cedar-parent</artifactId>\s*<version>([^<]+)</version>',
            pom.read_text(encoding='utf-8'),
        )
        if not match or not match.group(1).endswith('-SNAPSHOT'):
            raise ValueError(f'cedar-parent does not declare a development snapshot in {pom}')
        return match.group(1).removesuffix('-SNAPSHOT')

    @classmethod
    def allocate(cls, now=None):
        now = now or dt.datetime.now(dt.timezone.utc)
        return f'{cls.development_base_version()}-dev.{now:%Y%m%d.%H%M}'

    @classmethod
    def _read(cls, relative_path, opener=None):
        opener = opener or urllib.request.urlopen
        url = cls.state_url(relative_path)
        try:
            with opener(url, timeout=15) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise TrainStateNotFound(f'build-train state does not exist: {relative_path}') from error
            raise ValueError(f'cannot read build-train state: HTTP {error.code}') from error
        except (http.client.HTTPException, OSError, ValueError) as error:
            raise ValueError(
                f'cannot read build-train state: {relative_path} ({type(error).__name__})'
            ) from error
        if not isinstance(payload, dict):
            raise ValueError(f'expected a build-train state object: {relative_path}')
        return payload

    @classmethod
    def state_url(cls, relative_path):
        return f'{cls.STATE_BASE_URL}/{relative_path}'

    @classmethod
    def browse_url(cls, relative_path):
        return (
            "https://github.com/metadatacenter/cedar-development/blob/"
            f"build-trains/{relative_path}"
        )

    @classmethod
    def current(cls, environment=None, opener=None):
        environment = invocation_environment() if environment is None else environment
        override = environment.get('CEDAR_TRAIN_VERSION')
        if override:
            return cls.validate(override)
        payload = cls._read('current.json', opener=opener)
        return cls.validate(payload.get('version'))

    @classmethod
    def completed(cls, version, opener=None):
        version = cls.validate(version)
        payload = cls._read(f'completed/{version}.json', opener=opener)
        if payload.get('version') != version:
            raise ValueError(f'completion record does not describe {version}')
        return version

    @classmethod
    def resolve(cls, requested=None, environment=None, opener=None):
        if requested:
            return cls.completed(requested, opener=opener)
        return cls.current(environment=environment, opener=opener)


class DockerTrain(BuildTrain):
    """Resolves only image trains whose complete registry inventory has been verified."""

    _verified_state = ContextVar('docker_verified_state', default=None)

    @classmethod
    @contextmanager
    def verified_state(cls, directory=None):
        """Read the controller's verified candidate before it publishes completion.

        Only the ephemeral train runner can opt in. This does not weaken image digest
        validation or let a workstation bypass the published completion contract.
        """
        if directory is None:
            yield
            return
        environment = invocation_environment()
        workspace = environment.get('GITHUB_WORKSPACE')
        if (environment.get('GITHUB_ACTIONS') != 'true'
                or environment.get('RUNNER_ENVIRONMENT') != 'github-hosted' or not workspace):
            raise ValueError('--verified-state is restricted to GitHub-hosted train acceptance')
        directory = Path(directory).resolve()
        if directory != Path(workspace).resolve() / 'build-trains' or not directory.is_dir():
            raise ValueError('--verified-state must be GITHUB_WORKSPACE/build-trains')
        token = cls._verified_state.set(directory)
        try:
            yield
        finally:
            cls._verified_state.reset(token)

    @classmethod
    def _read(cls, relative_path, opener=None):
        directory = cls._verified_state.get()
        if directory is None:
            return super()._read(relative_path, opener=opener)
        path = (directory / relative_path).resolve()
        if not path.is_relative_to(directory / 'docker'):
            raise ValueError('Candidate state must be a Docker verification record')
        try:
            payload = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise ValueError(f'Cannot read verified candidate: {relative_path}') from error
        if not isinstance(payload, dict):
            raise ValueError(f'Invalid verified candidate: {relative_path}')
        return payload

    @classmethod
    def current(cls, environment=None, opener=None):
        environment = invocation_environment() if environment is None else environment
        override = environment.get('CEDAR_DOCKER_TRAIN_VERSION')
        if override:
            return cls.validate(override)
        payload = cls._read('docker/current.json', opener=opener)
        return cls.validate(payload.get('version'))

    @classmethod
    def completion(cls, version, opener=None):
        version = cls.validate(version)
        payload = cls._read(f'docker/completed/{version}.json', opener=opener)
        cls.validate_completion(version, payload)
        return payload

    @staticmethod
    def validate_completion(version, payload):
        """Return the unique image names after checking their train tags and digests."""
        if not isinstance(payload, dict) or payload.get('version') != version:
            raise ValueError(f'Docker completion record does not describe {version}')
        if 'plan' in payload and payload['plan'] != f'docker/trains/{version}.json':
            raise ValueError(f'Docker completion record names the wrong plan for {version}')
        images = payload.get('images')
        if not isinstance(images, list) or not images:
            raise ValueError(f'Docker completion record for {version} has no images')
        names = set()
        references = set()
        for image in images:
            if not isinstance(image, dict):
                raise ValueError(f'Docker completion record for {version} has an invalid image')
            name = image.get('image')
            reference = image.get('reference')
            digest = image.get('digest')
            if not isinstance(name, str) or not name.startswith('cedar-'):
                raise ValueError(f'Docker completion record for {version} has an invalid image name')
            if not isinstance(reference, str) or not reference.endswith(f'/{name}:{version}'):
                raise ValueError(
                    f'Docker completion record for {version} has an invalid image reference'
                )
            DockerImages.validate_image_prefix(reference.rpartition('/')[0])
            if not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
                raise ValueError(
                    f'Docker completion record for {version} has an invalid image digest'
                )
            if name in names or reference in references:
                raise ValueError(f'Docker completion record for {version} has duplicate images')
            names.add(name)
            references.add(reference)
        return names

    @classmethod
    def completed(cls, version, opener=None):
        version = cls.validate(version)
        cls.completion(version, opener=opener)
        return version


class NpmTrain(BuildTrain):
    """Resolves only npm graphs whose registry tarballs and source commits were verified."""

    @classmethod
    def current(cls, environment=None, opener=None):
        environment = invocation_environment() if environment is None else environment
        override = environment.get('CEDAR_NPM_TRAIN_VERSION')
        if override:
            return cls.validate(override)
        payload = cls._read('npm/current.json', opener=opener)
        return cls.validate(payload.get('version'))

    @classmethod
    def completed(cls, version, opener=None):
        version = cls.validate(version)
        payload = cls._read(f'npm/completed/{version}.json', opener=opener)
        if payload.get('version') != version:
            raise ValueError(f'npm completion record does not describe {version}')
        return version
