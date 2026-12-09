"""Bring a running development realm up to the development seed's sign-in settings.

Keycloak imports a realm seed only when it creates the realm, so a change to the seed reaches a
realm that already exists only through the admin API. This module applies the part of the seed that
decides who may sign in and how: the code and token lifetimes, the client the test scripts sign in
through, and the grants CEDAR's browser clients accept. Everything else in the realm is left alone.
"""
import json
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SEED = Path('cedar-development', 'os-mirror', 'development-macos', 'CEDAR_HOME', 'keycloak',
            'keycloak-realm.CEDAR.development.2023-07-05.json')
REALM = 'CEDAR'
LIFETIMES = (
    'accessCodeLifespan',
    'accessCodeLifespanUserAction',
    'accessCodeLifespanLogin',
    'accessTokenLifespan',
    'accessTokenLifespanForImplicitFlow',
    'actionTokenGeneratedByUserLifespan',
)
TEST_CLIENT = 'cedar-e2e'
TEST_CLIENT_FIELDS = ('enabled', 'publicClient', 'standardFlowEnabled', 'implicitFlowEnabled',
                      'directAccessGrantsEnabled', 'serviceAccountsEnabled', 'redirectUris', 'webOrigins')
WEB_CLIENT = 'cedar-angular-app'
WEB_CLIENT_FIELDS = ('standardFlowEnabled', 'implicitFlowEnabled', 'directAccessGrantsEnabled')
WEB_CLIENT_ATTRIBUTES = ('pkce.code.challenge.method',)
# Bridging and Monitoring sign in through the browser alone. Their keycloak-js 21 adapter sends no
# PKCE challenge unless asked to, so the seed requires one only of the web client.
FRONTEND_CLIENTS = ('cedar-frontend-bridging', 'cedar-frontend-monitoring')
FRONTEND_CLIENT_FIELDS = ('directAccessGrantsEnabled',)


class KeycloakRealmError(ValueError):
    pass


def load_seed(cedar_home):
    return json.loads((Path(cedar_home) / SEED).read_text(encoding='utf-8'))


def seed_client(seed, client_id):
    for client in seed['clients']:
        if client['clientId'] == client_id:
            return client
    raise KeycloakRealmError(f'The development seed has no client {client_id}')


def _current(live, name, wanted):
    """A live client's value, reading a list Keycloak leaves out because it is empty as that empty list."""
    value = live.get(name)
    return [] if value is None and isinstance(wanted, list) else value


def _update(live, wanted, fields, attributes):
    """The live client with the seed's value for each named field and attribute, and what changed."""
    changed = [name for name in fields if _current(live, name, wanted[name]) != wanted[name]]
    live_attributes = live.get('attributes') or {}
    changed += [name for name in attributes if live_attributes.get(name) != wanted['attributes'][name]]
    merged = dict(live)
    merged.update({name: wanted[name] for name in fields})
    merged['attributes'] = {**live_attributes, **{name: wanted['attributes'][name] for name in attributes}}
    return changed, merged


