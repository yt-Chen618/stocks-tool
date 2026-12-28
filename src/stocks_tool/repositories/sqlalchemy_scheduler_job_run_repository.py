from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from stocks_tool.db.models import BrokerAccountRecord, SchedulerJobRunRecord, SchedulerTaskStateRecord
from stocks_tool.domain.enums import SchedulerJobRunStatus
from stocks_tool.domain.models import SchedulerJobRun, SchedulerTaskState
from stocks_tool.ports.repository import SchedulerJobRunRepository, SchedulerTaskStateRepository


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


class SQLAlchemySchedulerJobRunRepository(SchedulerJobRunRepository, SchedulerTaskStateRepository):
    def __init__(self, session: Session) -> None:
        self.session = session

    def create_run(
        self, run: SchedulerJobRun, *, update_task_state: bool = True, lease_owner: str | None = None,
    ) -> SchedulerJobRun:
        record = SchedulerJobRunRecord(id=run.id)
        try:
            self._apply_run(record, run)
            if update_task_state and self._upsert_state_from_run(run, lease_owner=lease_owner) is None:
                record.raw_payload = {**(record.raw_payload or {}), "lease_status": "lost"}
            self.session.add(record)
            self.session.commit()
            self.session.refresh(record)
            return self._to_domain(record)
        except Exception:
            self.session.rollback()
            raise

    def list_runs(
        self,
        *,
        external_account_id: str | None = None,
        job_key: str | None = None,
        limit: int = 50,
    ) -> list[SchedulerJobRun]:
        query = (
            select(SchedulerJobRunRecord)
            .order_by(SchedulerJobRunRecord.started_at.desc(), SchedulerJobRunRecord.created_at.desc())
            .limit(limit)
        )
        if external_account_id is not None:
            query = query.where(SchedulerJobRunRecord.external_account_id == external_account_id)
        if job_key is not None:
            query = query.where(SchedulerJobRunRecord.job_key == job_key)
        return [self._to_domain(record) for record in self.session.execute(query).scalars().all()]

    def get_state(
        self,
        *,
        external_account_id: str | None,
        job_key: str,
    ) -> SchedulerTaskState | None:
        record = self._get_state_record(external_account_id=external_account_id, job_key=job_key)
        return self._state_to_domain(record) if record is not None else None

    def list_states(
        self,
        *,
        external_account_id: str | None = None,
        job_key: str | None = None,
        limit: int = 100,
    ) -> list[SchedulerTaskState]:
        query = (
            select(SchedulerTaskStateRecord)
            .order_by(SchedulerTaskStateRecord.updated_at.desc(), SchedulerTaskStateRecord.created_at.desc())
            .limit(limit)
        )
        if external_account_id is not None:
            query = query.where(SchedulerTaskStateRecord.external_account_id == external_account_id)
        if job_key is not None:
            query = query.where(SchedulerTaskStateRecord.job_key == job_key)
        return [self._state_to_domain(record) for record in self.session.execute(query).scalars().all()]

    def try_acquire_lease(
        self,
        *,
        external_account_id: str | None,
        job_key: str,
        job_label: str | None,
        lease_owner: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> SchedulerTaskState:
        try:
            record = self._get_state_record(
                external_account_id=external_account_id,
                job_key=job_key,
                for_update=True,
            )
            if record is None:
                record = SchedulerTaskStateRecord(
                    broker_account_id=self._resolve_broker_account_id(self.session, external_account_id),
                    external_account_id=external_account_id,
                    job_key=job_key,
                )
                self.session.add(record)
            try:
                return self._commit_lease_attempt(
                    record,
                    job_label=job_label,
                    lease_owner=lease_owner,
                    lease_expires_at=lease_expires_at,
                    now=now,
                )
            except IntegrityError:
                # A concurrent scheduler may have inserted the missing state
                # row after the initial SELECT ... FOR UPDATE. Roll back the
                # failed insert, wait for the committed row, and evaluate the
                # lease again.
                self.session.rollback()
                record = self._get_state_record(
                    external_account_id=external_account_id,
                    job_key=job_key,
                    for_update=True,
                )
                if record is None:
                    raise
                return self._commit_lease_attempt(
                    record,
                    job_label=job_label,
                    lease_owner=lease_owner,
                    lease_expires_at=lease_expires_at,
                    now=now,
                )
        except Exception:
            self.session.rollback()
            raise

    def _commit_lease_attempt(
        self,
        record: SchedulerTaskStateRecord,
        *,
        job_label: str | None,
        lease_owner: str,
        lease_expires_at: datetime,
        now: datetime,
    ) -> SchedulerTaskState:
        if (
            record.lease_owner
            and record.lease_owner != lease_owner
            and record.lease_expires_at is not None
            and _utc(record.lease_expires_at) > _utc(now)
        ):
            self.session.commit()
            return self._state_to_domain(record)
        record.job_label = job_label or record.job_label
        record.lease_owner = lease_owner
        record.lease_acquired_at = now
        record.lease_expires_at = lease_expires_at
        record.updated_at = now
        self.session.commit()
        self.session.refresh(record)
        return self._state_to_domain(record)

    def renew_lease(
        self, *, external_account_id: str, job_key: str, lease_owner: str,
        now: datetime, lease_expires_at: datetime,
    ) -> bool:
        record = self._get_state_record(
            external_account_id=external_account_id, job_key=job_key, for_update=True,
        )
        if (
            record is None or record.lease_owner != lease_owner or not record.lease_expires_at
            or _utc(record.lease_expires_at) <= _utc(now)
        ):
            self.session.rollback()
            return False
        record.lease_expires_at = lease_expires_at
        self.session.commit()
        return True

    def release_lease(
        self,
        *,
        external_account_id: str | None,
        job_key: str,
        lease_owner: str,
    ) -> SchedulerTaskState | None:
        record = self._get_state_record(external_account_id=external_account_id, job_key=job_key, for_update=True)
        if record is None or record.lease_owner != lease_owner:
            self.session.commit()
            return self._state_to_domain(record) if record is not None else None
        record.lease_owner = None
        record.lease_acquired_at = None
        record.lease_expires_at = None
        record.updated_at = datetime.now(timezone.utc)
        self.session.commit()
        self.session.refresh(record)
        return self._state_to_domain(record)

    def upsert_from_run(self, run: SchedulerJobRun) -> SchedulerTaskState:
        state = self._upsert_state_from_run(run)
        self.session.commit()
        if state is None:
            state = self._get_state_record(external_account_id=run.external_account_id, job_key=run.job_key)
            if state is None:
                raise ValueError("Missing scheduler task state.")
        self.session.refresh(state)
        return self._state_to_domain(state)

    @staticmethod
    def _resolve_broker_account_id(session: Session, external_account_id: str | None) -> str | None:
        if external_account_id is None:
            return None
        broker_account = session.execute(
            select(BrokerAccountRecord).where(BrokerAccountRecord.external_account_id == external_account_id)
        ).scalar_one_or_none()
        return broker_account.id if broker_account is not None else None

    def _apply_run(self, record: SchedulerJobRunRecord, run: SchedulerJobRun) -> None:
        record.broker_account_id = self._resolve_broker_account_id(self.session, run.external_account_id)
        record.external_account_id = run.external_account_id
        record.job_key = run.job_key
        record.job_label = run.job_label
        record.status = run.status.value
        record.started_at = run.started_at
        record.completed_at = run.completed_at
        record.duration_ms = run.duration_ms
        record.next_attempt_at = run.next_attempt_at
        record.backoff_seconds = run.backoff_seconds
        record.consecutive_failures = run.consecutive_failures
        record.error_message = run.error_message
        record.detail = run.detail
        record.raw_payload = run.raw_payload

    def _get_state_record(
        self,
        *,
        external_account_id: str | None,
        job_key: str,
        for_update: bool = False,
    ) -> SchedulerTaskStateRecord | None:
        query = select(SchedulerTaskStateRecord).where(
            SchedulerTaskStateRecord.external_account_id == external_account_id,
            SchedulerTaskStateRecord.job_key == job_key,
        )
        if for_update:
            query = query.with_for_update().execution_options(populate_existing=True)
        return self.session.execute(query).scalar_one_or_none()

    def _upsert_state_from_run(
        self, run: SchedulerJobRun, *, lease_owner: str | None = None,
    ) -> SchedulerTaskStateRecord | None:
        record = self._get_state_record(
            external_account_id=run.external_account_id,
            job_key=run.job_key,
            for_update=True,
        )
        # Keep late observations in history but fence the latest projection
        # using the same row lock as acquisition, renewal and release.
        if record is None and lease_owner is not None:
            return None
        if record is not None:
            if record.last_started_at and _utc(record.last_started_at) > _utc(run.started_at):
                return None
            if record.lease_owner != lease_owner:
                return None
            if lease_owner is not None and (
                record.lease_expires_at is None
                or _utc(record.lease_expires_at) <= _utc(run.completed_at or run.started_at)
                or (record.lease_acquired_at and _utc(record.lease_acquired_at) > _utc(run.started_at))
            ):
                return None
        if record is None:
            record = SchedulerTaskStateRecord(id=run.id)
            self.session.add(record)
        record.broker_account_id = self._resolve_broker_account_id(self.session, run.external_account_id)
        record.external_account_id = run.external_account_id
        record.job_key = run.job_key
        record.job_label = run.job_label
        record.last_run_id = run.id
        record.last_status = run.status.value
        record.last_started_at = run.started_at
        record.last_completed_at = run.completed_at
        record.next_attempt_at = run.next_attempt_at
        record.backoff_seconds = run.backoff_seconds
        record.consecutive_failures = run.consecutive_failures
        record.error_message = run.error_message
        record.detail = run.detail
        record.updated_at = datetime.now(timezone.utc)
        return record

    @staticmethod
    def _to_domain(record: SchedulerJobRunRecord) -> SchedulerJobRun:
        return SchedulerJobRun(
            id=record.id,
            job_key=record.job_key,
            job_label=record.job_label,
            external_account_id=record.external_account_id,
            status=SchedulerJobRunStatus(record.status),
            started_at=record.started_at,
            completed_at=record.completed_at,
            duration_ms=record.duration_ms,
            next_attempt_at=record.next_attempt_at,
            backoff_seconds=record.backoff_seconds,
            consecutive_failures=record.consecutive_failures,
            error_message=record.error_message,
            detail=record.detail,
            raw_payload=record.raw_payload,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )

    @staticmethod
    def _state_to_domain(record: SchedulerTaskStateRecord) -> SchedulerTaskState:
        return SchedulerTaskState(
            id=record.id,
            job_key=record.job_key,
            job_label=record.job_label,
            external_account_id=record.external_account_id,
            last_run_id=record.last_run_id,
            last_status=SchedulerJobRunStatus(record.last_status) if record.last_status else None,
            last_started_at=record.last_started_at,
            last_completed_at=record.last_completed_at,
            next_attempt_at=record.next_attempt_at,
            backoff_seconds=record.backoff_seconds,
            consecutive_failures=record.consecutive_failures,
            error_message=record.error_message,
            detail=record.detail,
            lease_owner=record.lease_owner,
            lease_acquired_at=record.lease_acquired_at,
            lease_expires_at=record.lease_expires_at,
            created_at=record.created_at,
            updated_at=record.updated_at,
        )
