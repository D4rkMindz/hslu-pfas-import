"""`pfas_import verify`: checks that the published tables are complete and plausible: the features, the
facility tokens, the facilities and the locations, each current and in its history, and the publication record.

Runs on its own at any time: it reads the four import files and the published tables, nothing else.
Exit code 1 if an error check fails; warnings are only logged.
"""
import datetime as dt
import logging
import time
from collections.abc import Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Protocol

import pandas as pd

from pfas_import.domain.sql_dialect import Dialect
from pfas_import.repository import factory
from pfas_import.repository.files import (
    FACILITIES_KEY,
    FACILITY_TOKENS_KEY,
    IMPORT_SOURCE_KEY,
    LOCATIONS_KEY,
    SUBSTANCES_KEY,
)
from pfas_import.verification import checks
from pfas_import.verification.checks import CheckResult, Severity

logger = logging.getLogger(__name__)


class PublishedTable(Protocol):
    dialect: Dialect
    name: str  # human-readable table name for the log
    table_sql: str  # table reference to use in SQL

    def columns(self) -> list[str]:
        """Column names in table order; empty if the table does not exist."""
        ...

    def query(self, sql: str) -> list[Sequence[Any]]: ...

    def history(self) -> PublishedTable:
        """The table with every publication."""
        ...


@dataclass(frozen=True)
class VerifyResult:
    checks: int
    passed: int
    warnings: int
    errors: int

    @property
    def exit_code(self) -> int:
        """0 all error checks passed, 1 at least one failed."""
        return 1 if self.errors else 0


class PublishedTables(Protocol):
    features: PublishedTable
    facility_tokens: PublishedTable
    facilities: PublishedTable
    locations: PublishedTable
    substances: PublishedTable
    publications: PublishedTable


def open_targets() -> AbstractContextManager[PublishedTables]:
    """The published tables of TARGET: PostgreSQL (local) or BigQuery (cloud)."""
    return factory.published_tables()


def read_import_file(source_file: str) -> pd.DataFrame:
    files = factory.dataset_files()
    logger.info("Reading import file %s", files.import_url(source_file))
    return files.read_import(source_file)


def _today(today: dt.date | None) -> dt.date:
    return today or dt.datetime.now(dt.UTC).date()


def _reconcile(
    target: PublishedTable, source: str, table_columns: list[str], expected: pd.DataFrame, label: str = ""
) -> list[CheckResult]:
    """Reconciliation of `source` (the table or one publication of its history) with the import file."""
    file_columns = [str(c) for c in expected.columns]
    common = [c for c in file_columns if c in table_columns]
    numeric = [c for c in checks.numeric_columns(expected) if c in common]
    row = target.query(checks.reconciliation_sql(source, common, numeric, target.dialect))[0]
    return checks.compare(
        file_columns,
        table_columns,
        checks.file_aggregates(expected, common, numeric),
        checks.table_aggregates(row, common, numeric),
        label=label,
    )


def _exists(target: PublishedTable, columns: list[str], label: str) -> CheckResult:
    return CheckResult(f"{label}published table exists", Severity.ERROR, 0 if columns else 1,
                       "" if columns else f"{target.name} not found")


def run(
    target: PublishedTable, expected: pd.DataFrame, today: dt.date | None = None, locations_table_sql: str | None = None
) -> list[CheckResult]:
    """All checks of `target` against the import file content `expected`; with `locations_table_sql`, also
    that every location_id exists in the location table."""
    table_columns = target.columns()
    if not table_columns:
        return [_exists(target, table_columns, "")]

    results = [_exists(target, table_columns, "")]
    results += checks.check_schema(table_columns)
    results += _reconcile(target, target.table_sql, table_columns, expected)
    results += checks.rule_results(
        target.query(checks.rule_checks_sql(target.table_sql, table_columns, target.dialect, _today(today)))
    )
    if locations_table_sql and "location_id" in table_columns:
        results += checks.rule_results(target.query(checks.references_sql(
            target.table_sql, "location_id", locations_table_sql, target.dialect,
            "every location_id exists in the location table",
        )))
    return results


