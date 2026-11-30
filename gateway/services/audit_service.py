import json

from fastapi import Request
from sqlalchemy.orm import Session

from gateway.database.models import AuditLog
from gateway.utils import client_ip


def record(
    db: Session,
    request: Request,
    action: str,
    resource_type: str,
    resource_id: int | None = None,
    details: dict | None = None,
) -> None:
    """Adds an audit row to the current transaction. The caller commits, so the change and its
    audit entry are saved together or not at all.

    Never put raw API keys, tokens or secrets in `details`.
    """
    db.add(
        AuditLog(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=json.dumps(details, default=str) if details else None,
            ip=client_ip(request),
        )
    )


def apply_changes(obj, changes: dict) -> dict:
    """Sets the changed fields on a model and returns {field: {"from": old, "to": new}} for the audit log."""
    diff = {}
    for field, new in changes.items():
        old = getattr(obj, field)
        if old != new:
            diff[field] = {"from": old, "to": new}
            setattr(obj, field, new)
    return diff


def audit_out(row: AuditLog) -> dict:
    return {
        "id": row.id,
        "action": row.action,
        "resource_type": row.resource_type,
        "resource_id": row.resource_id,
        "details": json.loads(row.details) if row.details else None,
        "ip": row.ip,
        "created_at": row.created_at,
    }
