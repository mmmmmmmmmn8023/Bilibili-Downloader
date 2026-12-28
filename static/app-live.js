// ==================== 直播录制 ====================
let liveStatusInfo = null;        // /api/live/status 的最新结果
let liveSessionByMid = {};        // mid -> 会话（供监控列表显示「录制中」）
let livePollTimer = null;
let livePollGen = 0;
let liveLogLastId = 0;
let liveLogReqSeq = 0;            // 直播日志请求序号
let liveFormLoaded = false;      // 弹窗配置表单是否已用最新状态填充（避免轮询重写用户正在编辑的输入）
let liveCfgSig = "";             // 上次渲染时的配置签名（变化时重绘面板）

const LIVE_FAST_MS = 3000;        // 有录制任务时快轮询
const LIVE_IDLE_MS = 30000;       // 空闲慢轮询（无录制时没必要 15 秒问一次）

function hasActiveLiveRecord() {
  return Object.values(liveSessionByMid).some(
    (x) => x && (x.status === "recording" || x.status === "reconnecting"));
}

function scheduleLivePoll(gen) {
  if (_bldAuthLost) return;
  if (gen === undefined) gen = ++livePollGen;
  else if (gen !== livePollGen) return;
  pollLiveStatus().finally(() => {
    if (_bldAuthLost || gen !== livePollGen) return;
    const delay = pageHidden
      ? LIVE_IDLE_MS
      : (hasActiveLiveRecord() ? LIVE_FAST_MS : LIVE_IDLE_MS);
    livePollTimer = setTimeout(() => scheduleLivePoll(gen),
      delay);
  });
}

function startLivePoll() {
  if (livePollTimer || _bldAuthLost) return;
  scheduleLivePoll();
}

function kickLivePoll() {
  if (_bldAuthLost) return;
  livePollGen++;
  if (livePollTimer) { clearTimeout(livePollTimer); livePollTimer = null; }
  scheduleLivePoll();
}

function stopLivePoll() {
  livePollGen++;
  if (livePollTimer) { clearTimeout(livePollTimer); livePollTimer = null; }
}

async function pollLiveStatus() {
  if (pageHidden || _bldAuthLost) return;
  const gen = livePollGen;
  try {
    const r = await fetch("/api/live/status");
    if (!r.ok) return;
    const d = await r.json();
    if (gen !== livePollGen) return;
    if (!d.ok) return;
    liveStatusInfo = d;
    const map = {};
    for (const sess of (d.sessions || [])) map[String(sess.mid)] = sess;
    const _cfg = d.config || {};
    const _cfgSig = [_cfg.live_record_enabled, _cfg.live_qn, _cfg.live_segment_minutes,
      _cfg.live_reconnect_delay, _cfg.live_max_retry].join("|");
    const changed = Object.keys(map).length !== Object.keys(liveSessionByMid).length
      || Object.keys(map).some((k) => {
           const a = map[k], b = liveSessionByMid[k];
           return !b || a.status !== b.status
             || (a.segments || []).length !== (b.segments || []).length
             || a.title !== b.title || a.error !== b.error;
         })
      || _cfgSig !== liveCfgSig;
    liveSessionByMid = map;
    if (changed) {
      liveCfgSig = _cfgSig;
      renderLivePanel();
    } else {
      // 结构没变时只更新顶部状态与已录时长，不重建 sessions innerHTML，
      // 避免每 3 秒打断 .live-segs 滚动/文字选中
      renderLiveStatusBox(d);
      updateLiveDurations();
    }
    if (changed) renderAutoList();   // 录制状态变化时刷新监控列表上的按钮文案
    if (isLivePanelOpen()) {
      // 首次拿到状态后把配置表单填上（openLiveModal 时可能还没有 liveStatusInfo）
      if (!liveFormLoaded && liveStatusInfo && liveStatusInfo.config) {
        loadLiveConfigForm();
        liveFormLoaded = true;
      }
      await pollLiveLog();
    }
  } catch (e) { /* 轮询失败忽略 */ }
}

