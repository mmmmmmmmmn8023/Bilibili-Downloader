# -*- coding: utf-8 -*-
"""autodl.py - 自动化下载后台线程。

从 server.py 搬出自动化下载相关函数与模块状态/常量：

  _auto_log / _auto_log_lock / _auto_check_lock / _auto_schedule_lock
  DEFAULT_AUTO_INTERVAL / MIN_AUTO_INTERVAL
  _auto_fail_count / _auto_fail_time

状态只在 autodl 函数内使用（已核实无外部引用），随函数一起搬入本模块。
外部依赖（server.py 的 STATE、load_config、_logger、_server_base_url 等，
以及 dynbuf 的 _auto_content_label）由 server.py 末尾调用 bind(globals())
注入本模块全局。
"""

from __future__ import annotations

from ..core.bindutil import bind_namespace

import threading

_NAMES = ('BilibiliAPI', 'DEFAULT_DOWNLOAD_TYPES', 'DEFAULT_USER', 'LOGS_DIR', 'STATE', '_auto_content_label', '_bump_config_version', '_current_access_token', '_logger', '_mask_secret', '_mask_webhook', '_server_base_url', 'db', 'download_tasks', 'dyn_folder_type_from_dynamic', 'json', 'load_config', 'os', 'tasks_lock', 'time', 'urllib')


def bind(ns):
    """把 server.py 的命名空间挂进本模块（只挂方法体真正用到的名字）。"""
    bind_namespace(globals(), _NAMES, ns)


# ---- 自动化下载实时日志缓冲（前端轮询拉取）----
_auto_log = []            # 最近日志，元素 {"id","ts","msg","level"}

_auto_log_lock = threading.Lock()
# 串行化所有"检查"操作（手动检查 / 立即检查 / 定期检查），避免并发线程同时下载同一UP
# 导致重复下载、历史误判和 part 文件/视频流竞争（[Errno 2] / "视频流文件不存在"）。
_auto_check_lock = threading.Lock()

# 后台定时调度器：单用户版只有一条 Timer。
_auto_schedule_lock = threading.Lock()

DEFAULT_AUTO_INTERVAL = 1800    # 默认 30 分钟
MIN_AUTO_INTERVAL = 300         # 最短 5 分钟，防止误设过短触发风控
# 带起始日期时：日常只快速看最新几批，完整补扫每 24 小时一次（手动检查仍完整补扫）
AUTO_FULL_SCAN_INTERVAL = 24 * 3600
AUTO_ROUTINE_MAX_BATCHES = 2

# 单 UP 主自动检查连续失败计数（用于风控冷却退避，见 _auto_download_up）
_auto_fail_count = {}
_auto_fail_time = {}
# 每轮达到提交上限时，下一轮从下一个 UP 主开始，避免固定顺序永远只轮到前面的 UP。
_auto_round_rotation = 0


def _safe_auto_interval(cfg):
    """安全解析自动检查间隔：非法值回落到默认值，不让一次手滑毁掉整条调度链。"""
    try:
        v = int(cfg.get("auto_interval", DEFAULT_AUTO_INTERVAL) or DEFAULT_AUTO_INTERVAL)
        return max(MIN_AUTO_INTERVAL, v)
    except Exception:
        try:
            auto_log(f"auto_interval 配置非法（{cfg.get('auto_interval')!r}），已回落到 {DEFAULT_AUTO_INTERVAL} 秒", "warn")
        except Exception:
            pass
        return DEFAULT_AUTO_INTERVAL


def _safe_auto_batch_limit(cfg):
    """安全解析每轮最多提交数（1~50，默认 5）。"""
    raw = cfg.get("auto_batch_limit", 5)
    if isinstance(raw, bool):
        return 5
    try:
        v = int(raw if raw is not None and raw != "" else 5)
    except Exception:
        return 5
    return max(1, min(50, v))


def _sanitize_auto_uids(uids):
    """清洗监控列表：只保留数字 UID、去重保序、忽略空项/畸形结构。

    前端虽已做正则校验，但 /api/config 可被脚本直接调用，
    后端必须自己把关，否则 "abc" / {"uid": "../x"} 会打进 B站接口。
    """
    out, seen = [], set()
    for u in uids or []:
        v = u.get("uid") if isinstance(u, dict) else u
        v = str(v or "").strip()
        if not v.isdigit() or v in seen:
            continue
        seen.add(v)
        if isinstance(u, dict):
            item = dict(u)
            item["uid"] = v
            out.append(item)
        else:
            out.append(v)
    return out