def run_tokens(
    target: PublishedTable, expected: pd.DataFrame, features_table_sql: str, facilities_table_sql: str | None = None
) -> list[CheckResult]:
    """All checks of the facility token table `target` against its import file content `expected`."""
    label = checks.TOKEN_LABEL
    table_columns = target.columns()
    if not table_columns:
        return [_exists(target, table_columns, label)]

    results = [_exists(target, table_columns, label)]
    results += checks.check_token_schema(table_columns)
    results += _reconcile(target, target.table_sql, table_columns, expected, label)

    rules_sql = checks.token_rule_checks_sql(
        target.table_sql, features_table_sql, table_columns, target.dialect, facilities_table_sql
    )
    if rules_sql:
        results += checks.rule_results(target.query(rules_sql))
    return results


def run_dimension(
    target: PublishedTable,
    expected: pd.DataFrame,
    label: str,
    key: str,
    required: Sequence[str],
    not_null: Sequence[str],
) -> list[CheckResult]:
    """All checks of a dimension table (facilities, locations) against its import file content `expected`."""
    table_columns = target.columns()
    if not table_columns:
        return [_exists(target, table_columns, label)]

    results = [_exists(target, table_columns, label)]
    results += checks.check_columns(table_columns, required, label)
    results += _reconcile(target, target.table_sql, table_columns, expected, label)
    rules_sql = checks.dimension_rule_checks_sql(target.table_sql, table_columns, target.dialect, label, key, not_null)
    if rules_sql:
        results += checks.rule_results(target.query(rules_sql))
    return results


def run_substances(target: PublishedTable, expected: pd.DataFrame, features_table_sql: str) -> list[CheckResult]:
    """All checks of the substance table `target` against its import file content `expected`: no key of its
    own (a sample has many rows), so the dimension checks without a key, and every sample_id is a feature row."""
    label = checks.SUBSTANCE_LABEL
    results = run_dimension(
        target, expected, label, "", checks.SUBSTANCE_COLUMNS, checks.SUBSTANCE_NOT_NULL_COLUMNS
    )
    if "sample_id" in target.columns():
        results += checks.rule_results(target.query(checks.references_sql(
            target.table_sql, "sample_id", features_table_sql, target.dialect,
            f"{label}every sample_id exists in the feature table",
        )))
    return results


def run_history(target: PublishedTable, expected: pd.DataFrame, label: str) -> list[CheckResult]:
    """The publication of the import file in the history of `target` equals the file. The history may have
    more columns: those of earlier publications."""
    history = target.history()
    label = f"{label}{checks.HISTORY_LABEL}"
    history_columns = history.columns()
    if not history_columns:
        return [_exists(history, history_columns, label)]

    file_columns = [str(c) for c in expected.columns]
    publication_date = expected[checks.PUBLICATION_DATE].iloc[0]
    return [_exists(history, history_columns, label)] + _reconcile(
        history,
        checks.publication_sql(history.table_sql, publication_date),
        [c for c in history_columns if c in file_columns],
        expected,
        label,
    )


def run_publications(target: PublishedTable, features: pd.DataFrame) -> list[CheckResult]:
    """The publication of the feature file is recorded; its feature columns are compared with the previous one."""
    label = checks.PUBLICATIONS_LABEL
    columns = target.columns()
    if not columns:
        return [_exists(target, columns, label)]

    publication_date = features[checks.PUBLICATION_DATE].iloc[0]
    recorded = int(target.query(checks.publication_recorded_sql(target.table_sql, publication_date))[0][0])
    previous = target.query(checks.previous_columns_sql(target.table_sql, publication_date))
    return [
        _exists(target, columns, label),
        CheckResult(
            f"{label}the publication of the import files is recorded",
            Severity.ERROR,
            0 if recorded == 1 else 1,
            "" if recorded == 1 else f"{recorded} rows for {publication_date}",
        ),
        checks.compare_columns_with_previous([str(c) for c in features.columns], previous[0][0] if previous else None),
    ]


def report(results: list[CheckResult]) -> tuple[int, int]:
    """Log one line per check and a summary; returns (errors, warnings)."""
    for result in results:
        line = f"{result.status}  {result.check}"
        if not result.passed:
            line += f"  ({result.failures}{': ' + result.detail if result.detail else ''})"
        elif result.detail:
            line += f"  ({result.detail})"

        if result.passed:
            logger.info(line)
        elif result.severity is Severity.ERROR:
            logger.error(line)
        else:
            logger.warning(line)

    passed = sum(r.passed for r in results)
    errors = sum(not r.passed and r.severity is Severity.ERROR for r in results)
    warnings = sum(not r.passed and r.severity is Severity.WARNING for r in results)
    logger.info("%s of %s checks passed, %s warnings, %s errors", passed, len(results), warnings, errors)
    return errors, warnings


