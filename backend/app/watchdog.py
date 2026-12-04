"""后端自愈看门狗。

2026-09-07 事故形态: polars 并发死锁把线程悬死在 collect 内部 (0 CPU 永久
挂起), 其中持锁者让 _write_lock 永久被占, 所有请求线程排队冻结, 只能人工
重启。并发闸 (app.polars_guard) 与写锁瘦身 (repository 乐观并发) 分别削减
触发概率与扩散半径; 看门狗是最后一层兜底 —— 探测走与事故相同的共享资源
路径 (collect 闸 + 全局写锁), 连续 N 次超时即判定进程已僵死, 主动退出交由
supervisor / Docker restart / dev 脚本拉起, 把恢复时间从"人工发现"缩短到
约一分钟。

误伤防护: 探测本身是毫秒级微型 collect + 1s 写锁试探, 阈值要求连续失败
(默认 2 次 × 15s 超时), 高负载下"慢而未死"不会触发。

2026-12-04 修复: 探测从 asyncio task 改为独立线程。原实现 _loop 是 event loop
里的 asyncio task, 探测超时依赖 asyncio.wait_for 的 loop.call_later; 当 event
loop 本身被阻塞/死锁时(某 async 代码同步调用 collect, 或事件循环被长期占用),
call_later 不再触发, 看门狗随之失效 —— 进程僵死却无人拉起(12-04 事故: 日志
停在 09:31:22, backend 0 CPU 挂起 4 小时, watchdog 未自杀)。改为独立线程后,
探测与超时完全脱离 event loop, 即使 event loop 卡死, 看门狗仍能按
probe_timeout_s 判定死锁并主动退出。
"""
from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable

import polars as pl

from app.config import settings
from app.polars_guard import guarded_collect

logger = logging.getLogger(__name__)


def default_probe(write_lock: threading.Lock | None = None) -> None:
    """探测关键共享资源: polars collect 闸 + 仓库全局写锁。

    任一被悬死线程占住即超时 — 正是 2026-09-07 冻结事故中被毒化的两条路径。
    """
    guarded_collect(pl.LazyFrame({"probe": [1]}).sum())
    if write_lock is not None:
        acquired = write_lock.acquire(timeout=1.0)
        if not acquired:
            raise TimeoutError("repository write lock unavailable")
        write_lock.release()


class HealthWatchdog:
    """周期探测; 连续 failure_threshold 次失败后调用 exit_cb(退出码)。

    探测在独立 daemon 线程执行, 主循环用 join(timeout) 判超时 —— 不依赖
    event loop, event loop 卡死时看门狗仍能工作。
    """

    def __init__(
        self,
        probe: Callable[[], None],
        *,
        exit_cb: Callable[[int], None],
        interval_s: float | None = None,
        probe_timeout_s: float | None = None,
        failure_threshold: int | None = None,
    ) -> None:
        self._probe = probe
        self._exit_cb = exit_cb
        self._interval_s = settings.watchdog_interval_s if interval_s is None else interval_s
        self._probe_timeout_s = (
            settings.watchdog_probe_timeout_s if probe_timeout_s is None else probe_timeout_s
        )
        self._failure_threshold = (
            settings.watchdog_failure_threshold if failure_threshold is None else failure_threshold
        )
        self._consecutive_failures = 0
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def _probe_once(self) -> bool:
        """在独立 daemon 线程执行探测, join(timeout) 判断是否超时悬死。

        返回 True = 探测在 probe_timeout_s 内完成; False = 探测悬死(死锁)。
        """
        t = threading.Thread(target=self._probe, daemon=True, name="watchdog-probe")
        t.start()
        t.join(timeout=self._probe_timeout_s)
        return not t.is_alive()

    def _thread_loop(self) -> None:
        while not self._stop.is_set():
            try:
                ok = self._probe_once()
            except BaseException as exc:  # noqa: BLE001
                ok = False
                logger.error("watchdog probe raised: %r", exc)
            if ok:
                self._consecutive_failures = 0
            else:
                self._consecutive_failures += 1
                logger.error(
                    "watchdog probe failed (%d/%d): probe timed out",
                    self._consecutive_failures,
                    self._failure_threshold,
                )
                if self._consecutive_failures >= self._failure_threshold:
                    logger.critical(
                        "watchdog: backend wedged (probe failed %d consecutive times); "
                        "exiting for supervisor restart",
                        self._consecutive_failures,
                    )
                    self._exit_cb(70)
                    return
            self._stop.wait(self._interval_s)

    def start(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(
                target=self._thread_loop, daemon=True, name="health-watchdog"
            )
            self._thread.start()

    async def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None


def start_watchdog(app_state, repo) -> HealthWatchdog | None:
    """lifespan 启动钩子; 返回实例挂到 app.state.watchdog 便于关闭。"""
    if not settings.watchdog_enabled:
        return None
    write_lock = getattr(repo, "_write_lock", None)
    watchdog = HealthWatchdog(
        lambda: default_probe(write_lock),
        exit_cb=lambda code: os._exit(code),
    )
    watchdog.start()
    return watchdog