def _auto_notify_text(cfg, content):
    """向企业微信群机器人发送一条文本消息（未配置 webhook 则静默跳过）。"""
    webhook = str(cfg.get("wecom_webhook") or "").strip()
    if not webhook:
        return
    # 日志里绝不落 webhook key 明文：只保留 host + 打码的 key
    masked = _mask_webhook(webhook)
    try:
        body = json.dumps({
            "msgtype": "text",
            "text": {"content": content},
        }, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            webhook, data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
        if resp_data.get("errcode") == 0:
            auto_log(f"通知已发送(企业微信机器人 {masked})")
        else:
            auto_log(f"通知发送失败(企业微信 {masked}) errcode={resp_data.get('errcode')} "
                     f"errmsg={_mask_secret(str(resp_data.get('errmsg') or ''))}", "error")
    except Exception as e:
        auto_log(f"通知发送失败(企业微信 {masked}): {_mask_secret(str(e)[:300])}", "error")


def _auto_notify(cfg, label, total_new):
    """自动检查结束后推送通知到微信（企业微信群机器人）。

    配置 wecom_webhook（企业微信群机器人的 webhook 完整 URL，含 ?key= 参数）。
    未配置则静默跳过。发送失败只记日志，不影响检查主流程。

    企业微信群机器人消息接口：
      POST https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=<KEY>
      请求体 {"msgtype": "text", "text": {"content": "..."}}
      响应 {"errcode": 0, "errmsg": "ok"}（0=成功）
    """
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    content = f"[{label}] 自动下载完成\n时间：{now}\n本次新增：{total_new} 条"
    _auto_notify_text(cfg, content)
def _do_auto_check(label="定时检查", force_full=False):
    """执行一次完整的自动化检查（所有启用 UP 主）。
    供手动触发和定时调度共用，内部加锁保证串行。
    label: 日志前缀（"手动检查"/"定时检查"）。
    """

    global _auto_round_rotation
    if not _auto_check_lock.acquire(timeout=300):
        auto_log("上一次自动化检查仍在执行（超过 5 分钟），跳过本次", "warn")
        return
    STATE.auto_busy = True
    # 先给默认值：下面 try 里若在赋值前就抛异常（load_config 读库失败等），
    # 后面的通知块仍能拿到 cfg / total_new，不会因 NameError 被裸 except 吞掉。
    cfg = {}
    total_new = 0
    try:
        cfg = load_config()
        uids = _sanitize_auto_uids(cfg.get("auto_uids") or [])
        if not uids:
            auto_log("监控列表为空或全部无效，跳过检查")
            return
        batch_limit = _safe_auto_batch_limit(cfg)
        # 轮换起始 UP：达到每轮提交上限时，下一轮从下一个 UP 开始。
        if uids:
            _start = _auto_round_rotation % len(uids)
            _auto_round_rotation = (_start + 1) % len(uids)
            if _start:
                uids = uids[_start:] + uids[:_start]
        # 已暂停（上次检测到登录失效）：定时检查不再发任何请求；
        # 手动检查允许执行，用于确认登录已恢复（恢复成功后自动清暂停标记）
        if cfg.get("auto_pause_reason") and label != "手动检查":
            return
        cookie = cfg.get("sessdata", "")
        proxy = cfg.get("proxy", "")
        if not cookie:
            _auto_pause("no_login")
            return
        # 注：拉动态列表不下载，speed_limit 对 fetch_dynamics_batch 无意义，故不传（下载由 _run_download 内部另行读取）。
        api = BilibiliAPI(cookie, proxy=proxy)
        # 每轮先校验登录态：失效则真正暂停监控（停定时器、不再请求），重新扫码后自动恢复
        try:
            _st = api.check_login()
        except Exception as _e:
            _st = {"login": False, "reason": "error", "msg": str(_e)}
        if not _st.get("login"):
            _reason = str(_st.get("reason") or "")
            if _reason in ("expired", "empty"):
                _auto_pause("login_expired" if _reason == "expired" else "no_login")
                return
            auto_log("%s 跳过：B站登录态校验受限（%s）" % (
                label, _st.get("msg") or _reason or "风控/网络"), "warn")
            return
        if cfg.get("auto_pause_reason"):
            # 手动检查确认登录已恢复：清除暂停标记并重新排定时检查
            _auto_resume()
        seen = set()
        total_new = 0
        submitted_this_round = 0
        # 定时快速检查是常态（每 5 分钟一轮）：逐 UP 的「无新内容」日志一天上万行、
        # 没有信息增量。只在有新增/异常时逐条记录，其余合并成一行汇总。
        quiet = (label == "定时检查") and not force_full
        up_count = 0
        up_summary = []
        for u in uids:
            if not isinstance(u, dict):
                uid = str(u) if u else ""
                uname = uid
            else:
                if not u.get("enabled", True):
                    continue
                uid = u.get("uid", "")
                uname = u.get("name", uid)
            if uid:
                if submitted_this_round >= batch_limit:
                    break
                up_count += 1
                if not quiet:
                    auto_log(f"{label} {uname}({uid})")
                got = _auto_download_up(
                    api, uid, uname, seen, force_full=force_full,
                    quiet=quiet, summary=up_summary,
                    submit_budget=batch_limit - submitted_this_round)
                total_new += got
                submitted_this_round += got
        if submitted_this_round >= batch_limit:
            auto_log(f"{label}本轮达到提交上限 {batch_limit} 条，剩余内容下一轮继续")
        # 直播录制：检查完动态后，顺带过一遍「勾了录直播」的监控 UP。
        # 放在同一轮里做，复用已有检查周期，不额外增加调度链；
        # 独立 try —— 直播接口/ffmpeg 出错不能影响动态检查的结果与通知。
        try:
            if STATE.LIVEREC is not None and cfg.get("live_record_enabled"):
                started = STATE.LIVEREC.poll_live_states(uids)
                if started:
                    auto_log(f"{label}：检测到 {started} 个 UP 主开播，已自动开始录制")
        except Exception as e:
            auto_log(f"{label}直播检测失败: {e}", "error")
        if quiet:
            _parts = _merge_up_summary(up_summary)
            auto_log(f"{label}完成：{up_count} 个 UP，本次新增 {total_new} 条"
                     + (f"（{'，'.join(_parts)}）" if _parts else ""))
        else:
            auto_log(f"{label}完成，本次新增 {total_new} 条")
    except Exception as e:
        auto_log(f"{label}异常: {e}", "error")
    finally:
        _auto_check_lock.release()
        STATE.auto_busy = False
    # 完成通知必须放在检查锁外：每条 webhook 可能同步等待 10 秒，
    # 放在锁内会把后续所有定时/手动检查一起堵住。
    try:
        _auto_notify(cfg, label, total_new)
    except Exception as e:
        # 不 raise（通知失败不该影响调度链），但要留痕：
        # 裸 except: pass 会让「通知为什么没发」永远查不到原因。
        auto_log(f"完成通知发送异常: {e}", "error")
def _schedule_next_check():
    """安排下一次定时检查（由前一次检查完成时调用，形成闭环）。单用户版只有一条链。"""

    try:
        cfg = load_config()
        if cfg.get("auto_pause_reason"):
            # 登录失效暂停中：不再排下一次检查（重新扫码后 _auto_resume 恢复）
            _cancel_auto_timer()
            return
        if not cfg.get("auto_schedule_enabled", False):
            auto_log("定时检查已关闭，停止调度")
            with _auto_schedule_lock:
                t = STATE.auto_schedule_timer
                STATE.auto_schedule_timer = None
                if t and t is not True:
                    t.cancel()
            return
        interval = _safe_auto_interval(cfg)
        with _auto_schedule_lock:
            old = STATE.auto_schedule_timer
            if old and old is not True:
                old.cancel()  # 换掉旧 Timer，避免重入时出现两条链
            t = threading.Timer(interval, _run_scheduled_check)
            t.daemon = True
            STATE.auto_schedule_timer = t
            t.start()
        auto_log(f"下一次定时检查: {interval // 60} 分钟后")
    except Exception as e:
        with _auto_schedule_lock:
            t = STATE.auto_schedule_timer
            STATE.auto_schedule_timer = None
            if t and t is not True:
                t.cancel()
        auto_log(f"安排定时检查失败：{e}", "error")
def _run_scheduled_check():
    """定时器回调：执行检查，无论成功失败都安排下一次（异常不终结调度链）。"""
    try:
        _do_auto_check(label="定时检查")
    except Exception as e:
        auto_log(f"定时检查异常：{e}", "error")
    finally:
        # 关键：即便本次检查抛异常，也要重新排下一次，否则整条链永久静默停摆
        try:
            _schedule_next_check()
        except Exception as e:
            auto_log(f"重建定时检查失败：{e}", "error")
def start_auto_scheduler():
    """启动定时检查调度器（由 main() 调用），幂等。单用户版只检查 default 配置一次。"""

    cfg = load_config()
    if cfg.get("auto_pause_reason"):
        auto_log("自动监控处于暂停状态（B站登录已失效），请重新扫码登录后自动恢复")
        return
    if not cfg.get("auto_schedule_enabled", False):
        # 明确打一行：否则日志里只有「下一次定时检查」消失，运维无法分清
        # 是「被关掉了」还是「调度链断了」。
        auto_log("定时检查未启用（auto_schedule_enabled=false），不启动调度")
        return
    with _auto_schedule_lock:
        if STATE.auto_schedule_timer:
            return
        STATE.auto_schedule_timer = True  # 占位，防重入
    # 首次不立即检查，等一个间隔后再开始（避免启动时立即消耗请求额度）
    _schedule_next_check()
def stop_auto_scheduler():
    """停止定时检查调度器。"""

    with _auto_schedule_lock:
        t = STATE.auto_schedule_timer
        STATE.auto_schedule_timer = None
        if t and t is not True:
            t.cancel()


def _cancel_auto_timer():
    """取消当前定时器并清空句柄（不改变 auto_schedule_enabled 用户设置）。"""
    with _auto_schedule_lock:
        t = STATE.auto_schedule_timer
        STATE.auto_schedule_timer = None
        if t and t is not True:
            t.cancel()


def _auto_pause(reason="login_expired"):
    """B站登录失效时真正暂停自动监控：持久化暂停标记 + 停掉定时器 + 通知一次。

    重新扫码登录成功后由 _auto_resume() 自动恢复；不修改用户自己的
    auto_schedule_enabled 设置。
    """
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    if cfg.get("auto_pause_reason"):
        # 已经处于暂停状态：不重复写库/发通知，只确保定时器已停
        _cancel_auto_timer()
        return
    now = time.time()
    try:
        def _apply(c):
            c["auto_pause_reason"] = str(reason or "login_expired")
            c["auto_paused_at"] = now
            return c
        db.update_config(_apply)
        _bump_config_version()
    except Exception:
        pass
    _cancel_auto_timer()
    auto_log("自动监控已暂停：B站登录已失效，请重新扫码登录后自动恢复", "warn")
    try:
        _auto_notify_text(
            load_config(),
            "自动监控已暂停\n原因：B站登录已失效\n请重新扫码登录，登录成功后会自动恢复监控。",
        )
    except Exception:
        pass


def _auto_resume():
    """清除暂停标记并恢复定时检查（重新扫码登录 / 备份恢复后调用）。返回是否恢复。"""
    try:
        cfg = load_config()
    except Exception:
        return False
    if not cfg.get("auto_pause_reason"):
        return False
    try:
        def _apply(c):
            c["auto_pause_reason"] = ""
            c["auto_paused_at"] = 0
            return c
        db.update_config(_apply)
        _bump_config_version()
    except Exception:
        pass
    _auto_fail_count.clear()
    _auto_fail_time.clear()
    if load_config().get("auto_schedule_enabled", False):
        _cancel_auto_timer()
        _schedule_next_check()
        auto_log("自动监控已恢复（B站登录已恢复）", "info")
    else:
        auto_log("自动监控暂停标记已清除（定时检查未启用）", "info")
    return True
def auto_log(msg, level="info"):
    """记录一条自动化日志：同时输出到控制台/文件、存入环形缓冲供前端轮询展示"""

    with _auto_log_lock:
        STATE.auto_log_seq += 1
        _entry = {
            "id": STATE.auto_log_seq,
            "ts": time.strftime("%H:%M:%S"),
            "msg": msg,
            "level": level,
        }
        _auto_log.append(_entry)
        # 仅保留最近 1000 条，避免内存无限增长
        if len(_auto_log) > 1000:
            del _auto_log[:len(_auto_log) - 1000]
        # 落盘持久化（原本仅在内存环形缓冲 + 通用 server.log，重启后前端导出拿不到专属日志）
        try:
            os.makedirs(LOGS_DIR, exist_ok=True)
            _p = os.path.join(LOGS_DIR, "auto.log")
            try:
                if os.path.getsize(_p) > 2 * 1024 * 1024:
                    _bak = _p + ".1"
                    try:
                        os.remove(_bak)
                    except OSError:
                        pass
                    os.replace(_p, _bak)
            except OSError:
                pass
            with open(_p, "a", encoding="utf-8") as _f:
                _f.write("%s [%s] %s\n" % (
                    time.strftime("%Y-%m-%d %H:%M:%S"),
                    str(level or "info").upper(), msg))
        except Exception:
            pass
    if level == "error":
        _logger.error(msg)
    elif level == "warn":
        _logger.warning(msg)
    # info 级别只落 auto.log：它已完整记录自动化日志，再写一份到 server.log 会让
    # 每 5 分钟一轮的定时检查把通用日志刷满（实测占 70%+ 行数），排查其它问题时被淹没。
def _auto_submit(kind, params, retry_on_full=True):
    """通过内部 HTTP 复用统一下载队列（与前端点击下载走完全相同的代码路径）。

    这样自动下载也能：进「下载任务」面板（可见 / 可取消 / 重试）、使用全局画质 / 文件夹 /
    文件设置、独立缓存目录、与手动下载行为完全一致。
    kind: 'video' | 'dynamic'。server 是 ThreadingHTTPServer，内部 HTTP 自调用会开新线程处理，
    不会死锁。

    地址不再写死 127.0.0.1:8000，而是走 _server_base_url()（PORT 由 env/config 解析，
    绑定后以真实端口回填），因此改端口不会再让自动下载静默全挂。
    """
    # 自动监控永远下载到服务器：即使设置里把默认下载去向切到「下载到本地」，
    # 也不能把后台自动任务送进浏览器暂存目录。
    params = dict(params or {})
    params["target"] = "server"
    url = f"{_server_base_url()}/api/download/{kind}"
    data = json.dumps(params, ensure_ascii=False).encode("utf-8")

    def _do_post():
        # 自带 X-Access-Token：非回环监听时 _guard 只认令牌，
        # 自调用没有浏览器注入的头，不带令牌会被 401 挡住（自动下载静默全挂）。
        headers = {"Content-Type": "application/json"}
        _tok = _current_access_token()
        if _tok:
            headers["X-Access-Token"] = _tok
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw) if raw else {}
            except Exception:
                payload = {}
            if payload.get("error"):
                auto_log(f"自动提交被拒绝({kind}): {payload['error']}", "error")
                return "fail"
            if payload.get("already_downloaded"):
                # 已存在（多因历史归错 default）——不是失败，但不该记成「本次新增」
                return "skipped"
            if payload.get("already_active"):
                # 同目标已在队列/下载中：不是本次新提交，避免重复计入「新增」
                return "active"
            if not payload.get("task_id"):
                auto_log(f"自动提交未获得任务ID({kind}): {raw[:200]}", "error")
                return "fail"
            return "ok"

    try:
        return _do_post()
    except urllib.error.HTTPError as e:
        # 队列满：做 1 次轻量延迟重试（其他错误直接失败）
        if retry_on_full and getattr(e, "code", 0) == 429:
            auto_log(f"自动提交队列已满({kind})，2 秒后重试 1 次")
            time.sleep(2)
            try:
                return _do_post()
            except Exception as e2:
                auto_log(f"自动提交下载重试失败({kind}): {e2}", "error")
                return "fail"
        auto_log(f"自动提交下载失败({kind}): {e}", "error")
        return "fail"
    except Exception as e:
        auto_log(f"自动提交下载失败({kind}): {e}（服务地址 {_server_base_url()}）", "error")
        return "fail"
