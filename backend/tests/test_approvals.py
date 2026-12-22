import time
import uuid

from app.main import app
from fastapi.testclient import TestClient

client = TestClient(app)


def _login(role: str):
    j = client.post(
        "/api/auth/dev-login",
        json={"email": f"{role}-{uuid.uuid4().hex[:8]}@c.com", "role": role},
    ).json()
    return {"Authorization": f"Bearer {j['token']}"}, j["user"]


def _stocked_sku(h, qty: int) -> int:
    loc = client.post(
        "/api/inventory/locations", json={"name": f"L-{uuid.uuid4().hex[:5]}"}, headers=h
    ).json()["id"]
    cat = client.post(
        "/api/item-categories",
        json={"name": "鼠标", "code": uuid.uuid4().hex[:8].upper()},
        headers=h,
    ).json()
    sku = client.post(
        "/api/skus",
        json={"category_id": cat["id"], "name": "鼠标",
              "default_location_id": loc, "safety_stock": 0},
        headers=h,
    ).json()
    client.post("/api/inventory/receive",
                json={"sku_id": sku["id"], "quantity": qty}, headers=h)
    return sku["id"]


def test_submit_approve_fulfill_deducts_stock():
    admin, _ = _login("it_admin")
    emp_h, emp = _login("employee")
    sid = _stocked_sku(admin, 10)

    r = client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 3}],
              "reason": "会议室需要"},
        headers=emp_h,
    )
    assert r.status_code == 201
    rid = r.json()["id"]
    assert r.json()["status"] == "pending"

    a = client.post(f"/api/approvals/{rid}/approve", headers=admin)
    assert a.json()["status"] == "approved"
    f = client.post(f"/api/approvals/{rid}/fulfill", headers=admin)
    assert f.status_code == 200 and f.json()["status"] == "fulfilled"

    # stock deducted 10 -> 7
    skus = client.get("/api/skus", headers=admin).json()["items"]
    assert next(s for s in skus if s["id"] == sid)["available"] == 7
    # employee sees the issue, enriched with the SKU name (not just #id)
    me = client.get("/api/m/me", headers=emp_h).json()
    issue = next(i for i in me["issues"] if i["sku_id"] == sid)
    assert issue["sku_name"] == "鼠标"  # _stocked_sku names it 鼠标
    assert issue["unit"] == "个"
    assert issue["quantity"] == 3


def test_reject_and_bad_state():
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    sid = _stocked_sku(admin, 5)
    rid = client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 1}],
              "reason": "x"},
        headers=emp_h,
    ).json()["id"]
    assert client.post(f"/api/approvals/{rid}/reject", headers=admin).json()["status"] == "rejected"
    # cannot fulfill a rejected request
    assert client.post(f"/api/approvals/{rid}/fulfill", headers=admin).status_code == 409


def test_fulfill_insufficient_stock_blocked():
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    sid = _stocked_sku(admin, 2)
    rid = client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 9}],
              "reason": "too many"},
        headers=emp_h,
    ).json()["id"]
    client.post(f"/api/approvals/{rid}/approve", headers=admin)
    assert client.post(f"/api/approvals/{rid}/fulfill", headers=admin).status_code == 409


def test_employee_cannot_approve():
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    sid = _stocked_sku(admin, 3)
    rid = client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 1}],
              "reason": "x"},
        headers=emp_h,
    ).json()["id"]
    assert client.post(f"/api/approvals/{rid}/approve", headers=emp_h).status_code == 403


def test_lark_webhook_url_verification():
    r = client.post("/api/lark/webhook", json={"type": "url_verification",
                                               "challenge": "abc123"})
    assert r.status_code == 200 and r.json()["challenge"] == "abc123"


