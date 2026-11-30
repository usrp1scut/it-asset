import io
import uuid
from datetime import UTC, datetime
from typing import Literal

import segno
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session

from app.core.audit import write_audit
from app.core.storage import get_object, put_object, remove_object
from app.deps import get_db
from app.modules.assets import importer, labels, service
from app.modules.assets.models import Asset, AssetClass, AssetType
from app.modules.assets.schemas import (
    AccessoryOut,
    AssetCreate,
    AssetDetailOut,
    AssetListResponse,
    AssetOut,
    AssetUpdate,
    AssignIn,
    AttachmentOut,
    BindAccessoriesIn,
    ChangeLogOut,
    ChangeTypeIn,
    NoteIn,
    ReasonIn,
    SetStatusIn,
    TransferIn,
)
from app.modules.assets.state_machine import (
    IllegalTransition,
    InfrastructureNotAssignable,
)
from app.modules.perms.deps import require_perm
from app.modules.users.models import User

router = APIRouter(prefix="/api/assets", tags=["assets"])

# Read = 资产台账「查看」;write = 「管理」。可在「角色权限」页调整(sys_admin 恒通过)。
staff = require_perm("assets", "view")
it_admin = require_perm("assets", "manage")


def _to_out(db: Session, asset: Asset) -> AssetOut:
    out = AssetOut.model_validate(asset)
    if asset.asset_type_id is not None:
        t = db.get(AssetType, asset.asset_type_id)
        if t is not None:
            out.asset_type_name = t.name
            out.asset_type_icon = t.icon
            out.asset_type_color = t.color
    return out


def _to_outs(db: Session, assets: list[Asset]) -> list[AssetOut]:
    # Single SELECT for all referenced types — avoids N+1 on the list endpoint.
    type_ids = {a.asset_type_id for a in assets if a.asset_type_id is not None}
    types: dict[int, AssetType] = {}
    if type_ids:
        for t in db.scalars(select(AssetType).where(AssetType.id.in_(type_ids))):
            types[t.id] = t
    outs: list[AssetOut] = []
    for a in assets:
        o = AssetOut.model_validate(a)
        t = types.get(a.asset_type_id) if a.asset_type_id is not None else None
        if t is not None:
            o.asset_type_name = t.name
            o.asset_type_icon = t.icon
            o.asset_type_color = t.color
        outs.append(o)
    return outs


def _detail(db: Session, code: str) -> AssetDetailOut:
    asset = service.get_asset(db, code)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    asn = service.active_assignment(db, asset.id)
    receipt_state, receipt_ack_at = "", None
    if asn is not None:
        if asn.acknowledged_at is not None:
            receipt_state, receipt_ack_at = "acknowledged", asn.acknowledged_at
        elif asn.receipt_msg_id:
            receipt_state = "pending"
    return AssetDetailOut(
        asset=_to_out(db, asset),
        lifecycle=[ChangeLogOut.model_validate(x) for x in service.lifecycle(db, asset.id)],
        accessories=[AccessoryOut.model_validate(x) for x in service.accessories(db, asset.id)],
        receipt_state=receipt_state,
        receipt_ack_at=receipt_ack_at,
    )


@router.get("", response_model=AssetListResponse)
def list_assets(
    db: Session = Depends(get_db),
    _: User = Depends(staff),
    status_: str | None = Query(None, alias="status"),
    asset_class: str | None = None,
    type_id: int | None = None,
    department_id: int | None = None,
    q: str | None = None,
    fields: str | None = None,
    regex: bool = False,
    issue: Literal["any", "owner_unbound", "type_missing"] | None = None,
    scrap_candidate: bool | None = None,
    page: int = 1,
    size: int = 20,
):
    # fields=asset_code,spec —— 逗号分隔的搜索字段;service 侧按白名单过滤,
    # 空/全非法则回退到全部列(与不传等价)。
    field_list = [f.strip() for f in fields.split(",") if f.strip()] if fields else None
    try:
        total, rows = service.list_assets(
            db, status=status_, asset_class=asset_class, type_id=type_id,
            department_id=department_id, q=q, fields=field_list, regex=regex,
            issue=issue, scrap_candidate=scrap_candidate, page=page, size=size,
        )
    except DataError as e:
        # Invalid user-supplied regex → POSIX engine errors. Roll back the
        # aborted transaction and answer 400 instead of leaking a 500.
        db.rollback()
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "正则表达式无效,请检查语法"
        ) from e
    return AssetListResponse(total=total, items=_to_outs(db, rows))


