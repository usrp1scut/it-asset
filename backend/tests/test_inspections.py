import uuid

from app.main import app
from fastapi.testclient import TestClient

client = TestClient(app)


def _login(role: str = "it_admin"):
    j = client.post(
        "/api/auth/dev-login",
        json={"email": f"{role}-{uuid.uuid4().hex[:8]}@c.com", "role": role},
    ).json()
    return {"Authorization": f"Bearer {j['token']}"}, j["user"]


def _type_id(h, prefix: str) -> int:
    types = client.get("/api/asset-types", headers=h).json()
    return next(t["id"] for t in types if t["code_prefix"] == prefix)


def test_inspection_remind_targets_pending_owners():
    admin, _ = _login("it_admin")
    emp_h, emp = _login("employee")
    pc = _type_id(admin, "PC")
    # an in-use personal asset assigned to the employee → the inspection item
    # has a responsible person to remind.
    code = client.post(
        "/api/assets", json={"asset_type_id": pc, "brand_model": "盘点机"}, headers=admin
    ).json()["asset_code"]
    client.post(f"/api/assets/{code}/assign", json={"user_id": emp["id"]}, headers=admin)
    task = client.post(
        "/api/inspections",
        json={"name": f"催办测试{uuid.uuid4().hex[:4]}", "scope_type": "personal_in_use"},
        headers=admin,
    ).json()
    tid = task["id"]

    r = client.post(f"/api/inspections/{tid}/remind", headers=admin)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["targets"] >= 1  # at least our assigned asset's owner
    # Every targeted owner is either DM'd or skipped (no open_id / Lark off) —
    # env-agnostic invariant. Test users have no open_id, so nothing real sends.
    assert body["reminded"] + body["not_sent"] == body["targets"]
    assert "ownerless_pending" in body and "lark_configured" in body

    # A closed task can't be reminded.
    assert client.post(f"/api/inspections/{tid}/close", headers=admin).status_code == 200
    assert client.post(f"/api/inspections/{tid}/remind", headers=admin).status_code == 409


def test_confirm_only_by_holder_or_manager_and_while_open():
    admin, _ = _login("it_admin")
    holder_h, holder = _login("employee")
    other_h, _ = _login("employee")
    finance_h, _ = _login("finance")
    pc = _type_id(admin, "PC")
    code = client.post(
        "/api/assets", json={"asset_type_id": pc, "brand_model": "盘点机"}, headers=admin
    ).json()["asset_code"]
    client.post(f"/api/assets/{code}/assign", json={"user_id": holder["id"]}, headers=admin)
    tid = client.post(
        "/api/inspections", json={"name": f"确认权限{uuid.uuid4().hex[:4]}"}, headers=admin,
    ).json()["id"]

    def confirm(h, status):
        return client.post(
            f"/api/inspections/{tid}/items/{code}/confirm", json={"status": status}, headers=h
        ).status_code

    def current():
        items = client.get(f"/api/inspections/{tid}", headers=admin).json()["items"]
        return next(i["confirm_status"] for i in items if i["asset_code"] == code)

    # 不是自己名下的资产,又没有盘点管理权限 → 不能改
    assert confirm(other_h, "mismatch") == 403
    assert confirm(finance_h, "mismatch") == 403
    assert current() == "pending"
    # 持有人可以确认自己的,盘点管理员可以改任何一项
    assert confirm(holder_h, "ok") == 200 and current() == "ok"
    assert confirm(admin, "mismatch") == 200 and current() == "mismatch"
    # 任务关闭后结果定格,谁都不能再改
    client.post(f"/api/inspections/{tid}/close", headers=admin)
    assert confirm(holder_h, "ok") == 409
    assert confirm(admin, "ok") == 409
    assert current() == "mismatch"


def test_holder_cannot_overwrite_a_managers_result():
    """回归:IT 标了差异,持有人以前能直接调接口改回正常,且不留痕迹。"""
    admin, admin_u = _login("it_admin")
    holder_h, holder = _login("employee")
    pc = _type_id(admin, "PC")
    code = client.post(
        "/api/assets", json={"asset_type_id": pc, "brand_model": "盘点机"}, headers=admin
    ).json()["asset_code"]
    client.post(f"/api/assets/{code}/assign", json={"user_id": holder["id"]}, headers=admin)
    tid = client.post(
        "/api/inspections", json={"name": f"覆盖{uuid.uuid4().hex[:4]}"}, headers=admin,
    ).json()["id"]

    def confirm(h, status, remark=None):
        return client.post(
            f"/api/inspections/{tid}/items/{code}/confirm",
            json={"status": status, "remark": remark}, headers=h,
        ).status_code

    def result():
        items = client.get(f"/api/inspections/{tid}", headers=admin).json()["items"]
        it = next(i for i in items if i["asset_code"] == code)
        return it["confirm_status"], it["remark"]

    # 自己先确认的,自己还能改
    assert confirm(holder_h, "ok") == 200 and confirm(holder_h, "mismatch", "屏幕坏了") == 200
    # IT 核对之后就定了
    assert confirm(admin, "mismatch", "序列号对不上") == 200
    for status in ("ok", "pending", "mismatch"):
        assert confirm(holder_h, status) == 403
    assert result() == ("mismatch", "序列号对不上")
    assert confirm(admin, "ok") == 200 and result() == ("ok", None)

    # 改动过的结果在操作日志里查得到改前改后;第一次确认不算改动
    logs = client.get("/api/audit-logs", params={"size": 100}, headers=admin).json()["items"]
    mine = [x for x in logs if x["action"] == "inspection.revise" and x["resource_id"] == code]
    assert len(mine) == 3
    last = max(mine, key=lambda x: x["id"])
    assert last["payload"]["before"] == {
        "status": "mismatch", "remark": "序列号对不上", "by": admin_u["id"],
    }
    assert last["payload"]["after"] == {"status": "ok", "remark": None}
