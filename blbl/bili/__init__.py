"""bili 包 - B站 API 与下载逻辑（阶段 B 拆分产物）。

- api.py        BilibiliAPI 多继承组装类
- client/user/dynamic/video/login/favorite/stream/downloader.py
                按功能拆出的 BilibiliAPI mixin
- naming/errors/labels/ffmpeg/constants/files/runtime/tasks.py
                纯函数、常量、ffmpeg 定位、任务状态、运行期可调参数
- dynbuf.py     动态分页缓冲（按 UID 缓存动态，避免翻页重复请求/风控）
"""
