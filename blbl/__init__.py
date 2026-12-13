"""BLBLD 业务模块包。

按类型归拢原先散落在项目根目录的 Python 模块：

    bilibili.py   B站 API 调用、下载与 FFmpeg 合并
    db.py         SQLite 存储层（历史 / 配置 / 任务队列 / 同步状态）
    cloudsync.py  下载目录 → 百度网盘 的定时同步调度
    blblbdy.py    百度网盘客户端（分片上传 / 文件管理，替代 bypy）
    liverecord.py 直播录制（开播检测、ffmpeg 录制、分段落盘）

入口仍是项目根目录的 server.py —— 不要把这些模块直接当脚本运行，
它们依赖包内相对导入（from . import ...）。
"""

__all__ = ["bilibili", "db", "cloudsync", "blblbdy", "liverecord"]