async function pollLiveLog() {
  if (pageHidden) return;
  const seq = ++liveLogReqSeq;
  const after = liveLogLastId;
  try {
    const r = await fetch("/api/live/log?after=" + after);
    if (!r.ok) return;
    const d = await r.json();
    if (seq !== liveLogReqSeq || after !== liveLogLastId) return;
    if (typeof d.last_id === "number") liveLogLastId = d.last_id;
    if (d.logs && d.logs.length) appendLiveLogs(d.logs);
  } catch (e) {}
}

function appendLiveLogs(logs) {
  const el = document.getElementById("liveLog");
  if (!el) return;
  // 用户往上翻看历史日志时不要被每 2 秒的轮询强行拽回底部
  const stickBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
  const frag = document.createDocumentFragment();
  for (const l of logs) {
    const div = document.createElement("div");
    div.style.color = l.level === "error" ? "#ff7b72" : l.level === "warn" ? "#d29922" : "#9da7b3";
    let ts = "";
    if (l.ts) { try { ts = new Date(l.ts * 1000).toLocaleTimeString("zh-CN", { hour12: false }); } catch (e) {} }
    div.textContent = (ts ? "[" + ts + "] " : "") + l.text;
    frag.appendChild(div);
  }
  el.appendChild(frag);
  while (el.childNodes.length > 200) el.removeChild(el.firstChild);
  if (stickBottom) el.scrollTop = el.scrollHeight;
}

function isLivePanelOpen() {
  const m = document.getElementById("liveModal");
  return !!m && m.classList.contains("show");
}

// 开启/关闭某 UP 的自动录播标记（存在 auto_uids 项里，随监控列表一起持久化）
async function toggleLiveRecord(uid) {
  const u = autoUpList.find((x) => String(x.uid) === String(uid));
  if (!u) return;
  const sess = liveSessionByMid[String(uid)];
  if (sess && (sess.status === "recording" || sess.status === "reconnecting")) {
    // 正在录制：这个按钮显示「录制中」，点击就是停止当前录制（与悬停提示一致）
    await liveStop(uid);
    return;
  }
  const turningOn = !u.live_record;
  if (!turningOn) {
    u.live_record = false;
    markAutoUidsDirty();
    renderAutoList();
    showToast("已关闭自动录播");
    return;
  }
  // 逐 UP 的「录播」标记：直接开启，不弹总开关提示（总开关是否开启由「直播录制」面板单独管理）
  u.live_record = true;
  markAutoUidsDirty();
  renderAutoList();
  // 打开后立刻试一次：若他此刻正在直播，马上开录，不用等下一次定时检查
  try {
    const r = await fetch("/api/live/start", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mid: String(uid), uname: u.name || "" }),
    });
    const d = await r.json();
    if (d.ok) {
      if (d.already) showToast("该 UP 正在录制中", "info");
      else showToast(`开始录制\n${u.name || uid}`, "ok");
      kickLivePoll();
    } else if (d.need_enable) {
      // 总开关未开启：录播标记已保留，但不再弹提示（总开关由「直播录制」面板单独管理）
      kickLivePoll();
    } else if (d.error && d.error !== "当前未开播") {
      showToast(`已开启自动录播\n${d.error}`, "warn");
    } else {
      showToast(`已开启自动录播\n${u.name || uid} 开播后会自动录制`, "ok");
    }
  } catch (e) {
    showToast(`已开启自动录播\n${u.name || uid} 开播后会自动录制`, "ok");
  }
}

// 手动开始/停止录制（录制面板里用，不限于监控列表）
async function liveStartManual() {
  const midEl = document.getElementById("liveManualMid");
  if (!(liveStatusInfo && liveStatusInfo.config && liveStatusInfo.config.live_record_enabled)) {
    // 总开关关闭时手动录制按钮是禁用的；这里兜底直接返回，不弹任何提示
    return;
  }
  const mid = (midEl ? midEl.value : "").trim();
  if (!/^\d+$/.test(mid)) { showToast("请输入有效的 UP 主 UID（纯数字）", "warn"); return; }
  const u = autoUpList.find((x) => String(x.uid) === mid);
  try {
    const r = await fetch("/api/live/start", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mid, uname: u ? (u.name || "") : "" }),
    });
    const d = await r.json();
    if (d.ok) {
      if (d.already) showToast("该 UP 正在录制中", "info");
      else showToast(`开始录制\n${u ? (u.name || mid) : mid}`, "ok");
      if (midEl) midEl.value = "";
      kickLivePoll();
    } else {
      showToast(`无法开始录制\n${d.error || "开始录制失败"}`, "warn");
    }
  } catch (e) { showToast(`无法开始录制\n${e.message}`, "err"); }
}

