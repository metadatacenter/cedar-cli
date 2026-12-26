"""Extraction on a Python without tarfile's data filter, which the macOS runner's 3.10.11 lacks."""
import io
import os
import tarfile

import pytest

from org.metadatacenter.release_support import archives


def member(name, content=b"", kind=tarfile.REGTYPE, target="", mode=0o644):
    entry = tarfile.TarInfo(name)
    entry.type, entry.linkname, entry.mode, entry.size = kind, target, mode, len(content)
    return entry, content


def archive(*members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for entry, content in members:
            tar.addfile(entry, io.BytesIO(content))
    return tarfile.open(fileobj=io.BytesIO(buffer.getvalue()))


@pytest.fixture(params=[False, pytest.param(True, marks=pytest.mark.skipif(
    not archives.HAS_DATA_FILTER, reason="this Python has no data filter"))])
def extract(request, monkeypatch, tmp_path):
    monkeypatch.setattr(archives, "HAS_DATA_FILTER", request.param)
    destination = tmp_path / "outer" / "destination"
    destination.mkdir(parents=True)

    def run(*members):
        archives.extract_within(archive(*members), destination)
        return destination
    return run


def test_an_ordinary_archive_keeps_its_links_and_executable_bits(extract):
    destination = extract(
        member("tool", kind=tarfile.DIRTYPE, mode=0o755),
        member("tool/bin/run", b"#!/bin/sh\n", mode=0o755),
        member("tool/current", kind=tarfile.SYMTYPE, target="bin/run"),
        member("tool/copy", kind=tarfile.LNKTYPE, target="tool/bin/run", mode=0o755))
    assert (destination / "tool/current").read_bytes() == b"#!/bin/sh\n"
    assert os.readlink(destination / "tool/current") == "bin/run"
    assert (destination / "tool/copy").stat().st_ino == (destination / "tool/bin/run").stat().st_ino
    assert (destination / "tool/bin/run").stat().st_mode & 0o7777 == 0o755


@pytest.mark.parametrize("members", [
    [member("../escaped", b"x")],
    [member("link", kind=tarfile.SYMTYPE, target="../../escaped")],
    [member("link", kind=tarfile.LNKTYPE, target="../escaped")],
    # Each name stays inside by itself; the second link is written through the first.
    [member("a", kind=tarfile.DIRTYPE, mode=0o755), member("a/up", kind=tarfile.SYMTYPE, target=".."),
     member("a/up/escape", kind=tarfile.SYMTYPE, target=".."), member("a/up/escape/pwned", b"x")],
])
def test_a_member_that_leads_outside_is_refused(extract, tmp_path, members):
    with pytest.raises(tarfile.TarError):
        extract(*members)
    outside = [path for path in tmp_path.rglob("*") if path.name in ("escaped", "pwned")]
    assert outside == []


def test_a_member_owned_by_root_with_special_bits_is_extracted_as_an_ordinary_file(extract):
    entry, content = member("run", b"x", mode=0o6777)
    entry.uid = entry.gid = 0
    entry.uname = entry.gname = "root"
    path = extract((entry, content)) / "run"
    assert path.stat().st_mode & 0o7022 == 0
    assert path.stat().st_uid == os.getuid()


def test_a_read_only_directory_does_not_stop_its_own_contents(extract):
    destination = extract(member("d", kind=tarfile.DIRTYPE, mode=0o555), member("d/file", b"x"))
    assert (destination / "d/file").read_bytes() == b"x"


def test_a_special_file_is_refused(extract):
    with pytest.raises(tarfile.TarError):
        extract(member("pipe", kind=tarfile.FIFOTYPE))
