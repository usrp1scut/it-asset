import uuid

from app.main import app
from fastapi.testclient import TestClient

client = TestClient(app)


def _login(role: str = "it_admin"):
    j = client.post(
        "/api/auth/dev-login",
        json={"email": f"{role}-{uuid.uuid4().hex[:8]}@lot.com", "role": role},
    ).json()
    return {"Authorization": f"Bearer {j['token']}"}, j["user"]


def _make_lark_users(n: int) -> list[int]:
    """Create n active users with a lark_open_id (the directory-sourced kind)."""
    from app.db import SessionLocal
    from app.modules.users.service import upsert_user_from_lark

    db = SessionLocal()
    try:
        ids = [
            upsert_user_from_lark(
                db, {"open_id": f"ou-{uuid.uuid4().hex[:10]}", "name": f"Lark用户{i}"}
            ).id
            for i in range(n)
        ]
        return ids
    finally:
        db.close()


def test_lottery_pool_is_lark_users_only():
    from app.db import SessionLocal
    from app.modules.lottery.service import eligible_user_ids

    lark_ids = _make_lark_users(3)
    non_lark = _login("employee")[1]["id"]  # dev-login → no lark_open_id

    db = SessionLocal()
    try:
        pool = set(eligible_user_ids(db))
    finally:
        db.close()
    assert all(lid in pool for lid in lark_ids)  # Lark users are eligible
    assert non_lark not in pool  # password / local account excluded


def test_lottery_draw_picks_distinct_lark_winners():
    admin, _ = _login("it_admin")
    _make_lark_users(4)  # ensure the Lark pool is big enough
    _login("employee")  # a non-Lark user that must never be drawn

    from app.db import SessionLocal
    from app.modules.lottery.service import eligible_user_ids

    r = client.post(
        "/api/lottery/draws",
        json={"name": f"测试抽奖{uuid.uuid4().hex[:6]}", "winner_count": 2, "tier": "first"},
        headers=admin,
    )
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["winner_count"] == 2
    assert d["tier"] == "first"  # tier round-trips
    ids = [w["user_id"] for w in d["winners"]]
    assert len(set(ids)) == 2  # distinct
    assert all(w["name"] for w in d["winners"])  # enriched names

    db = SessionLocal()
    try:
        pool = set(eligible_user_ids(db))
    finally:
        db.close()
    assert all(i in pool for i in ids)  # every winner is a Lark user

    hist = client.get("/api/lottery/draws", headers=admin).json()
    assert any(x["id"] == d["id"] for x in hist)


def test_lottery_validation():
    admin, _ = _login("it_admin")
    _make_lark_users(2)  # keep the pool non-empty so over-pool is the failure
    tag = uuid.uuid4().hex[:6]
    elig = client.get("/api/lottery/eligible-count", headers=admin).json()["count"]

    # more winners than the active pool → 400
    over = client.post(
        "/api/lottery/draws",
        json={"name": f"超额{tag}", "winner_count": elig + 1},
        headers=admin,
    )
    assert over.status_code == 400

    # blank name → 400 (a name is always required)
    blank = client.post("/api/lottery/draws", json={"winner_count": 1}, headers=admin)
    assert blank.status_code == 400

    # < 1 winner is rejected by the schema (422)
    assert client.post(
        "/api/lottery/draws", json={"name": f"零{tag}", "winner_count": 0}, headers=admin
    ).status_code == 422

    # unknown prize SKU → 400
    bad = client.post(
        "/api/lottery/draws",
        json={"name": f"坏SKU{tag}", "winner_count": 1, "prize_sku_id": 999999999},
        headers=admin,
    )
    assert bad.status_code == 400

    # invalid tier → 400
    bad_tier = client.post(
        "/api/lottery/draws",
        json={"name": f"坏档{tag}", "winner_count": 1, "tier": "platinum"},
        headers=admin,
    )
    assert bad_tier.status_code == 400