@router.post("", response_model=AssetOut, status_code=status.HTTP_201_CREATED)
def create_asset(body: AssetCreate, db: Session = Depends(get_db), user: User = Depends(it_admin)):
    data = body.model_dump(exclude={"prefix"})
    prefix = body.prefix
    # The asset_type drives both the code prefix and the personal /
    # infrastructure split; when provided it overrides any body values.
    # The legacy (asset_class + prefix) pair stays accepted so the
    # Phase-0 importer keeps working.
    if body.asset_type_id is not None:
        t = db.get(AssetType, body.asset_type_id)
        if t is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "资产类型不存在")
        prefix = t.code_prefix
        data["asset_class"] = t.asset_class
    if not prefix or data.get("asset_class") is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "请选择资产类型,或同时提供 asset_class 与 prefix",
        )
    asset = service.create_asset(db, data, prefix, user.id)
    write_audit(db, actor_user_id=user.id, action="asset.create",
                resource_type="asset", resource_id=asset.asset_code)
    return _to_out(db, asset)


@router.post("/import")
async def import_assets(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(it_admin),
):
    """Phase 0 — 导入云文档/Excel(容脏,不卡门;认不出的值逐条列进 warnings)。"""
    content = await file.read()
    rows = importer.parse_workbook(content)
    summary = importer.import_rows(db, rows, user.id)
    write_audit(db, actor_user_id=user.id, action="asset.import",
                resource_type="asset", payload=summary)
    return summary


@router.get("/export")
def export_assets(db: Session = Depends(get_db), _: User = Depends(it_admin)):
    """导出带编号清单(供 IT 打印贴标 / 回写云文档)。"""
    data = importer.export_workbook(db)
    return StreamingResponse(
        iter([data]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=assets.xlsx"},
    )


class LabelsIn(BaseModel):
    codes: list[str]
    # Layout key from labels.LAYOUTS — `compact` (4×8), `standard` (3×6),
    # `large` (2×4), `a204` (die-cut 3×6). Defaults to compact.
    layout: str = labels.DEFAULT_LAYOUT
    # Skip this many leading label slots on the first page (0-based start
    # position) so a partially-used sheet can be reused. Clamped to one page.
    start_offset: int = 0


@router.get("/labels/layouts")
def label_layouts(_: User = Depends(it_admin)):
    """List the label-layout presets the frontend offers in its picker."""
    return labels.list_layouts()


@router.post("/labels")
def print_labels(
    body: LabelsIn, db: Session = Depends(get_db), user: User = Depends(it_admin)
):
    """A4 PDF: QR + asset_code + brand_model + spec + owner.

    `body.layout` selects density — see labels.LAYOUTS.
    """
    codes = [c.strip() for c in body.codes if c and c.strip()]
    if not codes:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请至少选择一个资产")
    if len(codes) > 500:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "单次最多 500 个")
    if body.layout not in labels.LAYOUTS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"未知布局 {body.layout!r}(可选: {', '.join(labels.LAYOUTS)})",
        )
    # Fetch the full asset records (one query) so the label text uses the
    # latest owner / brand / spec snapshot.
    assets = db.scalars(
        select(Asset).where(Asset.asset_code.in_(codes), Asset.deleted_at.is_(None))
    ).all()
    found = {a.asset_code: a for a in assets}
    missing = [c for c in codes if c not in found]
    if missing:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, f"以下资产编号不存在: {', '.join(missing[:5])}"
        )
    # Preserve the caller's order, not the DB's.
    rows = [
        labels.LabelRow(
            asset_code=found[c].asset_code,
            brand_model=found[c].brand_model,
            spec=found[c].spec,
            owner_name=found[c].owner_name,
            department_name=found[c].department_name,
        )
        for c in codes
    ]
    per_page = labels.LAYOUTS[body.layout].cols * labels.LAYOUTS[body.layout].rows
    start_offset = max(0, min(body.start_offset, per_page - 1))
    pdf = labels.render_labels_pdf(rows, layout_id=body.layout, start_offset=start_offset)
    write_audit(db, actor_user_id=user.id, action="asset.labels.print",
                resource_type="asset",
                payload={"count": len(codes), "layout": body.layout,
                         "start_offset": start_offset})
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": 'attachment; filename="asset-labels.pdf"'},
    )


@router.get("/migration-stats")
def migration_stats(db: Session = Depends(get_db), _: User = Depends(staff)):
    return importer.stats(db)


@router.post("/rematch")
def rematch(db: Session = Depends(get_db), user: User = Depends(it_admin)):
    """Re-resolve free-text owner/department against the directory (post contact-sync)."""
    summary = importer.rematch_unlinked(db)
    write_audit(db, actor_user_id=user.id, action="asset.rematch",
                resource_type="asset", payload=summary)
    return summary


@router.get("/{code}", response_model=AssetDetailOut)
def get_detail(code: str, db: Session = Depends(get_db), _: User = Depends(staff)):
    return _detail(db, code)


