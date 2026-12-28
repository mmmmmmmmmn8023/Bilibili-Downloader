// ==================== 自动化下载弹窗 ====================
let autoStatus = {}; // uid → {has_new, count}
let autoStatusAt = 0; // 上次拉取 autoStatus 的时间戳（客户端 5 分钟节流用）
let autoLogLastId = 0;   // 实时日志轮询游标
let autoLogTimer = null; // 轮询定时器
let autoRunning = false; // 自动化是否在运行
let autoPaused = false;      // B站登录失效导致自动监控已暂停
let autoPauseReason = "";    // 暂停原因（login_expired / no_login）
let autoUidsLoaded = false;   // 页面启动后是否已从服务端拉过 auto_uids
let _autoUidsLoadPromise = null;

// 页面启动/用户卡片点「监控」前先同步服务端 auto_uids：
// 之前 autoUpList 只有打开「自动下载」弹窗才会填充，用户卡片上的监控按钮
// 操作的是空列表——点击只是改了内存，打开弹窗时又被 loadAutoData() 覆盖丢失。
async function refreshAutoUids() {
  if (_autoUidsLoadPromise) return _autoUidsLoadPromise;
  _autoUidsLoadPromise = (async () => {
    try {
      const r = await fetch("/api/config");
      if (!r.ok) throw new Error("HTTP " + r.status);
      const cfg = await r.json();
      autoUpList = Array.isArray(cfg.auto_uids) ? cfg.auto_uids : [];
      autoUidsLoaded = true;
      if (typeof syncMonitorBtn === "function") syncMonitorBtn();
      return true;
    } catch (e) {
      return false;
    } finally {
      _autoUidsLoadPromise = null;
    }
  })();
  return _autoUidsLoadPromise;
}

// 把当前 autoUpList 持久化到服务端（用户卡片「监控」按钮用，立即生效不依赖弹窗保存按钮）
async function persistAutoUids() {
  const r = await fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ auto_uids: autoUpList }),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok || d.ok === false) throw new Error(d.error || ("HTTP " + r.status));
  autoUidsLoaded = true;
}