async function liveStop(mid) {
  try {
    const r = await fetch("/api/live/stop", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mid: String(mid) }),
    });
    const d = await r.json();
    if (d.ok) showToast("已停止录制", "ok");
    else showToast(`停止失败\n${d.error || "该 UP 没有进行中的录制"}`, "warn");
    kickLivePoll();
  } catch (e) { showToast(`停止失败\n${e.message}`, "err"); }
}

// 渲染录制面板：会话列表 + 配置
function renderLivePanel() {
  const listEl = document.getElementById("liveSessions");
  const cfgEl = document.getElementById("liveCfgState");
  if (!listEl) return;
  const d = liveStatusInfo;
  if (!d) { listEl.innerHTML = '<div class="live-empty">加载中…</div>'; return; }
  renderLiveStatusBox(d);
  const sessions = d.sessions || [];
  if (!sessions.length) {
    // 空态给出可操作的三步指引，而不是一句「暂无」
    const autoOn = d.config && d.config.live_record_enabled;
    listEl.innerHTML = `<div class="live-empty">
      <div class="live-empty-title">暂无录制任务</div>
      <ol class="live-empty-steps">
        <li>${autoOn ? "录播总开关已开启 ✓" : "先在「录制设置」勾选「开启录播总开关」并保存"}</li>
        <li>到「自动下载」的监控列表里，点某个 UP 的「录播」按钮</li>
        <li>该 UP 开播后会自动开始录制；也可在「手动录制」输入 UID 立即开录</li>
      </ol>
    </div>`;
  } else {
    listEl.innerHTML = sessions.map((s) => {
      const segs = s.segments || [];
      const sizeTxt = fmtBytes(s.total_size || 0);
      // active 必须先算：下面「已录时长」和状态样式都要用它。
      // （上一版误把它放在使用之后，触发 TDZ 的 ReferenceError，整个面板渲染中断。）
      const active = s.status === "recording" || s.status === "reconnecting";
      const stTxt = { recording: "录制中", reconnecting: "断流重连中", stopped: "已停止", cancelled: "已停止", error: "异常结束" }[s.status] || s.status;
      const stCls = active ? "running" : (s.status === "error" ? "err" : "off");
      const stopBtn = active
        ? `<button class="btn-text" onclick='liveStop(${jsAttr(s.mid)})'>停止</button>` : "";

      const errLine = s.error ? `<div class="live-err">${escapeHtml(s.error)}</div>` : "";
      // 分段多时只列最近 5 个，其余折叠 —— 一场 6 小时直播按 30 分钟分段有 12 个文件，
      // 全铺开会把面板撑得很长，反而看不清关键状态。
      let segList = "";
      if (segs.length) {
        const shown = segs.slice(-5);
        const more = segs.length - shown.length;
        segList = `<div class="live-segs">`
          + (more > 0 ? `<span class="live-segs-more">另有 ${more} 个较早文件…</span>` : "")
          + shown.map((g) => `<span title="${escapeAttr(g.path || g.name)}">${escapeHtml(g.name)} · ${fmtBytes(g.size || 0)}</span>`).join("")
          + `</div>`;
      }
      return `<div class="live-session" data-live-mid="${escapeAttr(String(s.mid))}">
        <div class="live-session-head">
          <span class="status-pill ${stCls}"><i class="dot"></i>${stTxt}</span>
          <span class="live-uname">${escapeHtml(s.uname || ("UID:" + s.mid))}</span>
          ${s.uname ? `<span class="live-uid">UID ${escapeHtml(String(s.mid))}</span>` : ""}
          <span class="live-meta">${sizeTxt}${s.retry ? ` · 重连 ${s.retry} 次` : ""}</span>
          <span class="live-actions">${stopBtn}</span>
        </div>
        <div class="live-title-line" title="${escapeAttr(s.title || "")}">${escapeHtml(s.title || "（无标题）")}</div>
        <div class="live-sub">${_liveSubText(s)}</div>
        ${segList}
        ${errLine}
      </div>`;
    }).join("");
  }
  if (cfgEl && d.config) {
    // 只显示「开 / 关」：画质、分段等值就在下方表单里，再复述一遍是重复信息。
    const on = !!d.config.live_record_enabled;
    cfgEl.textContent = on ? "已开启" : "已关闭";
    cfgEl.classList.toggle("ok", on);
    cfgEl.classList.toggle("off", !on);
    // 手动录制按钮跟着总开关状态禁用/启用，避免点了才弹失败提示
    updateLiveManualState(on);
  }
}

