"""Transaction-scoped PostgreSQL Row-Level Security (RLS) session context helpers."""

from __future__ import annotations

from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

AUTHENTICATED_RLS_ROLE = "app_authenticated"
WORKER_EXTRACTION_ROLE = "app_extraction_worker"
WORKER_CLEANUP_ROLE = "app_cleanup_worker"

ALLOWED_WORKER_ROLES = frozenset({WORKER_EXTRACTION_ROLE, WORKER_CLEANUP_ROLE})
PROHIBITED_PRIVILEGED_ROLES = frozenset({"postgres", "service_role", "supabase_admin", "rdsadmin"})

_WORKER_CONTEXT_FUNCTIONS: dict[str, str] = {
    WORKER_EXTRACTION_ROLE: "app_private.set_extraction_worker_context",
    WORKER_CLEANUP_ROLE: "app_private.set_cleanup_worker_context",
}

RLS_RESET_STATEMENTS: tuple[str, ...] = (
    "RESET ROLE",
    "SELECT set_config('app_private.worker_account_id', '', false)",
    "SELECT set_config('request.jwt.claim.sub', '', false)",
    "SELECT set_config('request.jwt.claim.role', '', false)",
)

_RLS_HOOK_KEY = "_rls_after_begin_attached"
_RLS_REQUEST_KEY = "_rls_request_subject"
_RLS_WORKER_KEY = "_rls_worker_scope"


def _dialect_name(db: Session) -> str | None:
    bind = db.get_bind()
    return getattr(bind.dialect, "name", None)


def _execute_request_rls(target: Session | Connection, provider_subject: str) -> None:
    target.execute(
        text("SELECT set_config('request.jwt.claim.sub', :provider_subject, true)"),
        {"provider_subject": provider_subject},
    )
    target.execute(text("SELECT set_config('request.jwt.claim.role', 'authenticated', true)"))
    target.execute(text(f"SET LOCAL ROLE {AUTHENTICATED_RLS_ROLE}"))


def _execute_worker_rls(target: Session | Connection, role: str, work_id: str) -> None:
    context_fn = _WORKER_CONTEXT_FUNCTIONS[role]
    target.execute(text(f"SET LOCAL ROLE {role}"))
    target.execute(text(f"SELECT {context_fn}(:work_id)"), {"work_id": work_id})


def _ensure_after_begin_reapply(db: Session) -> None:
    """Re-apply active request or worker RLS context whenever a Session starts a new transaction."""

    if db.info.get(_RLS_HOOK_KEY):
        return

    @event.listens_for(db, "after_begin")
    def _reapply_rls(session: Session, transaction, connection: Connection) -> None:
        if getattr(connection.dialect, "name", None) != "postgresql":
            return
        worker_scope = session.info.get(_RLS_WORKER_KEY)
        if worker_scope is not None:
            role, work_id = worker_scope
            _execute_worker_rls(connection, role, work_id)
            return
        provider_subject = session.info.get(_RLS_REQUEST_KEY)
        if provider_subject is not None:
            _execute_request_rls(connection, provider_subject)

    db.info[_RLS_HOOK_KEY] = True


def apply_request_rls_context(
    db: Session,
    *,
    account_id: str,
    provider_subject: str,
) -> bool:
    """Apply transaction-local verified JWT claims and authenticated RLS role on PostgreSQL.

    Returns True when PostgreSQL RLS session statements were issued, or False when
    running on SQLite (local/test). Fails closed if required identity values are blank.
    """

    cleaned_account = account_id.strip()
    cleaned_subject = provider_subject.strip()
    if not cleaned_account or not cleaned_subject:
        raise ValueError("Both account_id and provider_subject are required for RLS context.")

    if _dialect_name(db) != "postgresql":
        return False

    if isinstance(db, Session):
        db.info.pop(_RLS_WORKER_KEY, None)
        db.info[_RLS_REQUEST_KEY] = cleaned_subject
        _ensure_after_begin_reapply(db)

    _execute_request_rls(db, cleaned_subject)
    return True


def apply_worker_rls_context(
    db: Session,
    *,
    role: str,
    work_id: str,
) -> bool:
    """Apply transaction-local non-BYPASSRLS worker role and derive account via work ID.

    Only explicitly allowlisted least-privilege worker roles are permitted. Account
    ownership is derived inside PostgreSQL from persisted state via a locked-down
    SECURITY DEFINER function; callers cannot supply an arbitrary account_id.
    """

    cleaned_role = role.strip()
    cleaned_work_id = work_id.strip()
    if cleaned_role in PROHIBITED_PRIVILEGED_ROLES or cleaned_role not in ALLOWED_WORKER_ROLES:
        raise ValueError(f"Unsupported or privileged worker RLS role: {cleaned_role!r}")
    if not cleaned_work_id:
        raise ValueError("A non-empty persisted work_id is required for worker RLS context.")

    if _dialect_name(db) != "postgresql":
        return False

    if isinstance(db, Session):
        db.info.pop(_RLS_REQUEST_KEY, None)
        db.info[_RLS_WORKER_KEY] = (cleaned_role, cleaned_work_id)
        _ensure_after_begin_reapply(db)

    _execute_worker_rls(db, cleaned_role, cleaned_work_id)
    return True


