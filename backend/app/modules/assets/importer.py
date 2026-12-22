"""Phase 0 importer/exporter — 云文档/Excel ↔ 资产台账(PRD §13.3)。"""

import io

from openpyxl import Workbook, load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.modules.assets.completeness import issue_clause
from app.modules.assets.matching import build_dept_index, build_user_index, name_key
from app.modules.assets.migration import (
    CLASS_LABELS,
    HEADER_ALIASES,
    KNOWN_PREFIXES,
    PREFIX_CLASS,
    STATUS_LABELS,
    CleanedRow,
    clean_row,
    code_prefix,
)
from app.modules.assets.models import Asset, AssetClass, AssetStatus, AssetType
from app.modules.assets.service import generate_asset_code

_MUTABLE = (
    "asset_class",
    "brand_model",
    "spec",
    "serial_number",
    "legacy_code",
    "status",
    "owner_name",
    "department_name",
    "purchase_date",
    "purchase_price",
    "remark",
    "scrap_candidate",
)


def _norm_header(h) -> str:
    # Lark/WPS headers may carry newlines/notes, e.g. "配置\n(PC规则:...)".
    return "" if h is None else str(h).strip().splitlines()[0].strip()


def _map_headers(headers: tuple) -> list[str | None]:
    keys: list[str | None] = []
    for h in headers:
        nh = _norm_header(h)
        key = None
        if nh:
            for cn, internal in HEADER_ALIASES.items():
                if nh == cn or nh.startswith(cn) or cn in nh:
                    key = internal
                    break
        keys.append(key)
    return keys


def parse_workbook(content: bytes) -> list[dict]:
    """Parse the ledger sheet → rows keyed by internal names.

    NOT read_only: real Lark/WPS exports omit the sheet <dimension>, which
    makes read_only mode truncate to a single row. We also pick the sheet
    whose header row best matches the known columns (skips 软件/empty sheets).
    """
    wb = load_workbook(io.BytesIO(content), data_only=True)

    best: tuple[int, list, list[str | None]] | None = None
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            if row is None or all(c is None or str(c).strip() == "" for c in row):
                continue
            keys = _map_headers(row)
            mapped = sum(1 for k in keys if k)
            if best is None or mapped > best[0]:
                best = (mapped, list(ws.iter_rows(values_only=True)), keys)
            break  # only inspect the first non-empty row as the header

    if best is None or best[0] < 3:
        return []

    _, all_rows, keys = best
    header_seen = False
    out: list[dict] = []
    for raw in all_rows:
        if raw is None or all(c is None or str(c).strip() == "" for c in raw):
            continue
        if not header_seen:
            header_seen = True  # skip the header row itself
            continue
        out.append({keys[i]: raw[i] for i in range(min(len(keys), len(raw))) if keys[i]})
    return out


class _TypeIndex:
    """库里配置的资产类型(名称 → 类型),类别/前缀以它为准。"""

    def __init__(self, db: Session):
        types = db.scalars(select(AssetType)).all()
        self.by_name = {t.name.strip().lower(): t for t in types if t.name}
        self.by_prefix: dict[str, list[AssetType]] = {}
        for t in types:
            self.by_prefix.setdefault(t.code_prefix.upper(), []).append(t)
        # 长名优先,避免「网络设备」被更短的「网络」抢先命中
        self._names = sorted(self.by_name.items(), key=lambda kv: -len(kv[0]))

    def resolve(self, text: str | None, prefix: str, type_unknown: bool) -> AssetType | None:
        if text:
            key = text.strip().lower()
            if key in self.by_name:
                return self.by_name[key]
            for name, t in self._names:
                if name in key:
                    return t
        if not type_unknown:  # 关键词表命中:前缀唯一对应一个库内类型时挂上
            cands = self.by_prefix.get(prefix.upper(), [])
            if len(cands) == 1:
                return cands[0]
        return None


    def by_code_prefix(self, prefix: str, cls) -> AssetType | None:
        cands = self.by_prefix.get(prefix, [])
        if len(cands) > 1 and cls is not None:
            cands = [t for t in cands if t.asset_class == cls]
        return cands[0] if len(cands) == 1 else None


