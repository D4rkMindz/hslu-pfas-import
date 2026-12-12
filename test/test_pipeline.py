"""The steps extract and load against a local object store: change detection compares the same hash that
`load` saves, so an unchanged source is detected after a publication."""
import datetime as dt
import hashlib
from contextlib import contextmanager, nullcontext

import pandas as pd
import pytest
from fsspec.implementations.local import LocalFileSystem

from pfas_import.pipeline import extract, load
from pfas_import.repository.factory import Publication, PublishedTables
from pfas_import.repository.files import (
    FACILITIES_KEY,
    FACILITY_TOKENS_KEY,
    IMPORT_SOURCE_KEY,
    LOCATIONS_KEY,
    RAW_SOURCE_KEY,
    SUBSTANCES_KEY,
    DatasetFiles,
)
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

    def save(self, publication_date, sha256: str, source_key: str, feature_columns) -> None:
        self.previous, self.key = sha256, source_key
        self.publication_date, self.feature_columns = publication_date, list(feature_columns)


class FakeTable:
    name = "fake table"

    def __init__(self):
        self.published: list[pd.DataFrame] = []

    def publish(self, df: pd.DataFrame) -> None:
        self.published.append(df)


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


def test_load_publishes_every_table_and_records_the_publication(files):
    """The record holds the raw hash that extract compares."""
    state = FakeState()
    extract.run(FakeSource(), files, state, RAW_SOURCE_KEY)
    day = dt.date(2026, 12, 1)
    for key, column in (
        (IMPORT_SOURCE_KEY, "pfas_sum"), (FACILITY_TOKENS_KEY, "rank"), (FACILITIES_KEY, "facility_id"),
        (LOCATIONS_KEY, "location_id"), (SUBSTANCES_KEY, "sample_id"),
    ):
        files.write_import(key, pd.DataFrame({"publication_date": [day], column: [1]}))
    tables = PublishedTables(FakeTable(), FakeTable(), FakeTable(), FakeTable(), FakeTable(), FakeTable())  # pyright: ignore[reportArgumentType]

    load.run(files, Publication(tables, state))  # pyright: ignore[reportArgumentType]

    published = [t.published for t in (tables.features, tables.facility_tokens, tables.facilities, tables.locations, tables.substances)]
    assert [len(p) for p in published] == [1, 1, 1, 1, 1]
    assert published[2][0].columns.tolist() == ["publication_date", "facility_id"]
    assert (state.publication_date, state.key, state.feature_columns) == (
        day, RAW_SOURCE_KEY, ["publication_date", "pfas_sum"]
    )
    assert not extract.run(FakeSource(), files, state, RAW_SOURCE_KEY).changed
    assert extract.run(FakeSource(b"next month"), files, state, RAW_SOURCE_KEY).changed