def test_apply_card_decision_shared_path():
    from app.db import SessionLocal
    from app.modules.approvals import service
    from app.modules.users.models import User

    admin, admin_user = _login("it_admin")
    emp_h, _ = _login("employee")
    sid = _stocked_sku(admin, 3)
    rid = client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 1}],
              "reason": "x"},
        headers=emp_h,
    ).json()["id"]

    db = SessionLocal()
    try:
        op = f"ou_{uuid.uuid4().hex[:10]}"
        db.get(User, admin_user["id"]).lark_open_id = op
        db.commit()
        assert service.apply_card_decision(db, rid, "approve", op) is True
        # idempotent: already decided -> no-op
        assert service.apply_card_decision(db, rid, "reject", op) is False
        # unknown / malformed -> no-op
        assert service.apply_card_decision(db, 999999999, "approve", op) is False
        assert service.apply_card_decision(db, rid, "bogus", op) is False
    finally:
        db.close()


def test_dashboard_pending_reflects_requests():
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    sid = _stocked_sku(admin, 4)
    client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 1}],
              "reason": "x"},
        headers=emp_h,
    )
    ov = client.get("/api/dashboard/overview", headers=admin).json()
    assert ov["stats"]["pending_approvals"] >= 1
    assert len(ov["recent_approvals"]) >= 1


def test_approval_enriched_names_and_items():
    admin, _ = _login("it_admin")
    emp_h, emp = _login("employee")
    sid = _stocked_sku(admin, 10)
    req = client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 2}],
              "reason": "会议室"},
        headers=emp_h,
    ).json()
    # the create response is already enriched
    assert req["requester_name"] == emp["name"]
    assert req["items"] and req["items"][0]["name"] == "鼠标"
    assert req["items"][0]["qty"] == 2

    # approve with a note → enriched approver_name + decision_note + decided_at
    a = client.post(f"/api/approvals/{req['id']}/approve",
                    json={"note": "同意,下周发"}, headers=admin).json()
    assert a["status"] == "approved"
    assert a["decision_note"] == "同意,下周发"
    assert a["approver_name"] is not None and a["decided_at"] is not None


def test_approval_batch_and_scope_all():
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    sid = _stocked_sku(admin, 10)
    ids = []
    for _ in range(3):
        ids.append(client.post(
            "/api/m/requests",
            json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 1}],
                  "reason": "批量"},
            headers=emp_h,
        ).json()["id"])

    res = client.post("/api/approvals/batch",
                      json={"ids": ids, "action": "approve", "note": "批量通过"},
                      headers=admin)
    assert res.status_code == 200 and res.json()["done"] == 3

    # re-running is forgiving — all now non-pending, so skipped
    again = client.post("/api/approvals/batch",
                        json={"ids": ids, "action": "approve"}, headers=admin).json()
    assert again["done"] == 0 and again["skipped"] == 3

    # scope=all surfaces the approved ones (the approval-centre history view)
    all_rows = client.get("/api/approvals?scope=all", headers=admin).json()
    got = {r["id"]: r for r in all_rows}
    assert all(got[i]["status"] == "approved" for i in ids)


def _set_rule(h, **kw):
    body = {"enabled": True, "consumable_only": True, "respect_sku_flag": True,
            "max_total_qty": None, "max_total_amount": None}
    body.update(kw)
    return client.put("/api/approvals/auto-rule", json=body, headers=h)


def _submit(emp_h, sid, qty=1):
    return client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": qty}], "reason": "x"},
        headers=emp_h,
    ).json()


def test_auto_approval_rule_qty_and_off():
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    sid = _stocked_sku(admin, 50)
    try:
        # off (default) → pending
        client.put("/api/approvals/auto-rule", json={"enabled": False}, headers=admin)
        r = _submit(emp_h, sid, 1)
        assert r["status"] == "pending" and r["auto_approved"] is False

        # on, qty threshold 5 → within auto-approves, over stays pending
        _set_rule(admin, max_total_qty=5)
        r = _submit(emp_h, sid, 3)
        assert r["status"] == "approved" and r["auto_approved"] is True
        assert "自动审批" in (r["decision_note"] or "")
        r = _submit(emp_h, sid, 9)
        assert r["status"] == "pending" and r["auto_approved"] is False
    finally:
        client.put("/api/approvals/auto-rule", json={"enabled": False}, headers=admin)