function openAutoModal() {
  document.getElementById("autoModal").classList.add("show");
  loadAutoData();
  kickAutoLogPoll();
}
async function loadAutoData() {
  try {
    const r = await fetch("/api/config");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const cfg = await r.json();
    // 每次都从服务器重新读取监控列表：未保存的改动在关闭弹窗时即作废，
    // 再次打开看到的就是服务器上的真实状态（所见即已保存）。
    autoUpList = cfg.auto_uids || [];
    autoUidsLoaded = true;
    clearAutoUidsDirty();
    // 同步起始日期
    const di = document.getElementById("autoCutoffDate");
    if (di) di.value = cfg.auto_cutoff_date || "";
    // 同步定时检查开关和间隔
    const toggle = document.getElementById("autoScheduleToggle");
    const sel = document.getElementById("autoIntervalSel");
    if (toggle) toggle.checked = cfg.auto_schedule_enabled || false;
    autoPaused = !!cfg.auto_pause_reason;
    autoPauseReason = cfg.auto_pause_reason || "";
    if (sel) {
      sel.disabled = !(cfg.auto_schedule_enabled || false);
      sel.value = String(cfg.auto_interval || 1800);
    }
    // 同步高级设置：风控冷却 / 每轮最多提交 / 完成通知
    const cd = document.getElementById("autoCooldown");
    if (cd) cd.value = cfg.auto_cooldown_minutes && String(cfg.auto_cooldown_minutes) !== "0" ? cfg.auto_cooldown_minutes : "";
    const bl = document.getElementById("autoBatchLimit");
    if (bl) bl.value = cfg.auto_batch_limit == null ? 5 : cfg.auto_batch_limit;
    const nu = document.getElementById("autoNotifyUrls");
    if (nu) nu.value = cfg.wecom_webhook || "";
    // 查询最新状态（未下载数量角标）。
    // 关键节流：这个接口会为**每个监控 UP 各打一次 B站接口**（首次，之后走 5 分钟
    // 服务端缓冲）。用户反复开关弹窗时不该每次都触发一遍 —— 这里在客户端也做
    // 一次 5 分钟节流，窗口期内直接复用上次结果，不再发请求。
    const _AUTO_STATUS_TTL = 5 * 60 * 1000;
    const nowTs = Date.now();
    if (autoUpList.length) {
      if (!autoStatus || !autoStatusAt || (nowTs - autoStatusAt) > _AUTO_STATUS_TTL) {
        const sr = await fetch("/api/auto/status", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ uids: autoUpList }),
        });
        const st = sr.ok ? await sr.json().catch(() => ({})) : {};
        if (!sr.ok || !st || st.error) {
          // 412/登录失败/风控不能当成“暂无新内容”缓存 5 分钟
          autoStatus = {};
          autoStatusAt = 0;
        } else {
          autoStatus = st;
          autoStatusAt = Date.now();
        }
      }
    } else {
      autoStatus = {};
      autoStatusAt = 0;
    }
  } catch (e) {
    autoStatus = {};
    showToast("读取自动化设置失败：" + (e && e.message ? e.message : "网络异常"), "err");
  }
  renderAutoList();
  syncMonitorBtn();
  refillAutoFaces();
}
async function addAutoUpManually() {
  const inp = document.getElementById("autoUidInput");
  if (!inp) return;
  const raw = inp.value.trim();
  if (!raw) return;
  const m = raw.match(/space\.bilibili\.com\/(\d+)/) || raw.match(/^(\d+)$/);
  if (!m) { await askNotice({ message: "请输入有效的UID或UP主主页链接" }); return; }
  const uid = m[1];
  if (autoUpList.some(u => String(u.uid) === uid)) { await askNotice({ message: "该UP主已在列表中" }); return; }
  inp.value = "";
  inp.placeholder = "正在获取UP主名...";
  let name = "";
  let face = "";
  try {
    const resp = await fetch(`/api/search?query=${encodeURIComponent(uid)}`);
    const d = await resp.json();
    name = (d.user && d.user.name) || "";
    face = (d.user && d.user.face) || "";
  } catch (e) { /* 忽略 */ }
  autoUpList.push({ uid, name: name || "UID:" + uid, face: face || "", enabled: true });
  inp.placeholder = "输入UID或主页链接手动添加";
  // 不即时落库：等用户点「保存设置」，避免误加就永久写进配置
  markAutoUidsDirty();
  renderAutoList();
}
function closeAutoModal() {
  document.getElementById("autoModal").classList.remove("show");
  stopAutoLogPolling();
  // 关闭即丢弃未保存改动：下次打开 loadAutoData() 会从服务器重新读，
  // 界面回到真实状态。不额外弹提示（用户已明确不要这个打扰）。
  clearAutoUidsDirty();
}

