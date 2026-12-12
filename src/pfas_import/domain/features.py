"""Implements the whole data transformation process.

`transform_all` builds the four published tables from the raw dataset, each with the `publication_date` of
the run as its first column (`substance_table` builds the fifth, in a second pass over the raw file):

- `features` (pfas_features, the fact table): one row per measurement with the nearest-source distances and
  band counts per source group, plus `year` and `location_id`
- `facility_tokens` (pfas_facility_tokens, a bridge): one row per (location, rank) for the K_FACILITIES
  nearest facilities within MAX_FACILITY_KM, with their `facility_id`; the input of the facility transformer
  in `pfas_trace`
- `facilities` (pfas_facilities, a dimension): one row per PFAS source facility, key `facility_id`
- `locations` (pfas_locations, a dimension): one row per measurement location, key `location_id`, with the
  proximity features (they depend on the place only)
- `substances` (pfas_substances): one row per (`sample_id`, `substance`) its lab analysed, with the detected
  `value` (0 when not detected) and `detected`; `sample_id` is the row number of the measurement in the raw
  file and also a column of `features`, so a model can learn each chemical separately

`FacilityIndex` turns any point into the same features and tokens, so `pfas_trace` can serve places
without a measurement. `transform` returns only the features, for callers that need just that table.
"""
import datetime as dt
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Literal

import numpy as np
import pandas as pd
from sklearn.neighbors import BallTree

from pfas_import.domain.errors import EmptySourceGroupPrefix, SourceGroupCollision

logger = logging.getLogger(__name__)

EARTH_RADIUS_KM: float = 6371.0088
BATCH_SIZE: int = 10_000
# The first 5 km are split into 0-1, 1-2 and 2-5 km, so a cluster right next to a measurement stands out.
COUNT_BANDS_KM: tuple[tuple[float, float], ...] = (
    (0.0, 1.0),
    (1.0, 2.0),
    (2.0, 5.0),
    (5.0, 25.0),
    (25.0, 50.0),
)
# Density of a source group around a point: the sum of exp(-d / DENSITY_SCALE_KM) over its sources within
# DENSITY_RADIUS_KM (beyond it a source would add less than exp(-5) = 0.007). Ten sources at 0.5 km score
# 7.8, ten at 4.9 km 0.9, where the 0-5 km count gives 10 for both.
DENSITY_SCALE_KM: float = 2.0
DENSITY_RADIUS_KM: float = 10.0
DENSITY_SUFFIX: str = f"density_{DENSITY_SCALE_KM:g}km"
assert DENSITY_RADIUS_KM <= COUNT_BANDS_KM[-1][1], "FacilityIndex.features reads the density from the band query"
# Mainland France including Corsica. Drops the overseas departments (Guadeloupe, Martinique,
# French Guiana, Réunion, Mayotte) and a few mainland records with broken coordinates.
MAINLAND_FRANCE_LAT: tuple[float, float] = (41.3, 51.1)
MAINLAND_FRANCE_LON: tuple[float, float] = (-5.2, 9.6)
# PostgreSQL's identifier limit minus the longest feature suffix (`_count_25_50km`).
POSTGRES_MAX_IDENTIFIER_LENGTH: int = 63
MAX_PREFIX_LENGTH: int = POSTGRES_MAX_IDENTIFIER_LENGTH - max(
    len(f"_count_{lower:g}_{upper:g}km") for lower, upper in COUNT_BANDS_KM
)
NOT_ELSEWHERE_CLASSIFIED: str = "_n_e_c"
MEASUREMENT_COLUMNS: list[str] = [
    "date", "year", "lat", "lon", "name", "city", "pfas_sum", "matrix", "unit", "type", "sector", "dataset_name",
]
LOCATION_ID_COLUMN: str = "location_id"
FACILITY_ID_COLUMN: str = "facility_id"
# The key of a publication: every row of every published table carries the day of its transform run.
PUBLICATION_DATE_COLUMN: str = "publication_date"
# The raw columns transform_all reads. The others are mostly free text (details, pfas_values, source_text)
# that took ~3 GB in memory and got the task OOM-killed.
# `pfas_values` is the exception: `RawBatchPreparer` replaces it per read batch by its count, so its text
# never stays in memory.
RAW_COLUMNS: list[str] = ["category", "country", *MEASUREMENT_COLUMNS, "pfas_values"]
SUBSTANCE_COUNT_COLUMN: str = "n_substances"
# The row number of a measurement in the whole raw file (0-based, before any filtering): unique within a
# publication, the key of `pfas_substances`.
SAMPLE_ID_COLUMN: str = "sample_id"
SUBSTANCE_COLUMN: str = "substance"
SUBSTANCE_VALUE_COLUMN: str = "value"
SUBSTANCE_DETECTED_COLUMN: str = "detected"
_NON_DETECT_COLUMN: str = "_lists_non_detect"
# Below this share of samples listing a non-detect, a dataset's lists may hold only detected substances, so
# the count would leak the result.
MIN_NON_DETECT_SHARE: float = 0.9
# Per-measurement columns that are not source columns.
DERIVED_MEASUREMENT_COLUMNS: list[str] = [SAMPLE_ID_COLUMN, SUBSTANCE_COUNT_COLUMN, "month"]

