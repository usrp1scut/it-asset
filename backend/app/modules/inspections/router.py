from datetime import UTC, datetime

import anyio
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.deps import get_current_user, get_db
from app.lark.client import get_lark_client
from app.modules.assets.models import Asset, AssetClass, AssetStatus
from app.modules.inspections.models import (
    ConfirmStatus,
    InspectionItem,
    InspectionStatus,
    InspectionTask,
)
from app.modules.perms.deps import has_perm, require_perm
from app.modules.users.models import User

router = APIRouter(prefix="/api/inspections", tags=["inspections"])
viewer = require_perm("inspections", "view")
it_admin = require_perm("inspections", "manage")


_SCOPES = {
    "personal_in_use", "personal_all", "infrastructure", "by_location", "by_department",
}


class CreateIn(BaseModel):
    name: str
    scope_type: str = "personal_in_use"
    location: str | None = None
    department_id: int | None = None


class ConfirmIn(BaseModel):
    status: ConfirmStatus
    remark: str | None = None


def _scope_query(body: CreateIn):
    if body.scope_type not in _SCOPES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"未知 scope_type: {body.scope_type}"
        )
    stmt = select(Asset).where(Asset.deleted_at.is_(None))
    if body.scope_type == "personal_in_use":
        stmt = stmt.where(
            Asset.asset_class == AssetClass.personal,
            Asset.status == AssetStatus.in_use,
        )
    elif body.scope_type == "personal_all":
        stmt = stmt.where(
            Asset.asset_class == AssetClass.personal,
            Asset.status != AssetStatus.scrapped,
        )
    elif body.scope_type == "infrastructure":
        stmt = stmt.where(Asset.asset_class == AssetClass.infrastructure)
    elif body.scope_type == "by_location":
        if not body.location:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "by_location 需要 location")
        stmt = stmt.where(Asset.location == body.location)
    elif body.scope_type == "by_department":
        if not body.department_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "by_department 需要 department_id"
            )
        stmt = stmt.where(Asset.department_id == body.department_id)
    return stmt


@router.post("", status_code=status.HTTP_201_CREATED)
def create_task(body: CreateIn, db: Session = Depends(get_db), user: User = Depends(it_admin)):
    """Snapshot assets matching the chosen scope into a stocktake task."""
    task = InspectionTask(
        name=body.name, scope_type=body.scope_type, created_by=user.id
    )
    db.add(task)
    db.flush()
    assets = db.scalars(_scope_query(body)).all()
    for a in assets:
        db.add(
            InspectionItem(task_id=task.id, asset_id=a.id, expected_owner_id=a.owner_user_id)
        )
    db.commit()
    write_audit(db, actor_user_id=user.id, action="inspection.create",
                resource_type="inspection", resource_id=str(task.id),
                payload={"name": task.name, "item_count": len(assets)})
    return {
        "id": task.id, "name": task.name, "scope_type": task.scope_type,
        "item_count": len(assets),
    }


def _progress(db: Session, task_id: int) -> dict[str, int]:
    agg = dict(
        db.execute(
            select(InspectionItem.confirm_status, func.count())
            .where(InspectionItem.task_id == task_id)
            .group_by(InspectionItem.confirm_status)
        ).all()
    )
    return {s.value: int(agg.get(s, 0)) for s in ConfirmStatus}


@router.get("")
def list_tasks(db: Session = Depends(get_db), _: User = Depends(viewer)):
    rows = db.scalars(
        select(InspectionTask).order_by(InspectionTask.started_at.desc())
    ).all()
    return [
        {
            "id": t.id,
            "name": t.name,
            "scope_type": t.scope_type,
            "status": t.status.value,
            "started_at": t.started_at.isoformat() if t.started_at else None,
            "ended_at": t.ended_at.isoformat() if t.ended_at else None,
            "progress": _progress(db, t.id),
        }
        for t in rows
    ]


def _item_rows(db: Session, task_id: int, only_mismatch: bool = False):
    stmt = (
        select(
            InspectionItem,
            Asset.asset_code, Asset.brand_model, Asset.owner_name, Asset.status,
            Asset.location,
        )
        .join(Asset, Asset.id == InspectionItem.asset_id)
        .where(InspectionItem.task_id == task_id)
    )
    if only_mismatch:
        stmt = stmt.where(InspectionItem.confirm_status == ConfirmStatus.mismatch)
    out = []
    for it, code, brand, owner, st, loc in db.execute(stmt).all():
        out.append({
            "asset_code": code,
            "brand_model": brand,
            "owner_name": owner,
            "asset_status": st.value if st else None,
            "location": loc,
            "confirm_status": it.confirm_status.value,
            "expected_owner_id": it.expected_owner_id,
            "remark": it.remark,
        })
    return out


@router.get("/{task_id}")
def get_task(task_id: int, db: Session = Depends(get_db), _: User = Depends(viewer)):
    task = db.get(InspectionTask, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "task not found")
    return {
        "id": task.id,
        "name": task.name,
        "scope_type": task.scope_type,
        "status": task.status.value,
        "started_at": task.started_at.isoformat() if task.started_at else None,
        "ended_at": task.ended_at.isoformat() if task.ended_at else None,
        "progress": _progress(db, task_id),
        "items": _item_rows(db, task_id),
    }


