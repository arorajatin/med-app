"""Tests for the Mumbai Supabase private data boundary, RLS context, storage, and retention."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import models
from app.ai.base import Extractor
from app.config import Settings
from app.database import _attach_rls_pool_reset
from app.services.drive import delete_ingestion
from app.services.extraction import run_extraction_job
from app.services.retention import (
    FAILURE_ENVELOPE_TTL_DAYS,
    process_deletion_cleanup_jobs,
    purge_expired_failure_envelopes,
    record_safe_failure_envelope,
)
from app.services.rls import (
    AUTHENTICATED_RLS_ROLE,
    RLS_RESET_STATEMENTS,
    WORKER_CLEANUP_ROLE,
    WORKER_EXTRACTION_ROLE,
    apply_request_rls_context,
    apply_worker_rls_context,
    reset_rls_connection_state,
)
from app.storage import (
    HttpResponse,
    LocalPrivateStorage,
    PrivateStorage,
    PrivateStorageError,
    SupabasePrivateStorage,
    build_raw_output_object_key,
    build_source_part_object_key,
    build_storage,
    redact_signed_url,
    verify_object_key_owner,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PROJECT_ROOT.parents[1]

MINIMAL_PDF = (
    b"%PDF-1.4\n"
    b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
    b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
    b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >> endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n"
    b"0000000058 00000 n \n0000000115 00000 n \n"
    b"trailer << /Size 4 /Root 1 0 R >>\nstartxref\n183\n%%EOF\n"
)


def _valid_production_kwargs(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "environment": "production",
        "database_url": "postgresql://app_user:secret@db.mumprojref123.supabase.co:5432/postgres",
        "storage_backend": "supabase",
        "supabase_data_boundary_enabled": True,
        "supabase_region": "ap-south-1",
        "supabase_project_ref": "mumprojref123",
        "supabase_url": "https://mumprojref123.supabase.co",
        "supabase_storage_bucket": "private-medical-records",
        "supabase_service_storage_key": "storage-workload-secret-key",
        "supabase_signed_url_ttl_seconds": 60,
        "dev_auth_enabled": False,
        "aws_region": "ap-south-1",
        "extraction_queue_backend": "sqs",
        "extraction_run_inline": False,
        "aws_extraction_sqs_queue_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-extraction-dispatch",
        "aws_extraction_dlq_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-extraction-dlq",
        "aws_extraction_callback_sqs_queue_url": "https://sqs.ap-south-1.amazonaws.com/123456789012/med-app-textract-callback",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. Fail-closed Mumbai production boundary & extraction capability gates
# ---------------------------------------------------------------------------


def test_production_boundary_accepts_valid_mumbai_config():
    settings = Settings(**_valid_production_kwargs())
    assert settings.supabase_region == "ap-south-1"
    assert settings.storage_backend == "supabase"
    assert settings.supabase_signed_url_ttl_seconds == 60


@pytest.mark.parametrize(
    ("override", "match"),
    [
        ({"dev_auth_enabled": True}, "DEV_AUTH_ENABLED must be false in production"),
        ({"supabase_region": None}, "SUPABASE_REGION must be 'ap-south-1'"),
        ({"supabase_region": "us-east-1"}, "SUPABASE_REGION must be 'ap-south-1'"),
        ({"database_url": "sqlite:///./med_app.db"}, "SQLite fallback is prohibited"),
        (
            {"database_url": "postgresql://postgres:pw@db.mumprojref123.supabase.co:5432/postgres"},
            "Privileged database role 'postgres' is prohibited",
        ),
        (
            {
                "database_url": "postgresql://supabase_admin:pw@db.mumprojref123.supabase.co:5432/postgres"
            },
            "Privileged database role 'supabase_admin' is prohibited",
        ),
        ({"storage_backend": "local"}, "local filesystem fallback is prohibited"),
        ({"supabase_project_ref": None}, "SUPABASE_PROJECT_REF is required"),
        ({"supabase_url": None}, "SUPABASE_URL is required"),
        ({"supabase_url": "http://mumprojref123.supabase.co"}, "valid https:// URL"),
        (
            {"supabase_url": "https://otherproj.supabase.co"},
            "must match the configured SUPABASE_PROJECT_REF",
        ),
        ({"supabase_service_storage_key": None}, "SUPABASE_SERVICE_STORAGE_KEY is required"),
        ({"supabase_signed_url_ttl_seconds": 61}, "between 1 and 60"),
        ({"supabase_signed_url_ttl_seconds": 0}, "between 1 and 60"),
    ],
)
def test_production_boundary_fails_closed_on_invalid_config(override, match):
    with pytest.raises(ValidationError, match=match):
        Settings(**_valid_production_kwargs(**override))


def test_data_boundary_flag_enforces_mumbai_even_outside_production_env():
    with pytest.raises(ValidationError, match="SUPABASE_REGION must be 'ap-south-1'"):
        Settings(
            environment="staging",
            supabase_data_boundary_enabled=True,
            supabase_region="ap-southeast-1",
            database_url="postgresql://app_user:pw@host:5432/db",
            storage_backend="supabase",
            supabase_project_ref="proj123",
            supabase_url="https://proj123.supabase.co",
            supabase_service_storage_key="key-123",
        )


def test_production_extraction_gate_requires_mumbai_aws_kms_zdr_and_non_mock():
    valid_ext = Settings(
        **_valid_production_kwargs(
            production_extraction_enabled=True,
            extraction_provider="aws_textract_bedrock",
            aws_region="ap-south-1",
            aws_kms_key_arn="arn:aws:kms:ap-south-1:123456789012:key/abc-123",
            aws_textract_staging_bucket="med-app-textract-staging-mumbai",
            bedrock_zdr_verified=True,
        )
    )
    assert valid_ext.production_extraction_enabled is True
    assert valid_ext.bedrock_zdr_verified is True

    for override, match in [
        ({"extraction_provider": "mock"}, "EXTRACTION_PROVIDER cannot be 'mock'"),
        ({"aws_region": "us-west-2"}, "AWS_REGION must be 'ap-south-1'"),
        ({"aws_kms_key_arn": None}, "AWS_KMS_KEY_ARN is required"),
        (
            {"aws_kms_key_arn": "arn:aws:kms:us-east-1:123456789012:key/abc-123"},
            "AWS_KMS_KEY_ARN must reference a key in 'ap-south-1'",
        ),
        ({"aws_textract_staging_bucket": None}, "AWS_TEXTRACT_STAGING_BUCKET is required"),
        ({"bedrock_zdr_verified": False}, "BEDROCK_ZDR_VERIFIED must be true"),
    ]:
        kwargs = _valid_production_kwargs(
            production_extraction_enabled=True,
            extraction_provider="aws_textract_bedrock",
            aws_region="ap-south-1",
            aws_kms_key_arn="arn:aws:kms:ap-south-1:123456789012:key/abc-123",
            aws_textract_staging_bucket="med-app-textract-staging-mumbai",
            bedrock_zdr_verified=True,
        )
        kwargs.update(override)
        with pytest.raises(ValidationError, match=match):
            Settings(**kwargs)


def test_build_storage_prohibits_local_fallback_when_boundary_or_extraction_enabled():
    local_settings = Settings(environment="local", storage_backend="local")
    assert isinstance(build_storage(local_settings), LocalPrivateStorage)

    prod_settings = Settings(**_valid_production_kwargs())
    assert isinstance(build_storage(prod_settings), SupabasePrivateStorage)

    tampered = prod_settings.model_copy(update={"storage_backend": "local"})
    with pytest.raises(PrivateStorageError, match="Local filesystem storage is prohibited"):
        build_storage(tampered)

    extraction_only = local_settings.model_copy(update={"production_extraction_enabled": True})
    with pytest.raises(PrivateStorageError, match="Local filesystem storage is prohibited"):
        build_storage(extraction_only)


# ---------------------------------------------------------------------------
# 2. Request & Worker RLS session context and pool reset
# ---------------------------------------------------------------------------


class _FakePostgresSession:
    def __init__(self) -> None:
        self.executed: list[tuple[str, dict[str, object] | None]] = []

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    def execute(self, statement, params=None):
        self.executed.append((str(statement), params))


def test_apply_request_rls_context_on_postgresql_and_sqlite(tmp_path):
    pg_session = _FakePostgresSession()
    applied = apply_request_rls_context(
        pg_session,  # type: ignore[arg-type]
        account_id="acc-123",
        provider_subject="sub-abc",
    )
    assert applied is True
    sqls = [sql for sql, _ in pg_session.executed]
    assert "set_config('request.jwt.claim.sub', :provider_subject, true)" in sqls[0]
    assert "set_config('request.jwt.claim.role', 'authenticated', true)" in sqls[1]
    assert sqls[2] == f"SET LOCAL ROLE {AUTHENTICATED_RLS_ROLE}"
    assert not any("app.account_id" in s for s in sqls)

    with pytest.raises(ValueError, match="account_id and provider_subject"):
        apply_request_rls_context(pg_session, account_id="  ", provider_subject="sub")  # type: ignore[arg-type]

    sqlite_engine = create_engine(f"sqlite:///{tmp_path / 'rls_noop.db'}")
    try:
        with Session(sqlite_engine) as db:
            assert (
                apply_request_rls_context(db, account_id="acc-123", provider_subject="sub-abc")
                is False
            )
    finally:
        sqlite_engine.dispose()


def test_apply_worker_rls_context_allows_only_scoped_non_bypass_roles():
    pg_session = _FakePostgresSession()
    assert (
        apply_worker_rls_context(
            pg_session,  # type: ignore[arg-type]
            role=WORKER_EXTRACTION_ROLE,
            work_id="job-1",
        )
        is True
    )
    assert pg_session.executed == [
        (f"SET LOCAL ROLE {WORKER_EXTRACTION_ROLE}", None),
        ("SELECT app_private.set_extraction_worker_context(:work_id)", {"work_id": "job-1"}),
    ]

    pg_cleanup = _FakePostgresSession()
    assert (
        apply_worker_rls_context(
            pg_cleanup,  # type: ignore[arg-type]
            role=WORKER_CLEANUP_ROLE,
            work_id="cleanup-9",
        )
        is True
    )
    assert pg_cleanup.executed == [
        (f"SET LOCAL ROLE {WORKER_CLEANUP_ROLE}", None),
        ("SELECT app_private.set_cleanup_worker_context(:work_id)", {"work_id": "cleanup-9"}),
    ]

    for forbidden in ("postgres", "service_role", "supabase_admin", "unknown_role"):
        with pytest.raises(ValueError, match="Unsupported or privileged worker RLS role"):
            apply_worker_rls_context(pg_session, role=forbidden, work_id="job-1")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="work_id is required"):
        apply_worker_rls_context(pg_session, role=WORKER_EXTRACTION_ROLE, work_id="   ")  # type: ignore[arg-type]


def test_reset_rls_connection_state_and_pool_reset_commit_behavior():
    executed: list[str] = []

    class _FakeConnection:
        dialect = SimpleNamespace(name="postgresql")

        def execute(self, stmt):
            executed.append(str(stmt))

    reset_rls_connection_state(_FakeConnection())  # type: ignore[arg-type]
    assert tuple(executed) == RLS_RESET_STATEMENTS

    # Verify pool reset hook commits when autocommit=False and skips when terminate_only=True
    pg_engine = create_engine("postgresql+psycopg://u:p@localhost:5432/db")
    try:
        _attach_rls_pool_reset(pg_engine)
        listeners = pg_engine.pool.dispatch.reset.listeners
        assert listeners

        class _FakeCursor:
            def __init__(self, log: list[str]) -> None:
                self.log = log

            def execute(self, sql: str) -> None:
                self.log.append(sql)

            def close(self) -> None:
                pass

        class _FakeDbapiConn:
            def __init__(self) -> None:
                self.autocommit = False
                self.log: list[str] = []
                self.committed = 0

            def cursor(self) -> _FakeCursor:
                return _FakeCursor(self.log)

            def commit(self) -> None:
                self.committed += 1

        conn_skip = _FakeDbapiConn()
        listeners[-1](conn_skip, None, SimpleNamespace(terminate_only=True))
        assert conn_skip.log == []
        assert conn_skip.committed == 0

        conn_reset = _FakeDbapiConn()
        listeners[-1](conn_reset, None, SimpleNamespace(terminate_only=False))
        assert tuple(conn_reset.log) == RLS_RESET_STATEMENTS
        assert conn_reset.committed == 1
    finally:
        pg_engine.dispose()


# ---------------------------------------------------------------------------
# 3. PostgreSQL offline DDL (`alembic upgrade/downgrade --sql`) & storage SQL
# ---------------------------------------------------------------------------


def test_postgresql_offline_migration_emits_rls_grants_and_clean_downgrade(capsys):
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = "postgresql+psycopg://user:pw@localhost:5432/med_app"

    command.upgrade(config, "head", sql=True)
    upgrade_ddl = capsys.readouterr().out

    assert "CREATE SCHEMA IF NOT EXISTS app_private" in upgrade_ddl
    assert "CREATE ROLE app_authenticated NOLOGIN NOBYPASSRLS" in upgrade_ddl
    assert "CREATE ROLE app_extraction_worker NOLOGIN NOBYPASSRLS" in upgrade_ddl
    assert "CREATE ROLE app_cleanup_worker NOLOGIN NOBYPASSRLS" in upgrade_ddl
    assert "CREATE OR REPLACE FUNCTION app_private.current_account_id()" in upgrade_ddl
    assert "SECURITY DEFINER" in upgrade_ddl
    assert "SET search_path = pg_catalog, public" in upgrade_ddl
    assert "app_private.worker_account_id" in upgrade_ddl
    assert "app_private.set_extraction_worker_context(p_job_id text)" in upgrade_ddl
    assert "app_private.set_cleanup_worker_context(p_cleanup_job_id text)" in upgrade_ddl
    assert "app_private.claim_next_extraction_job_id()" in upgrade_ddl
    assert "app_private.claim_pending_cleanup_job_ids(p_limit integer DEFAULT 50)" in upgrade_ddl
    assert "GRANT USAGE ON SCHEMA public TO app_authenticated" in upgrade_ddl
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON public.ingestions" in upgrade_ddl
    assert "CREATE TABLE deletion_cleanup_jobs" in upgrade_ddl
    assert "CREATE TABLE safe_failure_envelopes" in upgrade_ddl
    assert "ck_safe_failure_envelopes_source_channel" in upgrade_ddl

    for table in (
        "accounts",
        "auth_identities",
        "profiles",
        "ingestions",
        "ingestion_parts",
        "medical_records",
        "extraction_jobs",
        "extraction_attempts",
        "metric_observations",
        "memory_candidates",
        "memory_facts",
        "deletion_cleanup_jobs",
        "safe_failure_envelopes",
        "telegram_webhook_updates",
        "chat_conversations",
        "chat_messages",
        "chat_personal_citations",
        "chat_external_citations",
    ):
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in upgrade_ddl
        assert f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY" in upgrade_ddl

    command.downgrade(config, "20260721_0001:base", sql=True)
    downgrade_ddl = capsys.readouterr().out
    drop_accounts_pos = downgrade_ddl.index("DROP TABLE accounts")
    drop_schema_pos = downgrade_ddl.index("DROP SCHEMA IF EXISTS app_private CASCADE")
    assert drop_accounts_pos < drop_schema_pos

    # Verify infra/supabase/rls_and_storage.sql uses AS RESTRICTIVE and isolates attempts/
    storage_sql = (REPO_ROOT / "infra" / "supabase" / "rls_and_storage.sql").read_text()
    assert "AS RESTRICTIVE" in storage_sql
    assert "split_part(name, '/', 5) = 'parts'" in storage_sql
    assert "split_part(name, '/', 5) IN ('parts', 'attempts')" in storage_sql


# ---------------------------------------------------------------------------
# 4. Shared LocalPrivateStorage + mocked SupabasePrivateStorage contract
# ---------------------------------------------------------------------------


class _FakeSupabaseTransport:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_delete_keys: set[str] = set()
        self.override_signed_path: str | None = None

    def __call__(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
    ) -> HttpResponse:
        self.calls.append((method, url))
        if "/storage/v1/object/sign/" in url and method == "POST":
            key = url.split("/storage/v1/object/sign/private-medical-records/", 1)[1]
            if key not in self.objects:
                return HttpResponse(404, b'{"error":"not_found"}')
            signed_path = (
                self.override_signed_path
                if self.override_signed_path is not None
                else f"/object/sign/private-medical-records/{key}?token=super-secret-signed-token"
            )
            return HttpResponse(200, json.dumps({"signedURL": signed_path}).encode())

        if "/storage/v1/object/authenticated/" in url and method == "GET":
            key = url.split("/storage/v1/object/authenticated/private-medical-records/", 1)[1]
            if key not in self.objects:
                return HttpResponse(404, b"")
            return HttpResponse(200, self.objects[key])

        if "/storage/v1/object/private-medical-records/" in url:
            key = url.split("/storage/v1/object/private-medical-records/", 1)[1]
            if method == "POST":
                self.objects[key] = body or b""
                return HttpResponse(200, b'{"Key":"ok"}')
            if method == "DELETE":
                if key in self.fail_delete_keys:
                    return HttpResponse(503, b"transient failure")
                if key not in self.objects:
                    return HttpResponse(404, b"")
                del self.objects[key]
                return HttpResponse(200, b"{}")

        return HttpResponse(400, b"unexpected request")


@pytest.mark.parametrize("backend", ["local", "supabase"])
def test_shared_private_storage_contract(backend, tmp_path):
    if backend == "local":
        storage: PrivateStorage = LocalPrivateStorage(
            Settings(environment="test", local_storage_root=str(tmp_path / "store"))
        )
    else:
        transport = _FakeSupabaseTransport()
        storage = SupabasePrivateStorage(
            Settings(**_valid_production_kwargs()),
            transport=transport,
        )

    assert isinstance(storage, PrivateStorage)

    stored = storage.save_bytes(
        account_id="acc-owner",
        ingestion_id="ing-1",
        part_id="part-1",
        filename="Asha_CBC_Report.pdf",
        content=MINIMAL_PDF,
    )
    assert re.match(
        r"^accounts/acc-owner/ingestions/ing-1/parts/part-1/[0-9a-f-]+$",
        stored.object_key,
    )
    assert "Asha" not in stored.object_key
    assert "CBC" not in stored.object_key
    assert storage.read_bytes(stored.object_key) == MINIMAL_PDF

    bucket, raw_key = storage.save_raw_output(
        account_id="acc-owner",
        ingestion_id="ing-1",
        attempt_id="att-1",
        payload=b'{"raw":"ok"}',
    )
    assert bucket == stored.storage_bucket
    assert re.match(
        r"^accounts/acc-owner/ingestions/ing-1/attempts/att-1/[0-9a-f-]+$",
        raw_key,
    )
    assert storage.read_bytes(raw_key) == b'{"raw":"ok"}'

    signed = storage.create_signed_read_url(
        account_id="acc-owner",
        object_key=stored.object_key,
        expires_in_seconds=45,
    )
    assert signed.expires_in_seconds == 45
    assert "/object/public/" not in signed.url
    assert "<redacted>" in repr(signed)
    assert "super-secret-signed-token" not in repr(signed)

    with pytest.raises(ValueError, match="between 1 and 60"):
        storage.create_signed_read_url(
            account_id="acc-owner",
            object_key=stored.object_key,
            expires_in_seconds=61,
        )

    with pytest.raises(PermissionError, match="Cross-account"):
        storage.create_signed_read_url(
            account_id="acc-intruder",
            object_key=stored.object_key,
        )

    storage.delete_object(stored.object_key)
    storage.delete_object(stored.object_key)
    with pytest.raises(FileNotFoundError):
        storage.read_bytes(stored.object_key)


def test_local_storage_rejects_path_traversal(tmp_path):
    storage = LocalPrivateStorage(
        Settings(environment="test", local_storage_root=str(tmp_path / "store"))
    )
    outside = tmp_path / "secret.txt"
    outside.write_text("do not read")

    with pytest.raises(PermissionError, match="path traversal"):
        storage.read_bytes("../secret.txt")
    with pytest.raises(PermissionError, match="path traversal"):
        storage.delete_object("../secret.txt")
    assert outside.exists()


def test_supabase_storage_rejects_public_and_cross_origin_signed_urls_and_redacts():
    transport = _FakeSupabaseTransport()
    storage = SupabasePrivateStorage(
        Settings(**_valid_production_kwargs()),
        transport=transport,
    )
    stored = storage.save_bytes(
        account_id="acc-1",
        ingestion_id="ing-1",
        part_id="part-1",
        filename="report.pdf",
        content=MINIMAL_PDF,
    )

    transport.override_signed_path = f"/object/public/private-medical-records/{stored.object_key}"
    with pytest.raises(PrivateStorageError, match="Public object URLs are prohibited") as exc_info:
        storage.create_signed_read_url(account_id="acc-1", object_key=stored.object_key)
    assert exc_info.value.__cause__ is None

    transport.override_signed_path = "https://evil.example.com/storage/v1/object/sign/k?token=x"
    with pytest.raises(PrivateStorageError, match="match the configured Supabase origin"):
        storage.create_signed_read_url(account_id="acc-1", object_key=stored.object_key)

    transport.override_signed_path = "http://mumprojref123.supabase.co/storage/v1/object/sign/k"
    with pytest.raises(PrivateStorageError, match="use https"):
        storage.create_signed_read_url(account_id="acc-1", object_key=stored.object_key)

    redacted = redact_signed_url(
        "GET https://proj.supabase.co/storage/v1/object/sign/b/k?token=secret123&apikey=key456"
    )
    assert "secret123" not in redacted
    assert "key456" not in redacted
    assert "token=<redacted>" in redacted

    with pytest.raises(PermissionError):
        verify_object_key_owner(account_id="acc-1", object_key="accounts/acc-1/../acc-2/x")
    assert (
        build_source_part_object_key(
            account_id="a1", ingestion_id="i1", part_id="p1", object_id="o1"
        )
        == "accounts/a1/ingestions/i1/parts/p1/o1"
    )
    assert (
        build_raw_output_object_key(
            account_id="a1", ingestion_id="i1", attempt_id="t1", object_id="o1"
        )
        == "accounts/a1/ingestions/i1/attempts/t1/o1"
    )


# ---------------------------------------------------------------------------
# 5. DeletionCleanupJob retry, 30-day envelope purge, & upload/extraction wiring
# ---------------------------------------------------------------------------


def test_deletion_cleanup_job_persists_and_retries_partial_storage_failure(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'retention.db'}"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = db_url
    command.upgrade(config, "head")

    transport = _FakeSupabaseTransport()
    storage = SupabasePrivateStorage(
        Settings(**_valid_production_kwargs()),
        transport=transport,
    )

    engine = create_engine(db_url)
    try:
        with Session(engine) as db:
            account = models.Account(id="acc-del")
            db.add(account)
            db.flush()
            identity = models.AuthIdentity(
                id="id-del",
                account_id=account.id,
                provider="test",
                provider_subject="sub-del",
                verified_at=models.utcnow(),
            )
            db.add(identity)
            ingestion = models.Ingestion(
                id="ing-del",
                account_id=account.id,
                source_channel="direct_file",
                upload_state="complete",
                assignment_state="unassigned",
                extraction_state="completed",
                display_filename="Private Lab.pdf",
                completed_at=models.utcnow(),
            )
            db.add(ingestion)
            db.flush()

            stored = storage.save_bytes(
                account_id=account.id,
                ingestion_id=ingestion.id,
                part_id="part-del",
                filename="Private Lab.pdf",
                content=MINIMAL_PDF,
            )
            part = models.IngestionPart(
                id="part-del",
                account_id=account.id,
                ingestion_id=ingestion.id,
                ordinal=0,
                storage_bucket=stored.storage_bucket,
                object_key=stored.object_key,
                original_filename=stored.filename,
                detected_mime_type=stored.mime_type,
                size_bytes=stored.size_bytes,
                sha256=stored.sha256,
                authorization_basis="authenticated_session",
                received_at=models.utcnow(),
                actor_identity_id=identity.id,
            )
            db.add(part)
            db.commit()

            transport.fail_delete_keys.add(stored.object_key)
            result = delete_ingestion(
                db,
                account_id=account.id,
                ingestion_id=ingestion.id,
                storage=storage,
            )
            assert result.purged_objects == 0

            db.refresh(ingestion)
            assert ingestion.tombstoned_at is not None
            job = db.query(models.DeletionCleanupJob).one()
            assert job.status == "failed"
            assert job.attempts == 1
            assert job.last_error_code == "storage_delete_failed"
            assert job.pending_object_keys == [stored.object_key]
            assert job.completed_at is None

            transport.fail_delete_keys.clear()
            processed = process_deletion_cleanup_jobs(db, storage=storage)
            assert processed == 1

            db.refresh(job)
            db.refresh(part)
            assert job.status == "completed"
            assert job.attempts == 2
            assert job.pending_object_keys == []
            assert job.last_error_code is None
            assert job.completed_at is not None
            assert part.object_key == ""
            with pytest.raises(FileNotFoundError):
                storage.read_bytes(stored.object_key)

            assert process_deletion_cleanup_jobs(db, storage=storage) == 0
    finally:
        engine.dispose()


def test_safe_failure_envelopes_allowlist_and_purge_after_30_days(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'envelopes.db'}"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = db_url
    command.upgrade(config, "head")

    engine = create_engine(db_url)
    try:
        with Session(engine) as db:
            db.add(models.Account(id="acc-env"))
            db.commit()

            t0 = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
            old_env = record_safe_failure_envelope(
                db,
                account_id="acc-env",
                stage="extraction",
                source_channel="direct_file",
                failure_code="textract_timeout",
                now=t0,
            )
            assert old_env.failure_code == "textract_timeout"
            assert old_env.expires_at.replace(tzinfo=UTC) == t0 + timedelta(
                days=FAILURE_ENVELOPE_TTL_DAYS
            )

            with pytest.raises(ValueError, match="source_channel"):
                record_safe_failure_envelope(
                    db,
                    account_id="acc-env",
                    stage="upload",
                    source_channel="patient_email@example.com",
                    failure_code="bad",
                )

            sanitized_env = record_safe_failure_envelope(
                db,
                account_id="acc-env",
                stage="upload",
                failure_code="Patient Asha Rao HbA1c 8.1% failed!",
                now=t0 + timedelta(days=10),
            )
            assert sanitized_env.failure_code == "unknown_failure"

            assert purge_expired_failure_envelopes(db, now=t0 + timedelta(days=29)) == 0
            assert db.query(models.SafeFailureEnvelope).count() == 2

            assert purge_expired_failure_envelopes(db, now=t0 + timedelta(days=30)) == 1
            remaining = db.query(models.SafeFailureEnvelope).all()
            assert [row.id for row in remaining] == [sanitized_env.id]
    finally:
        engine.dispose()


class _FailingExtractor(Extractor):
    provider_name = "failing_test_provider"

    def extract(self, parts):
        raise RuntimeError("Patient Asha Rao secret lab value 999")


def test_extraction_failure_records_safe_failure_envelope(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'extract_fail.db'}"
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.attributes["database_url"] = db_url
    command.upgrade(config, "head")

    storage = LocalPrivateStorage(
        Settings(environment="test", local_storage_root=str(tmp_path / "store"))
    )
    engine = create_engine(db_url)
    try:
        with Session(engine) as db:
            account = models.Account(id="acc-ex")
            db.add(account)
            db.flush()
            identity = models.AuthIdentity(
                id="id-ex",
                account_id=account.id,
                provider="test",
                provider_subject="sub-ex",
                verified_at=models.utcnow(),
            )
            db.add(identity)
            ingestion = models.Ingestion(
                id="ing-ex",
                account_id=account.id,
                source_channel="camera",
                upload_state="complete",
                assignment_state="unassigned",
                extraction_state="queued",
                display_filename="Photo.pdf",
                completed_at=models.utcnow(),
            )
            db.add(ingestion)
            db.flush()
            stored = storage.save_bytes(
                account_id=account.id,
                ingestion_id=ingestion.id,
                part_id="part-ex",
                filename="Photo.pdf",
                content=MINIMAL_PDF,
            )
            db.add(
                models.IngestionPart(
                    id="part-ex",
                    account_id=account.id,
                    ingestion_id=ingestion.id,
                    ordinal=0,
                    storage_bucket=stored.storage_bucket,
                    object_key=stored.object_key,
                    original_filename=stored.filename,
                    detected_mime_type=stored.mime_type,
                    size_bytes=stored.size_bytes,
                    sha256=stored.sha256,
                    authorization_basis="authenticated_web_upload",
                    received_at=models.utcnow(),
                    actor_identity_id=identity.id,
                )
            )
            job = models.ExtractionJob(
                id="job-ex",
                account_id=account.id,
                ingestion_id=ingestion.id,
                status="queued",
            )
            db.add(job)
            db.commit()

            run_extraction_job(
                db,
                job_id=job.id,
                storage=storage,
                extractor=_FailingExtractor(),
                use_worker_rls=True,
            )

            envelope = db.query(models.SafeFailureEnvelope).one()
            assert envelope.account_id == account.id
            assert envelope.ingestion_id == ingestion.id
            assert envelope.job_id == job.id
            assert envelope.stage == "extraction"
            assert envelope.source_channel == "camera"
            assert envelope.failure_code == "extraction_failed"
            assert "Asha" not in envelope.failure_code
    finally:
        engine.dispose()
