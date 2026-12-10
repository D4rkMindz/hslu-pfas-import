"""`FacilityIndex` gives a point the same features and tokens that `transform_all` gives a measurement."""
import datetime as dt
import time

import numpy as np
import pandas as pd
from test_facility_tokens import PRESUMPTIVE, PRODUCER, USER, facility, measurement, raw

from pfas_import.domain.features import (
    LOCATION_ID_COLUMN,
    PUBLICATION_DATE_COLUMN,
    FacilityIndex,
    facilities_table,
    transform_all,
)

FACILITY_COLUMNS = ["facility_id", "lat", "lon", "source_group", "category", "type", "sector", "name", "city"]


def dataset() -> pd.DataFrame:
    rng = np.random.default_rng(0)
    records = [measurement(48.0 + rng.random(), 2.0 + rng.random(), date="2023-01-01") for _ in range(15)]
    for i in range(40):
        lat, lon = 48.0 + rng.random(), 2.0 + rng.random()
        records.append(facility([PRODUCER, USER, PRESUMPTIVE][i % 3], lat, lon, type=f"t{i % 4}",
                                sector=f"Sector {i % 5}" if i % 3 == 2 else None))
    return raw(*records)


def test_features_and_tokens_match_transform_all():
    raw_df = dataset()
    out = transform_all(raw_df)
    # The output coordinates are downcast to float32, so query with the full-precision ones.
    points = raw_df.loc[raw_df["category"] == "Measurement", ["lat", "lon"]].reset_index(drop=True)
    locations = points.assign(**{LOCATION_ID_COLUMN: out.features[LOCATION_ID_COLUMN]}).drop_duplicates(LOCATION_ID_COLUMN)
    locations = locations.sort_values(LOCATION_ID_COLUMN)
    index = FacilityIndex.build(out.facilities)

    features = index.features(points)
    pd.testing.assert_frame_equal(features, out.features[list(features.columns)], check_dtype=False, rtol=1e-5)
    pd.testing.assert_frame_equal(
        index.tokens(locations, locations[LOCATION_ID_COLUMN].to_numpy()).reset_index(drop=True),
        out.facility_tokens.drop(columns=PUBLICATION_DATE_COLUMN), check_dtype=False, rtol=1e-5,
    )


def test_facilities_table_columns_and_dense_ids():
    table = facilities_table(dataset().query('category != "Measurement"'))
    assert list(table.columns) == FACILITY_COLUMNS
    assert table["facility_id"].tolist() == list(range(len(table)))


def test_token_facility_ids_point_at_matching_facility():
    out = transform_all(dataset())
    joined = out.facility_tokens.merge(out.facilities, on="facility_id", suffixes=("", "_f"))
    assert len(joined) == len(out.facility_tokens) > 0
    for column in ("source_group", "category", "type"):
        assert (joined[column] == joined[f"{column}_f"]).all()


def test_single_point_query_is_fast():
    out = transform_all(dataset())
    index = FacilityIndex.build(out.facilities)
    point = pd.DataFrame({"lat": [48.5], "lon": [2.5]})
    times = []
    for _ in range(20):
        start = time.perf_counter()
        index.features(point)
        index.tokens(point, np.array([0]))
        times.append(time.perf_counter() - start)
    assert sorted(times)[10] < 0.005


def test_features_match_the_pre_facility_index_implementation(tmp_path):
    """Same features as main before the merge with FacilityIndex (5d03396); presumptive facilities without
    sector and type still count in `presumptive_*` (and only there)."""
    import importlib.util
    import subprocess

    old_file = tmp_path / "old_features.py"
    old_file.write_text(subprocess.run(
        ["git", "show", "5d03396:src/pfas_import/domain/features.py"], capture_output=True, text=True, check=True,
    ).stdout)
    spec = importlib.util.spec_from_file_location("old_features", old_file)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)

    raw_df = pd.concat(
        [dataset(), raw(facility(PRESUMPTIVE, 48.5, 2.5, type=None, sector=None))], ignore_index=True
    )
    day = dt.date(2026, 1, 1)
    new_out = transform_all(raw_df, day)
    pd.testing.assert_frame_equal(new_out.features, old.transform_all(raw_df, day).features)
    assert new_out.facilities["source_group"].isna().sum() == 1
    assert new_out.facilities["facility_id"].tolist() == list(range(len(new_out.facilities)))
    assert new_out.facility_tokens["facility_id"].isin(
        new_out.facilities.dropna(subset=["source_group"])["facility_id"]
    ).all()