// ---- 自动化实时日志轮询（按需：自动化运行或弹窗打开才高频）----
const AUTO_FAST_MS = 2000;     // 弹窗打开：高频
const AUTO_IDLE_MS = 30000;    // 弹窗关闭：低频兜底（只为了右下角「自动监控中」提示）
function isAutoModalOpen() {
  const m = document.getElementById("autoModal");
  return !!m && m.classList.contains("show");
}
// 弹窗打开才高频；关着时降到 30 秒。
// 原先是 autoRunning || 弹窗打开 → 只要自动化在跑，哪怕弹窗关着也每 2 秒拉一次日志，
// 用户根本看不到那些日志，纯属空转打服务器。
function autoLogInterval() {
  return isAutoModalOpen() ? AUTO_FAST_MS : AUTO_IDLE_MS;
}
let autoLogGeneration = 0;   // 与 pollGeneration 同理：防止 kick 后出现两条并行的日志轮询链
let autoLogReqSeq = 0;       // 日志请求序号：丢弃旧响应，防止重复追加同一条日志
function scheduleAutoLog(gen) {
  if (_bldAuthLost) return;
  if (gen === undefined) {
    gen = ++autoLogGeneration;
  } else if (gen !== autoLogGeneration) {
    return;
  }
  pollAutoLog().finally(() => {
    if (_bldAuthLost || gen !== autoLogGeneration) return;
    autoLogTimer = setTimeout(() => scheduleAutoLog(gen), autoLogInterval());
  });
}
function startAutoLogPolling() {
  if (autoLogTimer) return;
  scheduleAutoLog();
}
// 打开弹窗时立即拉一次，避免最多等 IDLE_POLL_MS
function kickAutoLogPoll() {
  autoLogGeneration++;
  if (autoLogTimer) { clearTimeout(autoLogTimer); autoLogTimer = null; }
  scheduleAutoLog();
}
function stopAutoLogPolling() {
  autoLogGeneration++;   // 让在飞的一轮不再续期
  if (autoLogTimer) { clearTimeout(autoLogTimer); autoLogTimer = null; }
}
async function pollAutoLog() {
  // 页面隐藏/登录失效时不发请求；由 scheduleAutoLog 负责下一次续期
  if (pageHidden || _bldAuthLost) return;
  const gen = autoLogGeneration;
  const seq = ++autoLogReqSeq;
  const after = autoLogLastId;
  try {
    const r = await fetch("/api/auto/log?after=" + after);
    if (!r.ok) return;
    const d = await r.json();
    // kick/重新打开后旧请求可能晚到：代次或游标变了都不能再应用。
    if (gen !== autoLogGeneration || seq !== autoLogReqSeq || after !== autoLogLastId) return;
    if (typeof d.last_id === "number") autoLogLastId = d.last_id;
    autoRunning = !!d.running;
    applyAutoPaused(d.paused, d.pause_reason);
    if (d.logs && d.logs.length) appendAutoLogs(d.logs);
  } catch (e) { /* 轮询失败忽略 */ }
}
function appendAutoLogs(logs) {
  const el = document.getElementById("autoLog");
  if (!el) return;
  // 用户往上翻看历史日志时不要被轮询强行拽回底部
  const stickBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
  const frag = document.createDocumentFragment();
  for (const l of logs) {
    const div = document.createElement("div");
    div.style.color = l.level === "error" ? "#ff7b72" : l.level === "warn" ? "#d29922" : "#9da7b3";
    div.textContent = `[${l.ts}] ${l.msg}`;
    frag.appendChild(div);
  }
  el.appendChild(frag);
  // 限制 DOM 数量，避免长时运行后卡顿
  while (el.childNodes.length > 300) el.removeChild(el.firstChild);
  if (stickBottom) el.scrollTop = el.scrollHeight;
}
function updateAutoRunIndicator() {
  const pill = document.getElementById("autoRunPill");
  const txt = document.getElementById("autoRunText");
  if (pill) {
    pill.classList.toggle("running", autoRunning && !autoPaused);
    pill.classList.toggle("err", autoPaused);
  }
  if (txt) txt.textContent = autoPaused ? "已暂停" : (autoRunning ? "运行中" : "空闲");
}
function applyAutoPaused(paused, reason) {
  const next = !!paused;
  const changed = autoPaused !== next;
  autoPaused = next;
  autoPauseReason = reason || "";
  updateAutoRunIndicator();
  updateAutoFloat();
  if (changed) renderAutoStatusBox(autoUpList.length, autoNewTotal());
}
function updateAutoFloat() {
  const f = document.getElementById("autoFloat");
  if (!f) return;
  f.style.display = (autoRunning || autoPaused) ? "flex" : "none";
  const dot = document.getElementById("autoFloatDot");
  const txt = document.getElementById("autoFloatText");
  if (dot) {
    dot.classList.toggle("running", autoRunning && !autoPaused);
    dot.classList.toggle("err", autoPaused);
  }
  if (txt) txt.textContent = autoPaused ? "自动监控已暂停" : "自动下载中";
}
function clearAutoLog() {
  const el = document.getElementById("autoLog");
  if (el) el.innerHTML = "";
  showToast("已清空当前显示；完整历史请通过「导出」下载日志文件");
}
async function exportAutoLog() {
  // 通过 fetch 下载服务端日志文件，确保走 fetch 包装器注入 token
  try {
    const resp = await fetch("/api/auto/log/export");
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const blob = new Blob([await resp.text()], { type: "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "auto_log.txt";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    showToast("已导出自动下载日志", "ok");
  } catch (e) {
    showToast("导出失败: " + (e.message || e), "err");
  }
}
// 监控UP主头像兜底：老数据没有 face 字段时用免登录的 /api/up_card 补，
// 与常用UP主列表同一接口；每轮最多 6 个，失败冷却 24 小时。
let _autoFaceRetryAt = {};
async function refillAutoFaces() {
  const now = Date.now();
  const missing = autoUpList.filter((u) => {
    if (u.face) return false;
    return now >= (_autoFaceRetryAt[u.uid] || 0);
  }).slice(0, 6);
  if (!missing.length) return;
  let changed = false;
  for (const u of missing) {
    try {
      const resp = await fetch("/api/up_card?mid=" + encodeURIComponent(u.uid));
      if (!resp.ok) { _autoFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000; continue; }
      const d = await resp.json();
      if (d.ok && d.face && /^https?:\/\//i.test(d.face)) {
        u.face = d.face;
        if (!u.name && d.name) u.name = d.name;
        changed = true;
      } else {
        _autoFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000;
      }
    } catch (e) {
      _autoFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000;
    }
  }
    if (changed) {
      renderAutoList();
      // 头像补齐是展示数据，不该把保存按钮标成「有未保存改动」；
      // 若用户当前没有其它未保存修改，直接静默回写服务端避免每次打开都重拉。
      if (!autoUidsDirty) {
        fetch("/api/config", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ auto_uids: autoUpList }),
        }).catch(() => {});
      }
    }
}

