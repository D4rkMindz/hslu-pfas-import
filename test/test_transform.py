import pandas as pd

from pfas_import.domain.features import (
    MAX_PREFIX_LENGTH,
    POSTGRES_MAX_IDENTIFIER_LENGTH,
    RawBatchPreparer,
    SubstanceBatches,
    _normalize_feature_name,
    add_substance_counts,
    substance_rows,
    transform,
    transform_all,
)


class TestNormalizeFeatureName:
    def test_short_name_is_only_normalized(self):
        assert _normalize_feature_name("Treatment and coating of metals") == "treatment_and_coating_of_metals"

    def test_short_name_keeps_n_e_c(self):
        assert _normalize_feature_name("Other n.e.c.") == "other_n_e_c"

    def test_long_name_drops_n_e_c(self):
        name = "Manufacture of other fabricated metal products n.e.c."

        assert _normalize_feature_name(name) == "manufacture_of_other_fabricated_metal_products"

    def test_long_name_is_cut_to_max_length(self):
        name = "Very long sector name " * 4

        prefix = _normalize_feature_name(name)

        assert len(prefix) <= MAX_PREFIX_LENGTH
        assert not prefix.endswith("_")
        assert name.lower().replace(" ", "_").startswith(prefix)


def record(category, lat, lon, sector=None, date=None, dataset_name="d", pfas_values=None):
    return {
        "category": category, "country": "France", "lat": lat, "lon": lon, "date": date,
        "year": int(date[:4]) if date else None, "name": "n", "city": "c",
        "pfas_sum": 1.0, "matrix": "Groundwater", "unit": "ng/l", "type": "t", "sector": sector,
        "dataset_name": dataset_name, "pfas_values": pfas_values,
    }


def test_unparseable_date_drops_the_row_instead_of_failing():
    raw = pd.DataFrame([
        record("Measurement", 48.85, 2.35, date="2024-01-01"),
        record("Measurement", 48.86, 2.36, date="2024-13-45"),
        record("PFAS production facility", 48.9, 2.4),
    ])

    features = transform(raw)

    assert features["date"].tolist() == [pd.Timestamp("2024-01-01")]


def test_every_column_fits_postgres_identifiers():
    raw = pd.DataFrame([
        record("Measurement", 48.85, 2.35, date="2024-01-01"),
        record("PFAS production facility", 48.9, 2.4),
        record("Known PFAS user", 48.8, 2.3),
        record("Presumptive", 48.7, 2.2, sector="Manufacture of other fabricated metal products n.e.c."),
    ])

    features = transform(raw)

    assert "manufacture_of_other_fabricated_metal_products_count_25_50km" in features.columns
    assert max(len(c) for c in features.columns) <= POSTGRES_MAX_IDENTIFIER_LENGTH


DETECTED = '[{"substance": "PFOA", "value": 1.0}]'
WITH_NON_DETECT = '[{"substance": "PFOA", "value": 1.0}, {"substance": "X", "less_than": 20.0}]'


class TestSubstanceCounts:
    def test_counts_and_flags_and_drops_text(self):
        df = pd.DataFrame({"pfas_values": [WITH_NON_DETECT, DETECTED, None, "", "{bad"]})
        original = df.copy()

        result = add_substance_counts(df)

        assert result["n_substances"].tolist() == [2, 1, pd.NA, pd.NA, pd.NA]
        assert result["_lists_non_detect"].tolist() == [True, False, False, False, False]
        assert "pfas_values" not in result.columns
        pd.testing.assert_frame_equal(df, original)


class TestProtocolColumns:
    def rows(self, dataset_name, texts):
        return [
            record("Measurement", 48.0 + i / 10, 2.0, date="2020-03-05", dataset_name=dataset_name, pfas_values=t)
            for i, t in enumerate(texts)
        ]

    def test_dataset_listing_non_detects_keeps_count_others_get_na(self):
        raw = pd.DataFrame(
            self.rows("full", [WITH_NON_DETECT] * 3) + self.rows("partial", [WITH_NON_DETECT, DETECTED])
        )

        features = transform(raw)

        assert features.loc[features["dataset_name"] == "full", "n_substances"].tolist() == [2, 2, 2]
        assert features.loc[features["dataset_name"] == "partial", "n_substances"].isna().all()
        assert (features["month"] == 3).all()

    def test_locations_have_no_per_measurement_columns(self):
        raw = pd.DataFrame(self.rows("full", [WITH_NON_DETECT]))

        locations = transform_all(raw).locations

        assert not {"n_substances", "month", "dataset_name"} & set(locations.columns)