@router.get("/{code}/qrcode")
def asset_qrcode(code: str, db: Session = Depends(get_db), _: User = Depends(staff)):
    """SVG QR. Payload is a deep-link URL when PUBLIC_BASE_URL is configured,
    else plain asset_code (scanner shows text but can't tap)."""
    asset = service.get_asset(db, code)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    buf = io.BytesIO()
    # micro=False forces a standard QR (3 finder patterns) — without this,
    # segno picks a Micro QR (1 finder pattern) when the payload is short
    # enough to fit (e.g., bare "PC-0002" when PUBLIC_BASE_URL is unset).
    # Lark scanCode + most generic scanners don't decode Micro QR, so the
    # user sees just the top-left finder block and can't scan.
    segno.make(service.qr_payload(asset.asset_code), error="m", micro=False).save(
        buf, kind="svg", scale=4, border=2
    )
    return Response(content=buf.getvalue(), media_type="image/svg+xml")


_ATTACH_TYPES = {
    "image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp",
    "application/pdf",
}
_ATTACH_MAX = 10 * 1024 * 1024  # 10 MB


def _safe_name(name: str | None) -> str:
    base = (name or "file").replace("\\", "/").split("/")[-1]
    cleaned = "".join(c for c in base if c.isalnum() or c in "._- ").strip()
    return cleaned[:120] or "file"


def _attachments(asset) -> list[dict]:
    return [a for a in (asset.photo_urls or []) if isinstance(a, dict)]


@router.get("/{code}/attachments", response_model=list[AttachmentOut])
def list_attachments(code: str, db: Session = Depends(get_db), _: User = Depends(staff)):
    asset = service.get_asset(db, code)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    return [AttachmentOut(**a) for a in _attachments(asset)]


@router.post("/{code}/attachments", response_model=list[AttachmentOut],
             status_code=status.HTTP_201_CREATED)
async def upload_attachment(
    code: str,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(it_admin),
):
    asset = service.get_asset(db, code)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    ctype = (file.content_type or "").lower()
    if ctype not in _ATTACH_TYPES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"不支持的文件类型: {ctype}")
    data = await file.read()
    if len(data) > _ATTACH_MAX:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "文件超过 10MB 上限")
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "空文件")
    name = _safe_name(file.filename)
    key = f"assets/{asset.asset_code}/{uuid.uuid4().hex}-{name}"
    put_object(key, data, ctype)
    desc = {
        "key": key,
        "name": name,
        "content_type": ctype,
        "size": len(data),
        "uploaded_at": datetime.now(UTC).isoformat(),
    }
    asset.photo_urls = [*_attachments(asset), desc]
    db.commit()
    db.refresh(asset)
    write_audit(db, actor_user_id=user.id, action="asset.attachment.add",
                resource_type="asset", resource_id=code)
    return [AttachmentOut(**a) for a in _attachments(asset)]


@router.get("/{code}/attachments/raw")
def get_attachment(
    code: str, key: str = Query(...), db: Session = Depends(get_db),
    _: User = Depends(staff),
):
    asset = service.get_asset(db, code)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    match = next((a for a in _attachments(asset) if a["key"] == key), None)
    if match is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "attachment not found")
    data = get_object(key)
    return Response(
        content=data,
        media_type=match["content_type"],
        headers={"Content-Disposition": f'inline; filename="{match["name"]}"'},
    )


@router.delete("/{code}/attachments")
def delete_attachment(
    code: str, key: str = Query(...), db: Session = Depends(get_db),
    user: User = Depends(it_admin),
):
    asset = service.get_asset(db, code)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    rest = [a for a in _attachments(asset) if a["key"] != key]
    if len(rest) == len(_attachments(asset)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "attachment not found")
    remove_object(key)
    asset.photo_urls = rest
    db.commit()
    write_audit(db, actor_user_id=user.id, action="asset.attachment.remove",
                resource_type="asset", resource_id=code)
    return {"ok": True}


@router.put("/{code}", response_model=AssetOut)
def update_asset(
    code: str, body: AssetUpdate, db: Session = Depends(get_db), user: User = Depends(it_admin)
):
    asset = service.get_asset(db, code)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    fields = body.model_dump(exclude_unset=True)
    # On a personal asset, owner_name / department_name are derived from the
    # assigned directory user (set via assign / transfer) — a free-text edit
    # must not desync them. Infrastructure can't be assigned, so its text
    # owner / department stay editable here.
    if asset.asset_class != AssetClass.infrastructure:
        fields.pop("owner_name", None)
        fields.pop("department_name", None)
    for k, v in fields.items():
        setattr(asset, k, v)
    db.commit()
    db.refresh(asset)
    write_audit(db, actor_user_id=user.id, action="asset.update",
                resource_type="asset", resource_id=code)
    return _to_out(db, asset)


