import io
from datetime import date

from app.modules.assets.migration import (
    clean_bool,
    clean_class,
    clean_date,
    clean_price,
    clean_serial,
    clean_status,
    clean_type,
    has_scrap_hint,
)
from app.modules.assets.models import AssetClass, AssetStatus
from openpyxl import Workbook


def test_clean_serial():
    assert clean_serial("无") == (None, None)
    assert clean_serial("") == (None, None)
    assert clean_serial("无,临时编号gw-1") == (None, "gw-1")
    assert clean_serial("无，临时编号x99-1") == (None, "x99-1")
    assert clean_serial("C02ZK5XAGD7M") == ("C02ZK5XAGD7M", None)


def test_clean_type():
    assert clean_type("网络设备")[:2] == (AssetClass.infrastructure, "NET")
    assert clean_type("PC")[:2] == (AssetClass.personal, "PC")
    assert clean_type("显示器")[:2] == (AssetClass.personal, "MON")
    cls, prefix, unknown = clean_type("外星科技")
    assert unknown is True and prefix == "OTH"


def test_clean_status_price_date_hint():
    assert clean_status("在用")[0] == AssetStatus.in_use
    assert clean_status("已报废")[0] == AssetStatus.scrapped
    assert clean_status("玄学")[1] is True  # unknown -> flag
    # 旧版导出写的是枚举值,必须能认回来(曾被识别成闲置)
    assert clean_status("in_use") == (AssetStatus.in_use, False)
    assert clean_status("maintenance") == (AssetStatus.maintenance, False)
    assert clean_status("使用中")[0] == AssetStatus.in_use
    assert clean_price("1,999元") == 1999
    assert clean_price("") is None
    assert clean_date("2025/01/15") == date(2025, 1, 15)
    assert clean_date("") is None
    assert has_scrap_hint("已超10年，建议报废") is True
    assert has_scrap_hint("正常") is False


def test_clean_class():
    assert clean_class("基础设施") == AssetClass.infrastructure
    assert clean_class("infrastructure") == AssetClass.infrastructure
    assert clean_class("个人发放") == AssetClass.personal
    assert clean_class("") is None
    assert clean_class("不知道") is None


def test_clean_bool_and_code_prefix():
    from app.modules.assets.migration import code_prefix

    assert clean_bool("True") is True and clean_bool("False") is False
    assert clean_bool("是") is True and clean_bool("否") is False
    assert clean_bool("") is None and clean_bool("也许") is None
    assert code_prefix("SW-0003") == "SW"
    assert code_prefix("gw1") is None


