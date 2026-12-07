import copy
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from org.metadatacenter import dev
from org.metadatacenter.util import KeycloakRealm
from org.metadatacenter.util.KeycloakRealm import KeycloakRealmError, plan
from org.metadatacenter.worker.DevWorker import DevError, DevWorker

CEDAR_HOME = Path(__file__).resolve().parents[2]


def seed():
    return KeycloakRealm.load_seed(CEDAR_HOME)


def live_realm_before_hardening():
    """A realm imported from the seed as it stood before the sign-in settings changed."""
    realm = copy.deepcopy(seed())
    for name in KeycloakRealm.LIFETIMES:
        realm[name] = 604800
    clients = {client['clientId']: client for client in realm['clients']}
    web = clients[KeycloakRealm.WEB_CLIENT]
    web['directAccessGrantsEnabled'] = True
    del web['attributes']['pkce.code.challenge.method']
    return realm, None, web


def frontends(realm, password=False):
    """Bridging's and Monitoring's clients from a realm, accepting password sign-in when asked."""
    clients = {client['clientId']: copy.deepcopy(client) for client in realm['clients']}
    found = {client_id: clients[client_id] for client_id in KeycloakRealm.FRONTEND_CLIENTS}
    for client in found.values():
        client['directAccessGrantsEnabled'] = password
    return found


@unittest.skipUnless((CEDAR_HOME / KeycloakRealm.SEED).is_file(), 'needs the cedar-development checkout')
class KeycloakRealmPlanTest(unittest.TestCase):

    def test_an_old_realm_gets_lifetimes_the_test_client_and_a_hardened_web_client(self):
        realm, test_client, web = live_realm_before_hardening()
        changes = plan(seed(), realm, test_client, web)

        self.assertEqual(['PUT', 'POST', 'PUT', 'PUT'], [method for _, method, _, _ in changes])
        lifetimes = changes[0][3]
        self.assertEqual(300, lifetimes['accessTokenLifespan'])
        self.assertEqual(60, lifetimes['accessCodeLifespan'])
        created = changes[1][3]
        self.assertEqual('cedar-e2e', created['clientId'])
        self.assertEqual('true', created['attributes']['cedar.provision-users'])
        self.assertEqual(f'/admin/realms/CEDAR/clients/{created["id"]}', changes[2][2])
        self.assertEqual([], changes[2][3]['redirectUris'])
        updated = changes[3][3]
        self.assertFalse(updated['directAccessGrantsEnabled'])
        self.assertEqual('S256', updated['attributes']['pkce.code.challenge.method'])
        self.assertEqual(web['redirectUris'], updated['redirectUris'], 'Everything else on the client stays')
        self.assertEqual(web['attributes']['post.logout.redirect.uris'],
                         updated['attributes']['post.logout.redirect.uris'])
        self.assertEqual(f'/admin/realms/CEDAR/clients/{web["id"]}', changes[3][2])

    def test_a_realm_that_matches_the_seed_needs_nothing(self):
        current = seed()
        clients = {client['clientId']: client for client in current['clients']}
        self.assertEqual([], plan(current, current, clients['cedar-e2e'], clients['cedar-angular-app']))

    def test_a_list_keycloak_leaves_out_because_it_is_empty_matches_an_empty_seed_list(self):
        current = seed()
        clients = {client['clientId']: copy.deepcopy(client) for client in current['clients']}
        del clients['cedar-e2e']['redirectUris']
        del clients['cedar-e2e']['webOrigins']
        self.assertEqual([], plan(current, current, clients['cedar-e2e'], clients['cedar-angular-app']))

    def test_a_changed_test_client_is_put_back(self):
        current = seed()
        clients = {client['clientId']: copy.deepcopy(client) for client in current['clients']}
        clients['cedar-e2e']['standardFlowEnabled'] = True
        clients['cedar-e2e']['attributes']['cedar.provision-users'] = 'false'

        changes = plan(current, current, clients['cedar-e2e'], clients['cedar-angular-app'])

        self.assertEqual(1, len(changes))
        summary, method, _, body = changes[0]
        self.assertEqual('PUT', method)
        self.assertIn('standardFlowEnabled', summary)
        self.assertIn('cedar.provision-users', summary)
        self.assertFalse(body['standardFlowEnabled'])
        self.assertEqual('true', body['attributes']['cedar.provision-users'])

    def test_a_new_test_client_takes_the_live_web_clients_scopes(self):
        realm, test_client, web = live_realm_before_hardening()
        web['defaultClientScopes'] = web['defaultClientScopes'] + ['basic']

        created = plan(seed(), realm, test_client, web)[1][3]

        self.assertIn('basic', created['defaultClientScopes'], 'Keycloak 25 and later put sub in the basic scope')

    def test_an_existing_test_client_gains_a_scope_the_web_client_has(self):
        current = seed()
        clients = {client['clientId']: copy.deepcopy(client) for client in current['clients']}
        clients['cedar-angular-app']['defaultClientScopes'].append('basic')

        changes = plan(current, current, clients['cedar-e2e'], clients['cedar-angular-app'], {'basic': 'scope-id'})

        self.assertEqual([('PUT', f'/admin/realms/CEDAR/clients/{clients["cedar-e2e"]["id"]}'
                                  '/default-client-scopes/scope-id', None)],
                         [(method, path, body) for _, method, path, body in changes])

    def test_a_scope_the_realm_does_not_define_is_refused(self):
        current = seed()
        clients = {client['clientId']: copy.deepcopy(client) for client in current['clients']}
        clients['cedar-angular-app']['defaultClientScopes'].append('basic')
        with self.assertRaises(KeycloakRealmError):
            plan(current, current, clients['cedar-e2e'], clients['cedar-angular-app'], {})

    def test_bridging_and_monitoring_stop_accepting_password_sign_in(self):
        current = seed()
        clients = {client['clientId']: client for client in current['clients']}
        live = frontends(current, password=True)

        changes = plan(current, current, clients['cedar-e2e'], clients['cedar-angular-app'], None, live)

        self.assertEqual([f'/admin/realms/CEDAR/clients/{live[name]["id"]}' for name in KeycloakRealm.FRONTEND_CLIENTS],
                         [path for _, _, path, _ in changes])
        for (_, method, _, body), name in zip(changes, KeycloakRealm.FRONTEND_CLIENTS):
            self.assertEqual('PUT', method)
            self.assertFalse(body['directAccessGrantsEnabled'])
            self.assertEqual(live[name]['redirectUris'], body['redirectUris'], 'Everything else on the client stays')
            self.assertNotIn('pkce.code.challenge.method', body['attributes'],
                             'keycloak-js 21 sends no PKCE challenge unless asked to')

    def test_frontend_clients_that_match_the_seed_need_nothing(self):
        current = seed()
        clients = {client['clientId']: client for client in current['clients']}
        self.assertEqual([], plan(current, current, clients['cedar-e2e'], clients['cedar-angular-app'], None,
                                  frontends(current)))

    def test_a_realm_without_a_frontend_client_is_refused(self):
        current = seed()
        clients = {client['clientId']: client for client in current['clients']}
        with self.assertRaises(KeycloakRealmError):
            plan(current, current, clients['cedar-e2e'], clients['cedar-angular-app'], None,
                 {'cedar-frontend-bridging': None})

    def test_a_realm_without_the_web_client_is_refused(self):
        current = seed()
        with self.assertRaises(KeycloakRealmError):
            plan(current, current, None, None)


