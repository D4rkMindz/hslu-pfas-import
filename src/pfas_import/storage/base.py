"""The contract of a feature store: where `pipeline/load.py` publishes the features and
`verification/verify.py` reads them back. `repository/factory.py` picks the backend (TARGET)."""
import datetime as dt
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import pandas as pd

from pfas_import.domain.sql_dialect import Dialect


@dataclass(frozen=True)
class Layout:
    """How BigQuery stores a table, chosen from its expected queries (README, "Partitioning and clustering").
    PostgreSQL ignores it."""

    partition_by: str | None = None  # a DATE, DATETIME or TIMESTAMP column
    partition_unit: Literal["DAY", "YEAR"] = "DAY"
    cluster_by: tuple[str, ...] = ()


NO_LAYOUT = Layout()


class FeatureStore(ABC):
    dialect: Dialect

    @abstractmethod
    def describe(self, table: str) -> str:
        """Human-readable table name for the log."""

    @abstractmethod
    def table_sql(self, table: str) -> str:
        """Table reference to use in SQL."""

    @abstractmethod
    def columns(self, table: str) -> list[str]:
        """Column names in table order; empty if the table does not exist."""

    @abstractmethod
    def query(self, sql: str) -> list[Sequence[Any]]: ...

    @abstractmethod
    def replace(self, table: str, df: pd.DataFrame, layout: Layout = NO_LAYOUT) -> None:
        """Replace `table` with `df` atomically: a failure leaves the previous table intact."""

    @abstractmethod
    def replace_partition(
        self, table: str, df: pd.DataFrame, column: str, value: dt.date, layout: Layout = NO_LAYOUT
    ) -> None:
        """Replace the rows of `table` where `column` = `value` with `df` (all its rows have that value)
        atomically; the other rows stay. Creates the table, partitioned by `column` per day, if it is
        missing. Columns new in `df` are added; columns missing in `df` are NULL in its rows."""
