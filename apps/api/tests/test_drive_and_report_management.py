"""Tests for Drive projections, rename, private download, and immediate report deletion."""

from pathlib import Path

from document_fixtures import pdf_bytes
from fastapi.testclient import TestClient

from app import models
from app.database import get_db


def auth(user_id: str = "user_1") -> dict[str, str]:
    return {"Authorization": f"Bearer {user_id}"}


def create_profile(
    client: TestClient,
    *,
    name: str = "Asha",
    relationship: str = "self",
    user_id: str = "user_1",
) -> dict:
    res = client.post(
        "/profiles",
        headers=auth(user_id),
        json={"display_name": name, "relationship": relationship},
    )
    assert res.status_code == 201, res.text
    return res.json()


def upload_report(
    client: TestClient,
    *,
    content: bytes,
    filename: str = "report.pdf",
    profile_id: str | None = None,
    user_id: str = "user_1",
) -> dict:
    data = {"provisional_profile_id": profile_id} if profile_id else {}
    res = client.post(
        "/ingestions/direct-file",
        headers=auth(user_id),
        files={"uploads": (filename, pdf_bytes(content), "application/pdf")},
        data=data,
    )
    assert res.status_code == 201, res.text
    return res.json()


def assign(
    client: TestClient, *, ingestion_id: str, profile_id: str, user_id: str = "user_1"
) -> dict:
    res = client.post(
        f"/ingestions/{ingestion_id}/assignment/{profile_id}",
        headers=auth(user_id),
    )
    assert res.status_code == 200, res.text
    return res.json()


def test_drive_family_views_month_and_condition_grouping(client: TestClient):
    """Drive groups only resolved reports by month/undated or trusted condition/uncategorized."""
    asha = create_profile(client, name="Asha", relationship="self")
    ravi = create_profile(client, name="Ravi", relationship="father")

    # 1. Unresolved report (no patient match) must NOT appear in Drive.
    unresolved = upload_report(
        client, content=b"Lab report\nCreatinine 1.0 mg/dL", filename="unassigned.pdf"
    )
    assert unresolved["ingestion"]["assignment_state"] == "needs_assignment"

    # 2. Asha dated report (2026-04-02) with a confirmed condition.
    up_asha = upload_report(
        client,
        content=b"Patient: Asha\nLab report 2026-04-02\nCreatinine 1.2 mg/dL",
        filename="asha-apr.pdf",
        profile_id=asha["id"],
    )
    rec_asha = up_asha["record"]
    assert rec_asha is not None

    # Confirm the record_date metadata so it appears in 2026-04.
    ext_asha = client.get(f"/records/{rec_asha['id']}/extraction", headers=auth()).json()
    date_cand = next(
        c for c in ext_asha["metadata_candidates"] if c["metadata_type"] == "record_date"
    )
    assert (
        client.patch(
            f"/records/{rec_asha['id']}/review",
            headers=auth(),
            json={
                "decisions": [
                    {
                        "candidate_type": "metadata",
                        "candidate_id": date_cand["id"],
                        "action": "confirm",
                    }
                ]
            },
        ).status_code
        == 200
    )

    # Seed two condition candidates: one confirmed ("Diabetes"), one pending ("Hypertension").
    with next(get_db()) as db:
        part = (
            db.query(models.IngestionPart)
            .filter_by(ingestion_id=up_asha["ingestion"]["id"])
            .first()
        )
        assert part is not None
        c1 = models.MemoryCandidate(
            account_id=part.account_id,
            ingestion_id=up_asha["ingestion"]["id"],
            record_id=rec_asha["id"],
            profile_id=asha["id"],
            attempt_id=ext_asha["attempts"][-1]["id"],
            subtype="documented_condition_candidate",
            label="Diabetes",
            original_value={"text": "Diabetes"},
            exact_condition_text="Diabetes",
            confidence=0.95,
        )
        c2 = models.MemoryCandidate(
            account_id=part.account_id,
            ingestion_id=up_asha["ingestion"]["id"],
            record_id=rec_asha["id"],
            profile_id=asha["id"],
            attempt_id=ext_asha["attempts"][-1]["id"],
            subtype="documented_condition_candidate",
            label="Hypertension",
            original_value={"text": "Hypertension"},
            exact_condition_text="Hypertension",
            confidence=0.95,
        )
        db.add_all([c1, c2])
        db.flush()
        db.add_all(
            [
                models.SourceReference(
                    account_id=part.account_id,
                    part_id=part.id,
                    memory_candidate_id=c1.id,
                    logical_page=1,
                    text_span="Diabetes",
                    bounding_polygon=[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]],
                ),
                models.SourceReference(
                    account_id=part.account_id,
                    part_id=part.id,
                    memory_candidate_id=c2.id,
                    logical_page=1,
                    text_span="Hypertension",
                    bounding_polygon=[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0]],
                ),
            ]
        )
        db.commit()
        c1_id = c1.id

    assert (
        client.patch(
            f"/records/{rec_asha['id']}/review",
            headers=auth(),
            json={
                "decisions": [
                    {"candidate_type": "memory", "candidate_id": c1_id, "action": "confirm"}
                ]
            },
        ).status_code
        == 200
    )

    # 3. Ravi undated report with no condition.
    up_ravi = upload_report(
        client,
        content=b"Patient: Ravi\nLab report\nHemoglobin 14.0 g/dL",
        filename="ravi-undated.pdf",
        profile_id=ravi["id"],
    )
    assert up_ravi["record"] is not None

    # All Family by month: 2026-04 then undated; unresolved excluded.
    drive_month = client.get("/drive", params={"group_by": "month"}, headers=auth())
    assert drive_month.status_code == 200
    groups = drive_month.json()["groups"]
    assert [g["key"] for g in groups] == ["2026-04", "undated"]
    assert [g["items"][0]["display_filename"] for g in groups] == [
        "asha-apr.pdf",
        "ravi-undated.pdf",
    ]

    # Member filter for Ravi shows only Ravi's undated report.
    drive_ravi = client.get(
        "/drive", params={"group_by": "month", "profile_id": ravi["id"]}, headers=auth()
    )
    assert drive_ravi.status_code == 200
    assert [g["key"] for g in drive_ravi.json()["groups"]] == ["undated"]
    assert len(drive_ravi.json()["groups"][0]["items"]) == 1

    # All Family by condition: confirmed Diabetes + Uncategorized (Ravi); pending Hypertension excluded!
    drive_cond = client.get("/drive", params={"group_by": "condition"}, headers=auth())
    assert drive_cond.status_code == 200
    cond_groups = drive_cond.json()["groups"]
    assert [g["label"] for g in cond_groups] == ["Diabetes", "Uncategorized"]
    assert cond_groups[0]["items"][0]["record_id"] == rec_asha["id"]
    assert cond_groups[1]["items"][0]["record_id"] == up_ravi["record"]["id"]

    # Foreign profile and unknown query params fail closed.
    assert (
        client.get("/drive", params={"profile_id": asha["id"]}, headers=auth("other")).status_code
        == 404
    )
    assert client.get("/drive", params={"unexpected": "1"}, headers=auth()).status_code == 422