def _apply_type(cleaned: CleanedRow, types: _TypeIndex) -> None:
    data = cleaned.data
    t = types.resolve(cleaned.type_text, cleaned.prefix, cleaned.type_unknown)
    if t is None and cleaned.type_unknown and not cleaned.type_text:
        # 旧版导出没有「类型」列:从资产编号前缀(SW-0003 → SW)推断
        p = code_prefix(data.get("asset_code"))
        if p:
            t = types.by_code_prefix(p, cleaned.class_explicit)
            if t is None and p in KNOWN_PREFIXES:
                cleaned.prefix = p
                cleaned.type_unknown = False
                if cleaned.class_explicit is None:
                    data["asset_class"] = PREFIX_CLASS[p]
                    cleaned.provided.add("asset_class")
    if t is not None:
        data["asset_type_id"] = t.id
        cleaned.provided.add("asset_type_id")
        cleaned.prefix = t.code_prefix
        cleaned.type_unknown = False
        if cleaned.class_explicit is not None and cleaned.class_explicit != t.asset_class:
            cleaned.warn("类别与资产类型不一致,已按类型设置")
        data["asset_class"] = t.asset_class  # 类型是类别的唯一真相源
        cleaned.provided.add("asset_class")


class _Matcher:
    """判断一行对应哪台在册资产(已删除的不算)。

    编号优先,对不上再看序列号;一台资产在一次导入里只认一行。编号出现在表里的
    资产只由写着那个编号的行来更新,别的行序列号填错了也碰不到它。
    """

    def __init__(self, db: Session, cleaned_rows: list[CleanedRow]):
        self.db = db
        self.written: set[int] = set()  # 本次导入已经写过的资产
        # 表里出现的编号 → 写着它的那些行填的序列号
        self.sheet_serials: dict[str, set[str]] = {}
        for c in cleaned_rows:
            if c.data["asset_code"]:
                serials = self.sheet_serials.setdefault(c.data["asset_code"], set())
                if c.data["serial_number"]:
                    serials.add(c.data["serial_number"])

    def _live(self, *where) -> list[Asset]:
        return list(self.db.scalars(
            select(Asset).where(Asset.deleted_at.is_(None), *where).order_by(Asset.id)
        ))

    def _free(self, a: Asset) -> bool:
        return a.id not in self.written and a.asset_code not in self.sheet_serials

    def find(self, cleaned: CleanedRow) -> Asset | None:
        code, serial = cleaned.data["asset_code"], cleaned.data["serial_number"]
        holder = None
        if code:
            taken = self.db.scalar(select(Asset).where(Asset.asset_code == code))
            holder = taken if taken is not None and taken.deleted_at is None else None
            if holder is not None and holder.id not in self.written:
                # 几行写了同一个编号时,序列号对得上的那行才是它
                sn = holder.serial_number
                if not sn or sn == serial or sn not in self.sheet_serials[code]:
                    return holder
            if taken is not None:
                again = self._recoded_before(cleaned)
                if again is not None:
                    return again
        # 编号那台就是这个序列号:这一行说的是它,不能落到同序列号的另一台上
        if not serial or (holder is not None and holder.serial_number == serial):
            return None
        hit = next((a for a in self._live(Asset.serial_number == serial) if self._free(a)), None)
        if hit is not None and code:
            cleaned.warn(f"资产编号「{code}」没用上:按序列号对上了 {hit.asset_code},更新的是那一台")
        return hit

    def _recoded_before(self, cleaned: CleanedRow) -> Asset | None:
        """编号被占的行,以前导入时可能已经换新编号建过档(原编号记在旧编号里)。
        序列号对得上才算;有一边没有序列号的,要型号也一样。"""
        d = cleaned.data
        serial = d["serial_number"]
        olds = [c for c in (d["asset_code"], d["legacy_code"]) if c]
        hits = [
            a for a in self._live(Asset.legacy_code.in_(olds))
            if self._free(a) and (
                a.serial_number == serial if a.serial_number and serial
                else a.brand_model == d["brand_model"]
            )
        ]
        return min(hits, key=lambda a: a.serial_number != serial, default=None)

    def serial_owner(self, serial: str, me: Asset | None = None) -> Asset | None:
        """导入完仍会占着这个序列号的另一台在册资产。表里正要把它改成别的序列号的
        不算,这样两台填反了的序列号可以在一张表里对调回来。"""
        for a in self._live(Asset.serial_number == serial):
            if a is me:
                continue
            planned = self.sheet_serials.get(a.asset_code)
            if a.id in self.written or not planned or serial in planned:
                return a
        return None


