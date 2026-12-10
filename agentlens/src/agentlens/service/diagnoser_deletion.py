"""Remove a diagnoser and its confirmed job bindings as one transaction."""

import json
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from agentlens.domain.enums import DiagnoserType, JobStatus
from agentlens.domain.errors import Conflict, NotFound
from agentlens.infra.ob.models import DiagnoserModel, JobModel


def delete_diagnoser(
    session: Session, uuid: str, *, unbind_jobs: bool, modifier: str | None
) -> None:
    try:
        # Job creation and rebinding lock the same diagnoser before saving references.
        diagnoser = session.scalar(
            select(DiagnoserModel).where(DiagnoserModel.uuid == uuid).with_for_update()
        )
        if diagnoser is None:
            raise NotFound(f"diagnoser {uuid!r} not found")
        if unbind_jobs and diagnoser.type != DiagnoserType.CUSTOM.value:
            raise Conflict("automatic job unbinding requires a custom diagnoser")

        # A locking read sees current bindings even after a concurrent job edit.
        jobs = session.scalars(
            select(JobModel)
            .where(
                JobModel.space_uuid == diagnoser.space_uuid,
                JobModel.agent_uuid == diagnoser.agent_uuid,
                func.json_contains(JobModel.diagnoser_uuids, json.dumps(uuid)),
            )
            .order_by(JobModel.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        for job in jobs:
            if not unbind_jobs:
                raise Conflict(f"diagnoser {uuid!r} is referenced by job {job.uuid!r}")
            if (job.spec or {}).get("managed_by") == "aivision.quick_diagnosis":
                raise Conflict(f"managed quick job {job.uuid!r} cannot be edited")
            job.diagnoser_uuids = [item for item in job.diagnoser_uuids if item != uuid]
            if not job.diagnoser_uuids:
                job.status = JobStatus.DISABLED.value
            if modifier:
                job.modifier = modifier
                job.creator = job.creator or modifier
            job.gmt_modified = datetime.now()

        session.delete(diagnoser)
        session.commit()
    except OperationalError as exc:
        session.rollback()
        if exc.orig.args and exc.orig.args[0] in (1205, 1213):
            raise Conflict("job bindings are being updated; retry deletion") from exc
        raise
    except Exception:
        session.rollback()
        raise