// 会话副标题（开始时间 + 已录时长 + 文件数）；render 与轮询局部更新共用
function _liveSubText(s) {
  const active = s.status === "recording" || s.status === "reconnecting";
  const started = s.started_at ? new Date(s.started_at * 1000).toLocaleString("zh-CN") : "";
  let endedAt = s.ended_at || 0;
  if (!endedAt && active) endedAt = Math.floor(Date.now() / 1000);
  const durTxt = (s.started_at && endedAt > s.started_at)
    ? ` · 已录 ${fmtDuration(endedAt - s.started_at)}` : "";
  const segs = s.segments || [];
  return `${started}${durTxt}${segs.length ? ` · ${segs.length} 个文件` : ""}`;
}

// 结构未变时只刷新「已录时长」文本，不重建整个会话列表（保留 .live-segs 滚动与文字选中）
function updateLiveDurations() {
  const d = liveStatusInfo;
  if (!d) return;
  for (const s of (d.sessions || [])) {
    let sel = null;
    try { sel = CSS.escape(String(s.mid)); } catch (e) { sel = String(s.mid); }
    const el = document.querySelector(`.live-session[data-live-mid="${sel}"] .live-sub`);
    if (el) {
      const t = _liveSubText(s);
      if (el.textContent !== t) el.textContent = t;
    }
    // 分段文件大小在录制期间持续增长，session 结构没变时也同步更新右上角总大小/重连次数，
    // 否则卡片上的文件大小会一直停在首次渲染时的值，直到分段数变化才刷新。
    const metaEl = document.querySelector(`.live-session[data-live-mid="${sel}"] .live-meta`);
    if (metaEl) {
      const mt = fmtBytes(s.total_size || 0) + (s.retry ? ` · 重连 ${s.retry} 次` : "");
      if (metaEl.textContent !== mt) metaEl.textContent = mt;
    }
  }
}

// 手动录制区域随录播总开关状态联动：关闭时输入框与按钮置灰，不弹提示。
function updateLiveManualState(enabled) {
  const btn = document.getElementById("liveManualBtn");
  const inp = document.getElementById("liveManualMid");
  if (btn) {
    btn.disabled = !enabled;
    btn.title = enabled ? "" : "录播总开关已关闭：请先在「录制设置」勾选「开启录播总开关」并保存";
  }
  if (inp) {
    inp.disabled = !enabled;
    inp.placeholder = enabled ? "输入 UP 主 UID（纯数字）" : "请先开启录播总开关";
  }
}

// 秒 → 「1 小时 23 分」/「23 分 45 秒」/「45 秒」
function fmtDuration(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  // 录制时长按分钟显示（秒级抖动没必要）。
  // 两个边界必须处理：
  //   不足 1 分钟 → 显示「<1 分钟」，而不是「0 分钟」
  //   超过 1 小时 → 仍用「X 小时 Y 分」，否则 2 小时会变成「120 分钟」
  if (h > 0) return `${h} 小时 ${m} 分`;
  if (m > 0) return `${m} 分钟`;
  return "<1 分钟";
}