# Facility tokens: the K nearest facilities of a measurement location, up to MAX_FACILITY_KM away.
# With K=32 the median location keeps all facilities within 50 km (median count 17, p90 51).
K_FACILITIES: int = 32
MAX_FACILITY_KM: float = 100.0
PRODUCER_CATEGORY: str = "PFAS production facility"
USER_CATEGORY: str = "Known PFAS user"
PRESUMPTIVE_CATEGORY: str = "Presumptive"
# Token groups of the tier-1 categories; presumptive facilities use their tier-2 prefix.
TIER1_GROUPS: dict[str, str] = {PRODUCER_CATEGORY: "producer", USER_CATEGORY: "user"}
FACILITY_TOKEN_COLUMNS: list[str] = [
    LOCATION_ID_COLUMN, "rank", "source_group", "category", "type",
    "distance_km", "bearing_sin", "bearing_cos", FACILITY_ID_COLUMN,
]
# Sorted by these, so ties in distance always resolve to the same facility order and `facility_id`.
FACILITY_SORT_COLUMNS: list[str] = ["lat", "lon", "source_group", "category", "type"]
FACILITY_COLUMNS: list[str] = [FACILITY_ID_COLUMN, *FACILITY_SORT_COLUMNS, "sector", "name", "city"]


@dataclass(frozen=True)
class TransformOutput:
    """The published tables of one transform run: features, tokens and locations share `location_id`,
    tokens and facilities `facility_id`. Both ids are only stable within one publication."""

    features: pd.DataFrame
    facility_tokens: pd.DataFrame
    facilities: pd.DataFrame
    locations: pd.DataFrame


def filter_mainland_france(df: pd.DataFrame) -> pd.DataFrame:
    """Keep measurements and sources inside mainland France (incl. Corsica); also used per read batch."""
    is_france: pd.Series = df["country"] == "France"
    lat: pd.Series = pd.to_numeric(df["lat"], errors="coerce")
    lon: pd.Series = pd.to_numeric(df["lon"], errors="coerce")
    inside: pd.Series = (
            is_france
            & lat.between(*MAINLAND_FRANCE_LAT)
            & lon.between(*MAINLAND_FRANCE_LON)
    )
    return df.loc[inside]


def add_substance_counts(df: pd.DataFrame) -> pd.DataFrame:
    """Replace `pfas_values` (JSON list of substances) by `n_substances` (entries, detected or not; NA when
    missing or invalid) and `_lists_non_detect` (any entry has `less_than`)."""
    texts = df["pfas_values"] if "pfas_values" in df.columns else pd.Series(pd.NA, index=df.index)
    counts: list = []
    non_detects: list[bool] = []
    for text in texts:
        try:
            entries = json.loads(text)
        except (TypeError, ValueError):
            entries = None
        if not isinstance(entries, list):
            counts.append(pd.NA)
            non_detects.append(False)
            continue
        counts.append(len(entries))
        non_detects.append(any(isinstance(e, dict) and e.get("less_than") is not None for e in entries))
    result = df.drop(columns=["pfas_values"], errors="ignore")
    result[SUBSTANCE_COUNT_COLUMN] = pd.array(counts, dtype="Int16")
    result[_NON_DETECT_COLUMN] = non_detects
    return result


