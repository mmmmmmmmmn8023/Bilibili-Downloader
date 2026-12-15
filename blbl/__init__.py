"""BLBLD 业务模块包。

按功能归拢原先后从 server.py / bilibili.py 拆出的模块：

    bilibili.py   B站 API 兼容门面（BilibiliAPI / 下载逻辑 / 任务状态等）
    db.py         SQLite 存储层（历史 / 配置 / 任务队列 / 同步状态）
    cloudsync.py  下载目录 → 百度网盘 的定时同步调度
    blblbdy.py    百度网盘客户端（分片上传 / 文件管理，替代 bypy）
    liverecord.py 直播录制（开播检测、ffmpeg 录制、分段落盘）

子包（按功能归类）：

    web/          HTTP 接口层：BaseHandler / 路由表 / 各业务 mixin
    bili/         B站 API 细节：BilibiliAPI 各功能 mixin、纯函数、
                  动态缓冲、任务状态、ffmpeg 定位
    core/         跨模块共享的基础状态（state.py 的 STATE 单例）
    auto/         下载自动化后台调度线程（autodl.py）

入口仍是项目根目录的 server.py —— 不要把这些模块直接当脚本运行，
它们依赖包内相对导入（from . import ...）。
"""

__all__ = ["bilibili", "db", "cloudsync", "blblbdy", "liverecord"]
