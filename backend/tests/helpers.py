"""测试共用的小工具。"""

import uuid


def scrap_asset(client, h: dict, code: str, reason: str = "测试报废") -> None:
    """把资产走完整的报废流程:申请 → 另一位管理员复核 → 处置。"""
    token = client.post(
        "/api/auth/dev-login",
        json={"email": f"reviewer-{uuid.uuid4().hex[:8]}@c.com", "role": "it_admin"},
    ).json()["token"]
    reviewer = {"Authorization": f"Bearer {token}"}
    r = client.post(f"/api/assets/{code}/scrap-request", json={"reason": reason}, headers=h)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    r = client.post(f"/api/scrap-requests/{rid}/approve", json={}, headers=reviewer)
    assert r.status_code == 200, r.text
    r = client.post(
        f"/api/scrap-requests/{rid}/dispose",
        json={"disposition_method": "recycle"}, headers=h,
    )
    assert r.status_code == 200, r.text