class _RowNumbering:
    """Numbers the rows of consecutive raw batches with a running offset, so a row has the same `sample_id`
    in every pass over the file. Call `number` on each batch, in file order, before any filtering."""

    def __init__(self) -> None:
        self._next_row = 0

    def number(self, df: pd.DataFrame) -> pd.DataFrame:
        first = self._next_row
        self._next_row += len(df)
        return df.assign(**{SAMPLE_ID_COLUMN: np.arange(first, self._next_row, dtype=np.int64)})


class RawBatchPreparer(_RowNumbering):
    """The batch filter of the transform step: numbers the rows, keeps mainland France only and replaces
    `pfas_values` by its counts. Stateful (the row offset), so use one instance per pass over the file."""

    def __call__(self, df: pd.DataFrame) -> pd.DataFrame:
        return add_substance_counts(filter_mainland_france(self.number(df)))


def _detected_value(entry: dict) -> float | None:
    """The detected value of a `pfas_values` entry: numeric, no `less_than`, above 0; else None."""
    value = entry.get("value")
    numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
    return float(value) if numeric and entry.get("less_than") is None and value > 0 else None


def substance_rows(df: pd.DataFrame) -> pd.DataFrame:
    """One row per (sample, substance) of the batch `df` (`sample_id`, `pfas_values`): the sum of the detected
    values (0.0 if none) and whether any entry was detected, so isomers of one substance become one row.
    Invalid JSON and entries without a substance name are skipped."""
    ids: list[int] = []
    names: list[str] = []
    values: list[float] = []
    for sample_id, text in zip(df[SAMPLE_ID_COLUMN], df["pfas_values"]):
        try:
            entries = json.loads(text)
        except (TypeError, ValueError):
            continue
        for entry in entries if isinstance(entries, list) else []:
            name = entry.get("substance") if isinstance(entry, dict) else None
            if isinstance(name, str) and name:
                ids.append(sample_id)
                names.append(name)
                value = _detected_value(entry)
                values.append(-1.0 if value is None else value)  # -1 marks not detected: a detected value is above 0
    rows = pd.DataFrame({
        SAMPLE_ID_COLUMN: np.array(ids, dtype=np.int64), SUBSTANCE_COLUMN: names, SUBSTANCE_VALUE_COLUMN: values,
    })
    rows[SUBSTANCE_DETECTED_COLUMN] = rows[SUBSTANCE_VALUE_COLUMN] > 0
    rows[SUBSTANCE_VALUE_COLUMN] = rows[SUBSTANCE_VALUE_COLUMN].clip(lower=0)
    merged = rows.groupby([SAMPLE_ID_COLUMN, SUBSTANCE_COLUMN], sort=False, as_index=False).agg(
        {SUBSTANCE_VALUE_COLUMN: "sum", SUBSTANCE_DETECTED_COLUMN: "any"}
    )
    merged[SUBSTANCE_VALUE_COLUMN] = merged[SUBSTANCE_VALUE_COLUMN].astype(np.float32)
    return merged


class SubstanceBatches(_RowNumbering):
    """The batch filter of the second pass over the raw file (columns: `pfas_values` only): numbers the rows
    like `RawBatchPreparer`, keeps the samples in `published_ids` and returns their `substance_rows`.

    The substance names are replaced by int32 codes of a growing vocabulary, because concatenating batches of
    strings (~19 million rows) would keep one Python string per row. `table` turns the codes back."""

    def __init__(self, published_ids: np.ndarray) -> None:
        super().__init__()
        self._published_ids = published_ids
        self._codes: dict[str, int] = {}

    def __call__(self, df: pd.DataFrame) -> pd.DataFrame:
        numbered = self.number(df)
        rows = substance_rows(numbered[numbered[SAMPLE_ID_COLUMN].isin(self._published_ids)])
        rows[SUBSTANCE_COLUMN] = np.array(
            [self._codes.setdefault(name, len(self._codes)) for name in rows[SUBSTANCE_COLUMN]], dtype=np.int32
        )
        return rows

    def table(self, coded: pd.DataFrame, publication_date: dt.date) -> pd.DataFrame:
        """The `pfas_substances` table from the concatenated results of `__call__` (which it changes)."""
        # In place: a copy of the 19 million rows would be 0.3 GB more at the peak.
        coded[SUBSTANCE_COLUMN] = pd.Categorical.from_codes(coded[SUBSTANCE_COLUMN], list(self._codes))
        # np.full, not a list: a list of 19 million dates next to the column was 0.15 GB more at the peak.
        coded.insert(0, PUBLICATION_DATE_COLUMN, np.full(len(coded), publication_date, dtype=object))
        return coded


