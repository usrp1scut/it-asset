import io

import pytest
from app.core import storage
from app.db import SessionLocal
from app.modules.perms.service import seed_defaults


@pytest.fixture(scope="session", autouse=True)
def _role_permissions():
    """角色权限平时由应用启动时写入,测试不走启动流程;在刚迁移完的空库上不补这一步,
    所有要权限的接口都会返回 403。已有的配置不会被覆盖。"""
    with SessionLocal() as db:
        seed_defaults(db)


class _Object(io.BytesIO):
    def release_conn(self) -> None:
        pass


class FakeMinio:
    """内存里的对象存储,只实现 app.core.storage 用到的那几个方法。"""

    def __init__(self) -> None:
        self.buckets: dict[str, dict[str, bytes]] = {}

    def bucket_exists(self, bucket: str) -> bool:
        return bucket in self.buckets

    def make_bucket(self, bucket: str) -> None:
        self.buckets[bucket] = {}

    def put_object(self, bucket: str, key: str, data, length: int, content_type: str) -> None:
        self.buckets[bucket][key] = data.read(length)

    def get_object(self, bucket: str, key: str) -> _Object:
        return _Object(self.buckets[bucket][key])

    def remove_object(self, bucket: str, key: str) -> None:
        self.buckets[bucket].pop(key, None)


@pytest.fixture(autouse=True)
def object_store(monkeypatch) -> FakeMinio:
    """测试不连真实的 MinIO:官方镜像已经拉不到,CI 起不了这个服务。
    只换掉客户端,app.core.storage 自己的逻辑照常执行。"""
    fake = FakeMinio()
    monkeypatch.setattr(storage, "_client", lambda: fake)
    return fake