def claim_next_extraction_job_id(db: Session) -> str | None:
    """Discover the next queued or due retrying extraction job ID under FORCE RLS or SQLite."""

    if _dialect_name(db) == "postgresql":
        db.execute(text(f"SET LOCAL ROLE {WORKER_EXTRACTION_ROLE}"))
        row = db.execute(
            text("SELECT app_private.claim_next_extraction_job_id()")
        ).scalar_one_or_none()
        return str(row) if row is not None else None

    from datetime import UTC, datetime

    from sqlalchemy import or_

    from app import models

    now = datetime.now(UTC)
    job = (
        db.query(models.ExtractionJob.id)
        .filter(
            models.ExtractionJob.is_active_generation.is_(True),
            or_(
                models.ExtractionJob.status == "queued",
                (
                    (models.ExtractionJob.status == "retrying")
                    & or_(
                        models.ExtractionJob.next_retry_at.is_(None),
                        models.ExtractionJob.next_retry_at <= now,
                    )
                ),
            ),
        )
        .order_by(models.ExtractionJob.created_at.asc())
        .first()
    )
    return str(job[0]) if job is not None else None


def claim_pending_outbox_event_ids(db: Session, *, limit: int = 50) -> list[str]:
    """Discover due pending extraction outbox event IDs under PostgreSQL FORCE RLS or SQLite."""

    if _dialect_name(db) == "postgresql":
        db.execute(text(f"SET LOCAL ROLE {WORKER_EXTRACTION_ROLE}"))
        rows = (
            db.execute(
                text("SELECT app_private.claim_pending_outbox_event_ids(:limit)"),
                {"limit": limit},
            )
            .scalars()
            .all()
        )
        return [str(event_id) for event_id in rows]

    from datetime import UTC, datetime

    from sqlalchemy import or_

    from app import models

    now = datetime.now(UTC)
    rows = (
        db.query(models.ExtractionOutboxEvent.id)
        .filter(
            models.ExtractionOutboxEvent.status == "pending",
            or_(
                models.ExtractionOutboxEvent.available_at.is_(None),
                models.ExtractionOutboxEvent.available_at <= now,
            ),
        )
        .order_by(models.ExtractionOutboxEvent.created_at.asc())
        .limit(limit)
        .all()
    )
    return [str(row[0]) for row in rows]


def list_reconcilable_extraction_job_ids(db: Session, *, limit: int = 100) -> list[str]:
    """Discover active non-terminal extraction job IDs for reconciliation under FORCE RLS or SQLite."""

    if _dialect_name(db) == "postgresql":
        db.execute(text(f"SET LOCAL ROLE {WORKER_EXTRACTION_ROLE}"))
        rows = (
            db.execute(
                text("SELECT app_private.list_reconcilable_extraction_job_ids(:limit)"),
                {"limit": limit},
            )
            .scalars()
            .all()
        )
        return [str(job_id) for job_id in rows]

    from app import models

    rows = (
        db.query(models.ExtractionJob.id)
        .filter(
            models.ExtractionJob.is_active_generation.is_(True),
            models.ExtractionJob.status.in_(("queued", "retrying", "extracting")),
        )
        .order_by(models.ExtractionJob.created_at.asc())
        .limit(limit)
        .all()
    )
    return [str(row[0]) for row in rows]


def claim_pending_cleanup_job_ids(
    db: Session,
    *,
    account_id: str | None = None,
    limit: int = 50,
) -> list[str]:
    """Discover pending/failed cleanup job IDs under PostgreSQL FORCE RLS or SQLite."""

    if _dialect_name(db) == "postgresql" and account_id is None:
        db.execute(text(f"SET LOCAL ROLE {WORKER_CLEANUP_ROLE}"))
        rows = (
            db.execute(
                text("SELECT app_private.claim_pending_cleanup_job_ids(:limit)"),
                {"limit": limit},
            )
            .scalars()
            .all()
        )
        return [str(job_id) for job_id in rows]

    from app import models

    query = db.query(models.DeletionCleanupJob.id).filter(
        models.DeletionCleanupJob.status.in_(["pending", "failed"])
    )
    if account_id is not None:
        query = query.filter(models.DeletionCleanupJob.account_id == account_id)
    rows = query.order_by(models.DeletionCleanupJob.created_at.asc()).limit(limit).all()
    return [str(row[0]) for row in rows]


def reset_rls_connection_state(connection: Connection) -> None:
    """Reset PostgreSQL role and custom claims so pooled identity never leaks."""

    if getattr(connection.dialect, "name", None) != "postgresql":
        return

    for statement in RLS_RESET_STATEMENTS:
        connection.execute(text(statement))
