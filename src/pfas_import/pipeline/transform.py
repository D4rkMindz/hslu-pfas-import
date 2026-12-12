"""`pfas_import transform`: turn the latest raw download into the feature files in the import bucket.

- reads raw/last_download.parquet from the data lake, only the columns and rows (mainland France) it needs,
  with each batch's `pfas_values` text replaced by the substance count
- extracts the features, the facility tokens, the facilities and the locations, all with the
  `publication_date` of this run, and writes them to import/last_import.parquet,
  last_facility_tokens.parquet, last_facilities.parquet and last_locations.parquet

Whether to transform at all is decided by `extract` (source changed) and the Kestra flow (or its `force`
input), so a manual `pfas_import transform` always transforms.
"""
import datetime as dt
import logging
import time
from dataclasses import dataclass

from pfas_import.domain.features import RAW_COLUMNS, prepare_raw_batch, transform_all
from pfas_import.repository.files import FACILITIES_KEY, FACILITY_TOKENS_KEY, LOCATIONS_KEY, DatasetFiles

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TransformResult:
    publication_date: str
    rows: int
    token_rows: int
    facility_rows: int
    location_rows: int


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

    raw_df = files.read_raw(raw_source_file, columns=RAW_COLUMNS, batch_filter=prepare_raw_batch)
    logger.info("Available: %s rows", len(raw_df))

    logger.info("Starting feature transformation")
    transform_started_at = time.monotonic()

    publication_date = dt.datetime.now(dt.UTC).date()
    output = transform_all(raw_df, publication_date)
    feature_df, tokens_df = output.features, output.facility_tokens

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

    logger.info(
        "========== process_dataset finished successfully: "
        "%s rows in %.1f s ==========",
        len(feature_df),
        time.monotonic() - started_at,
    )

    return TransformResult(
        publication_date=publication_date.isoformat(),
        rows=len(feature_df),
        token_rows=len(tokens_df),
        facility_rows=len(output.facilities),
        location_rows=len(output.locations),
    )