def test_lottery_redraw_unrestricted():
    # Re-drawing the same name+tier is allowed (no 防重抽) — each is its own draw.
    admin, _ = _login("it_admin")
    _make_lark_users(4)
    name = f"年会{uuid.uuid4().hex[:6]}"
    body = {"name": name, "winner_count": 1, "tier": "first"}
    first = client.post("/api/lottery/draws", json=body, headers=admin)
    again = client.post("/api/lottery/draws", json=body, headers=admin)
    assert first.status_code == 201
    assert again.status_code == 201
    assert first.json()["id"] != again.json()["id"]
    # both rounds are recorded
    hist = client.get("/api/lottery/draws", headers=admin).json()
    assert sum(1 for d in hist if d["name"] == name) == 2


def test_lottery_delete_single_draw():
    admin, _ = _login("it_admin")
    _make_lark_users(2)
    name = f"删除单条{uuid.uuid4().hex[:6]}"
    d = client.post(
        "/api/lottery/draws", json={"name": name, "winner_count": 1}, headers=admin
    ).json()

    # delete it
    assert client.delete(f"/api/lottery/draws/{d['id']}", headers=admin).status_code == 204
    # gone from history + fetch-by-id 404
    assert client.get(f"/api/lottery/draws/{d['id']}", headers=admin).status_code == 404
    assert all(x["id"] != d["id"] for x in client.get("/api/lottery/draws", headers=admin).json())
    # deleting a missing draw → 404
    assert client.delete(f"/api/lottery/draws/{d['id']}", headers=admin).status_code == 404


def test_lottery_clear_history():
    admin, _ = _login("it_admin")
    _make_lark_users(2)
    tag = uuid.uuid4().hex[:6]
    client.post("/api/lottery/draws", json={"name": f"清A{tag}", "winner_count": 1}, headers=admin)
    client.post("/api/lottery/draws", json={"name": f"清B{tag}", "winner_count": 1}, headers=admin)

    r = client.delete("/api/lottery/draws", headers=admin)
    assert r.status_code == 200
    assert r.json()["deleted"] >= 2
    # history is now empty
    assert client.get("/api/lottery/draws", headers=admin).json() == []


def test_lottery_delete_requires_role():
    # plain employees cannot delete / clear history
    emp, _ = _login("employee")
    assert client.delete("/api/lottery/draws/1", headers=emp).status_code == 403
    assert client.delete("/api/lottery/draws", headers=emp).status_code == 403


def test_lottery_access_excludes_only_employees():
    # plain employees are blocked…
    emp, _ = _login("employee")
    assert client.post(
        "/api/lottery/draws", json={"name": "x", "winner_count": 1}, headers=emp
    ).status_code == 403
    assert client.get("/api/lottery/draws", headers=emp).status_code == 403

    # …but any other role (e.g. finance, neither admin nor employee) may use it
    fin, _ = _login("finance")
    _make_lark_users(2)
    assert client.get("/api/lottery/eligible-count", headers=fin).status_code == 200
    r = client.post(
        "/api/lottery/draws",
        json={"name": f"财务抽{uuid.uuid4().hex[:6]}", "winner_count": 1},
        headers=fin,
    )
    assert r.status_code == 201


def test_lottery_hr_can_use():
    hr, _ = _login("hr")
    _make_lark_users(2)
    assert client.get("/api/lottery/eligible-count", headers=hr).status_code == 200
    r = client.post(
        "/api/lottery/draws",
        json={"name": f"HR抽{uuid.uuid4().hex[:6]}", "winner_count": 1},
        headers=hr,
    )
    assert r.status_code == 201


