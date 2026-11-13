"""事件循环调度延迟（loop lag）采样：让「共享循环是否被卡」第一次可度量。

背景（《架构评估-应用架构与持久化选型-2026-11-10》§7.1 / 决策备忘录
2026-11-13 §6.2.1）：作业体早已是子进程 + ``async for``，长作业本身不占循环，
但仍有 Argon2id KDF / 全量序列化等**同步点位**会把整条循环压住 50–150 ms。
此前全仓既无 lag 指标，也无 ``slow_callback_duration``，无法证伪「多作业拖慢循环」。

三档观测，缺一不可：

1. **生产度量（本模块）**：100 ms 采样（10 Hz）、60 s 环形缓冲，导出
   ``p50 / p99 / max`` 三个 gauge 挂到**已有** ``/api/metrics``（复用其
   Bearer/session 双鉴权，不新增端点、不新增鉴权面、不引第三方客户端库）。
   不用 1 s 间隔：asyncio 定时器在阻塞结束才回调，1 Hz 对亚秒阻塞约 50% 漏检；
   SSE 心跳分辨率 300 ms 且无客户端连接即零数据，只能做粗告警，不能当度量。
2. **定位（仅 dev/CI）**：``RESTIC_LOOP_DEBUG=1`` 时由 ``main.lifespan`` 开
   ``loop.set_debug`` + ``slow_callback_duration=0.05``，asyncio 直接打印
   「Executing <Task…> took 0.134 s」，点名到函数。生产常开有可测开销。
3. **回归门（CI）**：``tests/test_event_loop_offload.py`` 用同一个采样器包住一次
   E74 / E02，断言 ``observed_max < 20 ms``；后人把 ``to_thread`` 去掉立即红灯。

纪律：C8（时间语义此处用 ``loop.time()`` 单调时钟，不是墙上时钟——测的是调度
延迟，不需要 UTC）；无样本时 p50/p99/max 一律 -1，与 metrics 既有「无历史为 -1」
口径一致。
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import threading
from collections import deque
from dataclasses import dataclass

__all__ = [
    "SAMPLE_INTERVAL_SECONDS",
    "WINDOW_SAMPLES",
    "LagSnapshot",
    "LoopLagSampler",
    "get_sampler",
]

# 100 ms 采样：能可靠捕获 ≥100 ms 的阻塞；每秒 10 次空唤醒远低于 SSE 每 0.3 s
# 的轮询开销。不要改成 1.0——1 Hz 对亚秒阻塞约 50% 漏检。
SAMPLE_INTERVAL_SECONDS = 0.1
# 60 s 窗口 @10 Hz
WINDOW_SAMPLES = 600


@dataclass(frozen=True)
class LagSnapshot:
    """一次渲染/断言用的延迟快照（秒）。无样本时三个分位均为 -1。"""

    p50: float
    p99: float
    maximum: float
    samples: int

    @property
    def available(self) -> bool:
        return self.samples > 0


class LoopLagSampler:
    """单进程单例采样器（``start`` / ``stop`` 幂等，供 lifespan 与 CI 共用）。

    ``record`` 与 ``snapshot`` 用锁保护：采样循环在事件循环线程，但 CI 反向断言
    可能从其它线程注入样本；缓冲是 ``deque(maxlen=…)``，不会无限增长。
    """

    def __init__(
        self,
        interval: float = SAMPLE_INTERVAL_SECONDS,
        window: int = WINDOW_SAMPLES,
    ) -> None:
        self._interval = float(interval)
        self._samples: deque[float] = deque(maxlen=int(window))
        self._lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None

    def record(self, lag_seconds: float) -> None:
        """记一个采样点（负延迟按 0 处理：定时器提前唤醒不构成卡顿）。"""
        with self._lock:
            self._samples.append(max(0.0, float(lag_seconds)))

    def reset(self) -> None:
        """清空窗口（lifespan 启动 / 每个 CI 用例开始时调用）。"""
        with self._lock:
            self._samples.clear()

    def snapshot(self) -> LagSnapshot:
        """最近 60 s 窗口的 p50 / p99 / max（秒）。"""
        with self._lock:
            values = sorted(self._samples)
        if not values:
            return LagSnapshot(p50=-1.0, p99=-1.0, maximum=-1.0, samples=0)

        def percentile(quantile: float) -> float:
            index = max(0, min(len(values) - 1, math.ceil(quantile * len(values)) - 1))
            return values[index]

        return LagSnapshot(
            p50=percentile(0.5),
            p99=percentile(0.99),
            maximum=values[-1],
            samples=len(values),
        )

    async def run(self) -> None:
        """采样循环：``now - expected`` 即本次调度被阻塞超出的部分。

        定时器只在循环重新空出来时才回调，故阻塞期间不会「补采」多个点——这正是
        100 ms 而非 1 s 的理由：间隔越短，阻塞结束后第一个回调越接近真实峰值。
        """
        loop = asyncio.get_running_loop()
        expected = loop.time() + self._interval
        while True:
            await asyncio.sleep(self._interval)
            now = loop.time()
            self.record(now - expected)
            # 每次重新对齐，避免把「一次长阻塞」累加进后续所有采样点。
            expected = now + self._interval

    def start(self) -> asyncio.Task[None]:
        """启动采样 task（重复调用复用同一 task；须在运行中的事件循环里调用）。"""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="event-loop-lag-sampler")
        return self._task

    async def stop(self) -> None:
        """取消采样 task 并等它退出（lifespan 关停 / 测试收尾都走这里）。"""
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# 进程内单例：render_prometheus 是同步函数（拿不到 request），只能走这里取值。
_default_sampler = LoopLagSampler()


def get_sampler() -> LoopLagSampler:
    """返回进程内采样器单例（lifespan 启动、metrics 渲染、CI 断言共用）。"""
    return _default_sampler