@router.get("/{task_id}/mismatches")
def get_mismatches(
    task_id: int, db: Session = Depends(get_db), _: User = Depends(viewer)
):
    task = db.get(InspectionTask, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "task not found")
    return _item_rows(db, task_id, only_mismatch=True)


@router.post("/{task_id}/items/{asset_code}/confirm")
def confirm_item(
    task_id: int,
    asset_code: str,
    body: ConfirmIn,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Confirm an item (or flag a mismatch) while the task is open: inspection
    managers for any asset, an employee only for one they hold — and never over
    a result someone else recorded. Changing a recorded result is audited."""
    asset = db.scalar(select(Asset).where(Asset.asset_code == asset_code))
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    item = db.scalar(
        select(InspectionItem).where(
            InspectionItem.task_id == task_id, InspectionItem.asset_id == asset.id
        ).with_for_update()
    )
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "inspection item not found")
    manager = has_perm(db, user, "inspections", "manage")
    if not manager and asset.owner_user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只能确认自己名下的资产")
    task = db.get(InspectionTask, task_id)
    if task.status != InspectionStatus.open:
        raise HTTPException(status.HTTP_409_CONFLICT, "盘点任务已关闭,不能再修改结果")
    recorded = item.confirm_status != ConfirmStatus.pending
    if recorded and not manager and item.confirmed_by != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "这项已有盘点结果,要修改请联系 IT")
    before = {
        "status": item.confirm_status.value, "remark": item.remark, "by": item.confirmed_by,
    }
    item.confirm_status = body.status
    item.confirmed_by = user.id
    item.confirmed_at = datetime.now(UTC)
    item.remark = body.remark
    db.commit()
    if recorded:
        write_audit(db, actor_user_id=user.id, action="inspection.revise",
                    resource_type="asset", resource_id=asset_code,
                    payload={"task_id": task_id, "before": before,
                             "after": {"status": body.status.value, "remark": body.remark}})
    return {"asset_code": asset_code, "confirm_status": item.confirm_status.value}


@router.post("/{task_id}/close")
def close_task(task_id: int, db: Session = Depends(get_db), user: User = Depends(it_admin)):
    task = db.get(InspectionTask, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "task not found")
    task.status = InspectionStatus.closed
    task.ended_at = datetime.now(UTC)
    db.commit()
    write_audit(db, actor_user_id=user.id, action="inspection.close",
                resource_type="inspection", resource_id=str(task.id))
    return {"id": task.id, "status": task.status.value}


def _dm(open_id: str | None, text: str) -> bool:
    """Best-effort Lark DM. Returns whether a send was actually attempted
    (Lark configured + open_id present). Never raises."""
    client = get_lark_client()
    if not client.configured or not open_id:
        return False
    try:
        anyio.run(client.send_user, open_id, text)
    except Exception:  # noqa: BLE001 — a reminder must never break the request
        return False
    return True


@router.post("/{task_id}/remind")
def remind_task(task_id: int, db: Session = Depends(get_db), user: User = Depends(it_admin)):
    """DM the responsible person of each still-pending (待核) item, asking them
    to present their asset for the stocktake. Personal assets only — infra has
    no owner. No-op-safe before Lark is configured (counts still返回)."""
    task = db.get(InspectionTask, task_id)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "task not found")
    if task.status != InspectionStatus.open:
        raise HTTPException(status.HTTP_409_CONFLICT, "任务已关闭,无需催办")

    rows = db.execute(
        select(Asset.owner_user_id, Asset.asset_code, Asset.brand_model)
        .join(InspectionItem, InspectionItem.asset_id == Asset.id)
        .where(
            InspectionItem.task_id == task_id,
            InspectionItem.confirm_status == ConfirmStatus.pending,
        )
    ).all()

    by_owner: dict[int, list[str]] = {}
    ownerless = 0
    for owner_id, code, brand in rows:
        if owner_id is None:
            ownerless += 1  # infra / unassigned — no one to DM
            continue
        by_owner.setdefault(owner_id, []).append(f"{code}{f' {brand}' if brand else ''}")

    users = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(by_owner)))}
        if by_owner else {}
    )
    reminded = sent_assets = not_sent = 0
    for owner_id, assets in by_owner.items():
        u = users.get(owner_id)
        text = (
            f"【资产盘点提醒】盘点任务「{task.name}」尚有 {len(assets)} 件你名下的资产待核对:\n"
            + "\n".join(assets)
            + "\n请配合 IT 现场核对,谢谢。"
        )
        if _dm(u.lark_open_id if u else None, text):
            reminded += 1
            sent_assets += len(assets)
        else:
            not_sent += 1  # no open_id, or Lark not configured

    write_audit(
        db, actor_user_id=user.id, action="inspection.remind",
        resource_type="inspection", resource_id=str(task.id),
        payload={"reminded": reminded, "targets": len(by_owner), "ownerless": ownerless},
    )
    return {
        "reminded": reminded,
        "assets": sent_assets,
        "targets": len(by_owner),
        "not_sent": not_sent,
        "ownerless_pending": ownerless,
        "lark_configured": get_lark_client().configured,
    }
