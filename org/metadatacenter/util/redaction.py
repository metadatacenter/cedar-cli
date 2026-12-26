"""Remove credential values from test evidence before it is stored, shown or shared.

The surrounding text stays, so a diagnostic still says which credential a command used. Redacting
redacted text changes nothing.
"""
import re

REDACTED = '[redacted]'

# A key is recognized by how it ends, so access_token, clientSecret and BMIR_NEXUS_PASSWORD are
# credentials and cedar-design-tokens is a repository.
_SECRET = r'(?:password|passwd|passphrase|secret|token|api[-_]?key|private[-_]?key|access[-_]?key)'
_KEY = re.compile(rf'(?i)(?:{_SECRET}|credentials?|authorization|cookie)\Z')

# The rest of an authorization or cookie header is the credential, whatever scheme it uses. A known
# scheme is kept, and only the word after it is removed.
_HEADER = re.compile(
    r'''(?i)((?:authorization|cookie)\\?["']?\s*[:=]\s*\\?["']?)'''
    r'''(?:((?:bearer|basic|apikey)\s+)[^\s"',;\\]+|(?!(?:bearer|basic|apikey)\s)[^\r\n"']+)''')
_BEARER = re.compile(r'''(?i)(\bbearer\s+)[^\s"',;\\]+''')
_URL = re.compile(r'(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{1,20}://)[^/@\s:]*:[^/@\s]+@')
_VALUE = r'''(?:\\?"(?:[^"\\]|\\(?!"))*\\?"|'[^']*'|[^\s,;]+)'''
_ASSIGNMENT = re.compile(rf'''(?i)({_SECRET}\\?["']?\s*[:=]\s*){_VALUE}''')
_OPTION = re.compile(rf'(?i)(--(?:[a-z0-9]+-)*{_SECRET}\s+){_VALUE}')


def is_credential(key):
    """Whether a field of this name holds a credential."""
    return bool(_KEY.search(str(key)))


def redact(text):
    text = _HEADER.sub(lambda match: match[1] + (match[2] or '') + REDACTED, text)
    text = _BEARER.sub(rf'\1{REDACTED}', text)
    text = _URL.sub(rf'\1{REDACTED}@', text)
    text = _OPTION.sub(rf'\1{REDACTED}', text)
    return _ASSIGNMENT.sub(rf'\1{REDACTED}', text)
