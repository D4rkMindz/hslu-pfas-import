"""`pfas_import load`: publish the five import files and record the publication in the store TARGET selects.

Each table is added to its history (`<table>_history`, the partition of its `publication_date`) and
replaces the current table (`repository/features.py`). The publication (`pfas_publications`) is recorded
last: it holds the hash of the raw file the tables were made from, the same hash `extract` compares, so an
unchanged source skips `transform` and `load` next time.

PostgreSQL writes everything in one transaction. BigQuery has none spanning tables, so a failure in between
only means the next run publishes again, replacing the same publication (`repository/ingestion_state.py`).
"""
import logging
import time

from pfas_import.domain.features import PUBLICATION_DATE_COLUMN
from pfas_import.repository.factory import Publication
from pfas_import.repository.files import (
    FACILITIES_KEY,
    FACILITY_TOKENS_KEY,
    IMPORT_SOURCE_KEY,
    LOCATIONS_KEY,
    RAW_SOURCE_KEY,
    SUBSTANCES_KEY,
    DatasetFiles,
)

logger = logging.getLogger(__name__)


def run(
    files: DatasetFiles,
    publication: Publication,
    import_file: str = IMPORT_SOURCE_KEY,
    tokens_file: str = FACILITY_TOKENS_KEY,
    raw_file: str = RAW_SOURCE_KEY,
) -> None:
    published = publication.tables
    feature_df = files.read_import(import_file)
    publication_date = feature_df[PUBLICATION_DATE_COLUMN].iloc[0]
    feature_columns = [str(c) for c in feature_df.columns]
    others = [
        (published.facility_tokens, tokens_file),
        (published.facilities, FACILITIES_KEY),
        (published.locations, LOCATIONS_KEY),
        (published.substances, SUBSTANCES_KEY),
    ]
    names = [published.features.name] + [table.name for table, _ in others]
    logger.info("Starting publication %s to %s", publication_date, ", ".join(names))

    source_sha256 = files.raw_sha256(raw_file)

    transaction_started_at = time.monotonic()
    with publication.state.transaction():
        published.features.publish(feature_df)
        del feature_df
        # One table in memory at a time: all five together (~1.7 GB, the substances ~19 million rows of it)
        # exceed the 2 GB of a pipeline step.
        for table, key in others:
            table.publish(files.read_import(key))
        publication.state.save(publication_date, source_sha256, raw_file, feature_columns)

    logger.info(
        "Publication %s committed successfully in %.1f s",
        publication_date,
        time.monotonic() - transaction_started_at,
    )