// 自动下载顶部状态胶囊：与网盘同步/直播录制同一套 status-pill 规格。
function autoNewTotal() {
  let total = 0;
  for (const u of autoUpList) {
    const st = autoStatus[String(u.uid)] || {};
    if (st.has_new && u.enabled !== false) total += st.count;
  }
  return total;
}
function renderAutoStatusBox(upCount, newTotal) {
  const box = document.getElementById("autoStatusBox");
  if (!box) return;
  const cfg = (typeof dlPrefs === "object" && dlPrefs) ? dlPrefs : null;
  const pill = (text, cls) => `<span class="status-pill${cls ? " " + cls : ""}"><i class="dot"></i>${escapeHtml(text)}</span>`;
  const autoOn = !!document.getElementById("autoScheduleToggle")?.checked;
  const pendingPill = autoPaused
    ? pill("暂停中，未检查", "off")
    : (newTotal > 0 ? pill(`${newTotal} 个待下载`, "ok") : pill("暂无新内容"));
  box.innerHTML = [
    pill(`监控 ${upCount} 个`, "idle"),
    autoPaused ? pill("已暂停 · 登录失效", "err")
      : (autoOn ? pill("定时检查已开启", "ok") : pill("定时检查已关闭")),
    pendingPill,
  ].join("");
}

