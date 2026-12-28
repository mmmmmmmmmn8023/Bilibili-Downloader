"""
liverecord.py - B站 直播录制
================================
按 UP 主（mid）录制直播流，原流直录不转码（CPU 占用极低，断流不丢已录数据）。

设计要点：
  1. **原流直录 .flv**：ffmpeg 直接 `-c copy` 拉 http-flv 流落盘，
     不重编码。好处是 CPU 几乎为 0、断流时已写入的数据完好可播。
     代价是文件为 flv 容器，需转码时下播后另行处理（本模块不自动转）。
  2. **定时分段**：用 ffmpeg 的 `-f segment`，每 N 秒切一个文件。
     长时间直播不会产生单个巨大文件，进程异常退出时最多丢最后一段。
  3. **断流重连**：直播会因网络或主播短暂断流而中断。ffmpeg 自带
     `-reconnect` 系列参数，但仍需在进程退出后判断「是真下播还是临时断流」，
     本模块用「探测直播状态 + 退避重试」区分：
        - 已下播       → 结束会话
        - 仍在直播     → 30s 后续录（同一会话，文件名带续录序号）
  4. **一 UP 一会话**：同一 mid 同时只允许一个录制进程，重复请求直接返回现有会话。

对外接口（供 server.py 调用）：
    RECORDER = LiveRecorder(base_dir, get_config_fn, db_module)
    RECORDER.start(mid, uname)     -> dict   开始录制（已在录则返回现有状态）
    RECORDER.stop(mid)             -> dict   停止录制
    RECORDER.status()              -> dict   全部会话状态快照
    RECORDER.snapshot(mid)         -> dict   单个会话
    RECORDER.poll_live_states()    -> None   由自动检查周期调用：开播自动录、下播自动停
"""

import os
import time
import threading

from .bili.author_dir import resolve_author_name
from .bili.ffmpeg import low_priority_cmd
import subprocess

from . import bilibili
from .core.util import _as_bool


# 默认配置（存在 app_config 的 live_* 键里）
DEFAULT_CONFIG = {
    "live_record_enabled": False,      # 自动录制总开关（开启后监控 UP 开播即录）
    "live_qn": 10000,                  # 画质：10000=原画，400=蓝光，250=超清，150=高清
    "live_segment_minutes": 30,        # 分段时长（分钟），0 = 不分段
    "live_reconnect_delay": 30,        # 断流后重试间隔（秒）
    "live_max_retry": 10,              # 连续重试上限，超过即结束会话
}

# 画质档位（B站 直播 qn）
LIVE_QN_TABLE = (
    (30000, "杜比"),
    (20000, "4K"),
    (10000, "原画"),
    (400, "蓝光"),
    (250, "超清"),
    (150, "高清"),
    (80, "流畅"),
)
LIVE_QN_LABEL = dict(LIVE_QN_TABLE)

_MAX_RETENTION_DAYS = 365

# 内存里保留的已结束录制会话上限（录制中的会话永不清理）。
# 之前 _sessions 只增不减：每场直播结束都留一张会话卡片，弹窗越积越长，
# 长时间运行还会让 /api/live/status 的响应持续变大。
_MAX_FINISHED_SESSIONS = 20

# 独立直播检测周期（秒）：只轮询「监控列表里标了录播」的 UP，与自动下载的
# 「定时检查」解耦 —— 以前直播检测挂在定时检查里，关掉定时检查后即使总开关
# 和逐 UP 录播标记都开着也不会自动录，和界面上「开启录播总开关+标记录播」
# 的直觉不符。90 秒一次：每个标记录播的 UP 一次轻量 room 接口。
_LIVE_POLL_INTERVAL = 90


def normalize_config(cfg):
    """把直播录制配置收敛到合法范围。读和写都要过一遍。

    只在写入时钳制的话，库里已有的老值会原样生效（与 cloudsync 踩过的坑相同）。
    """
    out = dict(DEFAULT_CONFIG)
    out.update({k: v for k, v in (cfg or {}).items() if k in DEFAULT_CONFIG and v is not None})
    out["live_record_enabled"] = _as_bool(out.get("live_record_enabled"))
    try:
        qn = int(out.get("live_qn") or 10000)
    except (TypeError, ValueError):
        qn = 10000
    # 只接受表里的档位，其余回落到原画
    out["live_qn"] = qn if qn in LIVE_QN_LABEL else 10000
    for key, lo, hi, dflt in (
        ("live_segment_minutes", 0, 360, 30),
        ("live_reconnect_delay", 5, 600, 30),
        ("live_max_retry", 0, 100, 10),
    ):
        try:
            v = int(out.get(key) if out.get(key) is not None else dflt)
        except (TypeError, ValueError):
            v = dflt
        out[key] = max(lo, min(hi, v))
    return out


