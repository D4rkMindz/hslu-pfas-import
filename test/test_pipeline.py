"""The steps extract and load against a local object store: change detection compares the same hash that
`load` saves, so an unchanged source is detected after a publication."""
import hashlib
from contextlib import contextmanager, nullcontext

import pandas as pd
import pytest
from fsspec.implementations.local import LocalFileSystem

from pfas_import.pipeline import extract, load
from pfas_import.repository.factory import Publication
from pfas_import.repository.files import FACILITY_TOKENS_KEY, IMPORT_SOURCE_KEY, RAW_SOURCE_KEY, DatasetFiles
from pfas_import.source.pfas_hub import DownloadStream
from pfas_import.storage.object_store import ObjectStore

PAYLOAD = b"parquet bytes of the source"


class FakeSource:
    url = "https://example.org/full.parquet"

    def __init__(self, payload: bytes = PAYLOAD):
        self.payload = payload

    @contextmanager
    def open(self):
        yield DownloadStream(status_code=200, content_length=len(self.payload), chunks=iter([self.payload]))


class BrokenSource(FakeSource):
    """Sends the first chunk, then the connection breaks."""

    def chunks(self):
        yield b"first chunk of the next month"
        raise ConnectionError("stream broke")

    @contextmanager
    def open(self):
        yield DownloadStream(status_code=200, content_length=None, chunks=self.chunks())


class FakeState:
    def __init__(self, previous: str | None = None):
        self.previous = previous

    def transaction(self):
        return nullcontext()

    def previous_sha256(self) -> str | None:
        return self.previous

    def save(self, sha256: str, source_key: str) -> None:
        self.previous, self.key = sha256, source_key


class FakeTable:
    name = "fake table"

    def __init__(self):
        self.replaced: list[pd.DataFrame] = []

    def replace(self, df: pd.DataFrame) -> None:
        self.replaced.append(df)


@pytest.fixture
def files(tmp_path) -> DatasetFiles:
    files = DatasetFiles(ObjectStore(LocalFileSystem(auto_mkdir=True), root=str(tmp_path)), "raw", "import")
    files.ensure_buckets()
    return files


def test_first_download_is_a_change(files):
    result = extract.run(FakeSource(), files, FakeState(), RAW_SOURCE_KEY)

    assert result.changed
    assert result.sha256 == hashlib.sha256(PAYLOAD).hexdigest()


def test_unchanged_download_stays_in_the_raw_bucket(files):
    """A forced rerun transforms the current snapshot, so it must not be deleted."""
    state = FakeState(previous=hashlib.sha256(PAYLOAD).hexdigest())

    result = extract.run(FakeSource(), files, state, RAW_SOURCE_KEY)

    assert not result.changed
    assert files.raw_sha256(RAW_SOURCE_KEY) == result.sha256


def test_broken_download_keeps_the_previous_raw_file(files):
    extract.run(FakeSource(), files, FakeState(), RAW_SOURCE_KEY)

    with pytest.raises(ConnectionError):
        extract.run(BrokenSource(), files, FakeState(), RAW_SOURCE_KEY)

    assert files.raw_sha256(RAW_SOURCE_KEY) == hashlib.sha256(PAYLOAD).hexdigest()


def test_no_download_compares_the_raw_file_in_the_bucket(files):
    """The backfill: an older version restored in the raw bucket is processed instead of the source."""
    with files.open_raw_for_writing(RAW_SOURCE_KEY) as raw:
        raw.write(b"restored older snapshot")
    published = FakeState(previous=hashlib.sha256(PAYLOAD).hexdigest())

    result = extract.run(BrokenSource(), files, published, RAW_SOURCE_KEY, download=False)

    assert result == extract.DownloadResult(
        changed=True, sha256=hashlib.sha256(b"restored older snapshot").hexdigest(), size_bytes=23
    )
    assert not extract.run(BrokenSource(), files, FakeState(result.sha256), RAW_SOURCE_KEY, download=False).changed


def test_load_saves_the_raw_hash_that_extract_compares(files):
    state = FakeState()
    extract.run(FakeSource(), files, state, RAW_SOURCE_KEY)
    files.write_import(IMPORT_SOURCE_KEY, pd.DataFrame({"pfas_sum": [1.0]}))
    files.write_import(FACILITY_TOKENS_KEY, pd.DataFrame({"location_id": [0]}))
    features, tokens = FakeTable(), FakeTable()

    load.run(files, Publication(features, tokens, state))  # pyright: ignore[reportArgumentType]

    assert (len(features.replaced), len(tokens.replaced)) == (1, 1)
    assert state.key == RAW_SOURCE_KEY
    assert not extract.run(FakeSource(), files, state, RAW_SOURCE_KEY).changed
    assert extract.run(FakeSource(b"next month"), files, state, RAW_SOURCE_KEY).changed