function renderAutoList() {
  const el = document.getElementById("autoUpList");
  if (!el) return;
  if (!autoUpList.length) {
    el.innerHTML = `<div class="live-empty">暂无监控 UP 主。在上方输入 UID 或主页链接添加。</div>`;
    renderAutoStatusBox(0, 0);
    const moreBtn = document.getElementById("autoUpMore");
    if (moreBtn) {
      moreBtn.classList.remove("visible");
      moreBtn.textContent = "更多";
    }
    return;
  }
  let newTotal = 0;
  el.innerHTML = autoUpList.map(u => {
    const uid = String(u.uid);
    const enabled = u.enabled !== false;
    const st = autoStatus[uid] || {};
    if (st.has_new && enabled) newTotal += st.count;
    const init = escapeHtml((u.name || "?").slice(0, 1));
    const avatar = u.face
      ? `<img class="au-avatar" src="${escapeAttr(avatarImageUrl(u.face, 160) || u.face)}" alt="" onerror="var p=this.nextElementSibling;if(p){this.style.display='none';p.style.display='flex';}else{this.style.visibility='hidden';}"><span class="au-avatar" style="display:none;align-items:center;justify-content:center;background:#fb7299;color:#fff;font-size:11px;">${init}</span>`
      : `<span class="au-avatar" style="display:flex;align-items:center;justify-content:center;background:#fb7299;color:#fff;font-size:11px;">${init}</span>`;
    // 「录直播」开关：仅当该 UP 在这轮直播状态里正在录制或用户勾选时点亮。
    // 用独立按钮而不是整行点击 —— 整行点击已用于开关「监控」，
    // 两者语义完全不同，混在一起会误触。
    const _sess = liveSessionByMid[uid];
    const recording = !!(_sess && (_sess.status === "recording" || _sess.status === "reconnecting"));
    const liveOn = !!(u.live_record);
    const liveDot = `<span class="au-live-dot" aria-hidden="true"></span>`;
    const liveBtn = liveOn
      ? `<button class="au-live on${recording ? " rec" : ""}" onclick="event.stopPropagation(); toggleLiveRecord('${escapeAttr(uid)}')"
                 title="${recording ? "正在录制，点击停止" : "已开启自动录播，点击关闭"}">
           ${liveDot}录播
         </button>`
      : `<button class="au-live" onclick="event.stopPropagation(); toggleLiveRecord('${escapeAttr(uid)}')"
                 title="开启后该 UP 开播会自动录制">
           ${liveDot}录播
         </button>`;
    // 方案 B：头像 + 昵称紧凑胶囊；不显示新内容数字角标。
    const titleText = (u.name ? (u.name + " ") : "") + "UID:" + uid;
    return `<div class="auto-up-item${enabled ? " checked" : ""}" onclick="toggleAutoUp('${escapeAttr(uid)}')" title="${escapeAttr(titleText)}">
      ${avatar}
      ${liveBtn}
      <button type="button" class="au-remove" onclick="event.stopPropagation(); removeAutoUp('${escapeAttr(uid)}')" title="移出列表" aria-label="移除 ${escapeAttr(u.name || ("UID:" + uid))}"><svg class="i"><use href="#ic-x"/></svg></button>
    </div>`;
  }).join("");
  // 汇总信息统一放到顶部 sync-status 胶囊区（与网盘同步/直播录制同一个展示位置）
  renderAutoStatusBox(autoUpList.length, newTotal);
  // 折叠/展开：判断是否超过两行，决定「更多」按钮显隐
  const moreBtn = document.getElementById("autoUpMore");
  if (moreBtn) {
    if (el.classList.contains("expanded")) {
      moreBtn.classList.add("visible");
      moreBtn.textContent = "收起";
    } else {
      const overflow = el.scrollHeight > el.clientHeight + 1;
      moreBtn.classList.toggle("visible", overflow);
      moreBtn.textContent = "更多";
    }
  }
}

function toggleAutoUpExpand() {
  const el = document.getElementById("autoUpList");
  if (!el) return;
  el.classList.toggle("expanded");
  const moreBtn = document.getElementById("autoUpMore");
  if (!moreBtn) return;
  if (el.classList.contains("expanded")) {
    moreBtn.classList.add("visible");
    moreBtn.textContent = "收起";
  } else {
    const overflow = el.scrollHeight > el.clientHeight + 1;
    moreBtn.classList.toggle("visible", overflow);
    moreBtn.textContent = "更多";
  }
}
// 监控列表是否有未保存改动。
// 勾选/取消/移除/全选反选/加录播 都只改内存，必须点「保存设置」才落库 ——
// 这样误点可以取消，不会一碰就永久改了服务器配置。
let autoUidsDirty = false;

// 标记有未保存改动，并在弹窗里提示（同时把保存按钮高亮，让用户知道要点它）
function markAutoUidsDirty() {
  autoUidsDirty = true;
  const btn = document.querySelector("#autoModal .btn-primary[onclick='saveAutoAdvanced()']");
  if (btn && !btn.dataset.dirty) {
    btn.dataset.dirty = "1";
    btn.dataset.origText = btn.textContent;
    btn.textContent = "保存设置 ●";
  }
}

// 清掉脏标记（保存成功后调用）
function clearAutoUidsDirty() {
  autoUidsDirty = false;
  const btn = document.querySelector("#autoModal .btn-primary[onclick='saveAutoAdvanced()']");
  if (btn && btn.dataset.dirty) {
    btn.textContent = btn.dataset.origText || "保存设置";
    delete btn.dataset.dirty;
    delete btn.dataset.origText;
  }
}

