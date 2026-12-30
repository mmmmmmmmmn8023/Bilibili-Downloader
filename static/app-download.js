// ==================== 下载 ====================

// 「下载到本地」：自动触发与任务面板手动按钮共用
const localSaveTriggered = new Set();
const _localSaveRequesting = new Set();
const _localSaveQueue = [];
let _localSaveTimer = null;

function _triggerBrowserDownload(url, filename) {
  try {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename || "";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { try { a.remove(); } catch (e) {} }, 1000);
  } catch (e) {}
}

function _drainLocalSaveQueue() {
  if (_localSaveTimer) return;
  const next = _localSaveQueue.shift();
  if (!next) return;
  _triggerBrowserDownload(next.url, next.name);
  _localSaveTimer = setTimeout(() => {
    _localSaveTimer = null;
    _drainLocalSaveQueue();
  }, 1200);
}

async function requestLocalSave(taskId, manual) {
  taskId = String(taskId || "").trim();
  if (!taskId || _localSaveRequesting.has(taskId)) return false;
  _localSaveRequesting.add(taskId);
  try {
    const resp = await fetch("/api/local_dl/prepare", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task_id: taskId }),
    });
    const d = await resp.json().catch(() => ({}));
    if (!resp.ok || !d.ok) {
      showToast(d.error || "本地暂存已清理，请点「重试」重新下载", "warn");
      return false;
    }
    _localSaveQueue.push({ url: location.origin + d.url, name: d.name });
    if (manual || _localSaveQueue.length <= 1) {
      showToast(d.mode === "zip"
        ? "已打包 zip，正在保存到本机（完整传完后服务器暂存自动删除）"
        : "正在保存到本机（完整传完后服务器暂存自动删除）", "ok");
    }
    _drainLocalSaveQueue();
    return true;
  } catch (e) {
    showToast("获取本地下载链接失败：" + (e && e.message ? e.message : "网络异常"), "err");
    return false;
  } finally {
    _localSaveRequesting.delete(taskId);
  }
}

function checkDownloadType(label, isCharge, silent, force) {
  // 下载类型过滤：权威来自服务端配置（dlPrefs），localStorage 只作离线兜底。
  // force=true 表示用户已在确认框里选了「仍要下载」，直接放行。
  // 注意：本函数必须保持同步（13 处调用依赖返回值），所以这里不弹确认框，
  // 「是否仍要下载」的询问由调用方（downloadVideo / downloadDynamic）负责。
  if (force) return true;
  const types = _dlTypes();
  if (isCharge && !types.includes("充电专属")) return false;
  if (isCharge) return true;
  if (!types.includes(label)) return false;
  return true;
}

// 类型被禁止时的询问框：允许用户「仍要下载」绕过本次限制。
// 返回 true = 用户选择仍要下载；false = 放弃。
// 服务端的手动下载接口不校验 download_types（只有自动下载才校验），
// 所以这里放行后确实能下下来。
async function askForceDownload(label) {
  return await askConfirm({
    title: "该类型已被禁止下载",
    message: `"${label}" 当前不在允许下载的类型里。`,
    foot: "选择「仍要下载」只对这一次生效；想永久启用请到「下载设置 → 下载类型」勾选。",
    okText: "仍要下载",
    danger: true,
  });
}

// 动态视频下载时，folder 命名模板的 dynType 取值（与 dy-type 显示一致）
function getFolderDynType(v) {
  const lbl = getDynTypeLabel(v);
  if (lbl === "转发") return "转发";
  if (lbl === "动态视频") return "动态视频";
  return "普通视频"; // 投稿视频动态 / 视频Tab 投稿视频
}

// 冻结当前 UP 主上下文（名称 / UID / 视频列表快照）。
// 「批量下载」「下载全部」这类任务会跨多次 await 提交，期间用户可能切到
// 另一个 UP 主并改写 currentData；如果每次提交都重读 currentData，会把后几条
// 任务错标成新 UP 主（目录、历史、任务列表的 UP 名/UID 全跟着变）。
function snapshotOwner() {
  const cd = (typeof currentData !== "undefined") ? currentData : null;
  const u = (cd && cd.user) ? cd.user : null;
  return {
    name: (u && u.name) ? String(u.name) : "未知UP主",
    uid: (u && u.uid != null) ? String(u.uid) : "",
    videos: (cd && Array.isArray(cd.videos)) ? cd.videos : [],
  };
}