class FakeAdminApi:
    def __init__(self, realm, clients):
        self.realm = realm
        self.clients = clients
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path))
        if path.endswith('/client-scopes'):
            return [{'name': 'basic', 'id': 'basic-id'}]
        return self.realm if method == 'GET' else None

    def client(self, client_id):
        return self.clients.get(client_id)


@unittest.skipUnless((CEDAR_HOME / KeycloakRealm.SEED).is_file(), 'needs the cedar-development checkout')
class KeycloakRealmApplyTest(unittest.TestCase):

    def test_check_reports_without_writing(self):
        realm, _, web = live_realm_before_hardening()
        api = FakeAdminApi(realm, {'cedar-angular-app': web, **frontends(realm, password=True)})

        changes = KeycloakRealm.apply(api, seed(), check=True)

        self.assertEqual(6, len(changes))
        self.assertEqual([('GET', '/admin/realms/CEDAR/client-scopes'), ('GET', '/admin/realms/CEDAR')], api.calls)

    def test_apply_writes_each_change(self):
        realm, _, web = live_realm_before_hardening()
        api = FakeAdminApi(realm, {'cedar-angular-app': web, **frontends(realm, password=True)})

        KeycloakRealm.apply(api, seed())

        self.assertEqual(['GET', 'GET', 'PUT', 'POST', 'PUT', 'PUT', 'PUT', 'PUT'], [method for method, _ in api.calls])


class KeycloakRealmCommandTest(unittest.TestCase):

    def test_refuses_any_profile_but_develop(self):
        with patch('org.metadatacenter.worker.DevWorker.invocation_environment',
                   return_value={'CEDAR_PROFILE': 'server', 'CEDAR_KEYCLOAK_HOST': '127.0.0.1'}):
            with self.assertRaises(DevError):
                DevWorker.apply_keycloak_realm()

    def test_refuses_a_keycloak_on_another_machine(self):
        with patch('org.metadatacenter.worker.DevWorker.invocation_environment',
                   return_value={'CEDAR_PROFILE': 'develop', 'CEDAR_KEYCLOAK_HOST': 'auth.example.org'}):
            with self.assertRaises(DevError):
                DevWorker.apply_keycloak_realm()

    def test_the_command_fails_when_the_check_finds_differences(self):
        with patch('org.metadatacenter.dev.DevWorker.apply_keycloak_realm', return_value=1) as action:
            result = CliRunner().invoke(dev.app, ['keycloak-realm', '--check'])

        self.assertEqual(1, result.exit_code)
        action.assert_called_once_with(True)


if __name__ == '__main__':
    unittest.main()
