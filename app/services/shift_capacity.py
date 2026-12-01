"""Shift capacity rules shared by public and administrative booking flows."""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AssignmentStatus, Shift, ShiftAssignment

OCCUPIED_STATUSES = {
    AssignmentStatus.confirmed,
    AssignmentStatus.checked_in,
    AssignmentStatus.attended,
}
ACTIVE_ASSIGNMENT_STATUSES = OCCUPIED_STATUSES | {AssignmentStatus.pending}


def available_places(db: Session, shift: Shift) -> int:
    assigned_count = (
        db.scalar(
            select(func.count(ShiftAssignment.id)).where(
                ShiftAssignment.shift_id == shift.id,
                ShiftAssignment.assignment_status.in_(OCCUPIED_STATUSES),
            )
        )
        or 0
    )
    return max(shift.needed_count - assigned_count, 0)