def plan(seed, realm, test_client, web_client, scope_ids=None, frontend_clients=None):
    """The changes that bring the live realm to the seed, as (summary, method, path, body) tuples.

    The test client takes its default client scopes from the live web client rather than from the
    seed, so the scripts receive the claims a browser sign-in receives. A seed older than Keycloak 25
    lacks the basic scope, which carries `sub`, and Keycloak adds it only to the clients it migrates.
    ``scope_ids`` identifies each live client scope by name, and ``frontend_clients`` maps each of
    `FRONTEND_CLIENTS` to its live client.
    """
    if web_client is None:
        raise KeycloakRealmError(f'The realm has no client {WEB_CLIENT}')
    scopes = web_client.get('defaultClientScopes') or []
    changes = []
    lifetimes = {name: seed[name] for name in LIFETIMES if realm.get(name) != seed[name]}
    if lifetimes:
        summary = ', '.join(f'{name} {realm.get(name)} to {value}' for name, value in lifetimes.items())
        changes.append((f'Set {summary}', 'PUT', f'/admin/realms/{REALM}', lifetimes))

    wanted = {**seed_client(seed, TEST_CLIENT), 'defaultClientScopes': scopes}
    if test_client is None:
        changes.append((f'Create the client {TEST_CLIENT}', 'POST', f'/admin/realms/{REALM}/clients', wanted))
        # Keycloak gives a client it creates through the admin API a redirect URI and a Web Origin
        # of /* when the request has none. The seed's client has neither, since it has no browser flow.
        changes.append((f'Remove the redirect URI and Web Origin Keycloak gives a new {TEST_CLIENT}', 'PUT',
                        f'/admin/realms/{REALM}/clients/{wanted["id"]}', wanted))
    else:
        changed, merged = _update(test_client, wanted, TEST_CLIENT_FIELDS, tuple(wanted['attributes']))
        if changed:
            changes.append((f'Update {TEST_CLIENT}: {", ".join(changed)}', 'PUT',
                            f'/admin/realms/{REALM}/clients/{test_client["id"]}', merged))
        # A client's representation lists its scopes, but only these endpoints change them.
        for name in scopes:
            if name not in (test_client.get('defaultClientScopes') or []):
                if name not in (scope_ids or {}):
                    raise KeycloakRealmError(f'The realm has no client scope {name}')
                changes.append((f'Give {TEST_CLIENT} the default client scope {name}', 'PUT',
                                f'/admin/realms/{REALM}/clients/{test_client["id"]}'
                                f'/default-client-scopes/{scope_ids[name]}', None))

    changed, merged = _update(web_client, seed_client(seed, WEB_CLIENT), WEB_CLIENT_FIELDS, WEB_CLIENT_ATTRIBUTES)
    if changed:
        changes.append((f'Update {WEB_CLIENT}: {", ".join(changed)}', 'PUT',
                        f'/admin/realms/{REALM}/clients/{web_client["id"]}', merged))
    for client_id, live in (frontend_clients or {}).items():
        if live is None:
            raise KeycloakRealmError(f'The realm has no client {client_id}')
        changed, merged = _update(live, seed_client(seed, client_id), FRONTEND_CLIENT_FIELDS, ())
        if changed:
            changes.append((f'Update {client_id}: {", ".join(changed)}', 'PUT',
                            f'/admin/realms/{REALM}/clients/{live["id"]}', merged))
    return changes


class AdminApi:
    """The Keycloak admin API, signed in as the master realm's administrator."""

    def __init__(self, base, username, password, opener=urllib.request.urlopen):
        self.base = base.rstrip('/')
        self.opener = opener
        form = urllib.parse.urlencode({'grant_type': 'password', 'client_id': 'admin-cli',
                                       'username': username, 'password': password}).encode()
        request = urllib.request.Request(f'{self.base}/realms/master/protocol/openid-connect/token', data=form,
                                         headers={'Content-Type': 'application/x-www-form-urlencoded'})
        try:
            with self.opener(request, timeout=30) as response:
                self.token = json.loads(response.read())['access_token']
        except urllib.error.HTTPError as error:
            raise KeycloakRealmError(f'Keycloak refused the administrator sign-in: HTTP {error.code}') from error

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {'Authorization': f'Bearer {self.token}'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(f'{self.base}{path}', data=data, headers=headers, method=method)
        try:
            with self.opener(request, timeout=30) as response:
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise KeycloakRealmError(f'{method} {path} failed: HTTP {error.code} {error.read()[:300]!r}') from error
        return json.loads(raw) if raw else None

    def client(self, client_id):
        found = self.call('GET', f'/admin/realms/{REALM}/clients?clientId={urllib.parse.quote(client_id)}')
        return found[0] if found else None


def apply(api, seed, check=False):
    """Plan the changes against the live realm and, unless only checking, make them. Returns the plan."""
    scope_ids = {scope['name']: scope['id'] for scope in api.call('GET', f'/admin/realms/{REALM}/client-scopes')}
    changes = plan(seed, api.call('GET', f'/admin/realms/{REALM}'), api.client(TEST_CLIENT), api.client(WEB_CLIENT),
                   scope_ids, {client_id: api.client(client_id) for client_id in FRONTEND_CLIENTS})
    if not check:
        for _, method, path, body in changes:
            api.call(method, path, body)
    return changes
