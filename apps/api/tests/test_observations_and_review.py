"""Tests for metric observations, metadata review, and documented-condition review."""

from datetime import date

from document_fixtures import pdf_bytes
from fastapi.testclient import TestClient

from app import models
from app.database import get_db


def auth(user_id: str = "user_1") -> dict[str, str]:
    return {"Authorization": f"Bearer {user_id}"}


def create_profile(client: TestClient, *, user_id: str = "user_1", name: str = "Asha") -> dict:
    response = client.post(
        "/profiles",
        headers=auth(user_id),
        json={"display_name": name, "relationship": "self"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def upload_and_assign(
    client: TestClient,
    *,
    content: bytes,
    profile_id: str,
    filename: str = "report.pdf",
    display_filename: str | None = None,
    user_id: str = "user_1",
) -> tuple[dict, dict]:
    data: dict[str, str] = {"provisional_profile_id": profile_id}
    if display_filename is not None:
        data["display_filename"] = display_filename
    upload = client.post(
        "/ingestions/direct-file",
        headers=auth(user_id),
        files={"uploads": (filename, pdf_bytes(content), "application/pdf")},
        data=data,
    )
    assert upload.status_code == 201, upload.text
    body = upload.json()
    record = body["record"]
    if record is None:
        assigned = client.post(
            f"/ingestions/{body['ingestion']['id']}/assignment/{profile_id}",
            headers=auth(user_id),
        )
        assert assigned.status_code == 200, assigned.text
        record = assigned.json()
    extraction = client.get(f"/records/{record['id']}/extraction", headers=auth(user_id))
    assert extraction.status_code == 200, extraction.text
    return record, extraction.json()


def test_fresh_database_has_no_observations_or_memory_facts(client: TestClient):
    """Task 7.2: a fresh database starts without extracted observations or memory facts."""
    profile = create_profile(client)
    obs = client.get(f"/profiles/{profile['id']}/observations", headers=auth())
    assert obs.status_code == 200
    assert obs.json()["observations"] == []
    mem = client.get(f"/profiles/{profile['id']}/memory", headers=auth())
    assert mem.status_code == 200
    assert mem.json()["facts"] == []


def test_observation_correction_exclusion_and_longitudinal_series(client: TestClient):
    """Observations can be corrected or excluded while retaining original provenance."""
    profile = create_profile(client)
    record_1, ext_1 = upload_and_assign(
        client,
        content=b"Lab report 2026-01-10\nCreatinine 1.1 mg/dL\nHemoglobin 13.5 g/dL",
        profile_id=profile["id"],
        filename="jan.pdf",
    )
    record_2, ext_2 = upload_and_assign(
        client,
        content=b"Lab report 2026-03-15\nCreatinine 1.4 mg/dL",
        profile_id=profile["id"],
        filename="mar.pdf",
    )
    assert ext_1["ingestion"]["review_state"] == "not_required"
    assert ext_2["ingestion"]["review_state"] == "not_required"

    # Set observed_on and body_system directly to test date ordering and body_system filtering.
    with next(get_db()) as db:
        obs_rows = (
            db.query(models.MetricObservation)
            .filter(models.MetricObservation.profile_id == profile["id"])
            .all()
        )
        for row in obs_rows:
            if row.record_id == record_1["id"]:
                row.observed_on = date(2026, 1, 10)
            else:
                row.observed_on = date(2026, 3, 15)
            row.body_system = "renal" if row.metric_identity == "creatinine" else "hematology"
        db.commit()

    # Longitudinal series filtered by metric_identity and body_system.
    series = client.get(
        f"/profiles/{profile['id']}/observations",
        params={"metric_identity": "creatinine", "body_system": "renal"},
        headers=auth(),
    )
    assert series.status_code == 200
    items = series.json()["observations"]
    assert [item["record_id"] for item in items] == [record_1["id"], record_2["id"]]
    assert [item["original_value"]["value"] for item in items] == [1.1, 1.4]

    # Correct the first creatinine observation.
    obs_id = items[0]["id"]
    corrected = client.patch(
        f"/observations/{obs_id}",
        headers=auth(),
        json={"action": "correct", "value": {"value": 1.05}, "unit": "mg/dL"},
    )
    assert corrected.status_code == 200, corrected.text
    corrected_body = corrected.json()
    assert corrected_body["quality_state"] == "user_corrected"
    assert corrected_body["original_value"] == {"value": 1.1}
    assert corrected_body["corrected_value"] == {"value": 1.05}
    assert corrected_body["corrected_unit"] == "mg/dL"
    assert corrected_body["corrected_at"] is not None

    # Observations never enter medical memory.
    memory = client.get(f"/profiles/{profile['id']}/memory", headers=auth()).json()
    assert memory["facts"] == []

    # Exclude the second creatinine observation.
    second_id = items[1]["id"]
    excluded = client.patch(
        f"/observations/{second_id}",
        headers=auth(),
        json={"action": "exclude", "reason": "hemolyzed sample"},
    )
    assert excluded.status_code == 200, excluded.text
    assert excluded.json()["quality_state"] == "excluded"
    assert excluded.json()["exclusion_reason"] == "hemolyzed sample"
    assert excluded.json()["excluded_at"] is not None

    # Active series omits excluded observation, while include_excluded returns it.
    active_series = client.get(
        f"/profiles/{profile['id']}/observations",
        params={"metric_identity": "creatinine"},
        headers=auth(),
    ).json()["observations"]
    assert [item["id"] for item in active_series] == [obs_id]

    full_series = client.get(
        f"/profiles/{profile['id']}/observations",
        params={"metric_identity": "creatinine", "include_excluded": True},
        headers=auth(),
    ).json()["observations"]
    assert [item["id"] for item in full_series] == [obs_id, second_id]

    # Record-level observation read returns observations for that source report.
    record_obs = client.get(f"/records/{record_1['id']}/observations", headers=auth())
    assert record_obs.status_code == 200
    assert len(record_obs.json()) == 2

    # Invalid updates fail closed.
    assert (
        client.patch(
            f"/observations/{obs_id}",
            headers=auth(),
            json={"action": "correct"},
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/observations/{obs_id}",
            headers=auth(),
            json={"action": "exclude", "value": {"value": 9.9}},
        ).status_code
        == 422
    )

    # Cross-account access is denied with 404.
    assert (
        client.get(f"/profiles/{profile['id']}/observations", headers=auth("other")).status_code
        == 404
    )
    assert (
        client.get(f"/records/{record_1['id']}/observations", headers=auth("other")).status_code
        == 404
    )
    assert (
        client.patch(
            f"/observations/{obs_id}",
            headers=auth("other"),
            json={"action": "exclude"},
        ).status_code
        == 404
    )


def test_metadata_review_edit_ignore_and_explicit_rename_precedence(client: TestClient):
    """Metadata review updates record fields, resets on ignore, and respects user rename."""
    profile = create_profile(client)
    record, ext = upload_and_assign(
        client,
        content=b"Lab report 2026-04-02\nHemoglobin 13.0 g/dL",
        profile_id=profile["id"],
        filename="orig.pdf",
        display_filename="My Custom Report Name",
    )

    # Seed a display_filename metadata candidate to verify explicit user rename wins.
    with next(get_db()) as db:
        first_part = (
            db.query(models.IngestionPart)
            .filter(models.IngestionPart.ingestion_id == ext["ingestion"]["id"])
            .first()
        )
        assert first_part is not None
        candidate = models.DocumentMetadataCandidate(
            account_id=first_part.account_id,
            ingestion_id=ext["ingestion"]["id"],
            record_id=record["id"],
            profile_id=profile["id"],
            attempt_id=ext["attempts"][-1]["id"],
            metadata_type="display_filename",
            original_value={"text": "Extracted Title"},
            confidence=0.9,
        )
        db.add(candidate)
        db.flush()
        db.add(
            models.SourceReference(
                account_id=first_part.account_id,
                part_id=first_part.id,
                metadata_candidate_id=candidate.id,
                logical_page=1,
                text_span="Lab report",
                bounding_polygon=[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]],
            )
        )
        db.commit()
        display_candidate_id = candidate.id

    date_candidate = next(
        item for item in ext["metadata_candidates"] if item["metadata_type"] == "record_date"
    )
    # Invalid date edit is rejected.
    bad = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(),
        json={
            "decisions": [
                {
                    "candidate_type": "metadata",
                    "candidate_id": date_candidate["id"],
                    "action": "edit",
                    "value": {"date": "not-a-date"},
                }
            ]
        },
    )
    assert bad.status_code == 422

    # Edit date and confirm display_filename; user rename must still take precedence.
    edited = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(),
        json={
            "decisions": [
                {
                    "candidate_type": "metadata",
                    "candidate_id": date_candidate["id"],
                    "action": "edit",
                    "value": {"date": "2026-04-05"},
                },
                {
                    "candidate_type": "metadata",
                    "candidate_id": display_candidate_id,
                    "action": "confirm",
                },
            ]
        },
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["record"]["record_date"] == "2026-04-05"
    assert edited.json()["record"]["display_filename"] == "My Custom Report Name"

    # Ignoring the previously edited date clears record_date.
    ignored = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(),
        json={
            "decisions": [
                {
                    "candidate_type": "metadata",
                    "candidate_id": date_candidate["id"],
                    "action": "ignore",
                }
            ]
        },
    )
    assert ignored.status_code == 200
    assert ignored.json()["record"]["record_date"] is None