def _usable_code(db: Session, code: str | None, cleaned: CleanedRow) -> str:
    """新建资产用的编号:表里给的能用就用,已被占用(含已删除资产)则另发一个并提示。"""
    if not code:
        return generate_asset_code(db, cleaned.prefix)
    holder = db.scalar(select(Asset).where(Asset.asset_code == code))
    if holder is None:
        return code
    new_code = generate_asset_code(db, cleaned.prefix)
    why = "属于已删除的资产" if holder.deleted_at is not None else "和本表其他行重复"
    cleaned.warn(f"资产编号「{code}」{why},已改用新编号 {new_code}")
    return new_code


def import_rows(db: Session, rows: list[dict], operator_id: int | None) -> dict:
    """导入/更新资产。容脏不卡门:认不出的值照样入库,逐条记进 warnings 返回给
    操作人当场核对;资产上不再打标记,缺口由 completeness 按数据实时推导。"""
    created = updated = 0
    users = build_user_index(db)
    depts = build_dept_index(db)
    types = _TypeIndex(db)
    touched: list[Asset] = []
    warnings: list[dict] = []
    cleaned_rows = [clean_row(row) for row in rows]
    matcher = _Matcher(db, cleaned_rows)
    seen: dict[frozenset, Asset] = {}  # 已处理过的行 → 它写到的资产

    for row, cleaned in zip(rows, cleaned_rows, strict=True):
        code, serial = cleaned.data["asset_code"], cleaned.data["serial_number"]
        row_key = frozenset(row.items())
        # 编号、序列号都没有的相同行不算重复:可能就是几台一样的设备
        if (code or serial) and row_key in seen:
            same = seen[row_key]
            warnings.append({
                "asset_code": same.asset_code,
                "brand_model": same.brand_model,
                "messages": ["这一行和前面的行完全相同,已跳过"],
            })
            continue
        _apply_type(cleaned, types)
        data = cleaned.data

        # fuzzy owner/department resolve; unresolved → text kept (warned below).
        unmatched: list[str] = []
        if data["owner_name"]:
            uid = users.resolve(data["owner_name"])
            if uid is not None:
                data["owner_user_id"] = uid
            else:
                unmatched.append(f"使用人「{data['owner_name']}」没匹配上飞书账号")
        if data["department_name"]:
            did = depts.get(name_key(data["department_name"]))
            if did is not None:
                data["department_id"] = did
            else:
                unmatched.append(f"部门「{data['department_name']}」没匹配上")

        existing = matcher.find(cleaned)
        data.pop("asset_code")

        # 基础设施的责任人/部门本来就是自由文本,对不上通讯录不用提示。
        cls = (data["asset_class"] if existing is None or "asset_class" in cleaned.provided
               else existing.asset_class)
        if cls != AssetClass.infrastructure:
            for msg in unmatched:
                cleaned.warn(msg)

        # 新建时类型认不出要提示;更新已有资产且没给类型,则保留原类型不提示。
        if cleaned.type_unknown and (existing is None or cleaned.type_text):
            cleaned.warn(
                f"类型「{cleaned.type_text}」认不出" if cleaned.type_text else "没给类型"
            )

        if existing is not None:
            if (
                "status" in cleaned.provided
                and data["status"] == AssetStatus.scrapped
                and existing.status != AssetStatus.scrapped
            ):
                cleaned.provided.discard("status")
                cleaned.warn("在册资产不能靠导入报废,状态未改;请走报废申请(双人复核)")
            if serial and serial != existing.serial_number:
                owner = matcher.serial_owner(serial, existing)
                if owner is not None:
                    cleaned.provided.discard("serial_number")
                    cleaned.warn(
                        f"序列号「{serial}」是 {owner.asset_code} 的,这台的序列号没有改,请核对"
                    )
            for k in (*_MUTABLE, "asset_type_id"):
                if k in cleaned.provided:
                    setattr(existing, k, data[k])
            if data.get("owner_user_id"):
                existing.owner_user_id = data["owner_user_id"]
            if data.get("department_id"):
                existing.department_id = data["department_id"]
            asset = existing
            db.flush()  # 后面的行要能按新序列号查到它
            updated += 1
        else:
            owner = matcher.serial_owner(serial) if serial else None
            if owner is not None:
                cleaned.warn(f"序列号「{serial}」和 {owner.asset_code} 重复,已单独建档")
            asset = Asset(**data)
            asset.asset_code = _usable_code(db, code, cleaned)
            if code and asset.asset_code != code:
                # 记下表里的原编号,同一张表再导时才认得回这一台
                asset.legacy_code = asset.legacy_code or code
            asset.created_by = operator_id
            db.add(asset)
            db.flush()
            created += 1

        touched.append(asset)
        matcher.written.add(asset.id)
        seen[row_key] = asset
        if cleaned.warnings:
            warnings.append({
                "asset_code": asset.asset_code,
                "brand_model": asset.brand_model,
                "messages": cleaned.warnings,
            })

    incomplete = sum(1 for a in touched if a.issues)
    db.commit()
    return {"created": created, "updated": updated, "incomplete": incomplete,
            "warnings": warnings, "total": len(rows)}


