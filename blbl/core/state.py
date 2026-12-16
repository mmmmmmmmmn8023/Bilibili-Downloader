# -*- coding: utf-8 -*-
"""state.py - 跨模块共享的可变运行时状态。

为什么需要这个模块：

server.py 里有 14 个名字被 `global` 声明后在函数内重新赋值。Python 的
`global` 只作用于**当前模块**的 `__dict__` —— 一旦把函数搬到另一个文件，
`global X` 就会指向新模块里不存在的 X，**运行时静默失效**（不报错，但
状态不同步，排查极其困难）。

把它们收进一个对象后，跨模块共享变成 `STATE.xxx = ...` 的属性赋值，
不受 `global` 语义限制，拆分文件时函数搬到哪都安全。

设计约定：
  * 这里只放**会被重新绑定**的可变状态；只读常量留在原处不动。
  * 所有属性在 __init__ 里给出初值，避免拆分后某条路径读到时是
    AttributeError。
  * 加锁对象（Lock 本身不重新赋值）不搬，仍留在 server.py。
"""

from __future__ import annotations

import threading


class ServerState:
    """进程级可变状态。

    注意：属性名刻意保持与旧模块级变量一致，让迁移期的 diff 一眼能对上。
    """

    __slots__ = (
        # ---- 启动时确定、之后只读（但由 main() 赋值）----
        "PORT",
        "AUTH_ENABLED",
        "EFFECTIVE_HOST",
        "EFFECTIVE_HOST_FROM_ENV",
        # ---- 外部服务实例 ----
        "SYNC",
        "LIVEREC",
        # ---- 下载调度（惰性创建，会重新赋值）----
        "download_executor",
        "executor_workers",
        "concurrency_sem",
        "concurrency_sem_value",
        "heavy_io_sem",
        # ---- 自动化下载 ----
        "auto_busy",
        "auto_schedule_timer",
        "live_schedule_timer",
        "auto_log_seq",
        "last_auto_check_ts",
    )

    def __init__(self):
        # 端口：main() 里按 env > config > 默认 解析后覆盖
        self.PORT = 8000
        # 是否要求账号密码登录
        self.AUTH_ENABLED = False
        # 实际生效的监听地址与来源（供 /api/config 如实回显）
        self.EFFECTIVE_HOST = ""
        self.EFFECTIVE_HOST_FROM_ENV = False
        # 云端同步 / 直播录制：main() 里创建；未启动时为 None
        self.SYNC = None
        self.LIVEREC = None
        # 下载线程池与并发信号量：惰性创建
        self.download_executor = None
        self.executor_workers = 0
        self.concurrency_sem = None
        self.concurrency_sem_value = 0
        # 重负载总闸门：惰性创建
        self.heavy_io_sem = None
        # 自动化下载
        self.auto_busy = False
        self.auto_schedule_timer = None
        self.live_schedule_timer = None
        self.auto_log_seq = 0
        self.last_auto_check_ts = 0.0


# 进程级单例
STATE = ServerState()


def reset_for_tests():
    """测试用：把状态重置为初始值。生产代码不调用。"""
    global STATE
    STATE = ServerState()