def test_documented_condition_candidate_review_and_provenance(client: TestClient):
    """Documented-condition candidates are never preselected and require explicit review."""
    profile = create_profile(client)
    record, ext = upload_and_assign(
        client,
        content=b"Prescription 2026-06-05\nTablet metformin 500 mg\nCreatinine 1.2 mg/dL",
        profile_id=profile["id"],
    )

    # Seed a validated documented_condition_candidate with a source reference.
    with next(get_db()) as db:
        first_part = (
            db.query(models.IngestionPart)
            .filter(models.IngestionPart.ingestion_id == ext["ingestion"]["id"])
            .first()
        )
        assert first_part is not None
        cond = models.MemoryCandidate(
            account_id=first_part.account_id,
            ingestion_id=ext["ingestion"]["id"],
            record_id=record["id"],
            profile_id=profile["id"],
            attempt_id=ext["attempts"][-1]["id"],
            subtype="documented_condition_candidate",
            label="Type 2 diabetes",
            original_value={"text": "Type 2 diabetes"},
            exact_condition_text="Type 2 diabetes",
            confidence=0.92,
        )
        db.add(cond)
        db.flush()
        db.add(
            models.SourceReference(
                account_id=first_part.account_id,
                part_id=first_part.id,
                memory_candidate_id=cond.id,
                logical_page=1,
                text_span="Diagnosis: Type 2 diabetes",
                bounding_polygon=[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]],
            )
        )
        db.commit()
        cond_id = cond.id

    refreshed = client.get(f"/records/{record['id']}/extraction", headers=auth()).json()
    med_cand = next(
        c for c in refreshed["memory_candidates"] if c["subtype"] == "prescription_medication"
    )
    cond_cand = next(c for c in refreshed["memory_candidates"] if c["id"] == cond_id)
    assert med_cand["default_selected"] is True
    assert med_cand["review_prompt"] is None
    assert cond_cand["default_selected"] is False
    assert cond_cand["review_prompt"] == "Condition written in this document — verify before saving"

    # Pending candidates produce no trusted memory.
    assert client.get(f"/profiles/{profile['id']}/memory", headers=auth()).json()["facts"] == []

    # Confirm the condition candidate, edit the medication.
    reviewed = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(),
        json={
            "decisions": [
                {
                    "candidate_type": "memory",
                    "candidate_id": cond_id,
                    "action": "confirm",
                },
                {
                    "candidate_type": "memory",
                    "candidate_id": med_cand["id"],
                    "action": "edit",
                    "value": {"medication_name": "Metformin 500 mg XR"},
                },
            ]
        },
    )
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["ingestion"]["review_state"] == "reviewed"

    # Observation remains unreviewed_extracted despite condition review.
    obs = client.get(f"/records/{record['id']}/observations", headers=auth()).json()
    assert obs and all(o["quality_state"] == "unreviewed_extracted" for o in obs)

    # Trusted memory now includes both the reviewed condition (with provenance) and medication.
    memory = client.get(f"/profiles/{profile['id']}/memory", headers=auth()).json()["facts"]
    by_cat = {fact["category"]: fact for fact in memory}
    assert set(by_cat) == {"condition", "medication"}
    assert by_cat["condition"]["title"] == "Type 2 diabetes"
    assert by_cat["condition"]["source_candidate_id"] == cond_id
    assert by_cat["condition"]["source_reference_id"] is not None
    assert by_cat["condition"]["details"]["exact_condition_text"] == "Type 2 diabetes"
    assert by_cat["medication"]["title"] == "Metformin 500 mg XR"

    # Editing the condition supersedes the old fact and keeps exact_condition_text.
    edited = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(),
        json={
            "decisions": [
                {
                    "candidate_type": "memory",
                    "candidate_id": cond_id,
                    "action": "edit",
                    "value": {"text": "Type 2 diabetes mellitus"},
                }
            ]
        },
    )
    assert edited.status_code == 200
    memory_after_edit = client.get(f"/profiles/{profile['id']}/memory", headers=auth()).json()[
        "facts"
    ]
    cond_facts = [f for f in memory_after_edit if f["category"] == "condition"]
    assert len(cond_facts) == 1
    assert cond_facts[0]["title"] == "Type 2 diabetes mellitus"
    assert cond_facts[0]["details"]["exact_condition_text"] == "Type 2 diabetes"

    # Ignoring the condition removes it from active trusted memory.
    ignored = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(),
        json={
            "decisions": [
                {
                    "candidate_type": "memory",
                    "candidate_id": cond_id,
                    "action": "ignore",
                }
            ]
        },
    )
    assert ignored.status_code == 200
    memory_after_ignore = client.get(f"/profiles/{profile['id']}/memory", headers=auth()).json()[
        "facts"
    ]
    assert [f["category"] for f in memory_after_ignore] == ["medication"]