async function saveAutoCutoffDate() {
  const input = document.getElementById("autoCutoffDate");
  const val = input ? input.value : "";
  try {
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_cutoff_date: val }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || d.ok === false) showToast(d.error || "保存起始日期失败", "err");
  } catch (e) { showToast("保存起始日期失败：" + e.message, "err"); }
}
async function toggleAutoSchedule() {
  const toggle = document.getElementById("autoScheduleToggle");
  const sel = document.getElementById("autoIntervalSel");
  const enabled = toggle ? toggle.checked : false;
  if (sel) sel.disabled = !enabled;
  // 顶部胶囊要立刻反映"已开启/已关闭"，否则要点开弹窗才更新
  renderAutoStatusBox(autoUpList.length, autoNewTotal());
  try {
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_schedule_enabled: enabled }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || d.ok === false) {
      if (toggle) toggle.checked = !enabled;
      if (sel) sel.disabled = enabled;
      renderAutoStatusBox(autoUpList.length, autoNewTotal());
      showToast(d.error || "保存定时检查开关失败", "err");
    }
  } catch (e) {
    if (toggle) toggle.checked = !enabled;
    if (sel) sel.disabled = enabled;
    renderAutoStatusBox(autoUpList.length, autoNewTotal());
    showToast("保存定时检查开关失败：" + e.message, "err");
  }
}
async function saveAutoInterval() {
  const sel = document.getElementById("autoIntervalSel");
  const val = sel ? parseInt(sel.value, 10) : 1800;
  try {
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ auto_interval: val }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok || d.ok === false) showToast(d.error || "保存检查间隔失败", "err");
  } catch (e) { showToast("保存检查间隔失败：" + e.message, "err"); }
}
// 保存自动化高级设置：风控冷却 / 每轮最多提交 / 完成通知 企业微信 webhook
async function saveAutoAdvanced() {
  const cdEl = document.getElementById("autoCooldown");
  const blEl = document.getElementById("autoBatchLimit");
  const nuEl = document.getElementById("autoNotifyUrls");
  const cooldown = cdEl && cdEl.value ? Math.max(0, parseInt(cdEl.value, 10) || 0) : 0;
  const batchLimit = blEl && blEl.value.trim() !== "" ? parseInt(blEl.value, 10) : 5;
  if (!(batchLimit >= 1 && batchLimit <= 50)) {
    showToast("每轮最多提交需为 1~50 个", "warn");
    if (blEl) { try { blEl.focus(); } catch (e) {} }
    return;
  }
  const wecom_webhook = nuEl ? (nuEl.value || "").trim() : "";
  try {
    // 监控列表（auto_uids）也在这里一并提交：勾选/反选/移除/加录播 都只改内存，
    // 由这一次保存统一落库。原先各操作各存一次，误点即永久生效、且无法撤销。
    const r = await fetch("/api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        auto_cooldown_minutes: cooldown,
        auto_batch_limit: batchLimit,
        wecom_webhook,
        auto_uids: autoUpList,
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok && d.ok !== false) {
      clearAutoUidsDirty();
      const btn = document.querySelector("#autoModal .btn-primary[onclick='saveAutoAdvanced()']");
      if (btn) {
        const old = btn.dataset.origText || "保存设置";
        btn.textContent = "已保存";
        setTimeout(() => { btn.textContent = old; }, 1500);
      }
      // 保存后让自动化状态与勾选一致（取消监控的 UP 不该再显示「未下载 N」）
      if (typeof autoStatus === "object") autoStatus = {};
      autoStatusAt = 0;   // 同时清节流时间戳，否则 5 分钟内再开弹窗不会重新拉状态
    } else {
      showToast(d.error || "保存失败，请检查后重试", "err");
    }
  } catch (e) { showToast("保存失败：" + e.message, "err"); }
}
async function toggleAutoUp(uid) {
  const u = autoUpList.find(u => String(u.uid) === String(uid));
  if (u) {
    u.enabled = u.enabled === false ? true : false;
  }
  markAutoUidsDirty();
  renderAutoList();
}
async function removeAutoUp(uid) {
  const idx = autoUpList.findIndex(u => String(u.uid) === String(uid));
  if (idx < 0) return;
  const u = autoUpList[idx] || {};
  const label = u.name || ("UID:" + uid);
  // 二次确认（用站内弹窗，不走浏览器原生 confirm）：移出监控列表会同时丢掉
  // 这条的两项设置 ——「enabled」（是否参与自动下载）与「live_record」
  // （是否开播自动录），且没有撤销入口。逐条列出会失去什么，避免误以为
  // 只是从列表里"隐藏"一行。
  const lines = [];
  if (u.enabled !== false) lines.push("不再自动检查 / 下载他的新投稿与动态");
  if (u.live_record) lines.push("不再自动录制他的直播");
  const ok = await askConfirm({
    title: "移出监控列表",
    message: `确定把 ${label} 移出监控列表吗？`,
    lines,
    foot: "已下载的文件不受影响。",
    okText: "移出",
    danger: true,
  });
  if (!ok) return;
  autoUpList.splice(idx, 1);
  markAutoUidsDirty();
  renderAutoList();
}
async function enableAllAutoUp() {
  const allEnabled = autoUpList.every(u => u.enabled !== false);
  autoUpList.forEach(u => u.enabled = !allEnabled);
  markAutoUidsDirty();
  renderAutoList();
}
async function manualAutoCheck() {
  const btn = document.getElementById("autoCheckBtn");
  if (btn) { btn.textContent = "检查中..."; btn.disabled = true; }
  try {
    const resp = await fetch("/api/auto/check", { method: "POST" });
    const d = await resp.json().catch(() => ({}));
    if (!resp.ok || d.ok === false) {
      showToast(d.error || ("检查失败（HTTP " + resp.status + "）"), "err");
      if (btn) { btn.textContent = "立即检查"; btn.disabled = false; }
      return;
    }
    if (btn) { btn.textContent = "已触发"; setTimeout(() => { if (btn) { btn.textContent = "立即检查"; btn.disabled = false; } }, 2000); }
  } catch (e) {
    showToast("检查失败：" + e.message, "err");
    if (btn) { btn.textContent = "立即检查"; btn.disabled = false; }
  }
}