def _normalize_feature_name(value: str) -> str:
    """Convert a source-group name into a readable column-name prefix.

    PostgreSQL silently cuts identifiers to 63 characters, so a prefix that is too long for its
    longest column (`<prefix>_count_25_50km`) is shortened: first the "not elsewhere classified"
    suffix `_n_e_c` is dropped, then it is cut to the maximum length.
    """
    normalized: str = value.lower()
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized)
    normalized = normalized.strip("_")

    if len(normalized) > MAX_PREFIX_LENGTH:
        normalized = normalized.removesuffix(NOT_ELSEWHERE_CLASSIFIED)
        normalized = normalized[:MAX_PREFIX_LENGTH].rstrip("_")

    return normalized


def _get_measurement_coordinates(
        feature_df: pd.DataFrame,
) -> tuple[np.ndarray, np.ndarray]:
    """Return valid measurement indices and coordinates in radians."""

    coordinates: pd.DataFrame = feature_df[
        ["lat", "lon"]
    ].apply(pd.to_numeric, errors="coerce")

    valid_measurements: np.ndarray = (
            coordinates.notna().all(axis=1)
            & coordinates["lat"].between(-90, 90)
            & coordinates["lon"].between(-180, 180)
    ).to_numpy()

    measurement_coords: np.ndarray = np.radians(
        coordinates.to_numpy(dtype=np.float64)
    )

    return valid_measurements, measurement_coords


def _measurements(df: pd.DataFrame) -> pd.DataFrame:
    """The measurement rows with coordinates and a date (MEASUREMENT_COLUMNS), numbered from 0."""
    measurements: pd.Series = df["category"] == "Measurement"
    # A date that doesn't parse counts as missing: the row is dropped instead of failing the whole run.
    has_date: pd.Series = pd.to_datetime(df["date"], errors="coerce").notna()
    unparseable_dates = int((measurements & df["date"].notna() & ~has_date).sum())
    if unparseable_dates:
        logger.warning("Dropping %s measurements with an unparseable date", unparseable_dates)

    valid: pd.Series = measurements & df[["lat", "lon"]].notna().all(axis=1) & has_date
    return df.loc[valid, [*MEASUREMENT_COLUMNS, SAMPLE_ID_COLUMN, SUBSTANCE_COUNT_COLUMN, _NON_DETECT_COLUMN]].copy().reset_index(drop=True)


def _presumptive_with_groups(df: pd.DataFrame, keep_ungrouped: bool = False) -> pd.DataFrame:
    """Presumptive sources with their tier-2 source group in `_source_group`; rows without one are dropped
    unless `keep_ungrouped`."""
    presumptive_df: pd.DataFrame = df.loc[
        df["category"] == PRESUMPTIVE_CATEGORY
        ].copy()

    # Use sector when available; otherwise fall back to type.
    sectors: pd.Series = (
        presumptive_df["sector"]
        .astype("string")
        .str.strip()
    )
    sectors = sectors.mask(sectors == "", pd.NA)

    source_types: pd.Series = (
        presumptive_df["type"]
        .astype("string")
        .str.strip()
    )
    source_types = source_types.mask(source_types == "", pd.NA)

    presumptive_df["_source_group"] = sectors.fillna(source_types)

    if keep_ungrouped:
        return presumptive_df
    return presumptive_df.loc[
        presumptive_df["_source_group"].notna()
    ]