def test_unanchored_documented_condition_fails_closed_before_persistence(client: TestClient):
    """Confirming a documented condition without a valid SourceReference fails closed with 422."""
    profile = create_profile(client)
    record, ext = upload_and_assign(
        client,
        content=b"Prescription 2026-06-05\nTablet metformin 500 mg",
        profile_id=profile["id"],
    )
    with next(get_db()) as db:
        first_part = (
            db.query(models.IngestionPart)
            .filter(models.IngestionPart.ingestion_id == ext["ingestion"]["id"])
            .first()
        )
        assert first_part is not None
        unanchored = models.MemoryCandidate(
            account_id=first_part.account_id,
            ingestion_id=ext["ingestion"]["id"],
            record_id=record["id"],
            profile_id=profile["id"],
            attempt_id=ext["attempts"][-1]["id"],
            subtype="documented_condition_candidate",
            label="Unanchored condition",
            original_value={"text": "Unanchored condition"},
            exact_condition_text="Unanchored condition",
            confidence=0.9,
        )
        db.add(unanchored)
        db.commit()
        unanchored_id = unanchored.id

    res = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(),
        json={
            "decisions": [
                {
                    "candidate_type": "memory",
                    "candidate_id": unanchored_id,
                    "action": "confirm",
                }
            ]
        },
    )
    assert res.status_code == 422
    with next(get_db()) as db:
        stored = db.query(models.MemoryCandidate).filter_by(id=unanchored_id).one()
        assert stored.review_status == "pending"
        assert db.query(models.MemoryFact).filter_by(source_candidate_id=unanchored_id).count() == 0


