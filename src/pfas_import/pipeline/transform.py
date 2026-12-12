"""`pfas_import transform`: turn the latest raw download into the feature files in the import bucket.

- reads raw/last_download.parquet from the data lake, only the columns and rows (mainland France) it needs,
  with each batch's `pfas_values` text replaced by the substance count
- extracts the features, the facility tokens, the facilities and the locations, all with the
  `publication_date` of this run, and writes them to import/last_import.parquet,
  last_facility_tokens.parquet, last_facilities.parquet and last_locations.parquet
- reads the raw file a second time, only `pfas_values`, for the substances of the published measurements
  (one row per sample and chemical, last_substances.parquet): the ~19 million parsed rows would not
  fit next to the first pass in the 2 GB of a pipeline step

Whether to transform at all is decided by `extract` (source changed) and the Kestra flow (or its `force`
input), so a manual `pfas_import transform` always transforms.
"""
import datetime as dt
import logging
import time
from dataclasses import dataclass

import numpy as np
import pandas as pd

from pfas_import.domain.features import (
    RAW_COLUMNS,
    SAMPLE_ID_COLUMN,
    RawBatchPreparer,
    SubstanceBatches,
    transform_all,
)
from pfas_import.repository.files import (
    FACILITIES_KEY,
    FACILITY_TOKENS_KEY,
    LOCATIONS_KEY,
    SUBSTANCES_KEY,
    DatasetFiles,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TransformResult:
    publication_date: str
    rows: int
    token_rows: int
    facility_rows: int
    location_rows: int
    substance_rows: int


def run(
    files: DatasetFiles,
    raw_source_file: str,
    target_file: str,
    tokens_file: str = FACILITY_TOKENS_KEY,
) -> TransformResult:
    """Read, transform and write the latest downloaded dataset."""
    started_at = time.monotonic()

    logger.info("========== process_dataset started ==========")
    logger.info("Source object: %s", files.raw_url(raw_source_file))

    raw_df = files.read_raw(raw_source_file, columns=RAW_COLUMNS, batch_filter=RawBatchPreparer())
    logger.info("Available: %s rows", len(raw_df))

    logger.info("Starting feature transformation")
    transform_started_at = time.monotonic()

    publication_date = dt.datetime.now(dt.UTC).date()
    output = transform_all(raw_df, publication_date)
    feature_df, tokens_df = output.features, output.facility_tokens
    facility_rows, location_rows = len(output.facilities), len(output.locations)

    logger.info(
        "Feature transformation completed: %s rows, %s columns, %s facility tokens in %.1f s",
        len(feature_df),
        len(feature_df.columns),
        len(tokens_df),
        time.monotonic() - transform_started_at,
    )

    # Release the raw DataFrame before writing the feature files.
    del raw_df

    files.write_import(target_file, feature_df)
    files.write_import(tokens_file, tokens_df)
    files.write_import(FACILITIES_KEY, output.facilities)
    files.write_import(LOCATIONS_KEY, output.locations)

    rows, token_rows = len(feature_df), len(tokens_df)
    published_ids = feature_df[SAMPLE_ID_COLUMN].to_numpy().copy()
    # The frames of the first pass are released, the second pass needs the memory.
    del feature_df, tokens_df, output

    substances = substance_table(files, raw_source_file, published_ids, publication_date)
    files.write_import(SUBSTANCES_KEY, substances)
    substance_rows = len(substances)

    logger.info(
        "========== process_dataset finished successfully: "
        "%s rows, %s substance rows in %.1f s ==========",
        rows,
        substance_rows,
        time.monotonic() - started_at,
    )

    return TransformResult(
        publication_date=publication_date.isoformat(),
        rows=rows,
        token_rows=token_rows,
        facility_rows=facility_rows,
        location_rows=location_rows,
        substance_rows=substance_rows,
    )


def substance_table(
    files: DatasetFiles, raw_source_file: str, published_ids: np.ndarray, publication_date: dt.date
) -> pd.DataFrame:
    """The second pass over the raw file: the substances of the published samples, numbered like the first."""
    started_at = time.monotonic()
    batches = SubstanceBatches(published_ids)
    coded = files.read_raw(raw_source_file, columns=["pfas_values"], batch_filter=batches)
    table = batches.table(coded, publication_date)
    logger.info("Substances: %s rows in %.1f s", len(table), time.monotonic() - started_at)
    return table