async function downloadVideo(bvid, title, username, silent, page, dynType, source = null, favName = "", owner = null, videoOwnerUid = null) {
  const ownerCtx = owner || snapshotOwner();
  const inflightKey = "v:" + bvid + (page ? "#P" + page : "");
  if (dlInflightKeys.has(inflightKey)) {
    if (!silent) showToast("正在提交下载请求，请稍候…", "info");
    return false;
  }
  dlInflightKeys.add(inflightKey);
  try {
    let isCharge = false;
    if (ownerCtx.videos && ownerCtx.videos.length) {
      const v = ownerCtx.videos.find(x => x.bvid === bvid);
      if (v) isCharge = v.charge_only;
    }
    if (!checkDownloadType("投稿视频", isCharge, silent)) {
      // 静默模式（批量/自动）直接拒绝；用户手动点下载时给「仍要下载」的机会
      if (silent) return false;
      if (!(await askForceDownload(isCharge ? "充电专属" : "投稿视频"))) return false;
    }
    username = username || ownerCtx.name;
    try {
      // 分P下载在任务标题里带 [P{n}]，否则面板里多个分P任务标题完全一样无法区分
      const _baseTitle = title || (typeof videoTitleById !== "undefined" && videoTitleById[bvid]) || bvid;
      const taskTitle = page ? `${_baseTitle} [P${page}]` : title;
      // 收藏夹/稍后再看/我的：当前页面可能还停留在某个 UP 主页，ownerCtx.uid 是那个 UP 的；
      // 归属必须用视频真实作者 owner_mid，否则下载历史会把视频记到当前浏览的 UP 名下。
      const payload = { bvid, title: taskTitle, username, uid: videoOwnerUid || ownerCtx.uid, qn: getVideoQn(), self_name: (typeof selfInfo !== "undefined" && selfInfo.name) ? selfInfo.name : "",
        task_label: (dynType === "动态视频" ? "动态视频" : (dynType === "转发" ? "转发" : "投稿视频")),
        target: (typeof getDownloadTarget === "function" ? getDownloadTarget() : "server") };
      if (dynType) payload.dynType = dynType;
      if (source) { payload.source = source; payload.self_name = selfInfo.name || "我"; }
      if (source === "favorites") { payload.fav_name = favName || ""; }
      if (page) payload.page = page;
      const resp = await fetch("/api/download/video", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
      if (data.error) {
        if (silent) { dlSubmitFailedKeys.add(inflightKey); showToast("下载失败：" + data.error, "err"); }
        else await askNotice({ message: data.error });
        return false;
      }
      if (data.already_active) {
        // 后端已有同目标的进行中任务（重复提交/请求中断后重试）
        if (data.task_id) taskItemMap[data.task_id] = { type: "video", id: bvid, title: taskTitle, page: page || 0, target: payload.target };
        if (!silent) showToast("该内容正在下载中，已跳过重复提交", "warn");
        toggleDownloadPanel(true);
        startPolling();
        return false;
      }
      if (data.already_downloaded) {
        // 已下载过，标记并刷新列表；按分P下载时服务端匹配的是 bvid#P，本地也按分P粒度标
        markDownloaded("0", page ? bvid + "#P" + page : bvid);
        rerenderCurrentTab();
        return false;
      }
      // 记录任务ID→项目映射，下载成功后才标记
      if (data.task_id) {
        taskItemMap[data.task_id] = { type: "video", id: bvid, title: taskTitle, page: page || 0, target: payload.target };
      }
      if (!silent && payload.target === "local") showToast("已提交「下载到本机」：服务器准备完成后自动保存到当前浏览器", "info");
      toggleDownloadPanel(true);
      startPolling();
      return true;
    } catch (e) {
      if (silent) { dlSubmitFailedKeys.add(inflightKey); showToast("下载请求失败: " + e.message, "err"); }
      else await askNotice({ message: "下载请求失败: " + e.message });
      return false;
    }
  } finally {
    dlInflightKeys.delete(inflightKey);
  }
}

// 下载动态。第一个参数可以是动态对象（批量下载等内部调用），
// 也可以是动态 id 字符串（卡片 onclick 只传 id，避免把整包 JSON 塞进 HTML 属性）。
async function downloadDynamic(dynamic, silent, page, owner = null) {
  if (typeof dynamic === "string") {
    const resolved = dynById[dynamic];
    if (!resolved) {
      await askNotice({ message: "动态数据已失效，请刷新后重试" });
      return false;
    }
    dynamic = resolved;
  }
  if (!dynamic || typeof dynamic !== "object") {
    await askNotice({ message: "动态数据已失效，请刷新后重试" });
    return false;
  }
  // 链接直达结果的动态自带 _owner（真实作者）；普通页面仍用当前 UP 上下文。
  const ownerCtx = owner || dynamic._owner || snapshotOwner();
  const inflightKey = "d:" + String(dynamic.id || dynamic.bvid || "") + (page ? "#P" + page : "");
  if (dlInflightKeys.has(inflightKey)) {
    if (!silent) showToast("正在提交下载请求，请稍候…", "info");
    return false;
  }
  dlInflightKeys.add(inflightKey);
  try {
    // 映射到下载类型标签（联合投稿为独立下载分类，和 TAB 栏筛选胶囊一致）
    const label = getDynDownloadLabel(dynamic);
    if (!checkDownloadType(label, dynamic.charge_only, silent)) {
      if (silent) return false;
      if (!(await askForceDownload(dynamic.charge_only ? "充电专属" : label))) return false;
    }
    const username = ownerCtx.name;
    try {
      // 动态视频分P下载：只给下发给后端的副本标题加 [P{n}] 用于任务面板区分，
      // 不修改原始 dynamic 对象（dynById 仍保持原样）。图文/文字动态没有 page，不受影响。
      let dynForPayload = dynamic;
      if (page) {
        const _base = String(dynamic.title || "").trim()
          || String(dynamic.text || "").trim().slice(0, 30)
          || String(dynamic.id || "");
        dynForPayload = Object.assign({}, dynamic, { title: `${_base} [P${page}]` });
      }
      const payload = { dynamic: dynForPayload, username, uid: ownerCtx.uid, qn: getVideoQn(), self_name: (typeof selfInfo !== "undefined" && selfInfo.name) ? selfInfo.name : "",
        task_label: (typeof getDynTypeLabel === "function" ? getDynTypeLabel(dynamic) : ""),
        target: (typeof getDownloadTarget === "function" ? getDownloadTarget() : "server") };
      if (page) payload.page = page;
      const resp = await fetch("/api/download/dynamic", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
      if (data.error) {
        if (silent) { dlSubmitFailedKeys.add(inflightKey); showToast("下载失败：" + data.error, "err"); }
        else await askNotice({ message: data.error });
        return false;
      }
      if (data.already_active) {
        if (data.task_id) taskItemMap[data.task_id] = { type: "dynamic", id: dynamic.id, bvid: dynamic.bvid || "0", title: dynamic.title || dynamic.text?.slice(0, 30), page: page || 0, target: payload.target };
        if (!silent) showToast("该内容正在下载中，已跳过重复提交", "warn");
        toggleDownloadPanel(true);
        startPolling();
        return false;
      }
      if (data.already_downloaded) {
        // 服务端按「动态 id 或 bvid 任一命中」判定已下载（视频 Tab 下载过/自动下载只写视频历史时
        // 会命中 bvid），本地必须把两个键都标上，否则切到视频 Tab / 我的视图仍显示可下载。
        // 带 page 时服务端判的是「动态id#P / bvid#P」，本地也按分P粒度标，避免把未下载的分P
        // 整体标成已下载。
        if (page) {
          markDownloaded(dynamic.id + "#P" + page,
                         dynamic.bvid ? dynamic.bvid + "#P" + page : "0");
        } else {
          markDownloaded(dynamic.id, dynamic.bvid || "0");
        }
        rerenderCurrentTab();
        return false;
      }
      // 记录任务ID→项目映射，下载成功后才标记
      if (data.task_id) {
        taskItemMap[data.task_id] = { type: "dynamic", id: dynamic.id, bvid: dynamic.bvid || "0", title: dynamic.title || dynamic.text?.slice(0, 30), page: page || 0 };
      }
      toggleDownloadPanel(true);
      startPolling();
      return true;
    } catch (e) {
      if (silent) { dlSubmitFailedKeys.add(inflightKey); showToast("下载请求失败: " + e.message, "err"); }
      else await askNotice({ message: "下载请求失败: " + e.message });
      return false;
    }
  } finally {
    dlInflightKeys.delete(inflightKey);
  }
}

// ==================== 多P（分P）弹窗 + 多P检测 ====================
// 卡片标题/动态对象的缓存，避免在 onclick 里传递含引号的字符串
const videoTitleById = {};
// 渲染卡片时记下 {title, username, dynType, source, favName}，分P弹窗里下载时复用，
// 避免「我的」页面分P下载丢来源/收藏夹、标题或归属取错 UP 主
const videoMetaById = {};
const dynById = {};
const videoById = {};
// 分P信息缓存：{bvid: {count, pages, title}}（来自 /api/video_page_counts 批量或 /api/video_pages 单条）
const pageDataCache = {};

// 分P弹窗里的下载入口：复用卡片渲染时记录的元信息
function downloadVideoPage(bvid, page) {
  const m = videoMetaById[bvid] || {};
  const pageArg = page || undefined;
  return downloadVideo(bvid, m.title || videoTitleById[bvid], m.username, false, pageArg,
    m.dynType, m.source || null, m.favName || "", m.owner || null, m.ownerUid || null);
}

// 打开分P弹窗：优先用缓存，否则拉取 /api/video_pages
async function openPagesModal(kind, key, bvid) {
  const overlay = document.getElementById("pagesModal");
  const body = document.getElementById("pagesModalBody");
  const titleEl = document.getElementById("pagesModalTitle");
  if (!overlay || !body) return;
  const cached = pageDataCache[bvid];
  if (cached && cached.pages && cached.pages.length > 1) {
    titleEl.textContent = "分P · " + (cached.title || bvid);
    renderPagesModal(body, kind, key, bvid, cached);
    overlay.classList.add("show");
    return;
  }
  body.innerHTML = '<div class="pages-loading">加载分P中…</div>';
  titleEl.textContent = "分P · " + (videoTitleById[bvid] || bvid);
  overlay.classList.add("show");
  try {
    const resp = await fetch("/api/video_pages?bvid=" + encodeURIComponent(bvid));
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const data = await resp.json();
    if (data.error) { body.innerHTML = '<div class="pages-err">' + escapeHtml(data.error) + "</div>"; return; }
    if (!data.pages || data.pages.length <= 1) {
      body.innerHTML = '<div class="pages-err">该视频为单P，无需展开</div>';
      return;
    }
    pageDataCache[bvid] = data;
    titleEl.textContent = "分P · " + (data.title || bvid);
    renderPagesModal(body, kind, key, bvid, data);
  } catch (e) {
    body.innerHTML = '<div class="pages-err">加载失败：' + escapeHtml(e.message) + "</div>";
  }
}

function closePagesModal() {
  const overlay = document.getElementById("pagesModal");
  if (overlay) overlay.classList.remove("show");
}

function renderPagesModal(body, kind, key, bvid, data) {
  const rows = data.pages.map((p) => {
    const pageNum = Number(p.page) || 0;
    const dur = p.duration ? formatDuration(p.duration) : "";
    const part = p.part || ("P" + pageNum);
    const dlOnclick = kind === "v"
      ? `downloadVideoPage(${jsAttr(bvid)}, ${pageNum})`
      : `downloadDynamicPage(${jsAttr(key)}, ${pageNum})`;
    return `<div class="pages-row">
      <span class="pages-idx">P${pageNum}</span>
      <span class="pages-name">${escapeHtml(part)}</span>
      <span class="pages-dur">${dur}</span>
      <button class="btn-download-sm" onclick='${dlOnclick}'>下载此集</button>
    </div>`;
  }).join("");
  const allOnclick = kind === "v"
    ? `downloadVideoPage(${jsAttr(bvid)})`
    : `downloadDynamicPage(${jsAttr(key)}, 0)`;
  body.innerHTML =
    `<div class="pages-head">共 ${data.pages.length} 集 · <button class="btn-download-sm" onclick='${allOnclick}'>下载全部</button></div>` + rows;
}

// 渲染列表后调用：批量探测当前可见视频是否为多P，仅对多P显示 分P 按钮
async function revealMultiP() {
  const btns = Array.from(document.querySelectorAll(".btn-pages[data-bvid]"));
  if (btns.length === 0) return;
  const toFetch = [];
  for (const btn of btns) {
    const bvid = btn.getAttribute("data-bvid");
    const info = pageDataCache[bvid];
    if (info && info.count != null) {
      btn.style.display = info.count > 1 ? "" : "none";
    } else {
      btn.style.display = "none";
      if (bvid && toFetch.indexOf(bvid) === -1) toFetch.push(bvid);
    }
  }
  if (toFetch.length === 0) return;
  try {
    const resp = await fetch("/api/video_page_counts?bvids=" + encodeURIComponent(toFetch.join(",")));
    const data = await resp.json();
    const map = data.bvids || {};
    for (const btn of btns) {
      const bvid = btn.getAttribute("data-bvid");
      const info = map[bvid];
      if (info && info.count != null) {
        pageDataCache[bvid] = info;
        btn.style.display = info.count > 1 ? "" : "none";
      } else {
        // 单P 或 解析失败：缓存为单P，避免重复请求
        pageDataCache[bvid] = { count: 1, pages: [] };
        btn.style.display = "none";
      }
    }
  } catch (e) {
    // 请求失败：保持隐藏即可
  }
}

async function downloadDynamicPage(dynId, page) {
  const d = dynById[dynId];
  if (!d) { await askNotice({ message: "动态数据已失效，请刷新列表后再试" }); return; }
  await downloadDynamic(d, false, page || null);
}

// ==================== 复选框/全选 ====================

// 同步单卡的选中高亮：复选框状态变化时给 .card 加/去 selected 类。
// 复选框是用户唯一能看到的「选没选」信号，卡片一多就难以确认，
// 整卡描边能让当前选择范围一眼可见。
function onVideoCheck(bvid, checked) {
  if (checked) {
    selectedVideos.add(bvid);
  } else {
    selectedVideos.delete(bvid);
  }
  // 事件源不可靠（全选/程序化修改也会走到这），统一按当前集合刷新对应卡片
  document.querySelectorAll(`#content .video-card[data-bvid="${CSS.escape(bvid)}"]`)
    .forEach((c) => c.classList.toggle("selected", checked));
  updateSelectAllCheckbox();
  updateSelectedCount();
}

function onDynamicCheck(dyid, checked) {
  if (checked) {
    selectedDynamics.add(dyid);
  } else {
    selectedDynamics.delete(dyid);
  }
  document.querySelectorAll(`#content .dynamic-card[data-dyid="${CSS.escape(dyid)}"]`)
    .forEach((c) => c.classList.toggle("selected", checked));
  updateSelectAllCheckbox();
  updateSelectedCount();
}

function toggleSelectAll(checked) {
  if (currentTab === "videos") {
    const videos = currentData.videos || [];
    if (checked) {
      // 全选未下载的视频。
      // 必须同时检查「下载类型开关」：以前只判 downloaded，于是「充电专属」这类
      // 在下载设置里被禁用的类型也会被全选上，用户再点「批量下载」才被静默跳过，
      // 表现为「勾上了却什么都没下」，且勾选框还留在界面上。
      // 这里用 silent=true 静默判断（不弹 alert），与 batchDownload 的预过滤口径一致。
      const _loc = typeof isLocalDownloadMode === "function" && isLocalDownloadMode();
      videos.forEach(v => {
        if (!_loc && (v.downloaded || isDownloadedCheck("0", v.bvid))) return;
        if (!checkDownloadType("投稿视频", !!v.charge_only, true)) return;
        selectedVideos.add(v.bvid);
      });
    } else {
      // 只取消当前页可见项；其它页的选中由「已选 N 个」如实反映，可再逐个取消
      videos.forEach(v => selectedVideos.delete(v.bvid));
    }
  } else {
    // 全选只作用于当前筛选类型下可见的动态（选了"充电专属"就只全选充电专属）
    let dynamics = currentData.dynamics || [];
    if (dynTypeFilter !== "全部") {
      dynamics = dynamics.filter(d => dynMatchesFilter(d, dynTypeFilter));
    }
    if (checked) {
      dynamics.forEach(d => {
        if (!["video", "image", "text", "article"].includes(d.type)) return;
        if ((typeof isLocalDownloadMode !== "function" || !isLocalDownloadMode()) && (d.downloaded || isDownloadedCheck(d.id, d.bvid))) return;
        // 同上：按该条动态实际归属的下载类型判断是否允许
        // （getDynDownloadLabel 与卡片徽章、下载时的判定同源，充电专属优先级最高）
        if (!checkDownloadType(getDynDownloadLabel(d), !!d.charge_only, true)) return;
        selectedDynamics.add(d.id);
      });
    } else {
      // 只取消当前筛选视图中可见的动态；其它页的选中保留
      dynamics.forEach(d => selectedDynamics.delete(d.id));
    }
  }
  rerenderCurrentTab();
}

function updateSelectAllCheckbox() {
  const cb = document.getElementById("selectAllCheckbox");
  if (!cb) return;
  // downloadable 的口径必须与 toggleSelectAll 完全一致（都要排除「下载设置里被禁的类型」）。
  // 否则这里把充电专属算进 downloadable，而全选时又不勾它，
  // every() 恒为 false → 全选框永远显示未选中/半选，用户以为全选没生效。
  const _loc = typeof isLocalDownloadMode === "function" && isLocalDownloadMode();
  if (currentTab === "videos") {
    const downloadable = (currentData.videos || []).filter(v =>
      (_loc || (!v.downloaded && !isDownloadedCheck("0", v.bvid)))
      && checkDownloadType("投稿视频", !!v.charge_only, true));
    cb.checked = downloadable.length > 0 && downloadable.every(v => selectedVideos.has(v.bvid));
    cb.indeterminate = !cb.checked && downloadable.some(v => selectedVideos.has(v.bvid));
  } else {
    let dyns = currentData.dynamics || [];
    if (dynTypeFilter !== "全部") {
      dyns = dyns.filter(d => dynMatchesFilter(d, dynTypeFilter));
    }
    const downloadable = dyns.filter(d =>
      ["video","image","text","article"].includes(d.type)
      && (_loc || (!d.downloaded && !isDownloadedCheck(d.id, d.bvid)))
      && checkDownloadType(getDynDownloadLabel(d), !!d.charge_only, true));
    cb.checked = downloadable.length > 0 && downloadable.every(d => selectedDynamics.has(d.id));
    cb.indeterminate = !cb.checked && downloadable.some(d => selectedDynamics.has(d.id));
  }
}

function updateSelectedCount() {
  const el = document.getElementById("selectedCount");
  const n = (currentTab === "videos") ? selectedVideos.size : selectedDynamics.size;
  if (el) el.textContent = n > 0 ? `已选 ${n} 个` : "";
  // 「批量下载」按钮：没有任何勾选时置为禁用。
  // 以前按钮始终可点，点了才弹「请先勾选…」，是一种"先让用户犯错再纠正"的交互；
  // 直接从禁用态表达「现在没什么可批量的」，用户一眼就能看出还差一步勾选。
  // 这里同时是唯一的状态同步点：勾选/取消勾选、全选、切换 Tab、下载完成清除勾选
  // 都会走到本函数，因此不必在别处重复设置。
  const btn = document.getElementById("batchBtn");
  if (btn) {
    // 正在提交时 batchDownload 会把 btn.disabled 置 true 并改写文案，
    // 此时不要被勾选状态覆盖回去（否则提交过程中按钮会重新变为可点）。
    if (!btn.dataset.submitting) btn.disabled = n === 0;
  }
}

// ==================== 批量下载（仅勾选项）====================

async function batchDownload() {
  if (!currentData) return;
  const btn = document.getElementById("batchBtn");
  // 同样冻结当前 UP 主上下文：批量提交是异步的，中途切换 UP 主不能让任务归属串号。
  const owner = snapshotOwner();

  if (currentTab === "videos") {
    // 获取勾选的视频：优先从全局对象缓存取，支持跨页勾选后一次批量下载
    let videos = [];
    for (const bvid of selectedVideos) {
      const v = videoById[bvid] || (currentData.videos || []).find(x => x.bvid === bvid);
      if (v) videos.push(v);
    }
    if (videos.length === 0) {
      await askNotice({ message: "请先勾选要下载的视频！" });
      return;
    }
    // 按下载设置预过滤，被禁止的静默跳过并计数（避免逐条弹窗）
    let skipped = 0;
    videos = videos.filter(v => {
      if (checkDownloadType("投稿视频", !!v.charge_only, true)) return true;
      skipped++; return false;
    });
    if (videos.length === 0) {
      await askNotice({ message: `勾选的视频均被下载设置禁止下载（共 ${skipped} 条，可在下载设置里修改）` });
      return;
    }
    btn.dataset.submitting = "1";   // 提交期间锁定，避免 updateSelectedCount 把它解禁
    btn.disabled = true;
    btn.textContent = "提交中...";
    toggleDownloadPanel(true);
    startPolling();
    // 并发提交：一次性全部提交到后端，真正下载并发由服务端 max_concurrent 控制（不再逐条 sleep 1s 串行）
    const BATCH = 10;
    for (let i = 0; i < videos.length; i += BATCH) {
      const chunk = videos.slice(i, i + BATCH);
      btn.textContent = `提交中... (${Math.min(i + BATCH, videos.length)}/${videos.length})`;
      await Promise.all(chunk.map(v => downloadVideo(v.bvid, v.title, undefined, true, undefined, getFolderDynType(v), null, "", owner)));
      chunk.forEach(v => {
        const key = "v:" + v.bvid;
        if (!dlSubmitFailedKeys.has(key)) selectedVideos.delete(v.bvid); // 提交失败的保留勾选，改好设置后可直接重试
        dlSubmitFailedKeys.delete(key);
      });
    }
    if (skipped > 0) await askNotice({
      title: "部分内容已跳过",
      message: `已跳过 ${skipped} 条被禁止下载的视频。`,
      foot: "如需下载这些类型，可在「下载设置」里修改。",
    });
  } else {
    // 获取勾选的动态：从全局对象缓存取，支持跨页勾选后一次批量下载
    let dynamics = [];
    for (const id of selectedDynamics) {
      const d = dynById[id] || (currentData.dynamics || []).find(x => x.id === id);
      if (d) dynamics.push(d);
    }
    if (dynamics.length === 0) {
      await askNotice({ message: "请先勾选要下载的动态！" });
      return;
    }
    // 按下载设置预过滤，被禁止的静默跳过并计数（避免逐条弹窗）
    let skipped = 0;
    dynamics = dynamics.filter(d => {
      const label = getDynDownloadLabel(d);
      if (checkDownloadType(label, !!d.charge_only, true)) return true;
      skipped++; return false;
    });
    if (dynamics.length === 0) {
      await askNotice({ message: `勾选的动态均被下载设置禁止下载（共 ${skipped} 条，可在下载设置里修改）` });
      return;
    }
    btn.dataset.submitting = "1";   // 提交期间锁定，避免 updateSelectedCount 把它解禁
    btn.disabled = true;
    btn.textContent = "提交中...";
    toggleDownloadPanel(true);
    startPolling();
    // 并发提交：一次性全部提交到后端，真正下载并发由服务端 max_concurrent 控制（不再逐条 sleep 1s 串行）
    const BATCH = 10;
    for (let i = 0; i < dynamics.length; i += BATCH) {
      const chunk = dynamics.slice(i, i + BATCH);
      btn.textContent = `提交中... (${Math.min(i + BATCH, dynamics.length)}/${dynamics.length})`;
      await Promise.all(chunk.map(d => downloadDynamic(d, true, null, owner)));
      chunk.forEach(d => {
        const key = "d:" + String(d.id || d.bvid || "");
        if (!dlSubmitFailedKeys.has(key)) selectedDynamics.delete(d.id);
        dlSubmitFailedKeys.delete(key);
      });
    }
    if (skipped > 0) await askNotice({
      title: "部分内容已跳过",
      message: `已跳过 ${skipped} 条被禁止下载的动态。`,
      foot: "如需下载这些类型，可在「下载设置」里修改。",
    });
  }

  // 提交结束：解除锁定，交回 updateSelectedCount 按「是否还有勾选」决定禁用态
  delete btn.dataset.submitting;
  btn.textContent = "批量下载";
  rerenderCurrentTab();     // 内部会调用 updateSelectedCount，勾选清空后按钮自动变灰
  updateSelectedCount();
}

// ==================== 下载全部（分批 100 条，逐次推进）====================
// 按钮文案为「下载全部」；点开弹窗按「下载全部 · UP昵称」展示范围选择。

// 打开范围选择弹窗：只列出「下载设置里允许的类型」+「全部」。
function downloadAllDynamics() {
  if (!currentUid) {
    askNotice({ message: "请先搜索一个UP主" });
    return;
  }
  const group = document.getElementById("dlAllScopeGroup");
  if (!group) return;
  const titleEl = document.getElementById("dlAllModalTitle");
  if (titleEl) {
    const upName = (currentData && currentData.user && currentData.user.name) ? String(currentData.user.name) : "UP主";
    titleEl.innerHTML = '<svg class="i"><use href="#ic-folder"/></svg>下载全部 · ' + escapeHtml(upName);
  }
  const types = _dlTypes();
  // 「全部」始终可选；单类型只展示下载设置允许的那些，
  // 避免用户选了某类型后才发现被禁用（那是"看起来能点、点了没用"）。
  const scopes = ["全部"].concat(DYN_CATEGORIES.filter(t => types.includes(t)));
  // 默认选中当前筛选胶囊对应的类型（用户多半想下正在看的那一类）
  const preset = (dynTypeFilter && dynTypeFilter !== "全部" && scopes.includes(dynTypeFilter))
    ? dynTypeFilter : "全部";
  group.innerHTML = scopes.map((s) => {
    const checked = s === preset ? " checked" : "";
    const active = s === preset ? " active" : "";
    const tip = s === "全部" ? "全部内容" : `仅${s}`;
    return `<label class="dyn-scope-item${active}">
      <input type="radio" name="dlAllScope" value="${escapeAttr(s)}"${checked}
             onchange="onDlAllScopeChange(this)">
      <span>${escapeHtml(tip)}</span>
    </label>`;
  }).join("");
  document.getElementById("dlAllModal").classList.add("show");
}

function onDlAllScopeChange(radio) {
  const group = document.getElementById("dlAllScopeGroup");
  if (!group) return;
  group.querySelectorAll(".dyn-scope-item").forEach((el) => el.classList.remove("active"));
  if (radio && radio.closest(".dyn-scope-item")) radio.closest(".dyn-scope-item").classList.add("active");
}

function closeDlAllModal() {
  const m = document.getElementById("dlAllModal");
  if (m) m.classList.remove("show");
}

function confirmDlAllScope() {
  const picked = document.querySelector('input[name="dlAllScope"]:checked');
  if (!picked) {
    showToast("请先选择下载范围", "warn");
    return;
  }
  const scope = picked.value || "全部";
  closeDlAllModal();
  downloadAllByScope(scope);
}

// 按指定范围执行：scope="全部" 表示不筛，否则只下该类型。
// 判定复用 dynMatchesFilter —— 与 TAB 筛选胶囊、服务端 dtype 过滤同一套逻辑。
async function downloadAllByScope(scope) {
  if (!currentUid) {
    await askNotice({ message: "请先搜索一个UP主" });
    return;
  }
  // 固定发起时的 UP 主身份：汇总和提交期间用户可能切到别的 UP 主，
  // 不能再用 currentUid / currentData 现取，否则会把新 UP 主的动态混进来、
  // 或把任务记到新 UP 主名下（目录/历史/任务面板全错）。
  const owner = snapshotOwner();
  const uidAtStart = owner.uid || String(currentUid);
  const btn = document.getElementById("downloadAllBtn");
  if (!btn || btn.disabled) return;
  btn.dataset.busy = "1";
  btn.disabled = true;

  const scopeFilter = scope || "全部";
  const scopeText = scopeFilter === "全部" ? "全部内容" : `「${scopeFilter}」`;

  // 1) 从第 1 页开始汇总，直到凑满 100 条未下载的或翻完
  btn.textContent = "汇总中...";
  const todo = [];
  const seenIds = new Set();  // 去重：防止深页被服务端钳制后重复收集同一页
  let skipped = 0;      // 被下载设置禁用的条数
  let outOfScope = 0;   // 不属于当前范围的条数（与 skipped 分开统计，避免提示数字混淆）
  let exhausted = false;
  let page = 1;
  try {
    while (todo.length < 100) {
      const url = `/api/dynamics?uid=${encodeURIComponent(uidAtStart)}&page=${page}`;
      const resp = await fetch(url);
      const data = await resp.json();
      if (data.error) throw new Error(data.error);
      const dyns = data.dynamics || [];
      if (dyns.length === 0) { exhausted = true; break; }
      // 服务端在深页会把 page 钳回能提供的最后一页：如果实际页码 < 请求页码，说明已到缓冲上限，
      // 继续请求只会反复拿到同一页，必须停下避免重复收集。
      const servedPage = Number(data.page) || page;
      const clamped = servedPage < page;
      for (const d of dyns) {
        if (todo.length >= 100) break;
        if (!d.id || seenIds.has(d.id)) continue;
        seenIds.add(d.id);
        if (!["video", "image", "text", "article"].includes(d.type)) continue;
        if (scopeFilter !== "全部" && !dynMatchesFilter(d, scopeFilter)) { outOfScope++; continue; }
        if ((typeof isLocalDownloadMode !== "function" || !isLocalDownloadMode())
            && (d.downloaded || isDownloadedCheck(d.id, d.bvid)
                || (d.type === "video" && isDownloadedCheck("0", d.bvid)))) continue;
        const label = getDynDownloadLabel(d);
        if (!checkDownloadType(label, !!d.charge_only, true)) { skipped++; continue; }
        todo.push(d);
      }
      if (clamped && page > 1) break;
      if (!data.has_more) { exhausted = true; break; }
      if (page >= 60) break;
      page++;
    }
  } catch (e) {
    await askNotice({ message: "获取动态列表失败: " + e.message });
    btn.disabled = false; delete btn.dataset.busy; btn.textContent = "下载全部";
    return;
  }

  if (todo.length === 0) {
    const scopePrefix = scopeFilter === "全部" ? "该UP的全部内容" : `该UP的${scopeText}内容`;
    if (exhausted) {
      if (skipped > 0) await askNotice({ message: `${scopePrefix}均已被下载或被下载设置跳过（${skipped} 条）` });
      else if (outOfScope > 0 && scopeFilter !== "全部") await askNotice({ message: `该UP没有可下载的${scopeText}内容（其余 ${outOfScope} 条不在所选范围内）` });
      else await askNotice({ message: `${scopePrefix}均已下载` });
    } else {
      await askNotice({ message: `未找到未下载的${scopeText}（已搜 ${page} 页，${skipped} 条被跳过）` });
    }
    btn.disabled = false; delete btn.dataset.busy; btn.textContent = "下载全部";
    return;
  }
  const okStart = await askConfirm({
    title: "下载全部 · " + owner.name,
    message: `将下载该UP的${scopeText}共 ${todo.length} 条未下载内容，确认开始？`,
    lines: skipped > 0 ? [`其中 ${skipped} 条会按「下载设置」被跳过`] : [],
    foot: "这批任务会进入下载队列，可在右侧「下载任务」里查看进度。",
    okText: "开始下载",
  });
  if (!okStart) {
    btn.disabled = false; delete btn.dataset.busy; btn.textContent = "下载全部";
    return;
  }

  // 3) 逐条下载
  toggleDownloadPanel(true);
  startPolling();
  // 分批并发提交（真正并发由服务端 max_concurrent 控制），
  // 不再逐条 sleep 1 秒：100 条会白等 100 秒才能全部提交完
  const ALL_BATCH = 10;
  let failedCount = 0;
  for (let i = 0; i < todo.length; i += ALL_BATCH) {
    const chunk = todo.slice(i, i + ALL_BATCH);
    btn.textContent = `下载中... (${Math.min(i + ALL_BATCH, todo.length)}/${todo.length})`;
    await Promise.all(chunk.map(d => downloadDynamic(d, true, null, owner)));
    chunk.forEach(d => {
      const key = "d:" + String(d.id || d.bvid || "");
      if (dlSubmitFailedKeys.has(key)) failedCount++;
      dlSubmitFailedKeys.delete(key);
    });
  }
  btn.disabled = false; delete btn.dataset.busy; btn.textContent = "下载全部";
  rerenderCurrentTab();
  // 站内提示弹窗，替代原生 alert（主题一致、不阻塞渲染）
  await askNotice({
    title: "下载已提交",
    message: `已触发下载 ${todo.length - failedCount} 条${scopeText}。`,
    lines: (skipped > 0 ? [`另跳过 ${skipped} 条被禁止下载的（可在下载设置里修改）`] : [])
      .concat(failedCount > 0 ? [`其中 ${failedCount} 条提交失败（见顶部提示）`] : []),
  });
}