def _make_sku(*, code: str, available: int) -> int:
    """Create a SKU under category `code` (created if missing) and stock it.
    Returns the sku id. Used to build prize / non-prize fixtures."""
    from app.db import SessionLocal
    from app.modules.inventory import service as inv
    from app.modules.inventory.models import (
        InventoryLocation,
        ItemCategory,
        ManagementMode,
        Sku,
    )
    from sqlalchemy import select

    db = SessionLocal()
    try:
        cat = db.scalar(select(ItemCategory).where(ItemCategory.code == code))
        if cat is None:
            cat = ItemCategory(name=code, code=code, management_mode=ManagementMode.inventory)
            db.add(cat)
            db.flush()
        loc = db.scalar(select(InventoryLocation))
        if loc is None:
            loc = InventoryLocation(name="测试仓")
            db.add(loc)
            db.flush()
        sku = Sku(
            sku_code=f"{code}-{uuid.uuid4().hex[:8]}",
            name="物品" + uuid.uuid4().hex[:4],
            category_id=cat.id,
            default_location_id=loc.id,
        )
        db.add(sku)
        db.commit()
        sid = sku.id
        loc_id = loc.id
        if available:
            inv.receive(db, sku_id=sid, quantity=available, location_id=loc_id, operator_id=None)
        return sid
    finally:
        db.close()


def _avail(sku_id: int) -> int:
    from app.db import SessionLocal
    from app.modules.inventory import service as inv

    db = SessionLocal()
    try:
        return inv.total_available(db, sku_id)
    finally:
        db.close()


def test_lottery_prizes_only_in_stock_prize_category():
    admin, _ = _login("it_admin")
    in_stock = _make_sku(code="GIFT", available=5)
    out_of_stock = _make_sku(code="GIFT", available=0)
    non_prize = _make_sku(code="ZZ", available=5)  # different category
    prizes = client.get("/api/lottery/prizes", headers=admin).json()
    ids = {p["id"] for p in prizes}
    assert in_stock in ids
    assert out_of_stock not in ids  # zero stock excluded
    assert non_prize not in ids  # non-奖品 category excluded
    assert next(p for p in prizes if p["id"] == in_stock)["available"] == 5


def test_lottery_prize_must_be_in_stock_prize():
    admin, _ = _login("it_admin")
    _make_lark_users(3)
    non_prize = _make_sku(code="ZZ", available=5)
    body = {"name": f"非奖品{uuid.uuid4().hex[:6]}", "winner_count": 1, "prize_sku_id": non_prize}
    assert client.post("/api/lottery/draws", json=body, headers=admin).status_code == 400
    zero = _make_sku(code="GIFT", available=0)
    body = {"name": f"零库存{uuid.uuid4().hex[:6]}", "winner_count": 1, "prize_sku_id": zero}
    assert client.post("/api/lottery/draws", json=body, headers=admin).status_code == 400


def test_lottery_confirm_stock_out_deducts():
    admin, _ = _login("it_admin")
    _make_lark_users(3)
    prize = _make_sku(code="GIFT", available=10)
    draw = client.post(
        "/api/lottery/draws",
        json={"name": f"出库{uuid.uuid4().hex[:6]}", "winner_count": 3, "prize_sku_id": prize},
        headers=admin,
    ).json()
    assert draw["stock_out_at"] is None
    assert _avail(prize) == 10  # drawing alone does not touch stock

    r = client.post(f"/api/lottery/draws/{draw['id']}/confirm-stock-out", headers=admin)
    assert r.status_code == 200, r.text
    assert r.json()["stock_out_at"] is not None
    assert _avail(prize) == 7  # deducted winner_count (3)

    # second confirm → 400 (already delivered)
    again = client.post(f"/api/lottery/draws/{draw['id']}/confirm-stock-out", headers=admin)
    assert again.status_code == 400
    assert _avail(prize) == 7  # unchanged


