"""资产信息完整度 —— 由现有字段实时推导,不落库。

取代旧的 needs_review 布尔标记:那个标记只在导入时打上,不带原因,能被手动
关掉,也会被不相关的操作顺手清掉,看到了也不知道该补什么。

这里只列「能在系统里动手补」的缺口,数据补齐后自动消失:

- owner_unbound:个人资产在用,却没绑定飞书账号的使用人 → 用「转移」指给对应员工
- type_missing :没挂资产类型 → 编辑资产时选择类型

基础设施的责任人/部门本来就是自由文本,不算缺口;已报废的资产不计。
"""

from sqlalchemy import and_, or_
from sqlalchemy.sql.elements import ColumnElement

from app.modules.assets.models import Asset, AssetClass, AssetStatus

OWNER_UNBOUND = "owner_unbound"
TYPE_MISSING = "type_missing"
ISSUE_CODES = (OWNER_UNBOUND, TYPE_MISSING)


def asset_issues(a: Asset) -> list[str]:
    if a.status == AssetStatus.scrapped:
        return []
    out: list[str] = []
    if (
        a.asset_class == AssetClass.personal
        and a.status == AssetStatus.in_use
        and a.owner_user_id is None
    ):
        out.append(OWNER_UNBOUND)
    if a.asset_type_id is None:
        out.append(TYPE_MISSING)
    return out


def issue_clause(code: str | None = None) -> ColumnElement[bool]:
    """与 asset_issues 等价的 SQL 条件;code 为空表示「任一缺口」。"""
    conds = {
        OWNER_UNBOUND: and_(
            Asset.asset_class == AssetClass.personal,
            Asset.status == AssetStatus.in_use,
            Asset.owner_user_id.is_(None),
        ),
        TYPE_MISSING: Asset.asset_type_id.is_(None),
    }
    picked = [conds[code]] if code else list(conds.values())
    return and_(Asset.status != AssetStatus.scrapped, or_(*picked))