def test_auto_approval_respects_sku_flag_and_amount():
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    try:
        _set_rule(admin, max_total_qty=100)

        # a SKU flagged need_approval blocks auto-approval
        loc = client.post("/api/inventory/locations",
                          json={"name": f"L-{uuid.uuid4().hex[:5]}"}, headers=admin).json()["id"]
        cat = client.post("/api/item-categories",
                          json={"name": "键盘", "code": uuid.uuid4().hex[:8].upper()},
                          headers=admin).json()
        sku = client.post("/api/skus",
                          json={"category_id": cat["id"], "name": "需审批键盘",
                                "default_location_id": loc, "safety_stock": 0,
                                "need_approval": True},
                          headers=admin).json()
        client.post("/api/inventory/receive",
                    json={"sku_id": sku["id"], "quantity": 10}, headers=admin)
        assert _submit(emp_h, sku["id"], 1)["status"] == "pending"

        # amount threshold: give a normal SKU a price, set a low cap → pending
        sid = _stocked_sku(admin, 50)
        from app.db import SessionLocal
        from app.modules.inventory.models import Sku
        db = SessionLocal()
        try:
            db.get(Sku, sid).price = 200
            db.commit()
        finally:
            db.close()
        _set_rule(admin, max_total_qty=100, max_total_amount=100)  # 200×1 > 100
        assert _submit(emp_h, sid, 1)["status"] == "pending"
        _set_rule(admin, max_total_qty=100, max_total_amount=1000)  # 200×1 ≤ 1000
        assert _submit(emp_h, sid, 1)["status"] == "approved"
    finally:
        client.put("/api/approvals/auto-rule", json={"enabled": False}, headers=admin)


def test_approvals_scope_visibility_gate():
    """Employees may only list their own requests; browsing scopes are gated."""
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    mgr_h, _ = _login("manager")
    assert client.get("/api/approvals?scope=all", headers=emp_h).status_code == 403
    assert client.get("/api/approvals", headers=emp_h).status_code == 403  # default for_me
    assert client.get("/api/approvals?scope=mine", headers=emp_h).status_code == 200
    assert client.get("/api/approvals?scope=all", headers=mgr_h).status_code == 200
    assert client.get("/api/approvals?scope=all", headers=admin).status_code == 200


def test_card_decision_attributes_operator():
    """A Lark card decision is attributed to the real operator (by open_id)."""
    from app.db import SessionLocal
    from app.modules.approvals import service
    from app.modules.users.models import User

    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    mgr_h, mgr = _login("manager")
    sid = _stocked_sku(admin, 5)
    # shared dev DB: make sure the auto-approval rule can't eat the request
    client.put("/api/approvals/auto-rule", json={"enabled": False}, headers=admin)
    rid = client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": [{"sku_id": sid, "qty": 1}],
              "reason": "归属测试"},
        headers=emp_h,
    ).json()["id"]

    open_id = f"ou_{uuid.uuid4().hex[:10]}"
    db = SessionLocal()
    try:
        u = db.get(User, mgr["id"])
        u.lark_open_id = open_id
        db.commit()
        assert service.apply_card_decision(db, rid, "approve", operator_open_id=open_id)
    finally:
        db.close()

    row = next(
        r for r in client.get("/api/approvals?scope=all", headers=admin).json()
        if r["id"] == rid
    )
    assert row["status"] == "approved"
    assert row["approver_name"] == mgr["name"]  # the real operator, not "first user"
    assert "Lark 卡片操作" in (row["decision_note"] or "")
    assert "未识别" not in row["decision_note"]


def _available(h, sid: int) -> int:
    rows = client.get("/api/skus", headers=h).json()["items"]
    return next(s for s in rows if s["id"] == sid)["available"]


def _approved(admin, emp_h, items: list[dict]) -> int:
    client.put("/api/approvals/auto-rule", json={"enabled": False}, headers=admin)
    rid = client.post(
        "/api/m/requests",
        json={"request_type": "consumable", "items": items, "reason": "x"}, headers=emp_h,
    ).json()["id"]
    assert client.post(f"/api/approvals/{rid}/approve", headers=admin).status_code == 200
    return rid