class TestSampleIds:
    def test_numbering_continues_across_batches_and_filtered_rows_keep_their_number(self):
        overseas = record("Measurement", 16.2, -61.5, date="2024-01-01")  # Guadeloupe: filtered out
        first = pd.DataFrame([record("Measurement", 48.85, 2.35, date="2024-01-01"), overseas])
        second = pd.DataFrame([overseas, record("Measurement", 45.76, 4.83, date="2024-01-01")])
        prepare = RawBatchPreparer()

        ids = [prepare(batch)["sample_id"].tolist() for batch in (first, second)]

        assert ids == [[0], [3]]

    def test_transform_all_numbers_an_unnumbered_frame_over_the_whole_frame(self):
        raw = pd.DataFrame([
            record("PFAS production facility", 48.9, 2.4),
            record("Measurement", 48.85, 2.35, date="2024-01-01"),
            record("Measurement", 16.2, -61.5, date="2024-01-01"),
            record("Measurement", 45.76, 4.83, date="2024-01-01"),
        ])

        features = transform_all(raw).features

        assert features["sample_id"].tolist() == [1, 3]
        assert "sample_id" not in transform_all(raw).locations.columns


class TestSubstanceRows:
    def parse(self, *texts):
        df = pd.DataFrame({"sample_id": range(len(texts)), "pfas_values": texts})
        return substance_rows(df).sort_values(["sample_id", "substance"]).reset_index(drop=True)

    def test_detected_not_detected_and_isomers(self):
        rows = self.parse(
            '[{"substance": "PFOS", "value": 11.0}, {"substance": "PFNA", "less_than": 0.5},'
            ' {"substance": "PFOS", "isomer": "br", "value": 2.5}, {"substance": "PFBA", "value": 0}]',
        )

        assert rows["substance"].tolist() == ["PFBA", "PFNA", "PFOS"]
        assert rows["value"].tolist() == [0.0, 0.0, 13.5]
        assert rows["detected"].tolist() == [False, False, True]
        assert rows["value"].dtype == "float32"

    def test_isomer_detected_next_to_a_non_detect_is_detected(self):
        rows = self.parse('[{"substance": "PFOS", "less_than": 1}, {"substance": "PFOS", "value": 3.0}]')

        assert rows[["value", "detected"]].values.tolist() == [[3.0, True]]

    def test_invalid_json_and_missing_substance_are_skipped(self):
        rows = self.parse("{bad", None, "", '{"substance": "PFOS"}', '[{"value": 1.0}, 5, {"substance": ""}]', DETECTED)

        assert rows["sample_id"].tolist() == [5]

    def test_no_rows_at_all(self):
        assert len(self.parse("{bad")) == 0

    def test_second_pass_returns_only_published_samples_numbered_like_the_first(self):
        batches = SubstanceBatches(published_ids=pd.Series([1, 2]).to_numpy())
        first = pd.DataFrame({"pfas_values": [DETECTED, WITH_NON_DETECT]})
        second = pd.DataFrame({"pfas_values": [DETECTED, DETECTED]})

        coded = pd.concat([batches(first), batches(second)], ignore_index=True)
        table = batches.table(coded, pd.Timestamp("2026-12-01").date())

        assert table.columns.tolist() == ["publication_date", "sample_id", "substance", "value", "detected"]
        assert table["sample_id"].tolist() == [1, 1, 2]
        assert table["substance"].tolist() == ["PFOA", "X", "PFOA"]
        assert table["substance"].dtype == "category"
        assert table["publication_date"].tolist() == [pd.Timestamp("2026-12-01").date()] * 3