def test_lottery_confirm_stock_out_guards():
    admin, _ = _login("it_admin")
    _make_lark_users(3)
    # no prize linked → 400
    d = client.post(
        "/api/lottery/draws",
        json={"name": f"无奖品{uuid.uuid4().hex[:6]}", "winner_count": 1},
        headers=admin,
    ).json()
    assert (
        client.post(f"/api/lottery/draws/{d['id']}/confirm-stock-out", headers=admin).status_code
        == 400
    )
    # insufficient stock (1 in stock, 3 winners) → 400, stock untouched
    prize = _make_sku(code="GIFT", available=1)
    d2 = client.post(
        "/api/lottery/draws",
        json={"name": f"不够{uuid.uuid4().hex[:6]}", "winner_count": 3, "prize_sku_id": prize},
        headers=admin,
    ).json()
    assert (
        client.post(f"/api/lottery/draws/{d2['id']}/confirm-stock-out", headers=admin).status_code
        == 400
    )
    assert _avail(prize) == 1
    # missing draw → 404
    assert (
        client.post("/api/lottery/draws/999999999/confirm-stock-out", headers=admin).status_code
        == 404
    )


def test_lottery_exclude_previous_winners():
    admin, _ = _login("it_admin")
    _make_lark_users(6)
    name = f"排除{uuid.uuid4().hex[:6]}"

    r1 = client.post(
        "/api/lottery/draws",
        json={"name": name, "winner_count": 2, "exclude_winners": True},
        headers=admin,
    ).json()
    won1 = {w["user_id"] for w in r1["winners"]}
    assert len(won1) == 2

    # round 2 under the same name + exclude → winners must not overlap round 1
    r2 = client.post(
        "/api/lottery/draws",
        json={"name": name, "winner_count": 2, "exclude_winners": True},
        headers=admin,
    ).json()
    won2 = {w["user_id"] for w in r2["winners"]}
    assert won1.isdisjoint(won2)

    # eligible-count with name+exclude reflects the shrunken pool (4 excluded)
    base = client.get("/api/lottery/eligible-count", headers=admin).json()["count"]
    after = client.get(
        "/api/lottery/eligible-count",
        params={"name": name, "exclude_winners": True},
        headers=admin,
    ).json()["count"]
    assert after == base - 4


def test_lottery_available_pool_on_off():
    from app.db import SessionLocal
    from app.modules.lottery.service import available_pool, eligible_user_ids

    admin, _ = _login("it_admin")
    _make_lark_users(4)
    name = f"svc{uuid.uuid4().hex[:6]}"
    r = client.post(
        "/api/lottery/draws", json={"name": name, "winner_count": 2}, headers=admin
    ).json()
    won = {w["user_id"] for w in r["winners"]}

    db = SessionLocal()
    try:
        full = set(eligible_user_ids(db))
        with_excl = set(available_pool(db, name=name, exclude_winners=True))
        without = set(available_pool(db, name=name, exclude_winners=False))
    finally:
        db.close()
    assert won <= full
    assert won.isdisjoint(with_excl)  # excluded when on
    assert won <= without  # still present when off


def test_lottery_notify_winners():
    admin, _ = _login("it_admin")
    _make_lark_users(3)
    draw = client.post(
        "/api/lottery/draws",
        json={"name": f"通知{uuid.uuid4().hex[:6]}", "winner_count": 2},
        headers=admin,
    ).json()
    assert draw["notified_at"] is None

    # notify → stamps notified_at, one DM attempt per winner (no-op-safe if Lark off)
    r = client.post(f"/api/lottery/draws/{draw['id']}/notify", headers=admin)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["notified_at"] is not None
    assert body["notified"] == 2

    # idempotent: second notify → 400
    assert (
        client.post(f"/api/lottery/draws/{draw['id']}/notify", headers=admin).status_code == 400
    )
    # missing draw → 404
    assert (
        client.post("/api/lottery/draws/999999999/notify", headers=admin).status_code == 404
    )