// 账号设置弹窗：B站扫码登录 与 面板登录账号密码 合并在同一弹窗内。
function openAccountModal() {
  clearPwdForm();
  document.getElementById("accountModal").classList.add("show");
}
// 登录态真正失效（expired）时提示用户重新扫码；带去重，避免每 5 分钟复检反复打扰。
// 仅处理 expired（登录态失效）；blocked/error 是风控或网络问题，重新扫码无效，不提示。
function autoOpenCookieOnProblem() {
  if (window.__cookieExpiredPrompted) return;
  window.__cookieExpiredPrompted = true;
  showToast("B站登录已过期，请在「设置 → 账号设置」重新扫码登录", "warn");
}
function closeAccountModal() {
  const m = document.getElementById("accountModal");
  if (m) m.classList.remove("show");
}

/* ===== 备份 / 导入 =====
   导出：GET /api/backup/export?include_history=1 → 下载成 .json 文件
   导入：读本地文件 → POST /api/backup/import → 展示 applied/skipped */
async function exportBackup() {
  const statusEl = document.getElementById("backupStatus");
  const includeHistory = !!(document.getElementById("backupIncludeHistory") || {}).checked;
  if (statusEl) statusEl.textContent = "正在导出…";
  try {
    const q = includeHistory ? "?include_history=1" : "";
    const resp = await fetch("/api/backup/export" + q);
    if (!resp.ok) {
      const e = await resp.json().catch(() => ({}));
      if (statusEl) statusEl.textContent = "导出失败：" + (e.error || ("HTTP " + resp.status));
      return;
    }
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    const ts = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
    a.href = url;
    a.download = `bili-backup-${ts}.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    if (statusEl) statusEl.textContent = "已导出：" + a.download;
  } catch (e) {
    if (statusEl) statusEl.textContent = "导出出错：" + (e.message || e);
  }
}

async function importBackup(input) {
  const statusEl = document.getElementById("backupStatus");
  const file = input && input.files && input.files[0];
  if (!file) return;
  try {
    const text = await file.text();
    let payload;
    try {
      payload = JSON.parse(text);
    } catch (e) {
      if (statusEl) statusEl.textContent = "文件不是合法 JSON";
      input.value = "";
      return;
    }
    if (!payload || payload.kind !== "bili-downloader-backup") {
      if (statusEl) statusEl.textContent = "不是本应用的备份文件";
      input.value = "";
      return;
    }
    const ok = await askConfirm({
      title: "导入备份",
      message: "确定导入这份备份吗？",
      lines: [
        "导出时间：" + (payload.exported_at || "未知"),
        "下载记录：" + (payload.history_count ? (payload.history_count + " 条") : "不含"),
        "设置项：" + Object.keys(payload.app_config || {}).length + " 项",
      ],
      foot: "设置会被覆盖为备份里的值；下载记录按 BV号/动态号去重追加，不会删除现有记录。",
      okText: "导入",
      danger: false,
    });
    if (!ok) { input.value = ""; return; }
    if (statusEl) statusEl.textContent = "正在导入…";
    const resp = await fetch("/api/backup/import", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ backup: payload }),
    });
    const d = await resp.json().catch(() => ({}));
    if (d.ok) {
      const parts = [];
      if (d.applied && d.applied.length) parts.push("已应用：" + d.applied.join("、"));
      if (d.skipped && d.skipped.length) parts.push("跳过：" + d.skipped.join("、"));
      if (statusEl) statusEl.textContent = parts.join("；") || "导入完成";
      await askNotice({ message: "导入完成，建议重启服务让全部设置生效。" });
    } else {
      if (statusEl) statusEl.textContent = "导入失败：" + (d.error || ("HTTP " + resp.status));
    }
  } catch (e) {
    if (statusEl) statusEl.textContent = "导入出错：" + (e.message || e);
  } finally {
    input.value = "";
  }
}

function updateCookieStatus() {
  const statusEl = document.getElementById("cookieStatus");
  const txt = document.getElementById("cookieStatusText");
  if (!statusEl || !txt) return;
  if (serverHasCookie) {
    // 已扫码登录，等待 verifyCookie 给结论
    if (statusEl.dataset.state === "empty" || !statusEl.dataset.state) {
      statusEl.dataset.state = "checking";
      txt.textContent = "已登录·验证中";
    }
  } else {
    statusEl.dataset.state = "empty";
    txt.textContent = "未登录";
  }
}

async function verifyCookie() {
  const statusEl = document.getElementById("cookieStatus");
  const txt = document.getElementById("cookieStatusText");
  if (!statusEl || !txt) return;
  statusEl.dataset.state = "checking";
  txt.textContent = "验证中...";
  try {
    const resp = await fetch("/api/check_cookie", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // 后端统一使用服务端保存的扫码登录态校验
      body: JSON.stringify({}),
    });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const d = await resp.json();
    if (d.has_sessdata !== undefined) serverHasCookie = !!d.has_sessdata;
    if (d.login) {
      statusEl.dataset.state = "ok";
      txt.textContent = "已登录";
      // 登录重新有效后，重置"已因失效弹过窗"标记，允许下次过期再自动弹
      window.__cookieExpiredPrompted = false;
      window.__biliExpired = false;  // 解除前端 B站接口门禁
    } else if (d.reason === "empty") {
      statusEl.dataset.state = "empty";
      txt.textContent = "未登录";
    } else if (d.reason === "expired") {
      // 真正登录态失效（B站返回未登录）→ 拦截 B站接口 + 提示重新扫码
      statusEl.dataset.state = "warn";
      txt.textContent = "登录已过期，请重新扫码";
      window.__biliExpired = true;
      autoOpenCookieOnProblem();
    } else if (d.reason === "blocked") {
      // 风控/网络受限，并非登录过期 —— 放行 + 警告，绝不设 __biliExpired
      statusEl.dataset.state = "warn";
      txt.textContent = "验证受限（风控/网络），功能仍可用，稍后重试";
    } else {
      // reason === "error" 等请求异常：放行 + 警告，不误报过期、不拦接口
      statusEl.dataset.state = "checking";
      txt.textContent = "已登录（验证受限，功能仍可用）";
    }
  } catch (e) {
    // 网络异常时退回"已登录但未验证"的提示，不误报过期
    if (serverHasCookie) {
      statusEl.dataset.state = "checking";
      txt.textContent = "已登录（验证失败）";
    } else {
      statusEl.dataset.state = "empty";
      txt.textContent = "未登录";
    }
  }
}