# 表头与导入识别的列名一致,导出的表可以直接改完再导回来。
_EXPORT_COLS = [
    ("资产编号", "asset_code"),
    ("类型", "type_name"),
    ("类别", "asset_class"),
    ("品牌型号", "brand_model"),
    ("配置", "spec"),
    ("序列号", "serial_number"),
    ("旧编号", "legacy_code"),
    ("状态", "status"),
    ("使用人", "owner_name"),
    ("所属部门", "department_name"),
    ("采购日期", "purchase_date"),
    ("原值", "purchase_price"),
    ("报废候选", "scrap_candidate"),
    ("备注", "remark"),
]


def _export_cell(a: Asset, attr: str, type_names: dict[int, str]) -> str:
    if attr == "type_name":
        return type_names.get(a.asset_type_id, "") if a.asset_type_id else ""
    v = getattr(a, attr)
    if v is None:
        return ""
    if attr == "status":
        return STATUS_LABELS.get(v, str(v))
    if attr == "asset_class":
        return CLASS_LABELS.get(v, str(v))
    if isinstance(v, bool):
        return "是" if v else "否"
    return str(v)


def export_workbook(db: Session) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "资产台账"
    ws.append([c[0] for c in _EXPORT_COLS])
    type_names = {t.id: t.name for t in db.scalars(select(AssetType))}
    for a in db.scalars(
        select(Asset).where(Asset.deleted_at.is_(None)).order_by(Asset.id)
    ):
        ws.append([_export_cell(a, attr, type_names) for _, attr in _EXPORT_COLS])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def rematch_unlinked(db: Session) -> dict:
    """Re-resolve free-text owner/department against the directory.

    Run after a contact sync widens the user/department set. Only fills in
    links that are still missing (unique fuzzy hits only); never overwrites.
    """
    scanned = owner_matched = dept_matched = 0
    users = build_user_index(db)
    depts = build_dept_index(db)
    rows = db.scalars(
        select(Asset).where(
            Asset.deleted_at.is_(None),
            ((Asset.owner_user_id.is_(None) & Asset.owner_name.is_not(None))
             | (Asset.department_id.is_(None) & Asset.department_name.is_not(None))),
        )
    ).all()
    for a in rows:
        scanned += 1
        if a.owner_user_id is None and a.owner_name:
            uid = users.resolve(a.owner_name)
            if uid is not None:
                a.owner_user_id = uid
                owner_matched += 1
        if a.department_id is None and a.department_name:
            did = depts.get(name_key(a.department_name))
            if did is not None:
                a.department_id = did
                dept_matched += 1
    db.commit()
    return {
        "scanned": scanned,
        "owner_matched": owner_matched,
        "dept_matched": dept_matched,
    }


def stats(db: Session) -> dict:
    total = db.scalar(select(func.count()).select_from(Asset)) or 0
    incomplete = db.scalar(
        select(func.count()).select_from(Asset).where(
            Asset.deleted_at.is_(None), issue_clause()
        )
    ) or 0
    return {"total": total, "incomplete": incomplete}