def print_sql(today: dt.date | None = None) -> int:
    """Print the SQL of the rule checks (e.g. for pgAdmin) and run nothing. Returns the exit code."""
    # stdout must only hold the SQL here.
    logging.disable(logging.INFO)

    with open_targets() as published:
        features, tokens = published.features, published.facility_tokens
        # The rule checks depend on the columns (tier-2 prefixes), so they are read from the table.
        columns = features.columns()
        if not columns:
            logger.error("%s not found", features.name)
            return 1
        print(checks.rule_checks_sql(features.table_sql, columns, features.dialect, _today(today)) + ";")

        token_columns = tokens.columns()
        if not token_columns:
            logger.error("%s not found", tokens.name)
            return 1
        print(checks.token_rule_checks_sql(
            tokens.table_sql, features.table_sql, token_columns, tokens.dialect, published.facilities.table_sql
        ) + ";")
        for table, label, key, not_null in _dimensions(published):
            if dimension_columns := table.columns():
                print(checks.dimension_rule_checks_sql(
                    table.table_sql, dimension_columns, table.dialect, label, key, not_null
                ) + ";")
        return 0


def _dimensions(published: PublishedTables) -> list[tuple[PublishedTable, str, str, tuple[str, ...]]]:
    return [
        (published.facilities, checks.FACILITY_LABEL, "facility_id", checks.FACILITY_NOT_NULL_COLUMNS),
        (published.locations, checks.LOCATION_LABEL, "location_id", checks.LOCATION_NOT_NULL_COLUMNS),
    ]


def main(
    source_file: str = IMPORT_SOURCE_KEY,
    tokens_file: str = FACILITY_TOKENS_KEY,
    today: dt.date | None = None,
) -> VerifyResult:
    started_at = time.monotonic()

    with open_targets() as published:
        features, tokens = published.features, published.facility_tokens
        facilities, locations = published.facilities, published.locations

        expected = read_import_file(source_file)
        logger.info("Verifying %s against %s (%s rows)", features.name, source_file, len(expected))
        results = run(features, expected, today, locations.table_sql)
        results += run_history(features, expected, "")
        results += run_publications(published.publications, expected)
        # One import file in memory at a time: the substances (~19 million rows) next to the others exceed
        # the 2 GB of a pipeline step.
        del expected

        expected_tokens = read_import_file(tokens_file)
        logger.info("Verifying %s against %s (%s rows)", tokens.name, tokens_file, len(expected_tokens))
        results += run_tokens(tokens, expected_tokens, features.table_sql, facilities.table_sql)
        results += run_history(tokens, expected_tokens, checks.TOKEN_LABEL)
        del expected_tokens

        for (table, label, key, not_null), key_file, required in zip(
            _dimensions(published),
            (FACILITIES_KEY, LOCATIONS_KEY),
            (checks.FACILITY_COLUMNS, checks.LOCATION_COLUMNS),
            strict=True,
        ):
            expected_dimension = read_import_file(key_file)
            logger.info("Verifying %s against %s (%s rows)", table.name, key_file, len(expected_dimension))
            results += run_dimension(table, expected_dimension, label, key, required, not_null)
            results += run_history(table, expected_dimension, label)
            del expected_dimension

        expected_substances = read_import_file(SUBSTANCES_KEY)
        logger.info(
            "Verifying %s against %s (%s rows)", published.substances.name, SUBSTANCES_KEY, len(expected_substances)
        )
        results += run_substances(published.substances, expected_substances, features.table_sql)
        results += run_history(published.substances, expected_substances, checks.SUBSTANCE_LABEL)

    errors, warnings = report(results)
    logger.info("Verification finished in %.1f s", time.monotonic() - started_at)
    return VerifyResult(
        checks=len(results),
        passed=sum(r.passed for r in results),
        warnings=warnings,
        errors=errors,
    )
