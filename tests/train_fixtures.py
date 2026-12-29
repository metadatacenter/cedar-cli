"""Synthetic train state independent of the CLI image inventory."""


def completed_stage(path):
    version = '2.9.3-dev.20260824.1847'
    if not path.startswith('docker/completed/'):
        return {'version': version}
    names = ['cedar-java', 'cedar-microservice']
    names += ['cedar-infra-' + name for name in (
        'keycloak', 'mongo', 'mysql', 'neo4j', 'nginx', 'opensearch', 'redis-persistent')]
    names += ['cedar-server-' + name for name in (
        'artifact', 'bridge', 'group', 'messaging', 'monitor', 'openview',
        'repo', 'resource', 'terminology', 'user', 'worker')]
    names += ['cedar-frontend-' + name for name in (
        'content', 'main', 'monitoring', 'openview', 'bridging', 'workspace', 'template-designer')]
    return {'version': version, 'images': [
        {'image': name, 'reference': f'registry.example/{name}:{version}',
         'digest': f'sha256:{number:064x}'} for number, name in enumerate(names, 1)]}
