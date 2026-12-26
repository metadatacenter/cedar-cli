import pytest

from org.metadatacenter import test_monitor as monitor
from org.metadatacenter.util.redaction import is_credential, redact


@pytest.mark.parametrize('text, secret, kept', [
    ('Authorization: Basic dXNlcjpwYXNz sent', 'dXNlcjpwYXNz', 'sent'),
    ('Authorization: apiKey 1234-5678', '1234-5678', 'apiKey'),
    ('authorization: Custom abc def', 'abc', 'authorization'),
    ('Authorization: abc123', 'abc123', 'Authorization'),
    ("curl -H 'Authorization: Bearer x.y.z' https://host/path", 'x.y.z', 'https://host/path'),
    ('{"Authorization": "Bearer x.y.z", "id": 7}', 'x.y.z', '"id": 7'),
    ('{"password": "two words", "id": 7}', 'two words', '"id": 7'),
    (r'{\"client_secret\": \"two words\", \"id\": 7}', 'two words', r'\"id\": 7'),
    ('BMIR_NEXUS_PASSWORD=hunter2 cedarcli', 'hunter2', 'cedarcli'),
    ('--client-secret hunter2 --verbose', 'hunter2', '--verbose'),
    ("accessToken: 'two words', id: 7", 'two words', 'id: 7'),
    ('mongodb://cedar:hunter2@localhost:27017/db', 'hunter2', 'localhost:27017/db'),
    ('redis://:hunter2@localhost', 'hunter2', 'localhost'),
    ('Set-Cookie: SESSION=abc; Path=/\nnext line', 'SESSION=abc', 'next line'),
])
def test_a_credential_is_removed_and_its_surroundings_stay(text, secret, kept):
    result = redact(text)
    assert secret not in result and kept in result and '[redacted]' in result
    assert redact(result) == result
    assert secret not in monitor.clean(text)


@pytest.mark.parametrize('text', [
    "SyntaxError: Unexpected token '}' in JSON", 'cedar-design-tokens: 3.0.13', 'http://localhost:8080 asks a@b',
    'The password field is required', 'tokenCount=5'])
def test_text_without_a_credential_is_unchanged(text):
    assert redact(text) == text


def test_a_field_is_a_credential_by_how_its_name_ends():
    for key in ('password', 'access_token', 'accessToken', 'client_secret', 'nexus_password', 'private_key',
                'secret_access_key', 'credentials', 'passphrase', 'cookie', 'Set-Cookie', 'X-API-Key', 'Authorization'):
        assert is_credential(key), key
    for key in ('cedar-design-tokens', 'revision', 'tokenCount', 'keyboard', 'sourceSha256'):
        assert not is_credential(key), key


def test_long_output_is_redacted_in_linear_time():
    import time
    for piece in ('a', 'token', 'token ', '--a-a', '"', 'password: ', 'authorization: ', '\\"', 'a-', 'x://'):
        text = piece * (400_000 // len(piece))
        started = time.perf_counter()
        redact(text)
        assert time.perf_counter() - started < 5, piece