def _auto_should_cooldown(uid, cooldown_min):
    """风控冷却检查：连续失败达阈值且仍在冷却期则返回 True（本次跳过该 UP）。"""
    if cooldown_min <= 0 or uid not in _auto_fail_time:
        return False
    last_fail = _auto_fail_time[uid]
    fails = _auto_fail_count.get(uid, 0)
    if fails >= 3 and (time.time() - last_fail) < cooldown_min * 60:
        return True
    if fails >= 3 and (time.time() - last_fail) >= cooldown_min * 60:
        # 冷却结束，重置计数再试
        _auto_fail_count[uid] = 0
        _auto_fail_time.pop(uid, None)
    return False


def _auto_cutoff_ts(cfg):
    """解析 auto_cutoff_date（YYYY-MM-DD），返回起始日期当天 00:00 的时间戳或 None。

    起始日期含当天：早于该日期 00:00 的内容才跳过（旧实现 +86400 且用 <=，
    会把用户设置的起始日期当天内容全部漏掉）。
    """
    cd = cfg.get("auto_cutoff_date", "")
    if not cd:
        return None
    try:
        from datetime import datetime
        return datetime.strptime(cd, "%Y-%m-%d").timestamp()
    except Exception:
        return None


def _auto_need_full_scan(uid, cfg, force_full=False, now=None):
    """判断本次检查是否需要完整补扫起始日期边界。无起始日期或手动强制检查 True；其余每24小时完整补扫一次。"""
    cutoff_date = str(cfg.get("auto_cutoff_date") or "").strip()
    if not cutoff_date or force_full:
        return True, cutoff_date
    try:
        st = db.auto_scan_get(uid) or {}
    except Exception:
        st = {}
    last_full = float(st.get("last_full_ts") or 0)
    prev_cutoff = str(st.get("cutoff_date") or "")
    if prev_cutoff == cutoff_date and str(st.get("resume_offset") or "").strip():
        # 上轮完整补扫达到批次/时间上限，从保存的断点继续。
        return True, cutoff_date
    if prev_cutoff != cutoff_date or not last_full:
        return True, cutoff_date
    cur = float(now if now is not None else time.time())
    return (cur - last_full) >= AUTO_FULL_SCAN_INTERVAL, cutoff_date


