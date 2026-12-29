"""Replace a file whole, so a reader or a crash never meets half of it.

Each write goes to a uniquely named sibling and is renamed over the target. Two processes writing
the same file therefore cannot share a temporary name, and a failed write leaves the previous
content in place and no temporary file behind.
"""
import json
import os
from pathlib import Path
import uuid


def write_bytes(path, content, *, mode=None, durable=False):
    """Replace `path` with `content`.

    `mode` sets the permissions, and without it the process's umask does. `durable` flushes the
    content and its directory entry to disk first, for state that has to survive a power loss.
    """
    path = Path(path)
    staged = path.with_name(f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp')
    try:
        descriptor = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666 if mode is None else mode)
        with os.fdopen(descriptor, 'wb') as stream:
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            stream.write(content)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)
    if durable:
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def write_text(path, text, *, mode=None, durable=False):
    write_bytes(path, text.encode('utf-8'), mode=mode, durable=durable)


def write_json(path, value, *, mode=None, durable=False, **options):
    """Replace `path` with `value` as JSON and a final newline; `options` go to `json.dumps`."""
    write_text(path, json.dumps(value, **options) + '\n', mode=mode, durable=durable)