def _tier2_prefixes(presumptive_df: pd.DataFrame) -> dict[str, str]:
    """Map every tier-2 column prefix to its source group; fail on empty prefixes and collisions."""
    group_names: dict[str, str] = {}

    for source_group in sorted(
            presumptive_df["_source_group"].unique().tolist()
    ):
        prefix: str = _normalize_feature_name(str(source_group))

        if not prefix:
            raise EmptySourceGroupPrefix(
                f"Source group {source_group!r} produces an empty prefix."
            )

        if prefix in group_names and group_names[prefix] != source_group:
            raise SourceGroupCollision(
                "Source-group naming collision: "
                f"{group_names[prefix]!r} and {source_group!r} "
                f"both normalize to {prefix!r}."
            )

        group_names[prefix] = str(source_group)

    return group_names


def _compress_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    """Reduces size of dataframe by downcasting numerical columns.

    Args:
        df (pd.DataFrame): DataFrame to compress.

    Returns:
        pd.DataFrame: Compressed DataFrame.
    """

    def _human_readable_size(num_bytes: int) -> str:
        for unit in ['B', 'KB', 'MB', 'GB']:
            if num_bytes < 1024:
                return f"{num_bytes:.2f} {unit}"
            num_bytes //= 1024
        return f"{num_bytes:.2f} TB"

    in_bytes = df.memory_usage(index=True, deep=True).sum()
    logger.info("unoptimized dataframe size: %s", _human_readable_size(int(in_bytes)))

    downcast_types: list[Literal["float", "integer"]] = ["float", "integer"]

    for downcast_type in downcast_types:
        cols: list[str] = list(df.select_dtypes(include=downcast_type).columns)

        for col in cols:
            df[col] = pd.to_numeric(df[col], downcast=downcast_type)

    out_bytes = df.memory_usage(index=True, deep=True).sum()
    reduction_pct = 0.0
    if in_bytes:
        reduction_pct = (1 - (out_bytes / in_bytes)) * 100

    logger.info("optimized dataframe size: %s (-%.2f%%)",
                _human_readable_size(int(out_bytes)), reduction_pct)

    return df


def _add_location_ids(feature_df: pd.DataFrame) -> None:
    """Number the unique (lat, lon) of the measurements 0..n-1 in sorted order (dense rank)."""
    feature_df[LOCATION_ID_COLUMN] = (
        feature_df.groupby(["lat", "lon"], sort=True).ngroup().astype(np.int64)
    )


def facilities_table(mainland_df: pd.DataFrame) -> pd.DataFrame:
    """The pfas_facilities table (FACILITY_COLUMNS): every facility with valid coordinates, `facility_id` =
    row number 0..n-1."""
    df = mainland_df
    tier1 = df.loc[df["category"].isin(list(TIER1_GROUPS))].copy()
    tier1["source_group"] = tier1["category"].map(TIER1_GROUPS)

    # Presumptive facilities without sector and type stay (source_group NA): they count in `presumptive_*`.
    presumptive = _presumptive_with_groups(df, keep_ungrouped=True)
    prefix_of = {group: prefix for prefix, group in _tier2_prefixes(presumptive.dropna(subset=["_source_group"])).items()}
    presumptive["source_group"] = presumptive["_source_group"].map(
        lambda group: prefix_of.get(str(group)) if pd.notna(group) else pd.NA
    )

    facilities = pd.concat([tier1, presumptive], ignore_index=True)
    facilities["lat"] = pd.to_numeric(facilities["lat"], errors="coerce")
    facilities["lon"] = pd.to_numeric(facilities["lon"], errors="coerce")
    valid = (
            facilities["lat"].between(-90, 90)
            & facilities["lon"].between(-180, 180)
    )
    facilities = facilities.loc[valid, FACILITY_COLUMNS[1:]].copy()
    for column in ("source_group", "category", "type", "sector", "name", "city"):
        facilities[column] = facilities[column].astype("string").str.strip()
    facilities = facilities.sort_values(FACILITY_SORT_COLUMNS, kind="mergesort").reset_index(drop=True)
    facilities.insert(0, FACILITY_ID_COLUMN, np.arange(len(facilities), dtype=np.int64))
    return facilities


def _feature_columns(prefix: str) -> list[str]:
    """Distance, band counts and density of a source group, in this order."""
    return [
        f"{prefix}_distance_min",
        *(f"{prefix}_count_{lo:g}_{hi:g}km" for lo, hi in COUNT_BANDS_KM),
        f"{prefix}_{DENSITY_SUFFIX}",
    ]