def _auto_item_old(d, dtype, user):
    """按已下载记录判断单条动态是否已处理。"""
    if dtype in ("video", "forward") and d.get("bvid"):
        return db.is_downloaded(data_dyid=str(d.get("id", "")), bvid=str(d.get("bvid", "")), user=user)
    did = d.get("id", "")
    return bool(did) and db.is_downloaded(data_dyid=did, user=user)


def _auto_record_submit(res, label, name, stat=None):
    """把 _auto_submit 结果写日志并返回 1（本次新提交）/ 0（跳过或失败）。"""
    if res == "ok":
        auto_log(f"{label} 已提交下载: {name}")
        return 1
    if res == "active":
        auto_log(f"{label} 已有相同下载在队列中，跳过重复提交: {name}")
        return 0
    if res == "skipped":
        return 0
    if stat is not None:
        stat["failed"] = int(stat.get("failed") or 0) + 1
    auto_log(f"{label} 提交失败: {name}", "error")
    return 0


# 这些错误属于「内容本身不可下载/配置明确跳过」，自动下载不应每 5 分钟反复提交
_AUTO_PERMANENT_ERROR_CODES = frozenset({
    "SKIP_DUR", "NOPAGE", "PAY", "BADTYPE", "NOBVID", "NOSTREAM", "TEMPLATE",
    "HTTP 404", "HTTP 403", "HTTP 452",
})