def test_lottery_selective_deliver_and_notify():
    admin, _ = _login("it_admin")
    _make_lark_users(3)
    prize = _make_sku(code="GIFT", available=10)
    draw = client.post(
        "/api/lottery/draws",
        json={"name": f"选择{uuid.uuid4().hex[:6]}", "winner_count": 3, "prize_sku_id": prize},
        headers=admin,
    ).json()
    wids = [w["id"] for w in draw["winners"]]
    assert len(wids) == 3

    # deliver only the first two → stock -2; draw-level stock_out_at still None
    r = client.post(
        f"/api/lottery/draws/{draw['id']}/confirm-stock-out",
        json={"winner_ids": wids[:2]},
        headers=admin,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["delivered"] == 2
    assert body["stock_out_at"] is None  # not everyone delivered yet
    assert _avail(prize) == 8
    dmap = {w["id"]: w["delivered_at"] for w in body["winners"]}
    assert dmap[wids[0]] and dmap[wids[1]] and dmap[wids[2]] is None

    # deliver the last → all delivered, stock_out_at set, stock -1 more
    r2 = client.post(
        f"/api/lottery/draws/{draw['id']}/confirm-stock-out",
        json={"winner_ids": [wids[2]]},
        headers=admin,
    ).json()
    assert _avail(prize) == 7
    assert r2["stock_out_at"] is not None

    # re-deliver an already-delivered winner → nothing to do → 400
    assert client.post(
        f"/api/lottery/draws/{draw['id']}/confirm-stock-out",
        json={"winner_ids": [wids[0]]},
        headers=admin,
    ).status_code == 400

    # notify only the first winner → count 1, draw-level notified_at None
    n = client.post(
        f"/api/lottery/draws/{draw['id']}/notify",
        json={"winner_ids": [wids[0]]},
        headers=admin,
    ).json()
    assert n["notified"] == 1
    assert n["notified_at"] is None
    nmap = {w["id"]: w["notified_at"] for w in n["winners"]}
    assert nmap[wids[0]] and nmap[wids[1]] is None
    # notify the rest (omit winner_ids → all remaining) → all notified, draw stamped
    n2 = client.post(f"/api/lottery/draws/{draw['id']}/notify", headers=admin).json()
    assert n2["notified"] == 2
    assert n2["notified_at"] is not None


def test_ensure_prize_category_recreates_when_missing():
    """A deleted 奖品 category is recreated by ensure_prize_category (startup)."""
    from app.db import SessionLocal
    from app.modules.inventory.models import ItemCategory, Sku
    from app.modules.lottery.service import (
        PRIZE_CATEGORY_CODE,
        ensure_prize_category,
        prize_category,
    )
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import select as sa_select

    db = SessionLocal()
    try:
        cat = ensure_prize_category(db)
        # detach SKUs then hard-delete the category directly (bypass the API guard)
        for s in db.scalars(sa_select(Sku).where(Sku.category_id == cat.id)):
            s.category_id = None
        db.commit()
        db.execute(sa_delete(ItemCategory).where(ItemCategory.id == cat.id))
        db.commit()
        assert prize_category(db) is None
        # startup ensure brings it back
        again = ensure_prize_category(db)
        assert again.code == PRIZE_CATEGORY_CODE
        assert prize_category(db) is not None
    finally:
        db.close()


def test_lottery_concurrent_stock_out_deducts_once():
    """回归:两次发放同时到达时,以前会扣两份奖品。"""
    from concurrent.futures import ThreadPoolExecutor

    admin, _ = _login("it_admin")
    _make_lark_users(3)
    for _ in range(3):
        prize = _make_sku(code="GIFT", available=10)
        did = client.post(
            "/api/lottery/draws",
            json={"name": f"并发{uuid.uuid4().hex[:6]}", "winner_count": 2, "prize_sku_id": prize},
            headers=admin,
        ).json()["id"]
        with ThreadPoolExecutor(4) as ex:
            codes = list(ex.map(
                lambda _, d=did: client.post(
                    f"/api/lottery/draws/{d}/confirm-stock-out", headers=admin
                ).status_code,
                range(4),
            ))
        assert sorted(codes) == [200, 400, 400, 400]
        assert _avail(prize) == 8