def _xlsx(rows: list[list]) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.append(["资产编号", "类型", "品牌型号", "配置", "序列号",
               "所属部门", "使用人", "状态", "采购日期", "原值", "备注"])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_import_roundtrip():
    import uuid

    from app.main import app
    from fastapi.testclient import TestClient

    client = TestClient(app)

    tok = client.post(
        "/api/auth/dev-login",
        json={"email": f"mig-{uuid.uuid4().hex[:6]}@c.com", "role": "it_admin"},
    ).json()["token"]
    h = {"Authorization": f"Bearer {tok}"}

    # Unique tokens so the test is hermetic regardless of pre-existing DB rows
    # (the suite shares the dev DB; serial-keyed idempotency would otherwise
    # turn creates into updates).
    rid = uuid.uuid4().hex[:8]
    sn1, sn3 = f"SN-{rid}-1", f"SN-{rid}-3"
    lenovo = f"联想-{rid}"
    ruijie = f"锐捷EAP262-{rid}"
    content = _xlsx([
        ["", "PC", f"Apple Mac mini {rid}", "m4-16g-256g", sn1,
         "研发部", "谢博", "在用", "", "", ""],
        ["", "PC", lenovo, "4590-16g-256g", "无,临时编号gw-1",
         "", "实习生", "闲置", "", "", "已超10年，建议报废"],
        ["", "网络设备", ruijie, "", sn3, "", "", "在用", "", "", ""],
    ])
    r = client.post(
        "/api/assets/import",
        files={"file": ("stock.xlsx", content,
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=h,
    )
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["total"] == 3
    assert s["created"] == 3
    msgs = [m for w in s["warnings"] for m in w["messages"]]
    assert any("实习生" in m for m in msgs)  # 使用人没匹配上 → 当场提示,不落标记

    # the dirty laptop row -> legacy_code + scrap_candidate
    lst = client.get(f"/api/assets?scrap_candidate=true&q={lenovo}", headers=h).json()
    item = next(i for i in lst["items"] if i["brand_model"] == lenovo)
    assert item["legacy_code"] == "gw-1"
    assert item["serial_number"] is None
    assert item["scrap_candidate"] is True
    assert item["asset_code"].startswith("PC-")

    # network device -> infrastructure + NET prefix
    net = client.get(f"/api/assets?q={ruijie}", headers=h).json()["items"][0]
    assert net["asset_class"] == "infrastructure"
    assert net["asset_code"].startswith("NET-")


def test_rematch_links_after_user_appears():
    import uuid

    from app.main import app
    from fastapi.testclient import TestClient

    client = TestClient(app)
    tok = client.post(
        "/api/auth/dev-login",
        json={"email": f"rm-{uuid.uuid4().hex[:6]}@c.com", "role": "it_admin"},
    ).json()["token"]
    h = {"Authorization": f"Bearer {tok}"}

    who = f"责任人{uuid.uuid4().hex[:6]}"
    # import while no such user exists -> owner unmatched -> 使用人未绑定
    content = _xlsx([["", "PC", "联想", "x", f"SNR-{uuid.uuid4().hex[:8]}",
                       "", who, "在用", "", "", ""]])
    client.post(
        "/api/assets/import",
        files={"file": ("s.xlsx", content,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=h,
    )
    before = client.get(f"/api/assets?q={who}", headers=h).json()["items"][0]
    assert "owner_unbound" in before["issues"]
    assert before["owner_user_id"] is None

    # the matching Lark user now exists
    client.post("/api/auth/dev-login", json={"email": f"{uuid.uuid4().hex[:6]}@c.com",
                                             "name": who})
    s = client.post("/api/assets/rematch", headers=h).json()
    assert s["owner_matched"] >= 1

    after = client.get(f"/api/assets?q={who}", headers=h).json()["items"][0]
    assert after["owner_user_id"] is not None
    assert "owner_unbound" not in after["issues"]


def _client_admin():
    import uuid

    from app.main import app
    from fastapi.testclient import TestClient

    client = TestClient(app)
    tok = client.post(
        "/api/auth/dev-login",
        json={"email": f"rt-{uuid.uuid4().hex[:6]}@c.com", "role": "it_admin"},
    ).json()["token"]
    return client, {"Authorization": f"Bearer {tok}"}


def _upload(client, h, content: bytes) -> dict:
    r = client.post(
        "/api/assets/import",
        files={"file": ("x.xlsx", content,
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers=h,
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_export_reimport_keeps_status_and_class():
    """导出 → 原样导入:在用不能变闲置,基础设施不能变个人发放。"""
    import uuid

    from openpyxl import load_workbook

    client, h = _client_admin()
    rid = uuid.uuid4().hex[:8]
    tname = f"核心交换-{rid}"
    t = client.post("/api/asset-types", json={
        "name": tname, "code_prefix": "SW", "asset_class": "infrastructure",
    }, headers=h)
    assert t.status_code in (200, 201), t.text
    type_id = t.json()["id"]

    sn_pc, sn_sw = f"RT-{rid}-PC", f"RT-{rid}-SW"
    _upload(client, h, _xlsx([
        ["", "PC", f"Mac {rid}", "", sn_pc, "", "", "在用", "", "", ""],
        ["", tname, f"H3C {rid}", "", sn_sw, "", "", "在用", "", "", ""],
    ]))
    sw = client.get(f"/api/assets?q={sn_sw}", headers=h).json()["items"][0]
    assert sw["asset_class"] == "infrastructure"
    assert sw["asset_type_id"] == type_id  # 按库里的类型名识别
    assert sw["asset_code"].startswith("SW-")

    # export, then feed the same file straight back in
    exp = client.get("/api/assets/export", headers=h)
    assert exp.status_code == 200
    ws = load_workbook(io.BytesIO(exp.content)).active
    header = [c.value for c in ws[1]]
    rows = {r[header.index("序列号")]: r for r in ws.iter_rows(min_row=2, values_only=True)}
    assert rows[sn_sw][header.index("状态")] == "在用"
    assert rows[sn_sw][header.index("类别")] == "基础设施"
    assert rows[sn_sw][header.index("类型")] == tname

    s = _upload(client, h, exp.content)
    assert s["created"] == 0

    for sn, cls in ((sn_pc, "personal"), (sn_sw, "infrastructure")):
        a = client.get(f"/api/assets?q={sn}", headers=h).json()["items"][0]
        assert a["status"] == "in_use", sn
        assert a["asset_class"] == cls, sn


def test_reimport_legacy_enum_values_and_blank_cells():
    """旧版导出(枚举值 + 无类型列)及空单元格不会把已有资产重置。"""
    import uuid

    client, h = _client_admin()
    rid = uuid.uuid4().hex[:8]
    sn = f"LG-{rid}"
    _upload(client, h, _xlsx([["", "交换机", f"锐捷 {rid}", "", sn, "", "", "在用", "", "", ""]]))

    # 旧版导出的表头/取值
    wb = Workbook()
    ws = wb.active
    ws.append(["资产编号", "类别", "品牌型号", "序列号", "状态", "部门"])
    ws.append(["", "infrastructure", f"锐捷 {rid}", sn, "in_use", ""])
    buf = io.BytesIO()
    wb.save(buf)
    s = _upload(client, h, buf.getvalue())
    assert s["warnings"] == []  # 旧格式的值都认得,没给类型也不该报
    a = client.get(f"/api/assets?q={sn}", headers=h).json()["items"][0]
    assert a["status"] == "in_use"
    assert a["asset_class"] == "infrastructure"

    # 状态/类型留空:保留原值
    _upload(client, h, _xlsx([["", "", f"锐捷 {rid} v2", "", sn, "", "", "", "", "", ""]]))
    a = client.get(f"/api/assets?q={sn}", headers=h).json()["items"][0]
    assert a["brand_model"] == f"锐捷 {rid} v2"
    assert a["status"] == "in_use"
    assert a["asset_class"] == "infrastructure"


def _legacy_export(rows: list[list]) -> bytes:
    """与旧版 export_workbook 完全一致的表头,取值为 str(枚举/布尔/日期/Decimal)。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "资产台账"
    ws.append(["资产编号", "类别", "品牌型号", "配置", "序列号", "旧编号", "状态",
               "使用人", "部门", "采购日期", "原值", "报废候选", "待核", "备注"])
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_import_legacy_export_format():
    import uuid

    client, h = _client_admin()
    rid = uuid.uuid4().hex[:6]
    pfx = f"L{rid.upper()}"
    t = client.post("/api/asset-types", json={
        "name": f"旧格式机柜-{rid}", "code_prefix": pfx, "asset_class": "infrastructure",
    }, headers=h).json()

    # 1) 新建:无「类型」列,靠资产编号前缀认回类型
    sn_new, sn_net = f"LGN-{rid}-1", f"LGN-{rid}-2"
    s = _upload(client, h, _legacy_export([
        [f"{pfx}-0007", "infrastructure", f"机柜 {rid}", "42U", sn_new, "gw-9", "in_use",
         "", "", "2025-01-15", "1999.00", "True", "False", ""],
        [f"NET-9{rid[:3]}", "infrastructure", f"交换机 {rid}", "", sn_net, "", "maintenance",
         "", "", "", "", "False", "False", ""],
    ]))
    assert s["created"] == 2
    a = client.get(f"/api/assets?q={sn_new}", headers=h).json()["items"][0]
    assert a["asset_code"] == f"{pfx}-0007"
    assert a["asset_type_id"] == t["id"]
    assert a["asset_class"] == "infrastructure"
    assert a["status"] == "in_use"
    assert a["legacy_code"] == "gw-9"
    assert a["scrap_candidate"] is True
    assert a["purchase_date"] == "2025-01-15"
    assert a["issues"] == []
    n = client.get(f"/api/assets?q={sn_net}", headers=h).json()["items"][0]
    assert n["asset_class"] == "infrastructure"
    assert n["status"] == "maintenance"

    # 2) 更新:同一份旧格式表改「报废候选」为 False 再导入,显式值生效,其余不变
    s = _upload(client, h, _legacy_export([
        [f"{pfx}-0007", "infrastructure", f"机柜 {rid}", "42U", sn_new, "gw-9", "in_use",
         "", "", "2025-01-15", "1999.00", "False", "True", ""],
    ]))
    assert s["updated"] == 1 and s["created"] == 0
    a = client.get(f"/api/assets?q={sn_new}", headers=h).json()["items"][0]
    assert a["scrap_candidate"] is False
    assert a["status"] == "in_use"
    assert a["asset_class"] == "infrastructure"
    assert a["asset_type_id"] == t["id"]


def test_issues_derived_filterable_and_self_clearing():
    """信息缺口按数据实时推导:能按缺口筛,补齐后自动消失,报废的不算。"""
    import uuid

    client, h = _client_admin()
    rid = uuid.uuid4().hex[:8]
    tname = f"缺口测试本-{rid}"
    # 独有前缀:测试共用一个库,别跟 PC 等种子类型撞前缀(会让按前缀回填变歧义)
    t = client.post("/api/asset-types", json={
        "name": tname, "code_prefix": f"Q{rid[:5].upper()}", "asset_class": "personal",
    }, headers=h).json()

    # 在用 + 使用人对不上飞书账号 → 使用人未绑定
    sn_owner = f"ISS-{rid}-O"
    who = f"查无此人{rid}"
    s = _upload(client, h, _xlsx([
        ["", tname, f"本 {rid}", "", sn_owner, "", who, "在用", "", "", ""],
    ]))
    assert s["incomplete"] == 1
    assert any(who in m for w in s["warnings"] for m in w["messages"])
    a = client.get(f"/api/assets?q={sn_owner}", headers=h).json()["items"][0]
    assert a["issues"] == ["owner_unbound"]

    def hits(issue: str, sn: str) -> int:
        return client.get(f"/api/assets?issue={issue}&q={sn}", headers=h).json()["total"]

    assert hits("owner_unbound", sn_owner) == 1
    assert hits("any", sn_owner) == 1
    assert hits("type_missing", sn_owner) == 0
    assert client.get("/api/assets?issue=bogus", headers=h).status_code == 422

    # 转移给真人 → 缺口消失
    emp = client.post("/api/auth/dev-login", json={
        "email": f"iss-{rid}@c.com", "name": f"员工{rid}",
    }).json()["user"]
    r = client.post(f"/api/assets/{a['asset_code']}/transfer",
                    json={"to_user_id": emp["id"]}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["issues"] == []
    assert hits("any", sn_owner) == 0

    # 没挂类型 → 类型未设置;改类型后消失
    sn_type = f"ISS-{rid}-T"
    b = client.post("/api/assets", json={
        "asset_class": "personal", "prefix": "PC", "serial_number": sn_type,
    }, headers=h).json()
    assert b["issues"] == ["type_missing"]
    assert hits("type_missing", sn_type) == 1
    r = client.post(f"/api/assets/{b['asset_code']}/change-type",
                    json={"asset_type_id": t["id"]}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["issues"] == []

    # 报废的不算缺口
    sn_scrap = f"ISS-{rid}-S"
    c = client.post("/api/assets", json={
        "asset_class": "personal", "prefix": "PC", "serial_number": sn_scrap,
    }, headers=h).json()
    r = client.post(f"/api/assets/{c['asset_code']}/scrap", json={"reason": "坏了"}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["issues"] == []
    assert hits("any", sn_scrap) == 0