def _auto_permanent_fail_keys():
    """返回当前任务列表里已永久失败内容的 id/bvid 集合，避免自动检查重复提交。"""
    keys = set()
    try:
        with tasks_lock:
            items = list(download_tasks.values())
        for t in items:
            if t.get("status") != "error":
                continue
            if t.get("error_code") not in _AUTO_PERMANENT_ERROR_CODES:
                continue
            p = t.get("params") or {}
            d = p.get("dynamic") or {}
            did = d.get("id")
            if did:
                keys.add(str(did))
            bv = d.get("bvid") or p.get("bvid")
            if bv:
                keys.add(str(bv))
    except Exception:
        pass
    return keys


def _auto_submit_one(d, dtype, label, uid, uname, cookie, max_pages, seen, stat=None):
    """处理一条通过过滤的动态：去重后按类型提交下载；返回 1 表示新提交，0 表示跳过/失败。"""
    if dtype == "video" and d.get("bvid"):
        bvid = d["bvid"]
        key = ("video", bvid)
        if key in seen:
            return 0
        seen.add(key)
        params = {
            "dynamic": d,
            "title": (d.get("title") or d.get("text") or "")[:30],
            "username": uname, "uid": uid, "cookie": cookie,
            "task_type": "dynamic", "max_pages": max_pages,
            "user": DEFAULT_USER,
        }
        return _auto_record_submit(_auto_submit("dynamic", params), label,
                                   f"{bvid} {d.get('title','')}", stat)
    if dtype == "forward" and d.get("bvid"):
        bvid = d["bvid"]
        key = ("forward", bvid)
        if key in seen:
            return 0
        seen.add(key)
        params = {
            "bvid": bvid,
            "title": d.get("title", ""),
            "username": uname, "uid": uid,
            "dynType": dyn_folder_type_from_dynamic(d),
            "cookie": cookie, "task_type": "video", "max_pages": max_pages,
            "user": DEFAULT_USER,
        }
        return _auto_record_submit(_auto_submit("video", params), label,
                                   f"{bvid} {d.get('title','')}", stat)
    did = d.get("id", "")
    key = ("dyn", str(did))
    if not did or key in seen:
        return 0
    seen.add(key)
    params = {
        "dynamic": d,
        "title": (d.get("title") or d.get("text") or "")[:30],
        "username": uname, "uid": uid, "cookie": cookie,
        "task_type": "dynamic", "max_pages": max_pages,
        "user": DEFAULT_USER,
    }
    return _auto_record_submit(_auto_submit("dynamic", params), label, str(did), stat)