def test_rename_download_and_delete_tombstone(client: TestClient, tmp_path: Path):
    """Rename preserves original filename/object key; download streams privately; delete purges cleanly."""
    storage_root = tmp_path / "storage"
    asha = create_profile(client, name="Asha")
    raw_pdf = pdf_bytes(
        b"Patient: Asha\nPrescription 2026-05-01\nTablet metformin 500 mg\nCreatinine 1.2 mg/dL"
    )
    upload = client.post(
        "/ingestions/direct-file",
        headers=auth(),
        files={"uploads": ("orig-rx.pdf", raw_pdf, "application/pdf")},
        data={"provisional_profile_id": asha["id"]},
    )
    assert upload.status_code == 201
    body = upload.json()
    ingestion_id = body["ingestion"]["id"]
    part_id = body["parts"][0]["id"]
    record_id = body["record"]["id"]

    # Confirm prescription so a MemoryFact exists before deletion.
    ext = client.get(f"/records/{record_id}/extraction", headers=auth()).json()
    assert len(ext["parts"]) == 1
    med = next(c for c in ext["memory_candidates"] if c["subtype"] == "prescription_medication")
    assert (
        client.patch(
            f"/records/{record_id}/review",
            headers=auth(),
            json={
                "decisions": [
                    {"candidate_type": "memory", "candidate_id": med["id"], "action": "confirm"}
                ]
            },
        ).status_code
        == 200
    )

    with next(get_db()) as db:
        part_row = db.query(models.IngestionPart).filter_by(id=part_id).one()
        original_key = part_row.object_key
        attempt_row = db.query(models.ExtractionAttempt).first()
        assert attempt_row is not None
        raw_output_key = attempt_row.raw_output_object_key
        assert raw_output_key is not None
        assert (storage_root / original_key).exists()
        assert (storage_root / raw_output_key).exists()

    # Rename report and verify Drive + Record reflect new display name while original filename & key stay unchanged.
    renamed = client.patch(
        f"/ingestions/{ingestion_id}/rename",
        headers=auth(),
        json={"display_filename": "May Metformin Rx"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["display_filename"] == "May Metformin Rx"

    drive_items = client.get("/drive", headers=auth()).json()["groups"][0]["items"]
    assert drive_items[0]["display_filename"] == "May Metformin Rx"

    with next(get_db()) as db:
        part_after = db.query(models.IngestionPart).filter_by(id=part_id).one()
        assert part_after.original_filename == "orig-rx.pdf"
        assert part_after.object_key == original_key

    # Authorized private download delivers exact bytes with private headers.
    dl = client.get(f"/ingestions/{ingestion_id}/parts/{part_id}/download", headers=auth())
    assert dl.status_code == 200
    assert dl.content == raw_pdf
    assert dl.headers["cache-control"] == "private, no-store"
    assert dl.headers["x-content-type-options"] == "nosniff"
    assert 'filename="orig-rx.pdf"' in dl.headers["content-disposition"]

    # Foreign user cannot download, rename, or delete.
    assert (
        client.get(
            f"/ingestions/{ingestion_id}/parts/{part_id}/download", headers=auth("other")
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/ingestions/{ingestion_id}/rename",
            headers=auth("other"),
            json={"display_filename": "Hacked"},
        ).status_code
        == 404
    )
    assert client.delete(f"/ingestions/{ingestion_id}", headers=auth("other")).status_code == 404

    # Delete report: tombstoned immediately, files purged, derived data invalidated.
    deleted = client.delete(f"/ingestions/{ingestion_id}", headers=auth())
    assert deleted.status_code == 200
    assert deleted.json()["purged_objects"] == 2

    assert not (storage_root / original_key).exists()
    assert not (storage_root / raw_output_key).exists()

    # Feed, Drive, detail, download, rename, delete, memory, observations all hide or 404 it immediately.
    assert client.get("/feed", headers=auth()).json()["items"] == []
    assert client.get("/drive", headers=auth()).json()["groups"] == []
    assert client.get(f"/ingestions/{ingestion_id}/extraction", headers=auth()).status_code == 404
    assert client.get(f"/records/{record_id}", headers=auth()).status_code == 404
    assert (
        client.get(
            f"/ingestions/{ingestion_id}/parts/{part_id}/download", headers=auth()
        ).status_code
        == 404
    )
    assert client.delete(f"/ingestions/{ingestion_id}", headers=auth()).status_code == 404
    assert client.get(f"/profiles/{asha['id']}/memory", headers=auth()).json()["facts"] == []
    assert (
        client.get(f"/profiles/{asha['id']}/observations", headers=auth()).json()["observations"]
        == []
    )

    # Non-PHI citation tombstone retained on MemoryFact; all sensitive derived rows removed.
    with next(get_db()) as db:
        fact = db.query(models.MemoryFact).filter_by(source_record_id=record_id).one()
        assert fact.is_active is False
        assert fact.source_candidate_id is None
        assert fact.source_reference_id is None
        assert fact.title == "Deleted report"
        assert fact.details == {"tombstoned": True}
        assert db.query(models.SourceReference).count() == 0
        assert db.query(models.PatientEvidence).count() == 0
        assert db.query(models.DocumentMetadataCandidate).count() == 0
        assert db.query(models.MemoryCandidate).count() == 0
        assert db.query(models.MetricObservation).count() == 0
        part_after_del = db.query(models.IngestionPart).filter_by(id=part_id).one()
        assert part_after_del.original_filename == "deleted"
        assert part_after_del.object_key == ""


def test_delete_cancels_queued_extraction_and_supports_idempotent_cleanup_retry(
    make_client, tmp_path: Path
):
    """Deleting a queued report cancels its job, blocks running it, and allows retryable object purge."""
    from app.ai.mock_provider import MockExtractor
    from app.config import get_settings
    from app.services.drive import purge_tombstoned_objects
    from app.services.extraction import run_extraction_job
    from app.storage import LocalPrivateStorage

    client = make_client(EXTRACTION_RUN_INLINE="false")
    storage_root = tmp_path / "storage"
    asha = create_profile(client, name="Asha")
    upload = client.post(
        "/ingestions/direct-file",
        headers=auth(),
        files={
            "uploads": (
                "queued.pdf",
                pdf_bytes(b"Patient: Asha\nCreatinine 1.1 mg/dL"),
                "application/pdf",
            )
        },
        data={"provisional_profile_id": asha["id"]},
    )
    assert upload.status_code == 201
    body = upload.json()
    ingestion_id = body["ingestion"]["id"]
    job_id = body["extraction_job"]["id"]
    assert body["extraction_job"]["status"] == "queued"

    # Delete while queued.
    deleted = client.delete(f"/ingestions/{ingestion_id}", headers=auth())
    assert deleted.status_code == 200

    # Job is cancelled and running it does not resurrect derived rows or flip status to failed.
    storage = LocalPrivateStorage(get_settings())
    with next(get_db()) as db:
        job = db.query(models.ExtractionJob).filter_by(id=job_id).one()
        assert job.status == "cancelled"
        after_run = run_extraction_job(
            db, job_id=job_id, storage=storage, extractor=MockExtractor()
        )
        assert after_run.status == "cancelled"
        assert db.query(models.MetricObservation).count() == 0

        # Simulate a leftover object key that failed initial purge, then retry cleanup idempotently.
        part = db.query(models.IngestionPart).filter_by(ingestion_id=ingestion_id).one()
        leftover = storage_root / "accounts" / part.account_id / "leftover.bin"
        leftover.parent.mkdir(parents=True, exist_ok=True)
        leftover.write_bytes(b"temp")
        part.object_key = str(leftover.relative_to(storage_root))
        db.commit()

        purged = purge_tombstoned_objects(
            db, account_id=part.account_id, ingestion_id=ingestion_id, storage=storage
        )
        assert purged == 1
        assert not leftover.exists()
        assert (
            purge_tombstoned_objects(
                db, account_id=part.account_id, ingestion_id=ingestion_id, storage=storage
            )
            == 0
        )
