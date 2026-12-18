"""线程安全内存 TTL 缓存（高并发读接口降负载）。

与 singleflight 互补：singleflight 只串行化「同一时刻」的并发相同请求，
结果用后即弃；本模块做「跨时刻」缓存——前端轮询 / 多客户端错峰访问时，
未过期的结果直接命中内存，不再反复 read_parquet + polars collect。

用法：
    from app.services.ttl_cache import ttl_cache

    @ttl_cache(seconds=600)  # 维表日级更新，缓存 10 分钟
    def _load_industry_map(engine) -> pl.DataFrame:
        ...

    # 结果依赖参数时，传 key_fn 生成可哈希 key：
    @ttl_cache(seconds=30, key_fn=lambda code: code)
    def last_quote(code: str) -> float:
        ...

线程安全：内部 threading.Lock + OrderedDict LRU，get/put/clear 均加锁。
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


class TTLCache(Generic[K, V]):
    """带 TTL + 容量上限的线程安全 LRU 缓存。"""

    def __init__(self, ttl: float, maxsize: int = 128):
        self.ttl = ttl
        self.maxsize = maxsize
        self._lock = threading.Lock()
        self._data: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def get(self, key: K) -> V | None:
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            ts, val = item
            if time.monotonic() - ts > self.ttl:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return val

    def put(self, key: K, value: V) -> None:
        with self._lock:
            self._data[key] = (time.monotonic(), value)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)


def ttl_cache(
    seconds: float,
    maxsize: int = 128,
    key_fn: Callable[..., K] | None = None,
) -> Callable:
    """按函数结果做内存 TTL 缓存的装饰器。

    - 默认以「函数名」为 key（适合全局单例依赖、结果全局一致的读函数，
      如维表加载 _load_industry_map，其 engine 参数为共享单例）。
    - 结果依赖参数时传 key_fn(*args, **kwargs) 生成可哈希 key。
    - 缓存实例挂在 wrapper.cache_clear 上，数据更新后可主动失效。
    """
    cache: TTLCache[K, V] = TTLCache(seconds, maxsize)

    def deco(fn: Callable) -> Callable:
        def wrapper(*args: Any, **kwargs: Any) -> V:
            key: K = key_fn(*args, **kwargs) if key_fn else fn.__name__  # type: ignore[assignment]
            hit = cache.get(key)
            if hit is not None:
                return hit
            val = fn(*args, **kwargs)
            cache.put(key, val)
            return val

        wrapper.cache_clear = cache.clear  # type: ignore[attr-defined]
        wrapper.cache_info = lambda: {"size": len(cache), "ttl": cache.ttl}  # type: ignore[attr-defined]
        return wrapper

    return deco
