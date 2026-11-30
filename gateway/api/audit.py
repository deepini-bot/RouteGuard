from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from gateway.api.deps import require_admin
from gateway.database.connection import get_db
from gateway.database.models import AuditLog
from gateway.services.audit_service import audit_out

router = APIRouter(prefix="/admin", tags=["audit"], dependencies=[Depends(require_admin)])


@router.get("/audit-logs")
def list_audit_logs(
    action: str | None = None,
    resource_type: str | None = None,
    resource_id: int | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """Newest first. Filter by action (e.g. key.revoke), resource_type and resource_id."""
    stmt = select(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if resource_type:
        stmt = stmt.where(AuditLog.resource_type == resource_type)
    if resource_id is not None:
        stmt = stmt.where(AuditLog.resource_id == resource_id)

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(AuditLog.id.desc()).limit(limit).offset(offset)).all()
    return {"total": total, "limit": limit, "offset": offset, "items": [audit_out(r) for r in rows]}