def _auto_process_batch(dyns, cfg, cutoff_end, types, uid, uname, cookie, max_pages, seen, submit_budget=None):
    """处理一批动态：返回 (sub_new, passed_filter, all_older_than_cutoff, submit_failed, stats)。

    submit_budget: 本轮剩余可提交数量；达到后把剩余内容留给下一轮。
    """
    all_older_than_cutoff = False
    if cutoff_end is not None and dyns:
        _times = [int(d.get("timestamp") or 0) for d in dyns]
        if _times and max(_times) < cutoff_end:
            all_older_than_cutoff = True
    passed_filter = False
    sub_new = 0
    submit_stat = {"failed": 0}
    stats = {"downloaded": 0, "disabled_type": 0, "old_date": 0, "no_ts": 0, "blocked": 0, "hit_limit": False}
    _perm_failed = _auto_permanent_fail_keys()
    # 批量查重：整批一次 SQL 取代逐条 is_downloaded（每批最多几十条，少几十次连接）
    dyids = [str(d.get("id")) for d in dyns if d.get("id")]
    bvids = [str(d.get("bvid")) for d in dyns if d.get("bvid")]
    batch_ok = True
    hit_d, hit_b = set(), set()
    try:
        hit_d, hit_b = db.is_downloaded_many(dyids=dyids, bvids=bvids, user=DEFAULT_USER)
    except Exception:
        batch_ok = False
    for d in dyns:
        dtype = d.get("type", "")
        # 类型标签：统一走 _auto_content_label，与监控胶囊的计数口径一致
        label = _auto_content_label(d)
        # 日期过滤
        if cutoff_end is not None:
            pub_ts = d.get("timestamp") or 0
            if not pub_ts:
                stats["no_ts"] += 1
                continue
            if int(pub_ts) < cutoff_end:
                stats["old_date"] += 1
                continue
        # 类型过滤
        if label not in types:
            stats["disabled_type"] += 1
            continue
        # 下载器只支持这些动态类型；转发的视频（带 bvid）走 video 路径，
        # 转发图文/文字与未知类型提交后必然 BADTYPE 永久失败，提前跳过。
        if dtype == "unknown" or (dtype == "forward" and not d.get("bvid")):
            stats["unsupported_type"] = int(stats.get("unsupported_type") or 0) + 1
            continue
        # 已通过类型+日期过滤，标记本批确有相关内容（用于「提前停」判据）
        passed_filter = True
        # 去重检查（按归属用户）
        did = str(d.get("id") or "")
        bv = str(d.get("bvid") or "")
        if batch_ok:
            if dtype in ("video", "forward") and bv:
                old = (did in hit_d) or (bv in hit_b)
            else:
                old = bool(did) and did in hit_d
        else:
            old = _auto_item_old(d, dtype, DEFAULT_USER)
        if old:
            stats["downloaded"] += 1
            continue
        if (did and did in _perm_failed) or (bv and bv in _perm_failed):
            stats["blocked"] += 1
            continue
        # --- 提交下载 ---
        if submit_budget is not None and sub_new >= submit_budget:
            stats["hit_limit"] = True
            break
        # 用真实提交结果计数：失败/重复/已存在不算「本次新增」
        sub_new += _auto_submit_one(d, dtype, label, uid, uname, cookie, max_pages, seen, submit_stat)
    stats["failed"] = int(submit_stat.get("failed") or 0)
    return sub_new, passed_filter, all_older_than_cutoff, stats["failed"], stats