// 顶部状态栏：与「网盘同步」的 syncStatusBox 同一套 status-pill 样式。
// 只放「需要一眼看到」的汇总信息，详细字段在下方卡片里。
function renderLiveStatusBox(d) {
  const box = document.getElementById("liveStatusBox");
  if (!box) return;
  const cfg = d.config || {};
  const sessions = d.sessions || [];
  const running = sessions.filter((x) => x.status === "recording" || x.status === "reconnecting").length;
  const totalSize = sessions.reduce((a, x) => a + (x.total_size || 0), 0);
  const pill = (text, cls) => `<span class="status-pill${cls ? " " + cls : ""}"><i class="dot"></i>${escapeHtml(text)}</span>`;
  box.innerHTML = [
    pill(cfg.live_record_enabled ? "录播总开关已开启" : "录播总开关已关闭", cfg.live_record_enabled ? "ok" : "off"),
    running ? pill(`录制中 ${running}`, "running") : pill("空闲", "idle"),
    sessions.length ? pill(`共 ${sessions.length} 个会话 · ${fmtBytes(totalSize)}`) : "",
  ].filter(Boolean).join("");
}

// 清空日志显示（只清 DOM，不影响服务端缓冲区）
function clearLiveLog() {
  const el = document.getElementById("liveLog");
  if (el) el.innerHTML = "";
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n >= 1024 * 1024 * 1024) return (n / 1024 / 1024 / 1024).toFixed(2) + " GB";
  if (n >= 1024 * 1024) return (n / 1024 / 1024).toFixed(1) + " MB";
  if (n >= 1024) return (n / 1024).toFixed(0) + " KB";
  return n + " B";
}

function openLiveModal() {
  const el = document.getElementById("liveModal");
  if (el) el.classList.add("show");
  liveFormLoaded = false;
  if (liveStatusInfo && liveStatusInfo.config) {
    loadLiveConfigForm();
    liveFormLoaded = true;
  }
  renderLivePanel();
  liveLogLastId = 0;
  liveLogReqSeq++;   // 让打开弹窗前仍在飞行的日志响应失效
  const logEl = document.getElementById("liveLog");
  if (logEl) logEl.innerHTML = "";
  kickLivePoll();
}

function closeLiveModal() {
  const el = document.getElementById("liveModal");
  if (el) el.classList.remove("show");
  liveFormLoaded = false;
}

function loadLiveConfigForm() {
  const d = liveStatusInfo;
  if (!d || !d.config) return;
  const c = d.config;
  const g = (id) => document.getElementById(id);
  if (g("liveEnabled")) g("liveEnabled").checked = !!c.live_record_enabled;
  if (g("liveQn")) g("liveQn").value = String(c.live_qn || 10000);
  if (g("liveSegment")) g("liveSegment").value = String(c.live_segment_minutes ?? 30);
  if (g("liveDelay")) g("liveDelay").value = String(c.live_reconnect_delay ?? 30);
  if (g("liveMaxRetry")) g("liveMaxRetry").value = String(c.live_max_retry ?? 10);
  updateLiveManualState(!!c.live_record_enabled);
}


async function saveLiveConfig() {
  const g = (id) => document.getElementById(id);
  // parseInt(...) || 默认值 会把合法的 0（例如 live_max_retry=0 不重连）当成空值回退，
  // 必须区分“没填/非法”和“明确填了 0”。
  const _intOr = (v, dflt) => {
    const n = parseInt(v, 10);
    return Number.isFinite(n) ? n : dflt;
  };
  const payload = {
    live_record_enabled: !!(g("liveEnabled") && g("liveEnabled").checked),
    live_qn: _intOr((g("liveQn") || {}).value, 10000),
    live_segment_minutes: Math.max(0, Math.min(360, _intOr((g("liveSegment") || {}).value, 0))),
    live_reconnect_delay: Math.max(5, Math.min(600, _intOr((g("liveDelay") || {}).value, 30))),
    live_max_retry: Math.max(0, Math.min(100, _intOr((g("liveMaxRetry") || {}).value, 10))),
  };
  try {
    const r = await fetch("/api/live/config", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!d.ok) { showToast(d.error || "保存失败", "err"); return; }
    showToast(d.stopped ? `直播设置已保存\n总开关已关闭，已停止 ${d.stopped} 个录制中的任务` : "直播设置已保存", d.stopped ? "warn" : "ok");
    kickLivePoll();
  } catch (e) { showToast(`保存失败\n${e.message}`, "err"); }
}
