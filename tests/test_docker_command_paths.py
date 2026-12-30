import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from org.metadatacenter.util.Util import Util
from org.metadatacenter.util.DockerImages import DockerImages
from org.metadatacenter.worker.CertificateWorker import CertificateError, CertificateWorker
from org.metadatacenter.worker.DockerWorker import DockerWorker
from org.metadatacenter.worker.Worker import CommandOutput


class DockerCommandPathsTest(unittest.TestCase):

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    @patch.object(DockerImages, 'server_versions', return_value={
        'CEDAR_MAVEN_VERSION': '2.9.3-SNAPSHOT',
        'NGINX_VERSION': '1.2.3',
    })
    @patch.object(DockerImages, 'build_home', return_value='/tmp/CEDAR/cedar-docker-build')
    @patch.object(DockerImages, 'source_revision', return_value='a' * 40)
    @patch.object(DockerImages, 'base_image_prefix', return_value='example/internal')
    @patch.object(DockerImages, 'reference', return_value=(
        'example/cedar/cedar-infra-nginx:2.9.3-dev.20260824.1847'
    ))
    @patch.object(DockerImages, 'manifest', return_value=(
        ['cedar-infra-nginx'], '2.9.3-dev.20260824.1847', 'example/cedar',
    ))
    def test_train_build_tags_image_and_downloads_same_maven_version(
            self, _manifest, _reference, _base_prefix, _revision, _home, _versions, execute):
        execute.return_value = CommandOutput(['All requested images built.'], 0)

        self.assertEqual(0, DockerWorker.build_images(
            ['cedar-infra-nginx'],
            train='2.9.3-dev.20260824.1847',
        ))

        command = execute.call_args.args[0][0]
        self.assertIn('CEDAR_DOCKER_VERSION="2.9.3-dev.20260824.1847"', command)
        self.assertIn('CEDAR_MAVEN_VERSION="2.9.3-dev.20260824.1847"', command)
        self.assertIn('CEDAR_IMAGE_PREFIX="example/internal"', command)
        self.assertIn('org.metadatacenter.cedar.train="2.9.3-dev.20260824.1847"', command)
        self.assertIn('org.opencontainers.image.revision="' + 'a' * 40 + '"', command)
        self.assertIn('-t "example/cedar/cedar-infra-nginx:2.9.3-dev.20260824.1847"', command)

    def test_backend_build_records_independent_inputs_and_refuses_frontend_mix(self):
        from org.metadatacenter.docker_support import images
        environment = {'CEDAR_BACKEND_MANIFEST_SHA256': 'b' * 64,
                       'CEDAR_TRAIN_MANIFEST_SHA256': 'a' * 64}
        with patch.object(images, 'invocation_environment', return_value=environment), \
             patch.object(DockerImages, 'manifest', return_value=([], '2.9.3-dev.20260824.1847', 'example')), \
             patch.object(DockerImages, 'base_image_prefix', return_value='example/internal'), \
             patch.object(DockerImages, 'build_home', return_value='/tmp/build'), \
             patch.object(DockerImages, 'server_versions', return_value={}), \
             patch.object(DockerImages, 'source_revision', return_value='c' * 40), \
             patch.object(DockerImages, 'reference', return_value='example/backend:test'), \
             patch.object(images.Worker, 'execute_generic_shell_commands', return_value=CommandOutput(['All requested images built.'], 0)) as execute:
            self.assertEqual(0, images.build_images(['cedar-server-repo'], train='2.9.3-dev.20260824.1847'))
            command = execute.call_args.args[0][0]
            self.assertIn('backend-manifest-sha256="' + 'b' * 64 + '"', command)
            self.assertNotIn('frontend-manifest-sha256', command)
            execute.reset_mock()
            self.assertEqual(1, images.build_images(['cedar-frontend-workspace']))
            execute.assert_not_called()
            environment['CEDAR_FRONTEND_MANIFEST_SHA256'] = 'd' * 64
            self.assertEqual(1, images.build_images(['cedar-server-repo']))
            execute.assert_not_called()
            environment.pop('CEDAR_FRONTEND_MANIFEST_SHA256')
            environment['CEDAR_BACKEND_MANIFEST_SHA256'] = 'invalid'
            self.assertEqual(1, images.build_images(['cedar-server-repo']))
            execute.assert_not_called()

    def _build_with(self, outputs, images_to_build):
        from org.metadatacenter.docker_support import images
        with patch.object(images, 'invocation_environment', return_value={}), \
             patch.object(DockerImages, 'manifest', return_value=([], '2.9.3-dev.20260824.1847', 'example')), \
             patch.object(DockerImages, 'base_image_prefix', return_value='example/internal'), \
             patch.object(DockerImages, 'build_home', return_value='/tmp/build'), \
             patch.object(DockerImages, 'server_versions', return_value={}), \
             patch.object(DockerImages, 'source_revision', return_value=None), \
             patch.object(DockerImages, 'reference', side_effect=lambda image, *rest: f'example/{image}:test'), \
             patch.object(images, '_sleep') as sleep, \
             patch.object(images.Worker, 'execute_generic_shell_commands', side_effect=outputs) as execute:
            code = images.build_images(images_to_build, train='2.9.3-dev.20260824.1847')
        return code, [call.args[0][0] for call in execute.call_args_list], [call.args[0] for call in sleep.call_args_list]

    def test_an_image_that_failed_on_a_download_outside_cedar_is_built_again(self):
        checksum = CommandOutput(['==> cedar-server-repo', 'done', '==> cedar-server-messaging',
                                  '#16 63.54 org.eclipse.aether.transfer.ChecksumFailureException: Checksum',
                                  'Build failed: cedar-server-messaging'], 1)
        code, scripts, pauses = self._build_with(
            [checksum, CommandOutput(['==> cedar-server-messaging', 'All requested images built.'], 0)],
            ['cedar-server-repo', 'cedar-server-messaging'])
        self.assertEqual((0, [60]), (code, pauses))
        self.assertIn('==> cedar-server-repo', scripts[0])
        self.assertNotIn('==> cedar-server-repo', scripts[1])
        self.assertIn('==> cedar-server-messaging', scripts[1])

    def test_a_download_failure_is_retried_twice_and_a_build_failure_never(self):
        failing = CommandOutput(['==> cedar-server-repo', 'status code: 429, reason phrase: Too Many Requests',
                                 'Build failed: cedar-server-repo'], 1)
        code, scripts, pauses = self._build_with([failing] * 3, ['cedar-server-repo'])
        self.assertEqual((1, 3, [60, 180]), (code, len(scripts), pauses))
        broken = CommandOutput(['==> cedar-server-repo', '[ERROR] COMPILATION ERROR', 'Build failed'], 1)
        code, scripts, pauses = self._build_with([broken], ['cedar-server-repo'])
        self.assertEqual((1, 1, []), (code, len(scripts), pauses))

    def test_server_versions_allow_the_train_manifest_to_override_frontend_pins(self):
        with patch.object(DockerImages, '_manifest_path', return_value='/tmp/cedar-images-base.sh'):
            with patch('builtins.open', unittest.mock.mock_open(
                    read_data='export CEDAR_WORKSPACE_NPM_VERSION=old\nexport NGINX_VERSION=1.2.3\n')):
                versions = DockerImages.server_versions({
                    'CEDAR_WORKSPACE_NPM_VERSION': 'immutable-train-version',
                })
        self.assertEqual('immutable-train-version', versions['CEDAR_WORKSPACE_NPM_VERSION'])
        self.assertEqual('1.2.3', versions['NGINX_VERSION'])

    def test_the_frontend_npm_registry_is_a_build_argument(self):
        with patch.object(DockerImages, '_manifest_path', return_value='/tmp/cedar-images-base.sh'):
            with patch('builtins.open', unittest.mock.mock_open(
                    read_data='export CEDAR_NPM_REGISTRY=https://nexus.example/npm-cedar\n'
                              'export NGINX_DIGEST=sha256:' + 'a' * 64 + '\n'
                              'export CEDAR_IMAGE_PREFIX=metadatacenter\n')):
                versions = DockerImages.server_versions({})
        self.assertEqual({
            'CEDAR_NPM_REGISTRY': 'https://nexus.example/npm-cedar',
            'NGINX_DIGEST': 'sha256:' + 'a' * 64,
        }, versions)

    @patch("org.metadatacenter.docker_support.images._prepare_frontend_volumes", return_value=True)
    @patch('org.metadatacenter.worker.DockerWorker.DockerImages.manifest',
           return_value=([], '2.9.3-SNAPSHOT', 'metadatacenter'))
    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    @patch.object(Util, 'cedar_home', '/tmp/CEDAR')
    def test_start_uses_local_snapshot_pull_policy_and_current_stack(
            self, execute, _manifest, prepare_frontend_volumes):
        execute.return_value = CommandOutput([], 0)

        self.assertEqual(0, DockerWorker.start_frontends(detach=True))
        prepare_frontend_volumes.assert_called_once()

        command = execute.call_args.args[0][0]
        self.assertEqual('docker compose up --detach --pull never', command)
        self.assertTrue(execute.call_args.kwargs['cwd'].endswith('cedar-docker-deploy/cedar-frontend'))

    @patch("org.metadatacenter.docker_support.images._prepare_frontend_volumes", return_value=True)
    @patch('org.metadatacenter.worker.DockerWorker.DockerImages.manifest',
           return_value=([], '2.9.3-SNAPSHOT', 'metadatacenter'))
    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    @patch.object(Util, 'cedar_home', '/tmp/CEDAR')
    def test_individual_component_commands_use_compose_service_names(
            self, execute, _manifest, _prepare_frontend_volumes):
        execute.return_value = CommandOutput([], 0)

        self.assertEqual(0, DockerWorker.start_frontend('designer', detach=True))
        self.assertEqual(
            'docker compose up --detach --pull never frontend-template-designer',
            execute.call_args.args[0][0],
        )

        self.assertEqual(0, DockerWorker.stop_microservice('open'))
        self.assertEqual(
            'docker compose stop server-openview',
            execute.call_args.args[0][0],
        )

        self.assertEqual(0, DockerWorker.start_keycloak(detach=True))
        self.assertEqual(
            'docker compose up --detach --pull never keycloak',
            execute.call_args.args[0][0],
        )

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    @patch.object(Util, 'cedar_home', '/tmp/CEDAR')
    def test_compose_failure_is_returned_to_the_cli(self, execute):
        execute.return_value = CommandOutput([], 17)

        self.assertEqual(17, DockerWorker.stop_microservices())

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    def test_validate_failure_is_returned_to_the_cli(self, execute):
        execute.return_value = CommandOutput([], 9)

        self.assertEqual(9, DockerWorker.validate())
        self.assertIn('CEDAR_IMAGE_PREFIX', execute.call_args.args[0][0])

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    def test_validate_rejects_malformed_image_prefix_before_compose(self, execute):
        self.assertEqual(1, DockerWorker.validate({'CEDAR_IMAGE_PREFIX': 'https://registry/cedar'}))
        execute.assert_not_called()

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    @patch.object(DockerImages, 'image_prefix', return_value='nexus.example.org:5000/cedar')
    def test_image_removal_uses_configured_prefix(self, _prefix, execute):
        execute.return_value = CommandOutput([], 0)

        self.assertEqual(0, DockerWorker.remove_images())

        command = execute.call_args.args[0][0]
        self.assertIn('nexus.example.org:5000/cedar/cedar-', command)

    def test_images_are_removed_by_tag_and_only_an_untagged_one_by_its_id(self):
        listing = ('registry.example/cedar/cedar-java 3.0.13 aaa\n'
                   'registry.example/cedar/cedar-java 3.0.14 aaa\n'
                   'registry.example/cedar/cedar-server <none> bbb\n'
                   'registry.example/other/cedar-java 1.0 ccc\n')
        with tempfile.TemporaryDirectory() as directory:
            docker = Path(directory) / 'docker'
            docker.write_text('#!/bin/sh\nif [ "$1" = images ]; then printf "%s" "$LISTING"; else '
                              'printf "%s\\n" "$@" > "$REMOVED"; fi\n')
            docker.chmod(0o755)
            removed = Path(directory) / 'removed'
            environment = {'PATH': f'{directory}:/usr/bin:/bin', 'LISTING': listing,
                           'REMOVED': str(removed)}

            def run(commands, **_kwargs):
                completed = subprocess.run(['bash', '-c', commands[0]], env=environment,
                                           capture_output=True, text=True, check=False)
                return CommandOutput([], completed.returncode)

            with patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands',
                       side_effect=run), \
                    patch.object(DockerImages, 'image_prefix', return_value='registry.example/cedar'), \
                    patch.object(DockerImages, 'base_image_prefix', return_value='registry.example/cedar'):
                self.assertEqual(0, DockerWorker.remove_images())
            self.assertEqual(['rmi', 'bbb', 'registry.example/cedar/cedar-java:3.0.13',
                              'registry.example/cedar/cedar-java:3.0.14'],
                             removed.read_text().splitlines())

    @patch("org.metadatacenter.docker_support.state._clear_active_deployment")
    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    @patch.object(DockerImages, 'image_prefix', return_value='nexus.example.org:5000/cedar')
    def test_container_removal_clears_deployment_state_only_after_success(
            self, _prefix, execute, clear):
        execute.return_value = CommandOutput([], 0)
        self.assertEqual(0, DockerWorker.remove_containers())
        clear.assert_called_once_with()

        clear.reset_mock()
        execute.return_value = CommandOutput([], 19)
        self.assertEqual(19, DockerWorker.remove_containers())
        clear.assert_not_called()

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    def test_certificate_setup_creates_both_external_volumes(self, execute):
        execute.return_value = CommandOutput([], 0)

        DockerWorker.create_certificates_volume()

        command = execute.call_args.args[0][0]
        self.assertIn('docker volume create cedar_cert', command)
        self.assertIn('docker volume create cedar_ca', command)

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    @patch.object(CertificateWorker, 'ensure_ca_and_domains', return_value=0)
    def test_certificate_copy_uses_only_locally_generated_material(self, ensure_certificates, execute):
        execute.return_value = CommandOutput([], 0)

        self.assertEqual(0, DockerWorker.copy_certificates())

        ensure_certificates.assert_called_once_with()
        command = execute.call_args.args[0][0]
        self.assertIn('docker cp "${CEDAR_CA_HOME}/certs"', command)
        self.assertIn('docker cp "${CEDAR_CA_HOME}/ca.crt"', command)
        self.assertIn('chown -R 101:101 /data', command)
        self.assertIn('chmod 0600', command)
        self.assertIn('chmod 0644', command)
        self.assertNotIn('cedar-docker-deploy/cedar-assets', command)

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    @patch.object(CertificateWorker, 'ensure_ca_and_domains',
                  side_effect=CertificateError('incomplete certificate state'))
    def test_certificate_copy_stops_before_docker_on_incomplete_state(self, _ensure_certificates, execute):
        self.assertEqual(1, DockerWorker.copy_certificates())
        execute.assert_not_called()

    @patch('org.metadatacenter.worker.DockerWorker.Worker.execute_generic_shell_commands')
    def test_volume_removal_includes_both_new_frontends(self, execute):
        execute.return_value = CommandOutput([], 0)

        DockerWorker.remove_volumes()

        command = execute.call_args.args[0][0]
        self.assertIn('log_frontend_workspace', command)
        self.assertIn('log_frontend_template_designer', command)


if __name__ == '__main__':
    unittest.main()
