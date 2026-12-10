"""`pfas_import transform`: turn the latest raw download into the feature files in the import bucket.

- reads raw/last_download.parquet from the data lake, only the columns and rows (mainland France) it needs
- extracts the features and the facility tokens and writes them to import/last_import.parquet and
  import/last_facility_tokens.parquet

Whether to transform at all is decided by `extract` (source changed) and the Kestra flow (or its `force`
input), so a manual `pfas_import transform` always transforms.
"""
import logging
import time
from dataclasses import dataclass

from pfas_import.domain.features import RAW_COLUMNS, filter_mainland_france, transform_all
from pfas_import.repository.files import FACILITY_TOKENS_KEY, DatasetFiles

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TransformResult:
    rows: int
    token_rows: int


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

    raw_df = files.read_raw(raw_source_file, columns=RAW_COLUMNS, batch_filter=filter_mainland_france)
    logger.info("Available: %s rows", len(raw_df))

    logger.info("Starting feature transformation")
    transform_started_at = time.monotonic()

    output = transform_all(raw_df)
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

    logger.info(
        "========== process_dataset finished successfully: "
        "%s rows in %.1f s ==========",
        len(feature_df),
        time.monotonic() - started_at,
    )

    return TransformResult(rows=len(feature_df), token_rows=len(tokens_df))
