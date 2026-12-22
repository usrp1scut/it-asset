"""Phase 0 存量迁移 — 列映射与清洗(PRD §13.2)。

纯函数,便于单测。原则:容脏——绝大多数字段可空,无法确定的照样入库并记进
warnings 当场提示,不卡门(PRD §3.2)。
"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from app.modules.assets.models import AssetClass, AssetStatus

# 类型 → (asset_class, 编号前缀)
_TYPE_MAP: dict[str, tuple[AssetClass, str]] = {
    "PC": (AssetClass.personal, "PC"),
    "电脑": (AssetClass.personal, "PC"),
    "台式机": (AssetClass.personal, "PC"),
    "笔记本": (AssetClass.personal, "PC"),
    "显示器": (AssetClass.personal, "MON"),
    "手机": (AssetClass.personal, "PHN"),
    "平板": (AssetClass.personal, "PAD"),
    "sim卡": (AssetClass.personal, "SIM"),
    "SIM": (AssetClass.personal, "SIM"),
    "网络设备": (AssetClass.infrastructure, "NET"),
    "交换机": (AssetClass.infrastructure, "NET"),
    "路由器": (AssetClass.infrastructure, "NET"),
    "AP": (AssetClass.infrastructure, "NET"),
    # 打印机通常为共享设备、无固定使用人 → 基础设施
    "打印机": (AssetClass.infrastructure, "PRT"),
}

_STATUS_MAP = {
    "在用": AssetStatus.in_use,
    "使用中": AssetStatus.in_use,
    "闲置": AssetStatus.idle,
    "库存": AssetStatus.idle,
    "待入库": AssetStatus.idle,
    "维修": AssetStatus.maintenance,
    "维修中": AssetStatus.maintenance,
    "报废": AssetStatus.scrapped,
    "已报废": AssetStatus.scrapped,
}

# 导出用的中文标签;导入时与枚举值(in_use / infrastructure …)一并识别,
# 保证「导出 → 改 → 再导入」往返不丢状态/类别。
STATUS_LABELS: dict[AssetStatus, str] = {
    AssetStatus.in_use: "在用",
    AssetStatus.idle: "闲置",
    AssetStatus.maintenance: "维修中",
    AssetStatus.scrapped: "已报废",
}

CLASS_LABELS: dict[AssetClass, str] = {
    AssetClass.personal: "个人发放",
    AssetClass.infrastructure: "基础设施",
}

_CLASS_MAP = {
    "个人发放": AssetClass.personal,
    "个人": AssetClass.personal,
    "基础设施": AssetClass.infrastructure,
}

_SCRAP_HINTS = ("建议报废", "无法点亮", "损坏", "已超10年", "报废", "无法开机", "无法重装")


@dataclass
class CleanedRow:
    prefix: str
    data: dict
    # 认不出/对不上的值,导入结果里逐条回给操作人;不落库。
    warnings: list[str] = field(default_factory=list)
    # 表格里实际给了值的字段;更新已有资产时只覆盖这些,
    # 避免空单元格把库里的状态/类别重置成默认值。
    provided: set[str] = field(default_factory=set)
    type_text: str | None = None
    type_unknown: bool = False
    class_explicit: AssetClass | None = None

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def _s(v) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    return s or None


KNOWN_PREFIXES = {prefix for _, prefix in _TYPE_MAP.values()}
PREFIX_CLASS = {prefix: cls for cls, prefix in _TYPE_MAP.values()}


def code_prefix(code: str | None) -> str | None:
    """'SW-0003' → 'SW';无前缀返回 None。"""
    if not code or "-" not in code:
        return None
    p = code.split("-", 1)[0].strip().upper()
    return p or None


def clean_type(raw) -> tuple[AssetClass, str, bool]:
    s = _s(raw)
    if s:
        for key, (cls, prefix) in _TYPE_MAP.items():
            if key in s:
                return cls, prefix, False
    # 未知类型:默认个人发放,前缀 OTH(导入时提示)
    return AssetClass.personal, "OTH", True


# 「没有序列号」的各种写法(去掉标点、转小写后比较)。认漏一个,填了同样占位词的
# 设备就会被当成同一台。
_NO_SERIAL = {
    "", "na", "none", "null", "nil", "unknown", "tbd",
    "暂无", "没有", "未知", "不详", "待补", "待补充", "待填", "待定", "待查",
}


def clean_serial(raw) -> tuple[str | None, str | None]:
    """返回 (serial_number, legacy_code)。'无'、'N/A'、'-' →None;'无,临时编号X'→legacy=X。"""
    s = _s(raw)
    if not s:
        return None, None
    if s.startswith("无"):
        # 例:无,临时编号gw-1 / 无，临时编号x99-1
        if "临时编号" in s:
            legacy = s.split("临时编号", 1)[1].strip(" ，,、:：")
            return None, legacy or None
        return None, None
    if re.sub(r"[\W_]+", "", s).lower() in _NO_SERIAL:
        return None, None
    return s, None


def clean_status(raw) -> tuple[AssetStatus, bool]:
    s = _s(raw)
    if s:
        try:  # 枚举值原样(本系统旧版导出写的是 in_use / idle …)
            return AssetStatus(s.lower()), False
        except ValueError:
            pass
        for key, st in _STATUS_MAP.items():
            if key in s:
                return st, False
    return AssetStatus.idle, True


def clean_class(raw) -> AssetClass | None:
    """「类别」列 → AssetClass;空或无法识别返回 None(交给类型推断)。"""
    s = _s(raw)
    if not s:
        return None
    try:
        return AssetClass(s.lower())
    except ValueError:
        pass
    for key, cls in _CLASS_MAP.items():
        if key in s:
            return cls
    return None


def clean_date(raw) -> date | None:
    if raw is None or _s(raw) is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    txt = str(raw).strip().replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            return datetime.strptime(txt, fmt).date()
        except ValueError:
            continue
    return None


def clean_price(raw) -> Decimal | None:
    s = _s(raw)
    if not s:
        return None
    s = s.replace(",", "").replace("¥", "").replace("元", "").strip()
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


_TRUE = {"true", "是", "1", "yes", "y", "√", "✓"}
_FALSE = {"false", "否", "0", "no", "n", "×"}


def clean_bool(raw) -> bool | None:
    """True/False(旧版导出)、是/否、1/0 …;空或无法识别返回 None。"""
    if isinstance(raw, bool):
        return raw
    s = _s(raw)
    if not s:
        return None
    s = s.lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    return None


def has_scrap_hint(remark) -> bool:
    s = _s(remark) or ""
    return any(h in s for h in _SCRAP_HINTS)


# 云文档表头 → 内部键
HEADER_ALIASES = {
    "资产编号": "asset_code",
    "旧编号": "legacy_code",
    "类型": "type",
    "类别": "asset_class",
    "品牌型号": "brand_model",
    "配置": "spec",
    "序列号": "serial",
    "所属部门": "department",
    "部门": "department",
    "使用人": "owner",
    "状态": "status",
    "采购日期": "purchase_date",
    "原值": "purchase_price",
    "备注": "remark",
    "报废候选": "scrap_flag",
    # 旧版导出的「待核」列忽略:信息缺口现在按数据实时推导
}


def clean_row(row: dict) -> CleanedRow:
    """row: 以内部键(见 HEADER_ALIASES 值)取值的一行原始数据。

    类型→类别/前缀的最终裁决(含查库里的资产类型)在导入服务里做;这里只按
    关键词做兜底推断,并记录「类别」列的显式值。
    """
    asset_class, prefix, type_unknown = clean_type(row.get("type"))
    class_explicit = clean_class(row.get("asset_class"))
    if class_explicit is not None:
        asset_class = class_explicit
    serial, legacy = clean_serial(row.get("serial"))
    legacy = _s(row.get("legacy_code")) or legacy
    status, status_unknown = clean_status(row.get("status"))
    remark = _s(row.get("remark"))

    data = {
        "asset_code": _s(row.get("asset_code")),
        "asset_class": asset_class,
        "brand_model": _s(row.get("brand_model")),
        "spec": _s(row.get("spec")),
        "serial_number": serial,
        "legacy_code": legacy,
        "status": status,
        "owner_name": _s(row.get("owner")),
        "department_name": _s(row.get("department")),
        "purchase_date": clean_date(row.get("purchase_date")),
        "purchase_price": clean_price(row.get("purchase_price")),
        "remark": remark,
        "scrap_candidate": has_scrap_hint(remark),
    }
    cleaned = CleanedRow(
        prefix=prefix,
        data=data,
        type_text=_s(row.get("type")),
        type_unknown=type_unknown,
        class_explicit=class_explicit,
    )
    cleaned.provided = {k for k, v in data.items() if v is not None}
    if not _s(row.get("status")) or status_unknown:
        cleaned.provided.discard("status")
    if class_explicit is None and type_unknown:
        cleaned.provided.discard("asset_class")
    scrap_flag = clean_bool(row.get("scrap_flag"))
    if scrap_flag is not None:
        # 「报废候选」列显式给了值:以它为准(备注里的报废字样仍可置为是)
        data["scrap_candidate"] = scrap_flag or data["scrap_candidate"]
    elif not data["scrap_candidate"]:
        # 只做加法:备注没写报废字样不代表要撤销已有的报废候选标记。
        cleaned.provided.discard("scrap_candidate")
    if status_unknown and _s(row.get("status")):
        cleaned.warn(f"状态「{_s(row.get('status'))}」认不出,按闲置入库")
    # 类型认不出、owner/department 匹配都需要查库,由导入服务补充提示。
    return cleaned