def _counts_and_density(distances_rad: np.ndarray) -> tuple[list[np.ndarray], np.ndarray]:
    """Band counts (one array per COUNT_BANDS_KM band) and density per point, from `query_radius`'s array of
    distance arrays (radians) up to the last band's outer radius."""
    n = len(distances_rad)
    point = np.repeat(np.arange(n), [len(d) for d in distances_rad])
    flat = np.concatenate(distances_rad)
    # `<=` as in `query_radius`, so a source right at a band border is counted as with count_only=True.
    within = {hi: np.bincount(point[flat <= hi / EARTH_RADIUS_KM], minlength=n) for _, hi in COUNT_BANDS_KM}
    counts = [within[hi] - (within[lo] if i else 0) for i, (lo, hi) in enumerate(COUNT_BANDS_KM)]
    near = flat <= DENSITY_RADIUS_KM / EARTH_RADIUS_KM
    density = np.bincount(point[near], weights=np.exp(-flat[near] * EARTH_RADIUS_KM / DENSITY_SCALE_KM), minlength=n)
    return counts, density


def _tree(facilities: pd.DataFrame) -> BallTree | None:
    if facilities.empty:
        return None
    return BallTree(np.radians(facilities[["lat", "lon"]].to_numpy(dtype=np.float64)), metric="haversine")


