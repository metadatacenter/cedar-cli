"""Bounded independent release checks; callers retain ownership of ledger writes."""
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextvars import copy_context

from org.metadatacenter.release_support.errors import RetryableReleaseError


def checked_map(check, items, *, workers=4):
    """Return results in input order and propagate a failure after running work settles.

    A guard's refusal is raised ahead of a transport fault, whichever came first. Raising the
    fault would have the caller retry work that the guard has already refused.
    """
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(copy_context().run, check, item) for item in items]
        try:
            wait(futures, return_when=FIRST_EXCEPTION)
        finally:
            for future in futures:
                future.cancel()
    failures = [error for error in (future.exception() for future in futures if not future.cancelled())
                if error is not None]
    for failure in failures:
        if not isinstance(failure, RetryableReleaseError):
            raise failure
    if failures:
        raise failures[0]
    return [future.result() for future in futures]
