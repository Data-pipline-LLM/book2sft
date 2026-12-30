import hashlib
import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from tracker.events import verify_artifact


class Body(io.BytesIO):
    def iter_chunks(self, chunk_size):
        while part := self.read(3):
            yield part


class Objects:
    def __init__(self, value):
        self.value = value
        self.reads = 0

    def get_object(self, **kwargs):
        self.reads += 1
        return {"Body": Body(self.value)}


def manifest(value):
    digest = hashlib.sha256(value).hexdigest()
    return {"key": "a" * 32 + "/" + digest, "sha256": digest, "size": len(value)}


def test_chunk_rows_are_read_and_verified_in_one_pass():
    value = b'{"id":"first"}\n{"id":"second"}\n'
    objects = Objects(value)
    assert [
        row["id"] for row in verify_artifact(objects, "bucket", manifest(value), True)
    ] == ["first", "second"]
    assert objects.reads == 1


def test_chunk_hash_mismatch_rejected():
    original = b'{"id":"first"}\n'
    objects = Objects(b'{"id":"other"}\n')
    with pytest.raises(ValueError, match="checksum"):
        verify_artifact(objects, "bucket", manifest(original), True)