@dataclass(frozen=True)
class FacilityIndex:
    """BallTrees over the pfas_facilities table: the one place that turns points into features and tokens."""

    facilities: pd.DataFrame
    _trees: dict[str, BallTree | None] = field(repr=False, compare=False)
    _all_tree: BallTree | None = field(repr=False, compare=False)

    @classmethod
    def build(cls, facilities: pd.DataFrame) -> FacilityIndex:
        group = facilities["source_group"]
        all_presumptive = facilities.loc[facilities["category"] == PRESUMPTIVE_CATEGORY]
        presumptive = all_presumptive.loc[all_presumptive["source_group"].notna()]
        trees: dict[str, BallTree | None] = {
            "producer": _tree(facilities.loc[group == "producer"]),
            "user": _tree(facilities.loc[group == "user"]),
            "presumptive": _tree(all_presumptive),
        }
        # Tier-2 columns follow the sorted source-group names, as before; a group is its sector, else its type.
        names = presumptive["sector"].fillna(presumptive["type"].mask(presumptive["type"] == "", pd.NA))
        by_prefix = dict(zip(presumptive["source_group"], names))
        for prefix in sorted(by_prefix, key=lambda p: str(by_prefix[p])):
            trees[prefix] = _tree(presumptive.loc[presumptive["source_group"] == prefix])
        return cls(facilities=facilities, _trees=trees, _all_tree=_tree(facilities.loc[group.notna()]))

    def features(self, points: pd.DataFrame) -> pd.DataFrame:
        """Nearest-source distance, band counts and density per source group, one row per point (same index).

        float32 distances and densities and int32 counts keep the table small; counts are float32 (NaN) only
        when a point has no valid coordinates.
        """
        valid, coords = _get_measurement_coordinates(points)
        positions = np.flatnonzero(valid)
        count_dtype, count_fill = (np.int32, 0) if valid.all() else (np.float32, np.nan)
        columns: dict[str, np.ndarray] = {}
        for prefix, tree in self._trees.items():
            distance_column, *count_columns, density_column = _feature_columns(prefix)
            columns[distance_column] = np.full(len(points), np.nan, dtype=np.float32)
            for column in count_columns:
                columns[column] = np.full(len(points), count_fill, dtype=count_dtype)
            columns[density_column] = np.full(len(points), np.nan, dtype=np.float32)
            for start in range(0, len(positions), BATCH_SIZE):
                rows = positions[start:start + BATCH_SIZE]
                batch = coords[rows]
                if tree is None:
                    for column in (*count_columns, density_column):
                        columns[column][rows] = 0
                    continue
                columns[distance_column][rows] = tree.query(batch, k=1)[0][:, 0] * EARTH_RADIUS_KM
                # One radius query up to the outer band (it covers DENSITY_RADIUS_KM too) gives counts and density.
                _, nearby = tree.query_radius(batch, r=COUNT_BANDS_KM[-1][1] / EARTH_RADIUS_KM, return_distance=True)
                counts, columns[density_column][rows] = _counts_and_density(nearby)
                for column, band_counts in zip(count_columns, counts):
                    columns[column][rows] = band_counts
        return pd.DataFrame(columns, index=points.index)

    def tokens(self, points: pd.DataFrame, location_ids: np.ndarray) -> pd.DataFrame:
        """Long table of the K_FACILITIES nearest facilities within MAX_FACILITY_KM per point.

        One row per (location_id, rank), rank 1 = nearest; points without a facility in range have no rows.
        """
        empty = pd.DataFrame({column: pd.Series(dtype=dtype) for column, dtype in (
            (LOCATION_ID_COLUMN, "int64"), ("rank", "int64"), ("source_group", "string"),
            ("category", "string"), ("type", "string"), ("distance_km", "float64"),
            ("bearing_sin", "float64"), ("bearing_cos", "float64"), (FACILITY_ID_COLUMN, "int64"),
        )})
        if self._all_tree is None or points.empty:
            return empty

        facilities = self.facilities.loc[self.facilities["source_group"].notna()].reset_index(drop=True)
        facility_rad = np.radians(facilities[["lat", "lon"]].to_numpy(dtype=np.float64))
        point_rad = np.radians(points[["lat", "lon"]].to_numpy(dtype=np.float64))
        k = min(K_FACILITIES, len(facilities))

        parts: list[pd.DataFrame] = []
        for start in range(0, len(points), BATCH_SIZE):
            batch = point_rad[start:start + BATCH_SIZE]
            distances_rad, indices = self._all_tree.query(batch, k=k)
            distances_km = distances_rad * EARTH_RADIUS_KM

            rows, slots = np.nonzero(distances_km <= MAX_FACILITY_KM)
            facility_index = indices[rows, slots]
            bearings = _bearings(batch[rows], facility_rad[facility_index])

            chosen = facilities.iloc[facility_index]
            parts.append(pd.DataFrame({
                LOCATION_ID_COLUMN: location_ids[start:start + BATCH_SIZE][rows],
                "rank": slots + 1,
                "source_group": chosen["source_group"].to_numpy(),
                "category": chosen["category"].to_numpy(),
                "type": chosen["type"].to_numpy(),
                "distance_km": distances_km[rows, slots],
                "bearing_sin": np.sin(bearings),
                "bearing_cos": np.cos(bearings),
                FACILITY_ID_COLUMN: chosen[FACILITY_ID_COLUMN].to_numpy(),
            }))

        tokens = pd.concat(parts, ignore_index=True) if parts else empty
        for column in ("source_group", "category", "type"):
            tokens[column] = tokens[column].astype("string")
        return tokens[FACILITY_TOKEN_COLUMNS]


def _bearings(from_rad: np.ndarray, to_rad: np.ndarray) -> np.ndarray:
    """Initial great-circle bearing (radians, clockwise from north) from each `from` point to each `to` point.

    Both arrays hold (lat, lon) in radians on the last axis and broadcast against each other.
    """
    lat1, lon1 = from_rad[..., 0], from_rad[..., 1]
    lat2, lon2 = to_rad[..., 0], to_rad[..., 1]
    d_lon = lon2 - lon1
    return np.arctan2(
        np.sin(d_lon) * np.cos(lat2),
        np.cos(lat1) * np.sin(lat2) - np.sin(lat1) * np.cos(lat2) * np.cos(d_lon),
    )


def _locations(feature_df: pd.DataFrame) -> pd.DataFrame:
    """One row per `location_id`: its coordinates and proximity features, as in the feature table."""
    location_columns = [
        LOCATION_ID_COLUMN, "lat", "lon",
        *(c for c in feature_df.columns if c not in MEASUREMENT_COLUMNS + DERIVED_MEASUREMENT_COLUMNS and c != LOCATION_ID_COLUMN),
    ]
    return (
        feature_df[location_columns]
        .drop_duplicates(LOCATION_ID_COLUMN)
        .sort_values(LOCATION_ID_COLUMN)
        .reset_index(drop=True)
    )


