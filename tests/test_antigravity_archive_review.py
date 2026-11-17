"""Bound tar metadata before the standard library allocates parser objects."""

import gzip
import io
import tarfile

import pytest

from core.extensions.build_recipes import BuildFailure, archive_size


URL = "https://registry.npmjs.org/fixture.tgz"


def compressed_tar(raw):
    # Keep expansion below the independent bomb-ratio fence: these cases
    # exercise tar metadata parsing, not gzip rejection.
    return gzip.compress(raw, compresslevel=0)


def test_forged_pax_size_is_rejected_before_metadata_read(monkeypatch):
    header = tarfile.TarInfo("package/pax")
    header.type, header.size = tarfile.XHDTYPE, 1024 * 1024 * 1024
    parsed = []
    def record(self, archive):
        parsed.append(self.size)
        raise BuildFailure("test stopped before an unsafe allocation")

    monkeypatch.setattr(tarfile.TarInfo, "_proc_pax", record)
    with pytest.raises(BuildFailure):
        archive_size(compressed_tar(header.tobuf() + b"\0" * 1024), URL)
    assert parsed == [], "a forged header reached the allocating PAX parser"


def test_pax_object_amplification_is_rejected_before_parsing(monkeypatch):
    # Each tiny record creates multiple Python objects in the PAX parser.
    # The expanded archive is small enough for the ordinary byte-size fence.
    payload = b"6 a=b\n" * 200000
    header = tarfile.TarInfo("package/pax")
    header.type, header.size = tarfile.XHDTYPE, len(payload)
    parsed = []
    def record(self, archive):
        parsed.append(self.size)
        raise BuildFailure("test stopped before object amplification")

    monkeypatch.setattr(tarfile.TarInfo, "_proc_pax", record)
    padding = b"\0" * (-len(payload) % 512)
    with pytest.raises(BuildFailure):
        archive_size(compressed_tar(header.tobuf() + payload + padding + b"\0" * 1024), URL)
    assert parsed == [], "large metadata reached the object-amplifying parser"


def test_deep_pax_chain_cannot_exhaust_python_recursion():
    header = tarfile.TarInfo("package/pax")
    payload = b"6 a=b\n"
    header.type, header.size = tarfile.XHDTYPE, len(payload)
    block = header.tobuf() + payload + b"\0" * (512 - len(payload))
    file_header = tarfile.TarInfo("package/index.js").tobuf()
    with pytest.raises(BuildFailure):
        archive_size(compressed_tar(block * 80 + file_header + b"\0" * 1024), URL)


@pytest.mark.parametrize("archive_format", [tarfile.PAX_FORMAT, tarfile.GNU_FORMAT])
def test_ordinary_long_names_and_small_metadata_remain_supported(archive_format):
    data = b"ordinary source\n"
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=archive_format) as archive:
        header = tarfile.TarInfo("package/" + "x" * 160 + ".js")
        header.size = len(data)
        header.pax_headers = {"comment": "small metadata"}
        archive.addfile(header, io.BytesIO(data))
    assert archive_size(compressed_tar(output.getvalue()), URL) == len(data)


def test_pax_sparse_map_is_rejected_before_its_parser(monkeypatch):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
        header = tarfile.TarInfo("package/sparse")
        header.size = 512
        header.pax_headers = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}
        archive.addfile(header, io.BytesIO(b"100000000\n".ljust(512, b"\0")))
    parsed = []

    def record(*args):
        parsed.append(True)
        raise BuildFailure("test stopped before sparse map parsing")

    monkeypatch.setattr(tarfile.TarInfo, "_proc_gnusparse_10", record)
    with pytest.raises(BuildFailure):
        archive_size(compressed_tar(output.getvalue()), URL)
    assert parsed == []
