"""End-to-end and unit tests for body-system grouping, unit normalization, and trends API."""

from datetime import date

import pytest
from document_fixtures import pdf_bytes
from fastapi.testclient import TestClient

from app import models
from app.ai.mock_provider import MockExtractor
from app.database import get_db
from app.services.metric_catalog import (
    normalize_measurement,
    normalize_reference_range,
    resolve_metric,
)

OWNER = "trends-owner"
OTHER = "trends-other"


def auth(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {user_id}"}


def _upload_and_assign(
    client: TestClient,
    *,
    user_id: str,
    profile_id: str,
    filename: str,
    content: bytes,
) -> tuple[dict, dict]:
    upload = client.post(
        "/ingestions/direct-file",
        headers=auth(user_id),
        files={"uploads": (filename, pdf_bytes(content), "application/pdf")},
        data={"provisional_profile_id": profile_id},
    )
    assert upload.status_code == 201, upload.text
    ingestion = upload.json()["ingestion"]
    if ingestion["assignment_state"] != "resolved":
        record = client.post(
            f"/ingestions/{ingestion['id']}/assignment/{profile_id}",
            headers=auth(user_id),
        )
        assert record.status_code == 200, record.text
        return ingestion, record.json()
    extraction = client.get(
        f"/ingestions/{ingestion['id']}/extraction",
        headers=auth(user_id),
    )
    assert extraction.status_code == 200, extraction.text
    return ingestion, extraction.json()["record"]


def test_metric_catalog_aliases_and_safe_unit_normalization():
    ldl = resolve_metric("LDL-C")
    assert ldl.metric_key == "ldl"
    assert ldl.body_system_key == "lipids"
    assert ldl.canonical_unit == "mg/dL"

    converted = normalize_measurement(ldl, active_value={"value": 3.0}, active_unit="mmol/L")
    assert converted.unit_normalized is True
    assert converted.canonical_unit == "mg/dL"
    assert converted.canonical_value == pytest.approx(116.01, abs=0.01)

    # Unknown unit must never be fabricated into a canonical conversion.
    unknown_unit = normalize_measurement(
        ldl, active_value={"value": 42.0}, active_unit="mystery_units"
    )
    assert unknown_unit.unit_normalized is False
    assert unknown_unit.canonical_value == 42.0
    assert unknown_unit.canonical_unit == "mystery_units"

    # Missing unit must never be fabricated.
    missing_unit = normalize_measurement(ldl, active_value={"value": 100.0}, active_unit=None)
    assert missing_unit.unit_normalized is False
    assert missing_unit.canonical_value == 100.0
    assert missing_unit.canonical_unit is None

    # Aliases map to canonical keys and body systems.
    assert resolve_metric("SGPT").metric_key == "alt"
    assert resolve_metric("SGPT").body_system_key == "liver"
    assert resolve_metric("SGOT").metric_key == "ast"
    assert resolve_metric("ALP").metric_key == "alkaline_phosphatase"
    assert resolve_metric("Unknown Marker X").body_system_key == "other"


def test_multi_lab_unit_normalization_and_body_system_grouping(client: TestClient):
    asha = client.post(
        "/profiles",
        headers=auth(OWNER),
        json={"display_name": "Asha Rao", "relationship": "self"},
    ).json()

    ing1, rec1 = _upload_and_assign(
        client,
        user_id=OWNER,
        profile_id=asha["id"],
        filename="jan-lipids.pdf",
        content=(
            b"Patient: Asha Rao\n"
            b"Lab report 2026-01-15\n"
            b"LDL 3.0 mmol/L\n"
            b"SGPT 34 U/L\n"
            b"Creatinine 0.9 mg/dL\n"
            b"HbA1c 5.8 %\n"
            b"TSH 2.4 uIU/mL\n"
        ),
    )
    ing2, rec2 = _upload_and_assign(
        client,
        user_id=OWNER,
        profile_id=asha["id"],
        filename="jun-lipids.pdf",
        content=(
            b"Patient: Asha Rao\nLab report 2026-06-20\nLDL 132 mg/dL\nHemoglobin 13.4 g/dL\n"
        ),
    )

    # Set observed_on, reference_range, and flag on the stored observations to test chronological
    # ordering, reference ranges, and abnormal flag roll-ups.
    with next(get_db()) as db:
        obs_rec1 = (
            db.query(models.MetricObservation)
            .filter(models.MetricObservation.record_id == rec1["id"])
            .all()
        )
        for obs in obs_rec1:
            obs.observed_on = date(2026, 1, 15)
            if obs.metric_identity == "ldl":
                obs.reference_range = {"low": 0, "high": 100, "text": "< 100 mg/dL"}
                obs.flag = "high"
        obs_rec2 = (
            db.query(models.MetricObservation)
            .filter(models.MetricObservation.record_id == rec2["id"])
            .all()
        )
        for obs in obs_rec2:
            obs.observed_on = date(2026, 6, 20)
            if obs.metric_identity == "ldl":
                obs.reference_range = {"low": 0, "high": 100, "text": "< 100 mg/dL"}
                obs.flag = "high"
        db.commit()

    tree_resp = client.get("/trends/tree", headers=auth(OWNER))
    assert tree_resp.status_code == 200, tree_resp.text
    tree = tree_resp.json()
    assert tree["root_label"] == "My Family"
    assert len(tree["profiles"]) == 1
    profile_node = tree["profiles"][0]
    assert profile_node["profile"]["id"] == asha["id"]

    system_keys = [sys["key"] for sys in profile_node["body_systems"]]
    assert system_keys == ["lipids", "liver", "kidney", "blood", "metabolic", "thyroid"]
    lipids = profile_node["body_systems"][0]
    assert lipids["label"] == "Heart & Lipids"
    assert lipids["has_abnormal"] is True
    assert lipids["metric_count"] == 1
    ldl_leaf = lipids["metrics"][0]
    assert ldl_leaf["metric_key"] == "ldl"
    assert ldl_leaf["latest_value"] == 132.0
    assert ldl_leaf["latest_unit"] == "mg/dL"
    assert ldl_leaf["observation_count"] == 2
    assert ldl_leaf["has_abnormal"] is True

    series_resp = client.get(f"/profiles/{asha['id']}/trends/ldl", headers=auth(OWNER))
    assert series_resp.status_code == 200, series_resp.text
    series = series_resp.json()
    assert series["body_system_key"] == "lipids"
    assert series["body_system_label"] == "Heart & Lipids"
    assert series["metric_key"] == "ldl"
    assert series["canonical_unit"] == "mg/dL"
    assert len(series["points"]) == 2

    first, second = series["points"]
    assert first["effective_date"] == "2026-01-15"
    assert first["canonical_value"] == pytest.approx(116.01, abs=0.01)
    assert first["canonical_unit"] == "mg/dL"
    assert first["unit_normalized"] is True
    assert first["original_value"] == {"value": 3.0}
    assert first["original_unit"] == "mmol/L"
    assert first["record_id"] == rec1["id"]
    assert first["ingestion_id"] == ing1["id"]
    assert first["report_display_filename"] == "jan-lipids.pdf"
    assert first["source_text_span"] is not None
    assert first["logical_page"] == 1
    assert first["reference_range"] == {"low": 0, "high": 100, "text": "< 100 mg/dL"}

    assert second["effective_date"] == "2026-06-20"
    assert second["canonical_value"] == 132.0
    assert second["canonical_unit"] == "mg/dL"
    assert second["unit_normalized"] is True
    assert second["record_id"] == rec2["id"]
    assert second["ingestion_id"] == ing2["id"]


def test_user_correction_precedence_and_exclusions(client: TestClient):
    asha = client.post(
        "/profiles",
        headers=auth(OWNER),
        json={"display_name": "Asha Rao", "relationship": "self"},
    ).json()

    # Add user-attested medical memory prose: must NEVER appear in trends.
    mem_resp = client.put(
        f"/profiles/{asha['id']}/attested-conditions",
        headers=auth(OWNER),
        json={"entries": [{"title": "Hypertension", "notes": "LDL mentioned in prose"}]},
    )
    assert mem_resp.status_code == 200, mem_resp.text

    # Upload an unassigned report (unknown patient name): must NEVER appear in trends.
    unassigned = client.post(
        "/ingestions/direct-file",
        headers=auth(OWNER),
        files={
            "uploads": (
                "unassigned.pdf",
                pdf_bytes(b"Patient: Unknown Person\nLab report\nCreatinine 2.5 mg/dL"),
                "application/pdf",
            )
        },
        data={"provisional_profile_id": asha["id"]},
    )
    assert unassigned.status_code == 201, unassigned.text
    assert unassigned.json()["ingestion"]["assignment_state"] == "needs_assignment"

    # Upload two resolved reports for Asha: one we will correct, one we will exclude, one delete.
    ing_keep, rec_keep = _upload_and_assign(
        client,
        user_id=OWNER,
        profile_id=asha["id"],
        filename="keep.pdf",
        content=b"Patient: Asha Rao\nLab report\nHemoglobin 120 g/L\nCreatinine 1.1 mg/dL",
    )
    ing_del, _ = _upload_and_assign(
        client,
        user_id=OWNER,
        profile_id=asha["id"],
        filename="to-delete.pdf",
        content=b"Patient: Asha Rao\nLab report\nTSH 4.2 uIU/mL",
    )

    obs_list = client.get(
        f"/records/{rec_keep['id']}/observations",
        headers=auth(OWNER),
    ).json()
    hb_obs = next(o for o in obs_list if o["metric_identity"] == "hemoglobin")
    cr_obs = next(o for o in obs_list if o["metric_identity"] == "creatinine")

    # Correct Hemoglobin from 120 g/L to 135 g/L -> canonical 13.5 g/dL.
    corr = client.patch(
        f"/observations/{hb_obs['id']}",
        headers=auth(OWNER),
        json={"action": "correct", "value": {"value": 135}, "unit": "g/L"},
    )
    assert corr.status_code == 200, corr.text

    # Exclude Creatinine -> must disappear from tree and series.
    excl = client.patch(
        f"/observations/{cr_obs['id']}",
        headers=auth(OWNER),
        json={"action": "exclude", "reason": "duplicate"},
    )
    assert excl.status_code == 200, excl.text

    # Delete the TSH report -> must disappear from tree and series.
    deleted = client.delete(f"/ingestions/{ing_del['id']}", headers=auth(OWNER))
    assert deleted.status_code == 200, deleted.text

    tree = client.get("/trends/tree", headers=auth(OWNER)).json()
    systems = tree["profiles"][0]["body_systems"]
    assert [s["key"] for s in systems] == ["blood"]
    hb_leaf = systems[0]["metrics"][0]
    assert hb_leaf["metric_key"] == "hemoglobin"
    assert hb_leaf["latest_value"] == pytest.approx(13.5, abs=0.01)
    assert hb_leaf["latest_unit"] == "g/dL"

    series = client.get(f"/profiles/{asha['id']}/trends/hemoglobin", headers=auth(OWNER)).json()
    assert len(series["points"]) == 1
    pt = series["points"][0]
    assert pt["ingestion_id"] == ing_keep["id"]
    assert pt["canonical_value"] == pytest.approx(13.5, abs=0.01)
    assert pt["canonical_unit"] == "g/dL"
    assert pt["unit_normalized"] is True
    assert pt["original_value"] == {"value": 120.0}
    assert pt["original_unit"] == "g/L"
    assert pt["corrected_value"] == {"value": 135}
    assert pt["corrected_unit"] == "g/L"
    assert pt["quality_state"] == "user_corrected"

    # Excluded creatinine returns empty series.
    cr_series = client.get(f"/profiles/{asha['id']}/trends/creatinine", headers=auth(OWNER)).json()
    assert cr_series["points"] == []


def test_trends_two_account_isolation(client: TestClient):
    owner_profile = client.post(
        "/profiles",
        headers=auth(OWNER),
        json={"display_name": "Asha", "relationship": "self"},
    ).json()
    other_profile = client.post(
        "/profiles",
        headers=auth(OTHER),
        json={"display_name": "Vikram", "relationship": "self"},
    ).json()

    _upload_and_assign(
        client,
        user_id=OWNER,
        profile_id=owner_profile["id"],
        filename="asha-lab.pdf",
        content=b"Patient: Asha\nLab report\nLDL 115 mg/dL",
    )

    other_tree = client.get("/trends/tree", headers=auth(OTHER)).json()
    assert [p["profile"]["id"] for p in other_tree["profiles"]] == [other_profile["id"]]
    assert other_tree["profiles"][0]["body_systems"] == []

    denied = client.get(
        f"/profiles/{owner_profile['id']}/trends/ldl",
        headers=auth(OTHER),
    )
    assert denied.status_code == 404


def test_reference_range_conversion_and_conflicting_unit_guard(client: TestClient):
    ldl = resolve_metric("ldl")
    converted = normalize_measurement(ldl, active_value={"value": 3.0}, active_unit="mmol/L")

    # Reference range in source unit (mmol/L) is converted to canonical mg/dL.
    converted_range = normalize_reference_range(
        ldl,
        reference_range={"low": 0, "high": 2.6, "unit": "mmol/L", "text": "0 - 2.6 mmol/L"},
        active_unit="mmol/L",
        normalized=converted,
    )
    assert converted_range is not None
    assert converted_range["low"] == 0.0
    assert converted_range["high"] == pytest.approx(100.54, abs=0.01)
    assert converted_range["unit"] == "mg/dL"
    assert "mg/dL" in converted_range["text"]

    # Reference range specifying a conflicting unit (already mg/dL) is NOT double-converted.
    untouched_range = normalize_reference_range(
        ldl,
        reference_range={"low": 0, "high": 100, "text": "< 100 mg/dL"},
        active_unit="mmol/L",
        normalized=converted,
    )
    assert untouched_range == {"low": 0, "high": 100, "text": "< 100 mg/dL"}

    # Verify end-to-end through /profiles/{id}/trends/{metric_key}.
    asha = client.post(
        "/profiles",
        headers=auth(OWNER),
        json={"display_name": "Asha Rao", "relationship": "self"},
    ).json()
    _, rec = _upload_and_assign(
        client,
        user_id=OWNER,
        profile_id=asha["id"],
        filename="ref-mmol.pdf",
        content=b"Patient: Asha Rao\nLab report 2026-02-01\nLDL 3.0 mmol/L\n",
    )
    with next(get_db()) as db:
        obs = (
            db.query(models.MetricObservation)
            .filter(
                models.MetricObservation.record_id == rec["id"],
                models.MetricObservation.metric_identity == "ldl",
            )
            .one()
        )
        obs.reference_range = {"low": 0, "high": 2.6, "text": "0 - 2.6 mmol/L"}
        db.commit()

    series = client.get(f"/profiles/{asha['id']}/trends/ldl", headers=auth(OWNER)).json()
    assert len(series["points"]) == 1
    ref = series["points"][0]["reference_range"]
    assert ref["low"] == 0.0
    assert ref["high"] == pytest.approx(100.54, abs=0.01)
    assert ref["unit"] == "mg/dL"


def test_mock_extractor_word_boundaries_for_lab_terms():
    extractor = MockExtractor()
    prose = (
        b"Patient: Asha Rao\n"
        b"General health note: history of mild asthma, low salt diet, "
        b"fasting recommended, past gastric discomfort, last visit in January.\n"
    )
    result = extractor.extract_document(
        file_bytes=prose,
        filename="clinical-note.pdf",
        mime_type="application/pdf",
    )
    assert result.document_type == "medical_record"
    assert result.observations == []


def test_custom_metric_grouped_under_single_latest_body_system(client: TestClient):
    asha = client.post(
        "/profiles",
        headers=auth(OWNER),
        json={"display_name": "Asha Rao", "relationship": "self"},
    ).json()
    ing1_resp, rec1 = _upload_and_assign(
        client,
        user_id=OWNER,
        profile_id=asha["id"],
        filename="custom-1.pdf",
        content=b"Patient: Asha Rao\nLab report 2026-01-10\n",
    )
    ing2_resp, rec2 = _upload_and_assign(
        client,
        user_id=OWNER,
        profile_id=asha["id"],
        filename="custom-2.pdf",
        content=b"Patient: Asha Rao\nLab report 2026-03-10\n",
    )

    att1_id = client.get(f"/ingestions/{ing1_resp['id']}/extraction", headers=auth(OWNER)).json()[
        "attempts"
    ][0]["id"]
    att2_id = client.get(f"/ingestions/{ing2_resp['id']}/extraction", headers=auth(OWNER)).json()[
        "attempts"
    ][0]["id"]

    with next(get_db()) as db:
        ing1 = db.query(models.Ingestion).filter(models.Ingestion.id == ing1_resp["id"]).one()
        ing2 = db.query(models.Ingestion).filter(models.Ingestion.id == ing2_resp["id"]).one()
        db.add_all(
            [
                models.MetricObservation(
                    account_id=ing1.account_id,
                    ingestion_id=ing1.id,
                    record_id=rec1["id"],
                    profile_id=asha["id"],
                    attempt_id=att1_id,
                    metric_identity="custom_ferritin_panel",
                    label="Custom Ferritin Panel",
                    body_system="other",
                    original_value={"value": 40},
                    original_unit="ng/mL",
                    observed_on=date(2026, 1, 10),
                    confidence=0.9,
                    quality_state="unreviewed_extracted",
                    is_active=True,
                ),
                models.MetricObservation(
                    account_id=ing2.account_id,
                    ingestion_id=ing2.id,
                    record_id=rec2["id"],
                    profile_id=asha["id"],
                    attempt_id=att2_id,
                    metric_identity="custom_ferritin_panel",
                    label="Custom Ferritin Panel",
                    body_system="blood",
                    original_value={"value": 52},
                    original_unit="ng/mL",
                    observed_on=date(2026, 3, 10),
                    confidence=0.9,
                    quality_state="unreviewed_extracted",
                    is_active=True,
                ),
            ]
        )
        db.commit()

    tree = client.get("/trends/tree", headers=auth(OWNER)).json()
    systems = tree["profiles"][0]["body_systems"]
    assert [s["key"] for s in systems] == ["blood"]
    assert systems[0]["metrics"][0]["metric_key"] == "custom_ferritin_panel"
    assert systems[0]["metrics"][0]["observation_count"] == 2