class LiveRecorder:
    """直播录制会话管理器。所有公开方法都线程安全。"""

    def __init__(self, base_dir, get_config_fn, db_module=None):
        self.base_dir = base_dir
        self._get_cfg = get_config_fn      # 返回完整配置 dict（含 live_* 键）
        self._db = db_module
        self._lock = threading.RLock()
        # mid -> session dict
        # session = {mid, uname, roomid, title, path, started_at, status,
        #            segments:[], proc, thread, stop_flag, retry, error}
        self._sessions = {}
        self._live_state = {}              # mid -> 上次探测到的直播状态
        self._logs = []                    # 最近日志（供前端轮询）
        self._log_seq = 0
        self._poll_lock = threading.Lock() # poll_live_states 防并发（定时检查 + 独立定时器）
        self._start_locks = {}             # mid -> Lock：同一 UP 的 start 串行化
        self._sched_lock = threading.Lock()
        self._sched_timer = None
        self._sched_stopped = False

    # ------------------------- 配置 / 日志 -------------------------
    def config(self):
        try:
            return normalize_config(self._get_cfg() or {})
        except Exception:
            return dict(DEFAULT_CONFIG)

    def _log(self, level, text):
        with self._lock:
            self._log_seq += 1
            self._logs.append({"id": self._log_seq, "ts": int(time.time()),
                               "level": level, "text": str(text)[:400]})
            if len(self._logs) > 300:
                del self._logs[:-300]

    def log_after(self, after=0):
        with self._lock:
            last = self._logs[-1]["id"] if self._logs else 0
            rows = list(self._logs) if after > last else [x for x in self._logs if x["id"] > after]
        return {"ok": True, "logs": rows, "last_id": last}

    # ------------------------- 目录 -------------------------
    def _download_root(self, cfg=None):
        """下载根目录（录播归档结构挂在它下面）。兜底逻辑与 server.get_download_base() 一致：
           ① 配置 download_dir ② BILI_DL_DOWNLOAD_DIR 环境变量 ③ <程序目录>/downloads
        """
        cfg = cfg or self.config()
        try:
            base = str(self._get_cfg().get("download_dir") or "").strip()
        except Exception:
            base = ""
        if not base:
            env = (os.environ.get("BILI_DL_DOWNLOAD_DIR") or "").strip()
            base = env if (env and os.path.isabs(env)) else \
                (os.path.join(self.base_dir, env) if env else "")
        if not base:
            base = os.path.join(self.base_dir, "downloads")
        return os.path.normpath(base)

    @staticmethod
    def _safe(name):
        return bilibili.sanitize_filename(str(name or "unknown")) or "unknown"

    # ------------------------- 流地址 -------------------------
    def _resolve_stream(self, mid, qn):
        """取直播流地址。返回 (url, roomid, title) 或抛异常。

        用 getRoomPlayInfo（新版取流接口）：它同时返回 flv 与 hls 两种格式。
        优先 http_stream + flv —— 单片连续流，ffmpeg 直录最稳；
        hls(m3u8) 是切片，录下来会有大量小文件且时间戳易跳。
        """
        api = bilibili.BilibiliAPI()
        # 1) 先确认开播并拿 roomid
        info = api._api_get(
            "https://api.live.bilibili.com/room/v1/Room/getRoomInfoOld",
            params={"mid": str(mid)},
            extra_headers={"Referer": "https://live.bilibili.com/"},
        )
        if not isinstance(info, dict) or info.get("code") != 0:
            raise RuntimeError("查询直播间信息失败")
        d = info.get("data") or {}
        roomid = d.get("roomid") or 0
        if not roomid:
            raise RuntimeError("该 UP 主没有直播间")
        if d.get("liveStatus") != 1:
            raise RuntimeError("当前未开播")
        title = str(d.get("title") or "").strip()

        # 2) 取流地址
        p = api._api_get(
            "https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo",
            params={
                "room_id": roomid,
                "protocol": "0,1",       # 0=http_stream, 1=http_hls
                "format": "0,1,2",       # 0=flv, 1=ts, 2=fmp4
                "codec": "0,1",
                "qn": int(qn or 10000),
                "platform": "web",
                "ptype": 8,
            },
            extra_headers={"Referer": f"https://live.bilibili.com/{roomid}"},
        )
        if not isinstance(p, dict) or p.get("code") != 0:
            raise RuntimeError("获取直播流地址失败（可能需要 Cookie 或该直播有观看限制）")

        playurl = ((p.get("data") or {}).get("playurl_info") or {}).get("playurl") or {}
        streams = playurl.get("stream") or []
        best = None
        for s in streams:
            if s.get("protocol_name") != "http_stream":
                continue
            for f in (s.get("format") or []):
                if f.get("format_name") != "flv":
                    continue
                for c in (f.get("codec") or []):
                    base = c.get("base_url") or ""
                    if not base:
                        continue
                    for u in (c.get("url_info") or []):
                        host = u.get("host") or ""
                        extra = u.get("extra") or ""
                        if host:
                            best = host + base + extra
                            break
                    if best:
                        break
                if best:
                    break
            if best:
                break
        if not best:
            # 兜底：任意一个带 base_url 的流
            for s in streams:
                for f in (s.get("format") or []):
                    for c in (f.get("codec") or []):
                        base = c.get("base_url") or ""
                        if base:
                            host = ((c.get("url_info") or [{}])[0].get("host") or "")
                            extra = ((c.get("url_info") or [{}])[0].get("extra") or "")
                            if host:
                                best = host + base + extra
                                break
                    if best:
                        break
                if best:
                    break
        if not best:
            raise RuntimeError("没有拿到可用的直播流地址")
        return best, roomid, title

    # ------------------------- 录制 -------------------------
    def _start_lock_for(self, mid):
        """同一 mid 的启动串行化锁（避免并发 start 各起一个 ffmpeg 会话）。"""
        with self._lock:
            lk = self._start_locks.get(mid)
            if lk is None:
                lk = threading.Lock()
                self._start_locks[mid] = lk
            return lk

    def start(self, mid, uname=""):
        """开始录制。已在录则直接返回现有会话（不会起第二个 ffmpeg）。"""
        mid = str(mid or "").strip()
        if not mid.isdigit():
            return {"ok": False, "error": "缺少有效的 UP 主 UID"}
        cfg = self.config()
        # 严格模式：总开关关闭时任何入口都不允许开录
        # （包括手动录制、监控列表逐 UP「录播」的立即开录）。
        # 开关只在「直播录制 → 录制设置」里开启并保存。
        if not cfg.get("live_record_enabled"):
            return {
                "ok": False,
                "need_enable": True,
                "error": "录播总开关已关闭，请先在「直播录制」里勾选「开启录播总开关」并保存设置",
            }
        # 同一 mid 并发 start 串行：_resolve_stream 是网络请求，若在锁外并发，
        # 两个请求会各自通过「未在录制」检查后都创建会话/ffmpeg。
        with self._start_lock_for(mid):
            with self._lock:
                cur = self._sessions.get(mid)
                if cur and cur.get("status") in ("recording", "reconnecting") and not cur.get("stop_flag"):
                    return {"ok": True, "already": True, "session": self._public(cur)}
                _wait_old = bool(cur and cur.get("status") in ("recording", "reconnecting") and cur.get("stop_flag"))
            if _wait_old:
                # 旧会话正在被停止（例如刚关掉总开关又马上打开）：等它收尾再开新会话，
                # 否则 start 会误判「已在录制中」返回旧会话，而旧会话几秒后变成 cancelled。
                _deadline = time.time() + 5
                while time.time() < _deadline:
                    with self._lock:
                        _cur2 = self._sessions.get(mid)
                        if not (_cur2 and _cur2.get("status") in ("recording", "reconnecting")):
                            break
                    time.sleep(0.2)

            ffmpeg = bilibili.find_ffmpeg()
            if not ffmpeg:
                return {"ok": False, "error": "未找到 ffmpeg，无法录制直播"}

            try:
                url, roomid, title = self._resolve_stream(mid, cfg.get("live_qn"))
            except Exception as e:
                self._log("error", f"[{uname or mid}] 开录失败：{e}")
                return {"ok": False, "error": str(e)}

            # 昵称兜底：手动录制时前端可能只传 mid（该 UP 不在监控列表里），
            # 于是会话卡与录制目录都会显示一串 UID。这里主动查一次用户信息补全。
            # 查不到的极少数情况才退回 UID，避免整段流程因查询失败而中断。
            if not str(uname or "").strip():
                uname = self._resolve_uname(mid) or mid
            # 按 UID 锁定首次昵称，避免 UP 改名后录播目录变化
            locked_uname = resolve_author_name(mid, uname) or uname or mid

            # 录播归档结构：<下载根>/<账号B站昵称>/录播/<UP主>-<mid>/...
            # 账号昵称取不到时退回 "default"（与下载路径的单用户兜底一致）。
            owner = self._owner_nickname(cfg) or "default"
            out_dir = os.path.join(self._download_root(cfg), self._safe(owner),
                                   "录播", self._safe(locked_uname) + "-" + self._safe(str(mid)))
            try:
                os.makedirs(out_dir, exist_ok=True)
            except OSError as e:
                return {"ok": False, "error": f"创建录制目录失败：{e}"}

            with self._lock:
                sess = {
                    "mid": mid,
                    "uname": uname or mid,
                    "roomid": roomid,
                    "title": title,
                    "dir": out_dir,
                    "started_at": time.time(),
                    "status": "recording",
                    "segments": [],
                    "proc": None,
                    "thread": None,
                    "stop_flag": False,
                    "retry": 0,
                    "error": "",
                    "url": url,
                }
                sess["task_id"] = "live-" + mid
                self._sessions[mid] = sess
            self._log("info", f"[{sess['uname']}] 开始录制：{title or '未命名'}（房间 {roomid}）")

            # 注册进下载任务面板（type=live）：开始即显示，录制中持续更新进度，
            # 结束标 done/error，手动停止标 cancelled。不写下载历史（downloads 表）。
            task_id = sess["task_id"]
            bilibili.update_task(task_id, "downloading", 0, "正在录制...",
                                 quality="录播", title=title or "直播录制",
                                 upname=uname or mid, task_type="live", params={})
            t = threading.Thread(target=self._record_loop, args=(sess, cfg, ffmpeg),
                                 name=f"liverec-{mid}", daemon=True)
            sess["thread"] = t
            t.start()
            return {"ok": True, "session": self._public(sess)}

    def _record_loop(self, sess, cfg, ffmpeg):
        """录制主循环：拉流 → 进程退出 → 判断下播/断流 → 重连或结束。"""
        mid = sess["mid"]
        seg_min = int(cfg.get("live_segment_minutes") or 0)
        delay = int(cfg.get("live_reconnect_delay") or 30)
        max_retry = int(cfg.get("live_max_retry") or 10)
        try:
            while not sess["stop_flag"]:
                try:
                    url = self._record_acquire_stream(sess, mid, cfg)
                except Exception as e:
                    msg = str(e)[:200]
                    if self._is_offline_msg(msg):
                        self._log("info", f"[{sess['uname']}] {msg}，录制结束")
                        break
                    # 网络/接口临时异常不能当成主播下播，按断流重试计数
                    sess["retry"] += 1
                    if sess["retry"] > max_retry:
                        sess["status"] = "error"
                        sess["error"] = msg or "取流失败"
                        self._log("error", f"[{sess['uname']}] 取流失败超过 {max_retry} 次：{msg}")
                        break
                    sess["status"] = "reconnecting"
                    self._log("warn", f"[{sess['uname']}] 取流失败（{msg}），{delay}s 后重试"
                              f"（第 {sess['retry']}/{max_retry} 次）")
                    for _ in range(delay):
                        if sess["stop_flag"]:
                            break
                        time.sleep(1)
                    continue
                if not url:
                    sess["status"] = "error"
                    sess["error"] = "未获取到直播流地址"
                    break
                if sess["stop_flag"]:
                    self._log("info", f"[{sess['uname']}] 录制已手动停止")
                    break
                cmd, out_path = self._record_build_cmd(sess, url, ffmpeg, seg_min)
                proc = self._record_spawn(sess, cmd, seg_min)
                if proc is None:
                    break
                self._record_wait(sess, proc)
                if sess["stop_flag"]:
                    self._log("info", f"[{sess['uname']}] 录制已手动停止")
                    break
                if not self._record_should_retry(sess, mid, delay, max_retry):
                    break
        except Exception as e:
            sess["error"] = str(e)[:200]
            self._log("error", f"[{sess['uname']}] 录制异常：{e}")
        finally:
            self._record_finish(sess)

    def _record_acquire_stream(self, sess, mid, cfg):
        """取流地址；失败抛异常，由 _record_loop 区分「已下播」与临时网络错误。"""
        url, roomid, title = self._resolve_stream(mid, cfg.get("live_qn"))
        sess["url"] = url
        if title:
            sess["title"] = title
        return url

    @staticmethod
    def _is_offline_msg(msg):
        """取流失败消息是否属于「确认未开播/没有直播间」（可结束录制）。"""
        msg = str(msg or "")
        return ("当前未开播" in msg) or ("没有直播间" in msg)

    def _record_build_cmd(self, sess, url, ffmpeg, seg_min):
        """拼 ffmpeg 下载命令与输出模板。"""
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        base_name = f"{self._safe(sess['uname'])}-{stamp}"
        if sess["retry"]:
            base_name += f"-r{sess['retry']}"
        out_tpl = os.path.join(sess["dir"], base_name + "-%03d.flv")
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning",
               "-rw_timeout", "15000000",          # 读写超时 15s，卡死时能自己退出
               "-i", url,
               "-c", "copy"]                       # 关键：不重编码
        if seg_min > 0:
            # 定时分段：segment_time 秒切一个，文件名递增
            cmd += ["-f", "segment", "-segment_time", str(seg_min * 60),
                    "-reset_timestamps", "1", "-segment_format", "flv"]
        cmd += ["-y", out_tpl if seg_min > 0 else os.path.join(sess["dir"], base_name + ".flv")]
        return cmd

    def _record_spawn(self, sess, cmd, seg_min):
        """启动 ffmpeg 进程；失败返回 None。"""
        try:
            proc = subprocess.Popen(low_priority_cmd(cmd), stdin=subprocess.PIPE,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except Exception as e:
            sess["status"] = "error"
            sess["error"] = f"ffmpeg 启动失败：{str(e)[:160]}"
            self._log("error", f"[{sess['uname']}] ffmpeg 启动失败：{e}")
            return None
        sess["proc"] = proc
        sess["status"] = "recording"
        sess["error"] = ""
        self._log("info", f"[{sess['uname']}] 录制进程已启动（分段 {seg_min} 分钟）" if seg_min
                  else f"[{sess['uname']}] 录制进程已启动（不分段）")
        return proc

    def _record_wait(self, sess, proc):
        """等待录制进程结束；每秒刷新一次分段列表与进度。"""
        _last_scan = 0.0
        while proc.poll() is None:
            if sess["stop_flag"]:
                break
            now = time.time()
            if now - _last_scan >= 1.0:
                _last_scan = now
                self._collect_segments(sess)
                _elapsed = int(now - sess["started_at"])
                _n = len(sess["segments"])
                _msg = f"录制中 {_elapsed // 60}:{_elapsed % 60:02d}（{_n} 个分段）"
                bilibili.update_task(sess["task_id"], "downloading", 0, _msg)
            time.sleep(0.5)
        if proc.poll() is None:
            # stop_flag 触发：优雅结束（发 q 让 ffmpeg 写完文件尾）
            self._graceful_stop(proc)
        sess["proc"] = None
        self._collect_segments(sess)

    def _record_should_retry(self, sess, mid, delay, max_retry):
        """进程自行退出后判断：下播就结束；仍直播则重连。返回是否继续 while 循环。"""
        live = self._is_live(mid)
        if live is False:
            self._log("info", f"[{sess['uname']}] 主播已下播，录制结束")
            return False
        if live is None:
            self._log("warn", f"[{sess['uname']}] 无法确认直播状态（接口异常），按断流重试处理")
        sess["retry"] += 1
        if sess["retry"] > max_retry:
            self._log("error", f"[{sess['uname']}] 断流重试超过 {max_retry} 次，放弃录制")
            sess["status"] = "error"
            sess["error"] = f"重试超过 {max_retry} 次"
            return False
        sess["status"] = "reconnecting"
        self._log("warn", f"[{sess['uname']}] 流中断{'但仍在直播' if live else '（状态未知）'}，{delay}s 后重连"
                          f"（第 {sess['retry']}/{max_retry} 次）")
        for _ in range(delay):
            if sess["stop_flag"]:
                break
            time.sleep(1)
        return True

    def _record_finish(self, sess):
        """收尾：标记会话终态、更新下载任务、裁剪历史会话。"""
        sess["proc"] = None
        self._collect_segments(sess)
        _task_id = sess.get("task_id")
        _stopped_by_user = bool(sess.get("stop_flag"))
        if sess["status"] == "error":
            _final = "error"
            _fm = sess.get("error") or "录制失败"
        elif _stopped_by_user:
            sess["status"] = "cancelled"
            _final = "cancelled"
            _fm = "已停止录制"
        else:
            if sess["status"] not in ("error",):
                sess["status"] = "stopped"
            _final = "done"
            _fm = f"录制完成（{len(sess['segments'])} 个分段）"
        sess["ended_at"] = time.time()
        # 会话结束后允许下一次直播轮询重新尝试（尤其取流/ffmpeg 失败后主播仍在线）。
        try:
            self._live_state[str(sess.get("mid") or "")] = False
        except Exception:
            pass
        self._log("info", f"[{sess['uname']}] 会话结束，共 {len(sess['segments'])} 个文件")
        # 同步任务终态到下载任务面板。不写下载历史（downloads 表）：
        # 一场直播动辄几 GB、与投稿记录混在一起会污染「已下载」列表和去重口径。
        if _task_id:
            bilibili.update_task(_task_id, _final, 100 if _final == "done" else 0, _fm,
                                 file_path=os.path.join(sess["dir"], "") if _final == "done" else None)
        # 会话结束后裁剪过旧的历史会话，只留最近 N 条（失败也要执行，避免残留）
        try:
            self._prune_sessions()
        except Exception:
            pass

    def _prune_sessions(self):
        """只保留最近 _MAX_FINISHED_SESSIONS 条已结束会话；录制中的会话绝不清理。

        返回本次移除的数量。
        """
        with self._lock:
            finished = [(m, s) for m, s in self._sessions.items()
                        if s.get("status") not in ("recording", "reconnecting")]
            if len(finished) <= _MAX_FINISHED_SESSIONS:
                return 0
            finished.sort(key=lambda kv: kv[1].get("ended_at") or kv[1].get("started_at") or 0)
            drop = finished[:len(finished) - _MAX_FINISHED_SESSIONS]
            for m, _ in drop:
                self._sessions.pop(m, None)
            return len(drop)

    def _collect_segments(self, sess):
        """扫描录制目录，把已生成的分段文件记入会话（供前端展示与统计）。"""
        try:
            names = sorted(os.listdir(sess["dir"]))
        except OSError:
            return
        # 目录按 UP 共用，只统计本次会话开始之后产生的文件，
        # 避免把该 UP 以前录制的历史 .flv 算进本场分段/总大小
        start_ts = float(sess.get("started_at") or 0)
        segs = []
        for n in names:
            if not n.lower().endswith(".flv"):
                continue
            p = os.path.join(sess["dir"], n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            if start_ts and st.st_mtime < start_ts:
                continue
            segs.append({"name": n, "size": st.st_size, "path": p})
        sess["segments"] = segs

    @staticmethod
    def _graceful_stop(proc):
        """让 ffmpeg 正常收尾：优先发 q（写完文件尾），超时再降级 kill。

        ffmpeg 在前台运行时从 stdin 读到 'q' 会停止并**正确写入容器索引**，
        这对 flv 尤其重要 —— 硬杀会让文件无法 seek（duration 变成 0）。
        """
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin:
                proc.stdin.write(b"q")
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=10)
            return
        except Exception:
            pass
        # 10 秒还没退 → 降级 terminate，再不行 kill
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _resolve_uname(self, mid):
        """按 mid 查 UP 主昵称，失败返回空串。

        用 acc/info 这个轻量接口；查不到（风控/无此用户）就返回空，
        由调用方决定回退成 UID —— 不让"取名字失败"阻断录制。
        """
        try:
            api = bilibili.BilibiliAPI()
            d = api._api_get(
                "https://api.bilibili.com/x/web-interface/card",
                params={"mid": str(mid), "photo": "false"},
                extra_headers={"Referer": f"https://space.bilibili.com/{mid}"},
            )
            if isinstance(d, dict) and d.get("code") == 0:
                card = (d.get("data") or {}).get("card") or {}
                name = str(card.get("name") or "").strip()
                if name:
                    return name
                # 部分响应把名字放在 data.name
                name = str((d.get("data") or {}).get("name") or "").strip()
                if name:
                    return name
        except Exception:
            pass
        return ""

    def _owner_nickname(self, cfg=None):
        """取登录用户（账号）的 B 站昵称，用于录播归档结构 <下载根>/<账号昵称>/录播/...。
        与 server 下载路径的取昵称逻辑一致：优先配置里的 sessdata 现取，失败回退空串。

        注意：不能用 self.config()（normalize_config 会把 sessdata 过滤掉），
        必须读原始配置。cfg 参数仅作兼容保留，实际一律从 _get_cfg() 读原始值。
        """
        try:
            raw = self._get_cfg() or {}
        except Exception:
            raw = {}
        try:
            cookie = str(raw.get("sessdata") or "").strip()
            if cookie:
                api = bilibili.BilibiliAPI(cookie, proxy=raw.get("proxy", ""))
                info = api.get_self_info()
                if info and info.get("login") and info.get("name"):
                    return str(info["name"]).strip()
        except Exception:
            pass
        return ""

    def _is_live(self, mid):
        """探测是否仍在直播（独立于录制进程）。"""
        try:
            api = bilibili.BilibiliAPI()
            d = api._api_get(
                "https://api.live.bilibili.com/room/v1/Room/getRoomInfoOld",
                params={"mid": str(mid)},
                extra_headers={"Referer": "https://live.bilibili.com/"},
            )
            if not isinstance(d, dict) or d.get("code") != 0:
                # 风控/房间接口业务失败不是“下播”，返回未知让录制走重连而不是结束。
                return None
            data = d.get("data") or {}
            status = data.get("liveStatus")
            if status is None:
                return None
            return bool(status == 1)
        except Exception:
            return None

    def stop(self, mid):
        """停止录制：杀掉 ffmpeg 并结束会话。"""
        mid = str(mid or "").strip()
        with self._lock:
            sess = self._sessions.get(mid)
            if not sess:
                return {"ok": False, "error": "该 UP 主没有进行中的录制"}
            if sess.get("ended_at") or sess.get("status") in ("done", "error", "cancelled", "stopped"):
                return {"ok": False, "error": "该录制会话已结束"}
            sess["stop_flag"] = True
            proc = sess.get("proc")
            _tid = sess.get("task_id")
        # 先标记取消中再阻塞等 ffmpeg，避免录制线程先落终态后又被这里覆盖回 cancelling。
        if _tid:
            bilibili.update_task(_tid, "cancelling", 0, "正在停止录制...")
        self._graceful_stop(proc)
        self._log("info", f"[{sess['uname']}] 已请求停止录制")
        return {"ok": True}

    def snapshot(self, mid):
        with self._lock:
            sess = self._sessions.get(str(mid or "").strip())
            return self._public(sess) if sess else None

    def status(self):
        with self._lock:
            rows = [self._public(s) for s in self._sessions.values()]
        rows.sort(key=lambda r: r.get("started_at") or 0, reverse=True)
        return {"ok": True, "sessions": rows, "config": self.config(),
                "qn_table": [{"qn": q, "label": l} for q, l in LIVE_QN_TABLE]}

    @staticmethod
    def _public(sess):
        """对外展示的会话视图（去掉进程对象等不可序列化字段）。"""
        if not sess:
            return None
        segs = sess.get("segments") or []
        return {
            "mid": sess["mid"],
            "uname": sess.get("uname", ""),
            "roomid": sess.get("roomid", 0),
            "title": sess.get("title", ""),
            "dir": sess.get("dir", ""),
            "status": sess.get("status", ""),
            "started_at": sess.get("started_at", 0),
            "ended_at": sess.get("ended_at", 0),
            "retry": sess.get("retry", 0),
            "error": sess.get("error", ""),
            "segments": list(segs),
            "total_size": sum(int(s.get("size") or 0) for s in segs),
            "live_url": f"https://live.bilibili.com/{sess.get('roomid')}" if sess.get("roomid") else "",
        }

    # ------------------------- 自动监控集成 -------------------------
    def poll_live_states(self, uids):
        """由自动检查周期调用：开播则自动开录，下播则记录状态。

        uids: [{uid, name, enabled, live_record}] —— 只有 live_record=True 的才自动录。
        返回本次新开录的数量。
        """
        cfg = self.config()
        if not cfg.get("live_record_enabled"):
            return 0
        # 定时检查线程与独立定时器可能同时触发：拿不到锁就跳过本次，避免重复探测。
        if not self._poll_lock.acquire(blocking=False):
            return 0
        try:
            started = 0
            for u in (uids or []):
                if not isinstance(u, dict):
                    continue
                # 录播只看逐 UP 的 live_record 标记，与「监控」的 enabled 开关无关：
                # 停用监控只停自动下载，不影响已勾选的录播；否则界面上两个独立按钮
                # 语义不一致（录播按钮点亮了却因停用监控而不自动录）。
                if not u.get("live_record"):
                    continue
                mid = str(u.get("uid") or "").strip()
                if not mid.isdigit():
                    continue
                live = self._is_live(mid)
                if live is None:
                    # 探测接口临时失败：不改写上次状态，避免误开/误判下播
                    continue
                prev = self._live_state.get(mid)
                self._live_state[mid] = live
                if live and prev is not True:
                    r = self.start(mid, u.get("name") or mid)
                    if r.get("ok") and not r.get("already"):
                        started += 1
                    elif not r.get("ok"):
                        # 启动失败（风控/取流/目录/ffmpeg）必须允许下轮重试，
                        # 不能把 _live_state 留在 True 后被 prev is True 永久跳过。
                        self._live_state[mid] = False
                elif not live and prev is True:
                    # 主播下播：录制线程通常已自行退出，这里只做状态记录
                    self._log("info", f"[{u.get('name') or mid}] 检测到下播")
            return started
        finally:
            self._poll_lock.release()

    # ------------------------- 独立直播检测定时器 -------------------------
    def start_scheduler(self):
        """启动独立直播检测定时器（幂等）。总开关关闭时定时器仍转，但每次跳过网络请求。"""
        with self._sched_lock:
            if self._sched_timer is not None:
                return
            self._sched_stopped = False
            t = threading.Timer(_LIVE_POLL_INTERVAL, self._scheduled_tick)
            t.daemon = True
            self._sched_timer = t
            t.start()

    def stop_scheduler(self):
        """停止独立直播检测定时器。"""
        with self._sched_lock:
            self._sched_stopped = True
            t = self._sched_timer
            self._sched_timer = None
            if t is not None:
                try:
                    t.cancel()
                except Exception:
                    pass

    def _scheduled_tick(self):
        """定时器回调：按配置里的监控列表做一次直播检测，然后重排下一次。"""
        try:
            cfg = self.config()
            if cfg.get("live_record_enabled"):
                try:
                    raw = self._get_cfg() or {}
                    uids = raw.get("auto_uids") or []
                except Exception:
                    uids = []
                started = self.poll_live_states(uids)
                if started:
                    self._log("info", f"定时直播检测：检测到 {started} 个 UP 主开播，已自动开始录制")
        except Exception as e:
            self._log("warn", f"定时直播检测失败：{e}")
        with self._sched_lock:
            if self._sched_stopped:
                return
            t = threading.Timer(_LIVE_POLL_INTERVAL, self._scheduled_tick)
            t.daemon = True
            self._sched_timer = t
            t.start()

    def poll_now(self):
        """立即在后台做一次直播检测（打开录播总开关后调用，不用等下一个 90 秒周期）。"""
        try:
            raw = self._get_cfg() or {}
            uids = raw.get("auto_uids") or []
        except Exception:
            uids = []

        def _run():
            try:
                started = self.poll_live_states(uids)
                if started:
                    self._log("info", f"开启总开关后立即检测：{started} 个 UP 主正在开播，已开始录制")
            except Exception:
                pass

        threading.Thread(target=_run, name="liverecord-poll-now", daemon=True).start()

    def stop_all_sessions(self):
        """停掉所有进行中的录制并清空直播状态缓存（总开关关闭时调用）。

        清空 _live_state 很关键：若不清，正在直播的 UP 会被记为 True，
        开关关闭再打开后 poll_live_states 看到 prev=True 不会重新开录。
        返回实际停止的会话数。
        """
        with self._lock:
            self._live_state.clear()
            mids = [m for m, s in self._sessions.items()
                    if s.get("status") in ("recording", "reconnecting")]
        stopped = 0
        for mid in mids:
            try:
                r = self.stop(mid)
                if r.get("ok"):
                    stopped += 1
            except Exception:
                pass
        return stopped

    def shutdown(self):
        """进程退出时清理所有录制进程。"""
        self.stop_scheduler()
        with self._lock:
            mids = list(self._sessions.keys())
        for mid in mids:
            try:
                self.stop(mid)
            except Exception:
                pass
