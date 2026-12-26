"""Tell a failure caused outside CEDAR from one caused by its code or its tests.

A download host or a CI service that is overloaded or down fails a build that the code did not
break: Maven Central refusing requests or serving a corrupt file, a release host answering 503,
GitHub's own service answering 504. Each signature below matches one such answer as the tool that
met it prints it. A gate may run a job again when every failure it reports carries a signature,
and never otherwise, so a failure in the code is still reported at once.

The signatures search the whole output rather than single lines, because Docker and GitHub wrap
long lines and a status code can land on the line after its message.

CEDAR's own Nexus is deliberately not an outside fault when it answers 429 or 500: it gives those
answers when its daily request budget is spent, and another attempt spends more of it.
"""
from __future__ import annotations

import re

NEXUS_HOST = "nexus.bmir.stanford.edu"

# The text around a match that is searched for Nexus's budget answers.
_NEXUS_WINDOW = 400

SIGNATURES: tuple[tuple[str, re.Pattern], ...] = (
    ("GitHub's service answered with a server error",
     re.compile(r"##\[error\](?:HTTP\s+5\d\d\b|Unexpected\s+HTTP\s+response:\s+5\d\d\b)")),
    ("a Maven repository refused or failed the request",
     re.compile(r"status\s+code:\s*(?:429|50[234])\b", re.IGNORECASE)),
    ("a Maven repository served a file that failed its checksum",
     re.compile(r"ChecksumFailureException")),
    ("a download host refused or failed the request",
     re.compile(r"curl:\s+\(\d+\)\s+The\s+requested\s+URL\s+returned\s+error:\s+(?:429|50[234])\b",
                re.IGNORECASE)),
    ("a container registry limited the pull rate",
     re.compile(r"\btoomanyrequests\b", re.IGNORECASE)),
    ("an npm registry timed out or failed the request",
     re.compile(r"npm\s+(?:ERR!|error)\s+code\s+(?:ETIMEDOUT|EAI_AGAIN|E429|E50[234])\b")),
    ("the GitHub runner lost its connection",
     re.compile(r"lost\s+communication\s+with\s+the\s+server|runner\s+has\s+received\s+a\s+shutdown\s+signal",
                re.IGNORECASE)),
)

# npm prints the status as an error code, E429, in which no word boundary precedes the digits.
_NEXUS_BUDGET_ANSWER = re.compile(r"(?:\b|E)(?:429|500)\b")


def _nexus_budget_answer(text: str, start: int, end: int) -> bool:
    window = text[max(0, start - _NEXUS_WINDOW):end + _NEXUS_WINDOW]
    return NEXUS_HOST in window and bool(_NEXUS_BUDGET_ANSWER.search(text[start:end]))


def outside_fault(text: str) -> str | None:
    """The outside cause that a failure's output shows, or None when it shows none."""
    if not text:
        return None
    for reason, pattern in SIGNATURES:
        for match in pattern.finditer(text):
            if not _nexus_budget_answer(text, match.start(), match.end()):
                return reason
    return None