def test_fulfill_is_all_or_nothing():
    """回归:一项缺货时前面的物品已经扣了库存,重试又扣一遍。"""
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    plenty, scarce = _stocked_sku(admin, 10), _stocked_sku(admin, 1)
    rid = _approved(admin, emp_h, [{"sku_id": plenty, "qty": 2}, {"sku_id": scarce, "qty": 5}])
    for _ in range(2):
        r = client.post(f"/api/approvals/{rid}/fulfill", headers=admin)
        assert r.status_code == 409 and "库存不足" in r.json()["detail"]
        assert (_available(admin, plenty), _available(admin, scarce)) == (10, 1)
    assert client.get("/api/m/me", headers=emp_h).json()["issues"] == []

    # 补货后再发:各扣一次
    client.post("/api/inventory/receive", json={"sku_id": scarce, "quantity": 4}, headers=admin)
    assert client.post(f"/api/approvals/{rid}/fulfill", headers=admin).status_code == 200
    assert (_available(admin, plenty), _available(admin, scarce)) == (8, 0)


def test_concurrent_fulfill_deducts_once():
    """回归:连点两下「发放」会扣两次库存。"""
    from concurrent.futures import ThreadPoolExecutor

    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    sid = _stocked_sku(admin, 50)
    for n in range(1, 6):
        rid = _approved(admin, emp_h, [{"sku_id": sid, "qty": 1}])
        with ThreadPoolExecutor(4) as ex:
            codes = list(ex.map(
                lambda _, r=rid: client.post(
                    f"/api/approvals/{r}/fulfill", headers=admin
                ).status_code,
                range(4),
            ))
        assert sorted(codes) == [200, 409, 409, 409]
        assert _available(admin, sid) == 50 - n


def test_fulfill_without_location_is_a_clear_409():
    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    cat = client.post("/api/item-categories",
                      json={"name": "无库位", "code": uuid.uuid4().hex[:8].upper()},
                      headers=admin).json()["id"]
    sku = client.post("/api/skus", json={"category_id": cat, "name": "无库位物品"},
                      headers=admin).json()["id"]
    rid = _approved(admin, emp_h, [{"sku_id": sku, "qty": 1}])
    r = client.post(f"/api/approvals/{rid}/fulfill", headers=admin)
    assert r.status_code == 409 and "无库位物品" in r.json()["detail"]


def test_request_quantity_zero_dropped_negative_refused():
    from app.db import SessionLocal
    from app.modules.approvals.models import ApprovalRequest

    admin, _ = _login("it_admin")
    emp_h, _ = _login("employee")
    a, b = _stocked_sku(admin, 5), _stocked_sku(admin, 5)
    body = {"request_type": "consumable", "reason": "x",
            "items": [{"sku_id": a, "qty": 100}, {"sku_id": b, "qty": -99}]}
    assert client.post("/api/m/requests", json=body, headers=emp_h).status_code == 422

    # 加了又减到 0 的行不进申请单
    body["items"] = [{"sku_id": a, "qty": 1}, {"sku_id": b, "qty": 0}]
    req = client.post("/api/m/requests", json=body, headers=emp_h).json()
    assert [i["sku_id"] for i in req["items"]] == [a]

    # 以前提交的单子里可能已经存着 0 的行,也要发得出去
    rid = _approved(admin, emp_h, [{"sku_id": a, "qty": 1}])
    db = SessionLocal()
    try:
        row = db.get(ApprovalRequest, rid)
        row.payload_json = {**row.payload_json,
                            "items": [{"sku_id": a, "qty": 1}, {"sku_id": b, "qty": 0}]}
        db.commit()
    finally:
        db.close()
    assert client.post(f"/api/approvals/{rid}/fulfill", headers=admin).status_code == 200
    assert (_available(admin, a), _available(admin, b)) == (4, 5)