def _load(db: Session, code: str):
    asset = service.get_asset(db, code)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "asset not found")
    return asset


@router.post("/{code}/change-type", response_model=AssetOut)
def change_type(
    code: str, body: ChangeTypeIn, db: Session = Depends(get_db), user: User = Depends(it_admin)
):
    """Move an asset to a different type. May re-code it (new prefix → new
    sequence number); the id and all FK relations are preserved. Returns the
    asset with its (possibly new) asset_code so the caller can re-key on it.
    """
    asset = _load(db, code)
    new_type = db.get(AssetType, body.asset_type_id)
    if new_type is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "资产类型不存在")
    old_code = asset.asset_code
    old_type_id = asset.asset_type_id
    try:
        asset = service.change_type(db, asset, new_type, user.id)
    except IllegalTransition as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    write_audit(
        db, actor_user_id=user.id, action="asset.change_type",
        resource_type="asset", resource_id=asset.asset_code,
        payload={
            "from_type_id": old_type_id,
            "to_type_id": new_type.id,
            "old_code": old_code,
            "new_code": asset.asset_code,
        },
    )
    return _to_out(db, asset)


@router.post("/{code}/status", response_model=AssetOut)
def set_asset_status(
    code: str, body: SetStatusIn, db: Session = Depends(get_db), user: User = Depends(it_admin)
):
    """Direct status change for infrastructure assets (启用 / 停用 / 修复完成).

    Personal assets are refused here — they change status through
    assign / return / repair / scrap so owner data stays in sync.
    """
    asset = _load(db, code)
    try:
        asset = service.set_status(db, asset, body.status, user.id, body.note)
    except IllegalTransition as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    write_audit(db, actor_user_id=user.id, action="asset.set_status",
                resource_type="asset", resource_id=code,
                payload={"to": body.status.value})
    return _to_out(db, asset)


@router.delete("/{code}")
def delete_asset(code: str, db: Session = Depends(get_db), user: User = Depends(it_admin)):
    """Soft-delete an asset — drops it from the ledger (recoverable in DB)."""
    asset = _load(db, code)
    service.delete_asset(db, asset, user.id)
    write_audit(db, actor_user_id=user.id, action="asset.delete",
                resource_type="asset", resource_id=code)
    return {"ok": True}


@router.post("/{code}/assign", response_model=AssetOut)
def assign(
    code: str, body: AssignIn, db: Session = Depends(get_db), user: User = Depends(it_admin)
):
    asset = _load(db, code)
    try:
        asset = service.assign(
            db, asset, body.user_id, user.id, body.note,
            notify_receipt=body.notify_receipt,
        )
    except (IllegalTransition, InfrastructureNotAssignable) as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    return _to_out(db, asset)


@router.post("/{code}/return", response_model=AssetOut)
def return_asset(
    code: str, body: NoteIn, db: Session = Depends(get_db), user: User = Depends(it_admin)
):
    asset = _load(db, code)
    try:
        asset = service.return_asset(db, asset, user.id, body.note)
    except (IllegalTransition, InfrastructureNotAssignable) as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    return _to_out(db, asset)


@router.post("/{code}/transfer", response_model=AssetOut)
def transfer(
    code: str, body: TransferIn, db: Session = Depends(get_db), user: User = Depends(it_admin)
):
    asset = _load(db, code)
    try:
        asset = service.transfer(db, asset, body.to_user_id, user.id, body.reason)
    except (IllegalTransition, InfrastructureNotAssignable) as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    return _to_out(db, asset)


@router.post("/{code}/repair", response_model=AssetOut)
def repair(
    code: str, body: ReasonIn, db: Session = Depends(get_db), user: User = Depends(it_admin)
):
    asset = _load(db, code)
    try:
        asset = service.repair(db, asset, user.id, body.reason)
    except IllegalTransition as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    return _to_out(db, asset)


@router.post("/{code}/scrap", response_model=AssetOut)
def scrap(code: str, body: ReasonIn, db: Session = Depends(get_db), user: User = Depends(it_admin)):
    asset = _load(db, code)
    try:
        asset = service.scrap(db, asset, user.id, body.reason)
    except IllegalTransition as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    write_audit(db, actor_user_id=user.id, action="asset.scrap",
                resource_type="asset", resource_id=code)
    return _to_out(db, asset)


@router.post("/{code}/accessories", response_model=AssetDetailOut)
def bind_accessories(
    code: str, body: BindAccessoriesIn, db: Session = Depends(get_db),
    user: User = Depends(it_admin),
):
    main = _load(db, code)
    service.bind_accessories(db, main, body.child_ids)
    return _detail(db, code)
