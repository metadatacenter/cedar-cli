"""Exercise the pre-filter tarfile API even on a Python with newer defaults."""
from contextlib import contextmanager, ExitStack
import tarfile
from unittest.mock import patch

from org.metadatacenter.release_support import archives


@contextmanager
def tarfile_without_data_filter():
    """Make the CLI's manual checks the only protection for these synthetic archives.

    Forcing only the CLI flag leaves newer tarfile defaults in place. Python 3.12
    warns about the implicit filter and 3.14 can reject a case the fallback missed.
    """
    with ExitStack() as stack:
        stack.enter_context(patch.object(archives, "HAS_DATA_FILTER", False))
        if hasattr(tarfile, "fully_trusted_filter"):
            stack.enter_context(patch.object(tarfile.TarFile, "extraction_filter",
                                             staticmethod(tarfile.fully_trusted_filter)))
        yield