def test_card_decision_needs_a_real_approver():
    """回归:操作人对不上时,以前会记到第一个管理员名下照样批准。"""
    from app.db import SessionLocal
    from app.modules.approvals import service
    from app.modules.users.models import User, UserStatus

    admin, _ = _login("it_admin")
    emp_h, emp = _login("employee")
    _, left = _login("manager")
    client.put("/api/approvals/auto-rule", json={"enabled": False}, headers=admin)
    rid = _submit(emp_h, _stocked_sku(admin, 5))["id"]

    db = SessionLocal()
    try:
        emp_oid, left_oid = (f"ou_{uuid.uuid4().hex[:10]}" for _ in range(2))
        db.get(User, emp["id"]).lark_open_id = emp_oid
        gone = db.get(User, left["id"])
        gone.lark_open_id, gone.status = left_oid, UserStatus.inactive
        db.commit()
        for oid in (None, "ou_nobody", emp_oid, left_oid):
            assert service.apply_card_decision(db, rid, "approve", oid) is False, oid
    finally:
        db.close()
    row = next(r for r in client.get("/api/approvals?scope=all", headers=admin).json()
               if r["id"] == rid)
    assert row["status"] == "pending" and row["approver_name"] is None


def test_refused_decision_releases_the_row_lock_at_once():
    """回归:报「不可审批」时锁还留着,要等请求收尾才放。"""
    import pytest
    from app.db import SessionLocal
    from app.modules.approvals import service
    from app.modules.approvals.models import ApprovalRequest
    from app.modules.users.models import User
    from sqlalchemy import select

    admin, admin_user = _login("it_admin")
    emp_h, _ = _login("employee")
    rid = _approved(admin, emp_h, [{"sku_id": _stocked_sku(admin, 5), "qty": 1}])
    assert client.post(f"/api/approvals/{rid}/fulfill", headers=admin).status_code == 200

    db, other = SessionLocal(), SessionLocal()
    try:
        op = db.get(User, admin_user["id"])
        for act in (service.approve, service.reject, service.fulfill):
            with pytest.raises(service.ApprovalError, match="当前状态 fulfilled 不可"):
                act(db, rid, op)
            other.scalar(  # 锁没放的话这里立刻报错
                select(ApprovalRequest).where(ApprovalRequest.id == rid)
                .with_for_update(nowait=True)
            )
            other.rollback()
    finally:
        db.close()
        other.close()


def test_webhook_waiting_for_a_lock_does_not_freeze_the_app():
    """回归:回调在事件循环里等行锁,期间整个后端都没有响应。"""
    from concurrent.futures import ThreadPoolExecutor

    from app.db import SessionLocal
    from app.modules.approvals.models import ApprovalRequest
    from app.modules.users.models import User
    from sqlalchemy import select, text

    admin, admin_user = _login("it_admin")
    emp_h, _ = _login("employee")
    client.put("/api/approvals/auto-rule", json={"enabled": False}, headers=admin)
    rid = _submit(emp_h, _stocked_sku(admin, 5))["id"]
    oid = f"ou_{uuid.uuid4().hex[:10]}"
    holder = SessionLocal()
    try:
        holder.get(User, admin_user["id"]).lark_open_id = oid
        holder.commit()
        # with 语句让所有请求共用一个事件循环,和真实服务一样
        with TestClient(app) as shared, ThreadPoolExecutor(2) as ex:
            holder.scalar(
                select(ApprovalRequest).where(ApprovalRequest.id == rid).with_for_update()
            )
            try:
                hook = ex.submit(shared.post, "/api/lark/webhook", json={
                    "open_id": oid,
                    "action": {"value": {"approval_id": rid, "decision": "approve"}},
                })
                waiting = text(
                    "select count(*) from pg_stat_activity where wait_event_type = 'Lock'"
                )
                for _ in range(100):  # 等回调真的卡在锁上
                    with SessionLocal() as s:
                        if s.scalar(waiting):
                            break
                    time.sleep(0.05)
                else:
                    raise AssertionError("回调没有去等锁")
                health = ex.submit(shared.get, "/health").result(timeout=5)
                assert health.status_code == 200 and not hook.done()
            finally:
                holder.rollback()  # 放锁,回调随即完成
            assert hook.result(timeout=10).json() == {"ok": True}
    finally:
        holder.close()
    row = next(r for r in client.get("/api/approvals?scope=all", headers=admin).json()
               if r["id"] == rid)
    assert row["status"] == "approved"