def test_issuer_name_metadata_review_and_recorrection_audit_preservation(client: TestClient):
    """issuer_name metadata updates record.issuer_name, and re-correcting keeps exclusion audit."""
    profile = create_profile(client)
    record, ext = upload_and_assign(
        client,
        content=b"Lab report 2026-04-02\nCreatinine 1.2 mg/dL",
        profile_id=profile["id"],
    )
    with next(get_db()) as db:
        first_part = (
            db.query(models.IngestionPart)
            .filter(models.IngestionPart.ingestion_id == ext["ingestion"]["id"])
            .first()
        )
        assert first_part is not None
        issuer = models.DocumentMetadataCandidate(
            account_id=first_part.account_id,
            ingestion_id=ext["ingestion"]["id"],
            record_id=record["id"],
            profile_id=profile["id"],
            attempt_id=ext["attempts"][-1]["id"],
            metadata_type="issuer_name",
            original_value={"text": "City Diagnostics"},
            confidence=0.9,
        )
        db.add(issuer)
        db.commit()
        issuer_id = issuer.id

    confirmed = client.patch(
        f"/records/{record['id']}/review",
        headers=auth(),
        json={
            "decisions": [
                {
                    "candidate_type": "metadata",
                    "candidate_id": issuer_id,
                    "action": "confirm",
                }
            ]
        },
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["record"]["issuer_name"] == "City Diagnostics"

    # Exclude then re-correct an observation; exclusion audit stays intact and unit can be cleared.
    obs_id = ext["observations"][0]["id"]
    assert (
        client.patch(
            f"/observations/{obs_id}",
            headers=auth(),
            json={"action": "exclude", "reason": "typo"},
        ).status_code
        == 200
    )
    recorrected = client.patch(
        f"/observations/{obs_id}",
        headers=auth(),
        json={"action": "correct", "value": {"value": 1.1}, "unit": None},
    )
    assert recorrected.status_code == 200
    body = recorrected.json()
    assert body["quality_state"] == "user_corrected"
    assert body["corrected_unit"] is None
    assert body["excluded_at"] is not None
    assert body["exclusion_reason"] == "typo"
