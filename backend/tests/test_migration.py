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

from tests.helpers import scrap_asset


def test_clean_serial():
    assert clean_serial("无") == (None, None)
    assert clean_serial("") == (None, None)
    assert clean_serial("无,临时编号gw-1") == (None, "gw-1")
    assert clean_serial("无，临时编号x99-1") == (None, "x99-1")
    assert clean_serial("C02ZK5XAGD7M") == ("C02ZK5XAGD7M", None)
    # 占位写法都算没有序列号,否则填了同样占位词的设备会被当成同一台
    for blank in ("N/A", "n/a", "NA", "N.A.", "-", "—", "/", "None", "暂无", "未知", "待补充"):
        assert clean_serial(blank) == (None, None), blank
    # 真序列号里带横杠、斜杠或含 NA 的不能误伤
    for real in ("SN-001/A", "NA1234", "0"):
        assert clean_serial(real) == (real, None)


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
    scrap_asset(client, h, c["asset_code"])
    detail = client.get(f"/api/assets/{c['asset_code']}", headers=h).json()["asset"]
    assert detail["status"] == "scrapped" and detail["issues"] == []
    assert hits("any", sn_scrap) == 0


def _import_table(client, h, header: list[str], rows: list[list]) -> dict:
    wb = Workbook()
    wb.active.append(header)
    for r in rows:
        wb.active.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    r = client.post("/api/assets/import", files={"file": ("a.xlsx", buf.getvalue())}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


_COLS = ["资产编号", "类型", "品牌型号", "序列号", "状态"]


def _found(client, h, q: str) -> list[dict]:
    return client.get("/api/assets", params={"q": q, "size": 100}, headers=h).json()["items"]


def _messages(summary: dict) -> str:
    return " | ".join(m for w in summary["warnings"] for m in w["messages"])


def test_import_placeholder_serials_stay_separate_assets():
    """回归:三台序列号都填 N/A 的设备,以前会互相覆盖只剩一台。"""
    import uuid

    client, h = _client_admin()
    tag = uuid.uuid4().hex[:8]
    rows = [["", "PC", f"机器{i}-{tag}", "N/A", "闲置"] for i in range(3)]
    s = _import_table(client, h, _COLS, rows)
    assert (s["created"], s["updated"]) == (3, 0)
    got = _found(client, h, tag)
    assert len(got) == 3 and all(a["serial_number"] is None for a in got)


def test_import_duplicate_serial_in_one_sheet_never_overwrites():
    import uuid

    client, h = _client_admin()
    tag = uuid.uuid4().hex[:8]
    sn = f"DUP-{tag}"
    rows = [["", "PC", f"甲-{tag}", sn, "闲置"], ["", "PC", f"乙-{tag}", sn, "闲置"]]
    s = _import_table(client, h, _COLS, rows)
    assert (s["created"], s["updated"]) == (2, 0)
    assert "重复" in _messages(s)
    assert {a["brand_model"] for a in _found(client, h, tag)} == {f"甲-{tag}", f"乙-{tag}"}

    # 同一张表再导一次:各自对回各自那台,既不覆盖也不越导越多
    s = _import_table(client, h, _COLS, rows)
    assert (s["created"], s["updated"]) == (0, 2)
    assert {a["brand_model"] for a in _found(client, h, tag)} == {f"甲-{tag}", f"乙-{tag}"}


def test_import_copied_row_with_same_code_gets_its_own_code():
    """在导出的表里复制一行、只改序列号来加设备:原来那台不能被盖掉。"""
    import uuid

    client, h = _client_admin()
    tag = uuid.uuid4().hex[:8]
    code = f"K{tag[:5].upper()}-0001"
    s = _import_table(client, h, _COLS, [
        [code, "PC", f"原件-{tag}", f"SN1-{tag}", "闲置"],
        [code, "PC", f"复制-{tag}", f"SN2-{tag}", "闲置"],
        [code, "PC", f"复制-{tag}", f"SN2-{tag}", "闲置"],  # 完全相同的行只算一次
    ])
    assert (s["created"], s["updated"]) == (2, 0)
    assert code in _messages(s) and "已跳过" in _messages(s)
    by_model = {a["brand_model"]: a for a in _found(client, h, tag)}
    assert by_model[f"原件-{tag}"]["asset_code"] == code
    assert by_model[f"原件-{tag}"]["serial_number"] == f"SN1-{tag}"
    assert by_model[f"复制-{tag}"]["asset_code"] != code


def test_import_does_not_write_into_deleted_asset():
    """回归:序列号/编号撞上已删除的资产时,以前报「更新成功」但台账里看不到。"""
    import uuid

    client, h = _client_admin()
    tag = uuid.uuid4().hex[:8]
    sn = f"DEL-{tag}"
    old = client.post("/api/assets", json={
        "asset_class": "personal", "prefix": "PC", "serial_number": sn,
    }, headers=h).json()["asset_code"]
    assert client.delete(f"/api/assets/{old}", headers=h).status_code == 200

    s = _import_table(client, h, _COLS, [[old, "PC", f"重录-{tag}", sn, "闲置"]])
    assert (s["created"], s["updated"]) == (1, 0)
    assert old in _messages(s) and "已删除" in _messages(s)  # 旧编号还占着,换了新号
    got = _found(client, h, sn)
    assert len(got) == 1 and got[0]["asset_code"] != old


def test_import_cannot_scrap_an_existing_asset():
    """报废要双人复核,不能靠导入一张写着「已报废」的表绕过去。"""
    import uuid

    client, h = _client_admin()
    tag = uuid.uuid4().hex[:8]
    code = client.post("/api/assets", json={
        "asset_class": "personal", "prefix": "PC", "brand_model": f"在册-{tag}",
    }, headers=h).json()["asset_code"]
    s = _import_table(client, h, _COLS, [
        [code, "PC", f"在册-{tag}", "", "已报废"],
        ["", "PC", f"历史-{tag}", "", "已报废"],  # 新建时照旧:历史台账里本来就报废了的
    ])
    assert "报废申请" in _messages(s)
    status = {a["brand_model"]: a["status"] for a in _found(client, h, tag)}
    assert status == {f"在册-{tag}": "idle", f"历史-{tag}": "scrapped"}


def _sheet_case():
    """两台在册资产 + 导入/查询小工具。"""
    import uuid

    client, h = _client_admin()
    tag = uuid.uuid4().hex[:8]

    def add(name: str, serial: str | None = None) -> str:
        return client.post("/api/assets", json={
            "asset_class": "personal", "prefix": "PC", "brand_model": f"{name}-{tag}",
            "serial_number": serial and f"{serial}-{tag}",
        }, headers=h).json()["asset_code"]

    def load(*rows) -> dict:
        """行:(编号, 名称, 序列号)"""
        return _import_table(client, h, _COLS, [
            [code, "PC", f"{name}-{tag}", serial and f"{serial}-{tag}", "闲置"]
            for code, name, serial in rows
        ])

    def ledger() -> dict[str, tuple]:
        def cut(v):
            return v and v.removesuffix(f"-{tag}")
        return {a["asset_code"]: (cut(a["brand_model"]), cut(a["serial_number"]))
                for a in _found(client, h, tag)}

    return client, h, add, load, ledger


def test_import_mistyped_serial_does_not_touch_the_other_asset():
    """回归:0002 那行序列号误填成 0001 的,以前 0001 被改掉、还多出一台。"""
    _, _, add, load, ledger = _sheet_case()
    a, b = add("A", "X"), add("B", "Y")
    s = load((b, "B改", "X"), (a, "A", "X"))
    assert (s["created"], s["updated"]) == (0, 2)
    assert ledger() == {a: ("A", "X"), b: ("B改", "Y")}
    assert a in _messages(s) and "请核对" in _messages(s)
    # 0001 不在表里也一样
    s = load((b, "B改", "X"))
    assert ledger() == {a: ("A", "X"), b: ("B改", "Y")}
    # 新编号的行误填了别人的序列号:单独建档,不动原来那台
    new = f"{b}-9"
    s = load((new, "C", "X"), (a, "A", "X"))
    assert (s["created"], s["updated"]) == (1, 1) and "重复" in _messages(s)
    assert ledger() == {a: ("A", "X"), b: ("B改", "Y"), new: ("C", "X")}


def test_import_can_swap_two_serials():
    _, _, add, load, ledger = _sheet_case()
    a, b = add("A", "X"), add("B", "Y")
    s = load((a, "A", "Y"), (b, "B", "X"))
    assert s["warnings"] == []
    assert ledger() == {a: ("A", "Y"), b: ("B", "X")}


def test_import_repeated_row_leaves_the_twin_serial_alone():
    """回归:两台同序列号,表里重复的行以前会写到另一台上。"""
    _, _, add, load, ledger = _sheet_case()
    a, b = add("A", "X"), add("B", "X")
    s = load((a, "A", "X"), (a, "A", "X"))
    assert (s["created"], s["updated"]) == (0, 1) and "已跳过" in _messages(s)
    assert ledger() == {a: ("A", "X"), b: ("B", "X")}
    # 不完全相同的重复行也不行:单独建档
    s = load((a, "A", "X"), (a, "A2", "X"))
    assert (s["created"], s["updated"]) == (1, 1)
    got = ledger()
    assert got[a] == ("A", "X") and got[b] == ("B", "X") and len(got) == 3


def test_import_row_with_wrong_code_follows_its_serial():
    """复制行忘了改编号,但序列号是另一台在册资产的:更新那一台,并说明编号没用上。"""
    _, _, add, load, ledger = _sheet_case()
    a, b = add("A", "X"), add("B", "Y")
    for rows in ([(a, "A", "X"), (a, "B改", "Y")], [(a, "B改", "Y"), (a, "A", "X")]):
        s = load(*rows)
        assert (s["created"], s["updated"]) == (0, 2)
        assert ledger() == {a: ("A", "X"), b: ("B改", "Y")}
        assert b in _messages(s)


def test_reimport_without_serial_does_not_pile_up():
    """回归:没有序列号、编号又被占用的行,以前每导一次就多建一台。"""
    client, h, add, load, ledger = _sheet_case()
    gone, kept = add("显示器"), add("原件")
    assert client.delete(f"/api/assets/{gone}", headers=h).status_code == 200
    rows = [(gone, "显示器", None), (kept, "原件", None), (kept, "复制", None)]
    s = load(*rows)
    assert (s["created"], s["updated"]) == (2, 1)
    first = ledger()
    assert first[kept] == ("原件", None) and len(first) == 3
    for _ in range(2):
        s = load(*rows)
        assert (s["created"], s["updated"], s["warnings"]) == (0, 3, [])
        assert ledger() == first
    # 换号的那台把表里的原编号记在旧编号里
    olds = {a["legacy_code"] for a in _found(client, h, "显示器") if a["asset_code"] in first}
    assert gone in olds
    # 之后在系统里补了序列号,再导旧表仍认得出
    monitor = next(c for c, v in first.items() if v[0] == "显示器")
    r = client.put(f"/api/assets/{monitor}", json={"serial_number": f"补录-{gone}"}, headers=h)
    assert r.status_code == 200 and r.json()["serial_number"] == f"补录-{gone}"
    assert load(*rows)["created"] == 0
    # 同编号的另一型号不会写到它头上
    s = load((gone, "另一台", None))
    assert s["created"] == 1 and ledger()[monitor][0] == "显示器"


def test_reimport_keeps_the_rows_own_legacy_code():
    client, h, add, _, ledger = _sheet_case()
    gone = add("旧机")
    client.delete(f"/api/assets/{gone}", headers=h)
    name = f"带旧编号-{gone}"
    rows = [[gone, "PC", name, "", "闲置", "gw-7"]]
    for created in (1, 0, 0):
        s = _import_table(client, h, [*_COLS, "旧编号"], rows)
        assert s["created"] == created
    got = [a for a in _found(client, h, gone) if a["brand_model"] == name]
    assert [a["legacy_code"] for a in got] == ["gw-7"]


def test_import_identical_rows_without_code_or_serial_are_separate_devices():
    _, _, _, load, ledger = _sheet_case()
    s = load(("", "同款显示器", None), ("", "同款显示器", None))
    assert s["created"] == 2 and len(ledger()) == 2