def _merge_up_summary(summary):
    """把各 UP 的快速检查计数合并成一行汇总（quiet 模式用）。"""
    total = {"downloaded": 0, "blocked": 0, "disabled": 0, "old": 0}
    for item in summary or []:
        for k in total:
            total[k] += int(item.get(k) or 0)
    parts = []
    if total["downloaded"]:
        parts.append(f"已下载 {total['downloaded']} 条")
    if total["blocked"]:
        parts.append(f"{total['blocked']} 条此前下载失败已跳过")
    if total["disabled"]:
        parts.append(f"{total['disabled']} 条类型未启用")
    if total["old"]:
        parts.append(f"{total['old']} 条早于起始日期")
    return parts


def _auto_download_up(api, uid, uname, seen=None, force_full=False, quiet=False, summary=None, submit_budget=None):
    """自动下载UP主的最新内容（遵循下载类型设置）。
    逐批检查，遇到全部已下载的批就停止，不继续向后翻。
    seen: 本次检查的去重集合（跨UP主共享）。
    quiet/summary: 定时快速检查时不再逐 UP 记录「无新内容」，改为把计数交给调用方合并输出。
    submit_budget: 本轮剩余可提交数量；达到后停止该 UP 的继续扫描。
    """
    if seen is None:
        seen = set()
    try:
        cfg = load_config()
        types = cfg.get("download_types") if "download_types" in cfg else list(DEFAULT_DOWNLOAD_TYPES)
        if not types:
            auto_log(f"{uname}({uid}): 下载类型全部禁用，跳过检查")
            return 0
        cookie = cfg.get("sessdata", "")
        cooldown_min = int(cfg.get("auto_cooldown_minutes", 30) or 0)
        max_pages = int(cfg.get("max_pages", 0) or 0)
        cutoff_end = _auto_cutoff_ts(cfg)
        full_scan, cutoff_date = _auto_need_full_scan(uid, cfg, force_full=force_full)
        scan_limit = 50 if full_scan else AUTO_ROUTINE_MAX_BATCHES
        if _auto_should_cooldown(uid, cooldown_min):
            auto_log(f"{uname}({uid}): 近期连续失败 {_auto_fail_count.get(uid, 0)} 次，冷却中（{cooldown_min} 分钟），本次跳过")
            return 0

        resume_offset = ""
        if full_scan and not force_full:
            try:
                _scan_st = db.auto_scan_get(uid) or {}
                if str(_scan_st.get("cutoff_date") or "") == cutoff_date:
                    _ro = str(_scan_st.get("resume_offset") or "")
                    resume_offset = "" if _ro == "__start__" else _ro
            except Exception:
                resume_offset = ""
        offset = resume_offset
        total_new = 0
        remaining_budget = submit_budget
        limit_hit = False
        scan_complete = False
        empty_batch_count = 0  # 连续空批计数，稳定后停止
        total_disabled = 0
        total_old = 0
        total_downloaded = 0
        total_blocked = 0

        for batch_no in range(1, scan_limit + 1):  # 完整补扫上限 50 批；日常快速检查 2 批
            dyns, next_offset, has_more = api.fetch_dynamics_batch(uid, offset)
            if not dyns:
                empty_batch_count += 1
                if empty_batch_count >= 3:
                    break
                if not has_more:
                    break
                offset = next_offset or ""
                if not offset:
                    break
                continue

            empty_batch_count = 0
            sub_new, passed_filter, all_older_than_cutoff, submit_failed, bstat = _auto_process_batch(
                dyns, cfg, cutoff_end, types, uid, uname, cookie, max_pages, seen,
                submit_budget=remaining_budget)
            total_new += sub_new
            if remaining_budget is not None:
                remaining_budget = max(0, int(remaining_budget) - sub_new)
            total_disabled += int(bstat.get("disabled_type") or 0)
            total_old += int(bstat.get("old_date") or 0)
            total_downloaded += int(bstat.get("downloaded") or 0)
            total_blocked += int(bstat.get("blocked") or 0)

            if bstat.get("hit_limit"):
                limit_hit = True
                auto_log(f"{uname}({uid}): 本轮达到提交上限，已提交 {total_new} 条，剩余内容下一轮继续")
                break

            # 整批扫完：若本批「有通过过滤的动态、且全部已下载」，则后续批次更老 -> 提前停止。
            # 注意判据是 passed_filter（而非“有提交下载”）—— 即便本批全因去重/已下载被跳过，
            # 只要它确属该类型+日期范围，就说明已扫到历史边界；反之若整批都被类型/日期过滤掉
            # （passed_filter=False），则不提前停，继续翻页找真正的目标内容。
            if all_older_than_cutoff:
                scan_complete = True
                if full_scan:
                    auto_log(f"{uname}({uid}): 第 {batch_no} 批均早于起始日期，停止继续扫描")
                break
            if not full_scan:
                # 日常快速检查：最新批无新内容即停；更老的历史补扫交给每日完整检查。
                # 但如果整批都被类型/日期过滤掉（passed_filter=False），继续翻下一批，
                # 避免“最新一批全是未启用类型”时漏掉第二批真正的目标内容。
                if sub_new == 0:
                    if not passed_filter and has_more and next_offset:
                        offset = next_offset
                        time.sleep(0.2)
                        continue
                    if submit_failed > 0:
                        auto_log(f"{uname}({uid}): 快速检查第 {batch_no} 批提交失败 {submit_failed} 条，停止继续扫描（下次检查重试）", "warn")
                    break
                if not has_more or not next_offset:
                    break
                offset = next_offset
                time.sleep(0.2)
                continue
            # 有起始日期时必须按日期边界扫完：中途某批已下载不代表更老批次没有漏下内容；
            # 无起始日期时才允许「本批无新提交就提前停」避免无界翻页。
            if cutoff_end is None and passed_filter and sub_new == 0 and dyns:
                scan_complete = True
                if submit_failed > 0:
                    auto_log(f"{uname}({uid}): 第 {batch_no} 批提交失败 {submit_failed} 条，停止继续扫描（下次检查重试）", "warn")
                else:
                    _parts = []
                    if total_downloaded:
                        _parts.append(f"已下载 {total_downloaded} 条")
                    if total_blocked:
                        _parts.append(f"{total_blocked} 条此前下载失败已跳过")
                    if total_disabled:
                        _parts.append(f"{total_disabled} 条类型未启用")
                    if total_old:
                        _parts.append(f"{total_old} 条早于起始日期")
                    auto_log(f"{uname}({uid}): 第 {batch_no} 批无新提交"
                             + (f"（{'，'.join(_parts)}）" if _parts else "")
                             + "，停止继续扫描")
                break
            if not has_more or not next_offset:
                scan_complete = True
                auto_log(f"{uname}({uid}): 已翻到底，共 {total_new} 条新内容")
                break
            offset = next_offset
            time.sleep(0.3)

        # 成功扫完（无论是否有新内容都算本次成功），清除该 UP 失败计数
        _auto_fail_count[uid] = 0
        _auto_fail_time.pop(uid, None)
        if full_scan:
            try:
                if scan_complete and not limit_hit:
                    db.auto_scan_set(uid, cutoff_date, time.time())  # 同时清空 resume_offset
                else:
                    # 达到批次上限或被单轮提交上限中断：保存当前 offset 下轮续扫，不标记完整完成。
                    # offset 为空（第一页就被提交上限中断）也要用哨兵表示“有待续扫”。
                    db.auto_scan_set_resume(uid, cutoff_date, offset or "__start__")
            except Exception:
                pass
        if total_new == 0:
            if quiet and not full_scan:
                # 定时快速检查的常态：不逐 UP 刷屏，交给 _do_auto_check 合并汇总
                if summary is not None:
                    summary.append({
                        "downloaded": total_downloaded,
                        "blocked": total_blocked,
                        "disabled": total_disabled,
                        "old": total_old,
                    })
            else:
                _parts = []
                if total_downloaded:
                    _parts.append(f"已下载 {total_downloaded} 条")
                if total_blocked:
                    _parts.append(f"{total_blocked} 条此前下载失败已跳过")
                if total_disabled:
                    _parts.append(f"{total_disabled} 条类型未启用")
                if total_old:
                    _parts.append(f"{total_old} 条早于起始日期")
                _mode = "" if full_scan else "快速检查，"
                auto_log(f"{uname}({uid}): {_mode}无新内容" + (f"（{'，'.join(_parts)}）" if _parts else ""))
        return total_new
    except Exception as e:
        auto_log(f"获取动态失败 uid={uid}: {e}", "error")
        _auto_fail_count[uid] = _auto_fail_count.get(uid, 0) + 1
        _auto_fail_time[uid] = time.time()
        return 0