def transform_all(df: pd.DataFrame, publication_date: dt.date | None = None) -> TransformOutput:
    """Extract the published tables from the raw dataset; `publication_date` defaults to today (UTC)."""
    if SAMPLE_ID_COLUMN not in df.columns:  # not numbered per batch, e.g. in tests
        df = df.assign(**{SAMPLE_ID_COLUMN: np.arange(len(df), dtype=np.int64)})
    mainland_df = filter_mainland_france(df)
    if SUBSTANCE_COUNT_COLUMN not in mainland_df.columns:  # not prepared per batch, e.g. in tests
        mainland_df = add_substance_counts(mainland_df)
    logger.info("Mainland France filter: keeping %s of %s records", len(mainland_df), len(df))

    logger.info("Building the facility index...")
    facilities_df = facilities_table(mainland_df)
    index = FacilityIndex.build(facilities_df)
    feature_df = _measurements(mainland_df)
    del mainland_df  # reduce RAM usage
    share = feature_df.groupby("dataset_name", dropna=False)[_NON_DETECT_COLUMN].transform("mean")
    feature_df[SUBSTANCE_COUNT_COLUMN] = feature_df[SUBSTANCE_COUNT_COLUMN].mask(share < MIN_NON_DETECT_SHARE).astype("Int16")
    feature_df = feature_df.drop(columns=_NON_DETECT_COLUMN)

    logger.info("Converting to datetime and adding year and location ids...")
    feature_df["date"] = pd.to_datetime(feature_df["date"])
    feature_df["year"] = pd.to_numeric(feature_df["year"], errors="coerce").astype("Int64")
    feature_df["month"] = feature_df["date"].dt.month.astype("Int8")
    _add_location_ids(feature_df)
    # Before `_compress_dataframe`, which may round the coordinates.
    locations = (
        feature_df[[LOCATION_ID_COLUMN, "lat", "lon"]]
        .drop_duplicates(LOCATION_ID_COLUMN)
        .sort_values(LOCATION_ID_COLUMN)
    )

    # The features depend on the place only: once per location (~39,000) instead of per measurement (~730,000)
    # keeps the transform within the 2 GB of a pipeline step (docker/kestra/files/flows/main_pfas-trace.step.yml).
    logger.info("Extracting features for %s locations...", len(locations))
    # Downcast on 39,000 rows, so the join doesn't widen 730,000 rows to int32 first.
    location_features = _compress_dataframe(index.features(locations.set_index(LOCATION_ID_COLUMN)))
    feature_df = feature_df.join(location_features, on=LOCATION_ID_COLUMN)
    del location_features
    feature_df[LOCATION_ID_COLUMN] = feature_df.pop(LOCATION_ID_COLUMN)  # last column, as before

    logger.info("Starting facility token extraction...")
    tokens_df = index.tokens(locations, locations[LOCATION_ID_COLUMN].to_numpy())
    logger.info(
        "Facility tokens: %s rows for %s of %s locations",
        len(tokens_df), tokens_df[LOCATION_ID_COLUMN].nunique(), feature_df[LOCATION_ID_COLUMN].nunique(),
    )

    logger.info("Compressing dataframes...")
    feature_df = _compress_dataframe(feature_df)
    feature_df[SAMPLE_ID_COLUMN] = feature_df[SAMPLE_ID_COLUMN].astype(np.int64)  # as in pfas_substances
    tokens_df = _compress_dataframe(tokens_df)
    # From the compressed features, so a location has exactly the values of its measurements.
    locations_df = _locations(feature_df)

    publication_date = publication_date or dt.datetime.now(dt.UTC).date()
    tables = (feature_df, tokens_df, facilities_df, locations_df)
    for table in tables:
        table.insert(0, PUBLICATION_DATE_COLUMN, [publication_date] * len(table))
    logger.info("Publication %s: %s facilities, %s locations", publication_date, len(facilities_df), len(locations_df))

    return TransformOutput(*tables)


def transform(df: pd.DataFrame) -> pd.DataFrame:
    """Extract TierA and TierB features from the raw dataset (the `features` of `transform_all`)."""
    return transform_all(df).features
