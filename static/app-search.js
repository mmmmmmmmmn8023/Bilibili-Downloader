// ==================== 搜索 ====================

let _searchTimer = null;  // 0.5s 防抖，避免快速连击搜索
let directLinkMode = false; // 链接直达结果渲染动态卡时隐藏筛选栏/复选框/分页
// 请求序号：翻页/切筛选连点时丢弃过期响应，避免慢请求覆盖新页面
let dynReqSeq = 0;
let videoReqSeq = 0;
let searchSeq = 0;      // 搜索请求序号：快速连续搜索时丢弃过期响应

// 从输入里提取 UID：纯数字，或 space.bilibili.com/123 之类的主页链接。
// 规则必须与服务端 BilibiliAPI.parse_uid 保持一致，否则前端放行、后端报错。
async function doSearch() {
  // 先清掉上一次防抖，再校验输入；否则清空输入后旧的定时器仍会执行旧查询。
  if (_searchTimer) { clearTimeout(_searchTimer); _searchTimer = null; }
  const input = document.getElementById("searchInput");
  const query = input.value.trim();
  if (!query) {
    await askNotice({ message: "请输入 UP 主 UID、主页链接或昵称" });
    return;
  }
  // 不再强制要求 UID / 链接格式：不是这两种就按「昵称」搜索。
  // 原来这里直接拦下来提示"只能填 UID 或主页链接"，把按名字找人的需求挡在门外。
  _searchTimer = setTimeout(() => {
    _searchTimer = null;
    searchByQuery(query);
  }, 500);
}

// 渲染「按昵称搜索」的候选 UP 主列表。
// 每项点击后以该 UID 重新搜索，走的是与直接填 UID 完全相同的流程，
// 因此后续的视频/动态/下载逻辑不需要任何特殊处理。
function renderUserCandidates(keyword, candidates) {
  const content = document.getElementById("content");
  if (!content) return;
  const rows = candidates.map((u) => {
    const uid = String(u.uid || "");
    const name = escapeHtml(u.name || ("UID:" + uid));
    const init = escapeHtml((u.name || "?").slice(0, 1));
    const _faceSrc = thumbUrl(u.face, 160) || u.face || "";
    const avatar = u.face
      ? `<img class="uc-avatar" src="${escapeAttr(_faceSrc)}" alt="" loading="lazy"
              onerror="this.style.display='none';var p=this.nextElementSibling;if(p)p.style.display='flex';">
         <span class="uc-avatar uc-avatar-fb" style="display:none;">${init}</span>`
      : `<span class="uc-avatar uc-avatar-fb">${init}</span>`;
    // 粉丝数/投稿数：接口偶尔缺字段，缺了就不显示，不留 "undefined"
    const meta = [];
    if (u.fans) meta.push(`粉丝 ${fmtCount(u.fans)}`);
    if (u.videos) meta.push(`投稿 ${fmtCount(u.videos)}`);
    const metaHtml = meta.length ? `<span class="uc-meta">${meta.join(" · ")}</span>` : "";
    const signHtml = u.sign ? `<div class="uc-sign">${escapeHtml(u.sign)}</div>` : "";
    return `<div class="uc-item" onclick='searchByQuery(${jsAttr(uid)})' title="点击查看 ${escapeAttr(u.name || uid)}">
      ${avatar}
      <div class="uc-body">
        <div class="uc-top"><span class="uc-name">${name}</span>${metaHtml}</div>
        <div class="uc-uid">UID: ${escapeHtml(uid)}</div>
        ${signHtml}
      </div>
      <button class="btn-favup" onclick='event.stopPropagation();addUp(${jsAttr(uid)}, ${jsAttr(u.name || "")}, ${jsAttr(u.face || "")})'>收藏</button>
    </div>`;
  }).join("");
  content.innerHTML = `
    <div class="uc-head">
      按昵称「${escapeHtml(keyword)}」找到 ${candidates.length} 个 UP 主，点击选择：
    </div>
    <div class="uc-list">${rows}</div>
  `;
}

// 大数字缩写：12345 → 1.2万，便于在候选行里显示粉丝数
function fmtCount(n) {
  const v = Number(n) || 0;
  if (v >= 100000000) return (v / 100000000).toFixed(1).replace(/\.0$/, "") + "亿";
  if (v >= 10000) return (v / 10000).toFixed(1).replace(/\.0$/, "") + "万";
  return String(v);
}

// 按 BV 号展示视频卡（搜索框直接填 BV 时走这条路径）。
// 不走 UP 主搜索流程：没有 UP 主信息、没有动态/分页，只把输入里的 BV 逐个取信息展示，
// 每张卡都能直接下载（复用 downloadVideo，与其它入口完全一致）。
let bvResultVideos = [];   // 当前 BV 结果集的镜像，供勾选/下载回调按 bvid 查找

// 新搜索/链接解析开始：立即作废旧翻页请求并清掉 UP 主上下文，
// 避免旧分页响应覆盖新页面、分页提示残留、以及“收藏当前”仍指向旧 UP 主。
function _invalidatePendingPager() {
  dynReqSeq++;
  videoReqSeq++;
  _setPagerLoading(false);
  _setPagerControlsDisabled(document.getElementById("content"), false);
  currentData = null;
  currentUid = "";
  if (typeof updateFavUpAddBtn === "function") updateFavUpAddBtn();
  if (typeof syncMonitorBtn === "function") syncMonitorBtn();
}

async function showVideosByBvids(bvids) {
  const seq = ++searchSeq;
  document.getElementById("userCard").style.display = "none";
  document.getElementById("tabs").style.display = "none";
  const content = document.getElementById("content");
  content.innerHTML = `
    <div class="loading">
      <div class="spinner"></div>
      正在获取 ${bvids.length} 个视频信息…
    </div>
  `;
  try {
    const url = `/api/video_infos?bvids=${encodeURIComponent(bvids.join(","))}`;
    const resp = await fetch(url);
    const data = await resp.json();
    if (seq !== searchSeq) return;
    if (data.error && !(data.infos && data.infos.length)) {
      content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }
    const infos = data.infos || [];
    const missing = data.missing || [];
    bvResultVideos = infos;
    // 同步「已下载」本地索引用的状态：后端已带回 downloaded 字段，这里直接采用
    content.innerHTML = renderBvCards(infos, missing, bvids.length);
    // 顺序：内容渲染完再探测多P，让「分P」按钮按实际情况出现
    queueMicrotask(revealMultiP);
  } catch (e) {
    if (seq !== searchSeq) return;
    content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>获取失败: ${escapeHtml(e.message)}</div></div>`;
  }
}

// 渲染 BV 结果卡片。结构刻意与 renderVideos 的卡片保持一致，
// 这样样式完全复用，不引入新的 CSS。
function renderBvCards(infos, missing, requestedCount) {
  const head = `<div class="uc-head">识别到 ${requestedCount} 个 BV 号，成功获取 ${infos.length} 个${missing.length ? `，失败 ${missing.length} 个` : ""}</div>`;
  if (!infos.length) {
    const list = missing.map((b) => `<code>${escapeHtml(b)}</code>`).join("、");
    return head + `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div>
      <div>没能获取到任何视频信息${list ? `<br><small style="color:var(--text-sub)">${list}</small>` : ""}<br>
      <small style="color:var(--text-sub)">请确认 BV 号是否正确、视频是否已删除或需要登录</small></div></div>`;
  }
  const cards = infos.map((v) => {
    const date = v.created ? new Date(v.created * 1000).toLocaleDateString("zh-CN") : "";
    videoTitleById[v.bvid] = v.title;
    const _ownerName = v.owner_name || "未知UP主";
    const _ownerUid = String(v.owner_mid || "");
    videoMetaById[v.bvid] = {
      title: v.title,
      username: _ownerName,
      dynType: "普通视频",
      ownerUid: _ownerUid,
    };
    videoById[v.bvid] = v;
    const isDl = v.downloaded || isDownloadedCheck("0", v.bvid);
    const _loc = isLocalDownloadMode();
    const dlBtn = (isDl && !_loc)
      ? `<button class="btn-download downloaded" disabled>已下载</button>`
      : `<button class="btn-download" title="${isDl ? "服务器已下载过，点此保存到当前设备" : ""}" onclick='downloadVideo(${jsAttr(v.bvid)}, ${jsAttr(v.title)}, ${jsAttr(_ownerName)}, false, undefined, "普通视频", null, "", null, ${jsAttr(_ownerUid)})'>下载</button>`;
    const direct = `<a class="btn-direct" href="https://www.bilibili.com/video/${encodeURIComponent(v.bvid)}" target="_blank" rel="noopener">直达</a>`;
    const pagesBtn = `<button class="btn-pages" style="display:none" data-bvid="${escapeAttr(v.bvid)}" data-kind="v" data-key="${escapeAttr(v.bvid)}" onclick='openPagesModal("v",${jsAttr(v.bvid)},${jsAttr(v.bvid)})'>分P</button>`;
    const dd = v.pages_count > 1 ? `<span class="dy-duration">${v.pages_count}P</span>` : "";
    const owner = v.owner_name
      ? `<div class="uc-uid">UP: ${escapeHtml(v.owner_name)}</div>` : "";
    return `
    <div class="card video-card ${selectedVideos.has(v.bvid) ? "selected" : ""}" data-bvid="${escapeAttr(v.bvid)}">
      <div class="check-col"></div>
      <div class="vc-cover-wrap">
        <img class="thumb" src="${escapeAttr(thumbUrl(v.cover, 320))}" alt="${escapeAttr(v.title)}" title="${escapeAttr(v.title)}" loading="lazy"
             onerror="this.style.opacity=0.3">
        ${dd}
      </div>
      <div class="info">
        <div class="dy-content"><div class="vtitle">${escapeHtml(v.title)}</div></div>
        ${owner}
        <div class="meta">
          <span><svg class="i"><use href="#ic-clock"/></svg>${formatDuration(v.duration)}</span>
          <span>${date}</span>
        </div>
        <div class="dy-actions">${pagesBtn}${direct}${dlBtn}</div>
      </div>
    </div>`;
  }).join("");
  const missNote = missing.length
    ? `<div class="uc-head" style="color:#f0883e">未获取到：${missing.map((b) => `<code>${escapeHtml(b)}</code>`).join("、")}</div>`
    : "";
  return head + missNote + `<div class="video-grid">${cards}</div>`;
}

// 从输入中提取 BV 号（与后端 BilibiliAPI.extract_bvids 同一规则）。
// 用途：搜索框里填 BV（单个或多个）时，直接出视频卡而不是走 UP 主搜索。
function extractBvids(text) {
  const out = [], seen = new Set();
  const re = /BV[1-9A-HJ-NP-Za-km-z]{10}/g;
  let m;
  const raw = String(text || "");
  while ((m = re.exec(raw)) !== null) {
    if (!seen.has(m[0])) { seen.add(m[0]); out.push(m[0]); }
  }
  return out;
}

// 核心搜索逻辑（输入框与「常用UP主」列表共用）
// 链接类输入判定：短链 / av号 / 动态链接。带 BV 的普通视频链接仍走原 extractBvids 快速路径。
function isLinkLikeQuery(text) {
  return /(?:b23\.tv|bili2233\.cn)\/|(?:^|[^a-z0-9])av\d{1,18}(?=$|[^a-z0-9])|(?:t\.bilibili\.com|bilibili\.com\/(?:opus|dynamic))\/\d+/i
    .test(String(text || ""));
}

// 链接解析直达（b23 短链 / av号 / 动态链接，可混含普通 BV/视频链接）。
async function showLinksByQuery(query) {
  const input = document.getElementById("searchInput");
  if (input) input.value = query;
  const seq = ++searchSeq;
  const content = document.getElementById("content");
  document.getElementById("userCard").style.display = "none";
  document.getElementById("tabs").style.display = "none";
  if (content) content.innerHTML = `<div class="loading"><div class="spinner"></div>正在解析链接…</div>`;
  try {
    const resp = await fetch("/api/resolve_links?q=" + encodeURIComponent(query));
    const data = await resp.json().catch(() => ({}));
    if (seq !== searchSeq) return;
    const bvids = Array.isArray(data.bvids) ? data.bvids : [];
    const dynamics = Array.isArray(data.dynamics) ? data.dynamics : [];
    if (!bvids.length && !dynamics.length) {
      if (content) content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error || "未识别到有效的链接")}</div></div>`;
      return;
    }
    if (bvids.length && !dynamics.length) {
      if (input) input.value = bvids.join(" ");
      await showVideosByBvids(bvids);
      return;
    }
    await showResolvedLinks(bvids, dynamics, data.errors || [], seq);
  } catch (e) {
    if (seq !== searchSeq) return;
    if (content) content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>链接解析失败: ${escapeHtml(e.message)}</div></div>`;
  }
}

// 同时含视频与动态链接（或仅动态链接）时的结果页：复用视频卡与动态卡组件。
async function showResolvedLinks(bvids, dynamics, errors, seq) {
  const content = document.getElementById("content");
  let infos = [], missing = [];
  const errs = Array.isArray(errors) ? errors.slice() : [];
  if (bvids.length) {
    try {
      const r = await fetch("/api/video_infos?bvids=" + encodeURIComponent(bvids.join(",")));
      const vd = await r.json();
      if (seq !== searchSeq) return;
      infos = vd.infos || [];
      missing = vd.missing || [];
      if (vd.error && !infos.length) errs.push(vd.error);
    } catch (e) {
      errs.push("获取视频信息失败: " + e.message);
    }
  }
  let videoHtml = "";
  if (bvids.length) {
    videoHtml = renderBvCards(infos, missing, bvids.length);
  }
  let dynHtml = "";
  if (dynamics.length) {
    for (const k of Object.keys(dynById)) delete dynById[k];
    selectedDynamics.clear();
    const counts = {};
    for (const d of dynamics) {
      d._owner = { name: d.owner_name || "未知UP主", uid: String(d.owner_uid || ""), videos: [] };
      const lbl = getDynTypeLabel(d);
      counts[lbl] = (counts[lbl] || 0) + 1;
    }
    dynTypeCounts = counts;
    dynTypeFilter = "全部";
    dynHasMore = false;
    dynLoaded = dynamics.length;
    dynFilteredLoaded = dynamics.length;
    currentDynPage = 1;
    directLinkMode = true;
    try {
      dynHtml = `<div class="uc-head">识别到 ${dynamics.length} 条动态</div>` + renderDynamics(dynamics);
    } finally {
      directLinkMode = false;
    }
  }
  const errHtml = errs.length
    ? `<div class="uc-head" style="color:#f0883e">未解析：${errs.map(escapeHtml).join("；")}</div>`
    : "";
  if (content) content.innerHTML = errHtml + videoHtml + dynHtml;
  queueMicrotask(revealMultiP);
}

async function searchByQuery(query) {
  _invalidatePendingPager();
  // 短链 / av号 / 动态链接 → 走后端解析（可混含 BV，也会一并解析）
  if (isLinkLikeQuery(query)) {
    await showLinksByQuery(query);
    return;
  }
  // 输入里含 BV 号 → 直接出视频卡（支持单个/多个，也可混着分享链接）。
  // 优先级放在 UID/昵称判定之前：BV 号是强特征，不存在歧义。
  const bvids = extractBvids(query);
  if (bvids.length) {
    const input0 = document.getElementById("searchInput");
    if (input0) input0.value = bvids.join(" ");
    await showVideosByBvids(bvids);
    return;
  }
  // 允许昵称：不再要求必须是 UID / 主页链接，非这两种格式由后端按名称搜索候选。
  const seq = ++searchSeq;
  document.getElementById("userCard").style.display = "none";
  document.getElementById("tabs").style.display = "none";
  document.getElementById("content").innerHTML = `
    <div class="loading">
      <div class="spinner"></div>
      正在搜索，请稍候...
    </div>
  `;

  try {
    const url = `/api/search?query=${encodeURIComponent(query)}`;
    const resp = await fetch(url);
    const data = await resp.json();
    if (seq !== searchSeq) return;

    // 按昵称搜索：后端返回候选列表而非某个 UP 主的详情。
    // 此时渲染选择列表，用户点一个再走正常流程（以该 uid 重新搜索）。
    if (data.mode === "user_candidates") {
      renderUserCandidates(data.keyword || query, data.candidates || []);
      return;
    }

    if (data.error) {
      document.getElementById("content").innerHTML = `
        <div class="empty"><div class="icon"><svg class="i"><use href="#ic-frown"/></svg></div><div>${escapeHtml(data.error)}</div></div>
      `;
      return;
    }

    currentData = data;
    // 让此前在途的翻页/搜索请求全部作废
    dynReqSeq++;
    videoReqSeq++;
    currentData.video_limited = data.video_limited || false;
    currentData.video_fallback = data.video_fallback || false;
    currentUid = data.user && data.user.uid ? String(data.user.uid) : "";
    videoTotal = data.video_total || data.videos.length;
    currentVideoPage = 1;
    videoPageCache = {};   // 新搜索重置视频页缓存，避免混入上一个UP主的数据
    // 动态分页状态初始化（首屏后端已拉好第1页）
    currentDynPage = 1;
    dynHasMore = !!data.dyn_has_more;
    dynLoaded = data.dyn_loaded || 0;
    dynImageText = data.dyn_image_text || 0;
    // 重新选择 UP 主后回到「全部动态」，不沿用之前的类型筛选
    dynTypeFilter = "全部";
    updateDynFilterState();   // 清掉会话存储/URL hash 里可能残留的筛选
    dynTypeCounts = data.dyn_type_counts || {};   // 整个缓冲的类型计数（筛选栏用）
    dynFilteredLoaded = dynLoaded;
    selectedVideos.clear();
    selectedDynamics.clear();
    // 新搜索清空旧 UP 主的对象缓存，避免跨 UP 取到旧数据；选中集同步清空
    for (const k of Object.keys(dynById)) delete dynById[k];
    for (const k of Object.keys(videoById)) delete videoById[k];
    for (const k of Object.keys(videoTitleById)) delete videoTitleById[k];
    for (const k of Object.keys(videoMetaById)) delete videoMetaById[k];
    for (const k of Object.keys(pageDataCache)) delete pageDataCache[k];
    renderUser(data.user, data.live);
    renderCounts(videoTotal, dynLoaded);
    document.getElementById("tabs").style.display = "flex";
    switchTab(currentTab);

    // 搜索成功后按当前 UP 主是否已收藏更新按钮
    updateFavUpAddBtn();

    // 如果有部分失败的警告，在顶部显示提示
    if (data.warnings && data.warnings.length > 0) {
      const warnDiv = document.createElement("div");
      warnDiv.style.cssText = "padding:10px 15px;margin:10px 0;border-radius:8px;background:#1c2128;border:1px solid #f0883e;color:#f0883e;font-size:13px;";
      warnDiv.innerHTML = `<b><svg class="i"><use href="#ic-alert"/></svg>部分功能受限：</b><br>${data.warnings.map(escapeHtml).join("<br>")}<br><br>建议在右上角扫码登录后重试。`;
      document.getElementById("content").insertBefore(warnDiv, document.getElementById("content").firstChild);
    }
  } catch (e) {
    if (seq !== searchSeq) return;
    document.getElementById("content").innerHTML = `
      <div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>请求失败: ${escapeHtml(e.message)}</div></div>
    `;
  }
}

// ==================== 常用UP主 ====================
// [{uid, name, face}]：以服务端库内的 fav_ups 为准（按账号隔离），
// 本地 localStorage 只做首屏缓存 —— 换浏览器/换设备登录同一账号，列表还在。
let favUps = [];
const FAV_UP_LIMIT = 30;

function readLocalFavUps() {
  try {
    const arr = JSON.parse(localStorage.getItem("bilibili_fav_ups") || "[]");
    return Array.isArray(arr) ? arr : [];
  } catch (e) {
    return [];
  }
}

// 常用UP主淘汰：优先移除 added_at 最早加入的；老数据没有时间戳时按原顺序从前淘汰。
function _trimFavUps(list) {
  if (!Array.isArray(list) || list.length <= FAV_UP_LIMIT) return list;
  const dropCount = list.length - FAV_UP_LIMIT;
  const dropIdx = list.map((u, idx) => ({ idx, ts: Number(u.added_at) || 0 }))
    .sort((a, b) => a.ts - b.ts || a.idx - b.idx)
    .slice(0, dropCount)
    .map((x) => x.idx);
  const drop = new Set(dropIdx);
  return list.filter((_, idx) => !drop.has(idx));
}

function normalizeFavUps(arr) {
  const out = (Array.isArray(arr) ? arr : [])
    .filter((u) => u && String(u.uid || "").trim())
    .map((u) => ({
      uid: String(u.uid),
      name: u.name || ("UID:" + u.uid),
      face: /^https?:\/\//i.test(u.face || "") ? u.face : "",
      added_at: Number(u.added_at) || 0,
    }));
  return _trimFavUps(out);
}

function loadFavUps() {
  favUps = normalizeFavUps(readLocalFavUps());
  renderFavUps();
  syncFavUpsFromServer();  // 异步：以服务端为准
}

async function syncFavUpsFromServer() {
  try {
    const resp = await fetch("/api/config");
    if (!resp.ok) return;
    const cfg = await resp.json();
    if (Array.isArray(cfg.fav_ups)) {
      favUps = normalizeFavUps(cfg.fav_ups);
      _lsSet("bilibili_fav_ups", JSON.stringify(favUps));
      renderFavUps();
    } else if (favUps.length) {
      // 老用户：服务端还没有这份列表，把本地已有的迁移上去
      persistFavUps();
    }
  } catch (e) {
    // 网络异常时继续用本地缓存
  }
  refillMissingFaces();
}

// 头像兜底：登录态失效时 get_user_info() 只给昵称没有头像，
// 用免登录的 /api/up_card 把缺口补回来。每轮最多 6 个，失败的冷却 24 小时。
let _favFaceRetryAt = {};
async function refillMissingFaces() {
  const now = Date.now();
  const missing = favUps.filter((u) => {
    if (u.face) return false;
    return now >= (_favFaceRetryAt[u.uid] || 0);
  }).slice(0, 6);
  if (!missing.length) return;
  let changed = false;
  for (const u of missing) {
    try {
      const resp = await fetch("/api/up_card?mid=" + encodeURIComponent(u.uid));
      if (!resp.ok) { _favFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000; continue; }
      const d = await resp.json();
      if (d.ok && d.face && /^https?:\/\//i.test(d.face)) {
        u.face = d.face;
        if (!u.name && d.name) u.name = d.name;
        changed = true;
      } else {
        _favFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000;
      }
    } catch (e) {
      _favFaceRetryAt[u.uid] = Date.now() + 24 * 3600 * 1000;
    }
  }
  if (changed) { renderFavUps(); persistFavUps(); }
}

// 列表变化后：本地缓存 + 上报服务端（失败不影响界面使用）
function persistFavUps() {
  const payload = normalizeFavUps(favUps);
  favUps = payload;
  try { localStorage.setItem("bilibili_fav_ups", JSON.stringify(payload)); } catch (e) {}
  fetch("/api/config", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ fav_ups: payload }),
  }).catch(() => {});
}

function renderFavUps() {
  const box = document.getElementById("favUpList");
  if (!box) return;
  if (!favUps.length) {
    box.innerHTML = `<span class="fav-up-empty">还没有收藏的UP主，搜索后点「收藏当前」即可加入</span>`;
    const moreEmpty = document.getElementById("favUpMore");
    if (moreEmpty) {
      moreEmpty.classList.remove("visible", "expanded");
      moreEmpty.textContent = "更多";
      moreEmpty.setAttribute("aria-expanded", "false");
    }
    updateFavUpAddBtn();
    if (typeof refreshSelfFavButtons === "function") refreshSelfFavButtons();
    return;
  }
  const items = favUps.map((u) => {
    const uid = String(u.uid);
    const init = (u.name || "?").slice(0, 1);
    const placeholder = `<span class="fav-up-avatar" style="display:${u.face ? "none" : "flex"};align-items:center;justify-content:center;background:#fb7299;color:#fff;font-size:12px;">${escapeHtml(init)}</span>`;
    const face = u.face
      ? `<img class="fav-up-avatar" src="${escapeAttr(avatarImageUrl(u.face, 160) || u.face)}" alt="" onerror="var p=this.nextElementSibling;if(p){this.style.display='none';p.style.display='flex';}else{this.style.visibility='hidden';}">` + placeholder
      : placeholder;
    const name = escapeHtml(u.name || ("UID:" + uid));
    return `<div class="fav-up-item" onclick='searchByQuery(${jsAttr(uid)})' title="${escapeAttr(u.name || ("UID:" + uid))}">
      ${face}
      <span class="fav-up-name">${name}</span>
      <button type="button" class="fav-up-del" onclick='event.stopPropagation();removeFavUp(${jsAttr(uid)})' title="移除" aria-label="移除 ${escapeAttr(u.name || ("UID:" + uid))}"><svg class="i"><use href="#ic-x"/></svg></button>
    </div>`;
  });
  box.innerHTML = items.join("");
  // 判断是否超过两行：折叠态下 scrollHeight > clientHeight 说明内容溢出，
  // 需要显示「更多」按钮；否则隐藏。展开态下始终显示「收起」。
  const moreBtn = document.getElementById("favUpMore");
  if (moreBtn) {
    if (box.classList.contains("expanded")) {
      moreBtn.classList.add("visible", "expanded");
      moreBtn.textContent = "收起";
      moreBtn.setAttribute("aria-expanded", "true");
    } else {
      const overflow = box.scrollHeight > box.clientHeight + 1;
      moreBtn.classList.toggle("visible", overflow);
      moreBtn.classList.remove("expanded");
      moreBtn.textContent = "更多";
      moreBtn.setAttribute("aria-expanded", "false");
    }
  }
  updateFavUpAddBtn();
  if (typeof refreshSelfFavButtons === "function") refreshSelfFavButtons();
}

function updateFavUpAddBtn() {
  const btn = document.getElementById("favUpAddBtn");
  if (!btn) return;
  const uid = String(currentUid || (currentData && currentData.user && currentData.user.uid) || "");
  const has = !!uid;
  btn.disabled = !has;
  const isFav = has && favUps.some((u) => String(u.uid) === uid);
  btn.classList.toggle("added", isFav);
  btn.innerHTML = `<svg class="i"><use href="#ic-star"/></svg>${isFav ? "已收藏" : "收藏当前"}`;
}

function toggleFavUpExpand() {
  const box = document.getElementById("favUpList");
  if (!box) return;
  box.classList.toggle("expanded");
  // 重算「更多/收起」按钮显隐
  const moreBtn = document.getElementById("favUpMore");
  if (box.classList.contains("expanded")) {
    if (moreBtn) {
      moreBtn.classList.add("visible", "expanded");
      moreBtn.textContent = "收起";
      moreBtn.setAttribute("aria-expanded", "true");
    }
  } else {
    const overflow = box.scrollHeight > box.clientHeight + 1;
    if (moreBtn) {
      moreBtn.classList.toggle("visible", overflow);
      moreBtn.classList.remove("expanded");
      moreBtn.textContent = "更多";
      moreBtn.setAttribute("aria-expanded", "false");
    }
  }
}

function addUp(uid, name, face) {
  uid = String(uid || "").trim();
  if (!uid) return;
  const existed = favUps.some((x) => String(x.uid) === uid);
  // 去重（按 uid）
  favUps = favUps.filter((x) => String(x.uid) !== uid);
  // 已收藏过 → 置顶（放到数组开头，列表顶部）；新收藏 → 置底（数组末尾）
  const entry = { uid, name: name || ("UID:" + uid), face: face || "", added_at: Date.now() };
  if (existed) {
    favUps.unshift(entry);
  } else {
    favUps.push(entry);
  }
  // 超出上限时按 added_at 淘汰最早加入的，不能直接掐掉数组头部
  // （重新置顶的作者会被 unshift 到头部，直接截头部会误删刚置顶的那位）。
  let evicted = "";
  if (favUps.length > FAV_UP_LIMIT) {
    const before = favUps.slice();
    favUps = _trimFavUps(favUps);
    const kept = new Set(favUps.map((x) => String(x.uid)));
    const dropped = before.filter((x) => !kept.has(String(x.uid)));
    evicted = dropped.map((x) => x.name || ("UID:" + x.uid)).join("、");
  }
  persistFavUps();
  renderFavUps();
  if (evicted) {
    showToast(`已收藏 ${name || uid}；超出 ${FAV_UP_LIMIT} 个上限，已移出最早收藏的 ${evicted}`, "warn");
  } else {
    showToast(existed ? "已置顶 · " + (name || ("UID:" + uid)) : "收藏成功 · " + (name || ("UID:" + uid)));
  }
}

function addCurrentUp() {
  if (!currentData || !currentData.user || !currentData.user.uid) {
    askNotice({ message: "请先搜索一个UP主" });
    return;
  }
  const u = currentData.user;
  addUp(u.uid, u.name, u.face);
}

async function removeFavUp(uid) {
  const u = favUps.find((x) => String(x.uid) === String(uid));
  const label = u ? (u.name || ("UID:" + uid)) : ("UID:" + uid);
  // 二次确认（站内弹窗）：移除立即生效、无撤销入口（要加回得重新搜索再点「收藏当前」），
  // 胶囊上那个叉号又紧挨着整块点击区（点胶囊会触发搜索），误触概率不低。
  const ok = await askConfirm({
    title: "移除常用UP主",
    message: `确定从「常用UP主」移除 ${label} 吗？`,
    foot: "不会取消对它的自动下载监控，只是移出这个快捷列表。",
    okText: "移除",
    danger: true,
  });
  if (!ok) return;
  favUps = favUps.filter((x) => String(x.uid) !== String(uid));
  persistFavUps();
  renderFavUps();
}

// ==================== 渲染 ====================

// B站图片CDN缩略图：在 hdslb.com 图片 URL 末尾追加 @<width>w.webp 等比缩放参数，
// 卡片缩略显示用，点击预览/下载仍用原图 URL。已带处理参数(@)或查询串、非 hdslb、gif 等不动。
// 规范化图片 URL：统一成 https 绝对地址。
// 必须处理三种输入（B站 各接口给的形式不一致，实测都出现过）：
//   1. https://host/...  原样
//   2. http://host/...   升到 https（HTTPS 页面下否则会被 Mixed Content 拦截）
//   3. //host/...        协议相对 URL —— 浏览器在 <img> 里能补全，但
//      以前的 thumbUrl 只放行 ^https?:// ，这类会被判成非法而返回 ""，
//      导致「搜索结果里的头像/封面整块空白」。用户搜索 API 返回的 upic
//      恰好就是 // 开头，所以按昵称搜索时头像必然不显示。
// 非 http(s) 协议（javascript:/data: 等）返回 ""，保持既有 XSS 防护。
function normalizeImageUrl(url) {
  const raw = String(url == null ? "" : url).trim();
  if (!raw) return "";
  if (/^\/\//.test(raw)) return "https:" + raw;          // 协议相对 → https 绝对
  if (/^http:\/\//i.test(raw)) return raw.replace(/^http:\/\//i, "https://");
  if (/^https:\/\//i.test(raw)) return raw;
  return "";
}

function isBiliImageHost(host) {
  const h = String(host || "").toLowerCase().replace(/\.$/, "");
  return h === "hdslb.com" || h.endsWith(".hdslb.com") ||
    h === "biliimg.com" || h.endsWith(".biliimg.com");
}

// 本地图片代理 URL（仅 B站图片域名；未登录/无密钥时返回空串由调用方回退远程地址）。
// 常规简单图片优先直连 B站 CDN 缩放，只有带 query / 已带 @ / 特殊格式才走本地代理，降低服务器负担。
function localImageUrl(url, width) {
  const raw = normalizeImageUrl(url);
  if (!raw) return "";
  try {
    const u = new URL(raw);
    if (!isBiliImageHost(u.hostname)) return "";
    if (window.__imgAuthEnabled && !window.__imgProxyKey) return "";
    const allowed = [64, 160, 320, 640, 1280, 1920];
    const w = allowed.includes(Number(width)) ? Number(width) : 320;
    let out = "/api/image?url=" + encodeURIComponent(raw) + "&w=" + w;
    if (window.__imgProxyKey) out += "&k=" + encodeURIComponent(window.__imgProxyKey);
    return out;
  } catch (e) {
    return "";
  }
}

function thumbUrl(url, width = 160) {
  if (!url) return url;
  // 安全 + 协议规范化：非 http(s) 一律回退空串（占位图），
  // 协议相对 URL 补成 https 绝对地址。
  url = normalizeImageUrl(url);
  if (!url) return "";
  try {
    const u = new URL(url);
    if (!isBiliImageHost(u.hostname)) return url;
    // 常规 B站主图 CDN（hdslb.com）直接按宽度转 WebP；服务器不再参与日常缩略图请求
    const _host = String(u.hostname || "").toLowerCase();
    const _cdnResize = (_host === "hdslb.com" || _host.endsWith(".hdslb.com"));
    if (_cdnResize && !u.pathname.includes("@") && !u.search) {
      const ext = (u.pathname.split(".").pop() || "").toLowerCase();
      const allowed = [64, 160, 320, 640, 1280, 1920];
      const w = allowed.includes(Number(width)) ? Number(width) : 160;
      if (["jpg", "jpeg", "png", "webp"].includes(ext)) return url + "@" + w + "w.webp";
    }
    // 带 query / 已带 @ / GIF 等特殊 URL 才走本地缩放代理；无 key 时回退直连
    const local = localImageUrl(url, width);
    return local || url;
  } catch (e) {
    return "";
  }
}

// 头像专用：走本地 /api/image 的 avatar 小缓存（仅头像；搜索候选/封面不走这里）
function avatarImageUrl(url, width = 160) {
  const raw = normalizeImageUrl(url);
  if (!raw) return "";
  try {
    const u = new URL(raw);
    if (!isBiliImageHost(u.hostname)) return raw;
    if (window.__imgAuthEnabled && !window.__imgProxyKey) return raw;
    const allowed = [64, 160, 320];
    const w = allowed.includes(Number(width)) ? Number(width) : 160;
    let out = "/api/image?url=" + encodeURIComponent(raw) + "&w=" + w + "&avatar=1&v=2";
    if (window.__imgProxyKey) out += "&k=" + encodeURIComponent(window.__imgProxyKey);
    return out;
  } catch (e) {
    return raw;
  }
}

// 点击作者信息卡头像查看原图（去掉 @ 缩放后缀走全屏预览，复用单图预览 Esc/点背景关闭）
function previewUserAvatarOriginal(ev) {
  if (ev) ev.stopPropagation();
  const avatar = document.getElementById("userAvatar");
  if (!avatar || avatar.style.display === "none") return;
  const orig = String(avatar.dataset.origFace || avatar.getAttribute("src") || "").split("@")[0];
  if (orig && typeof previewImage === "function") previewImage(orig);
}

function renderUser(user, live) {
  document.getElementById("userCard").style.display = "block";
  // 头像：有图则显示；加载失败或无图则回退到首字母占位，避免出现空白/破图
  const avatar = document.getElementById("userAvatar");
  const avatarFallback = document.getElementById("userAvatarFallback");
  if (user.face) {
    avatar.dataset.origFace = normalizeImageUrl(String(user.face).split("@")[0]);
    avatar.src = avatarImageUrl(user.face, 160) || user.face;
    avatar.style.display = "block";
    if (avatarFallback) avatarFallback.style.display = "none";
  } else {
    delete avatar.dataset.origFace;
    avatar.style.display = "none";
    if (avatarFallback) {
      avatarFallback.textContent = (user.name || "?").trim().charAt(0);
      avatarFallback.style.display = "flex";
    }
  }
  document.getElementById("userName").textContent = user.name;
  const uidEl = document.getElementById("userUid");
  if (uidEl) uidEl.textContent = (user.uid != null && user.uid !== 0) ? "UID: " + user.uid : "";
  document.getElementById("userSign").textContent = user.sign || "";
  // 投稿数量：视频数（archive_count，navnum.video 校正）+ 图文数（album_count，navnum.album）
  const vcEl = document.getElementById("userVideoCount");
  if (vcEl) vcEl.textContent = (user.archive_count != null ? user.archive_count : "-");
  const acEl = document.getElementById("userAlbumCount");
  if (acEl) acEl.textContent = (user.album_count != null ? user.album_count : "-");
  // 等级徽章：按需求不展示用户等级，始终隐藏
  const lvEl = document.getElementById("userLevel");
  if (lvEl) lvEl.style.display = "none";
  syncMonitorBtn();
  renderUserLive(user, live);
}

// 当前直播信息（renderUserLive 写入，openLiveRoom 读取）
let _currentLiveUrl = "";

// 渲染用户卡下方的直播状态卡。
// live 为 null（没直播间/查询失败）或未在直播时直接隐藏 —— 不占位、不显示灰卡。
function renderUserLive(user, live) {
  const card = document.getElementById("userLiveCard");
  if (!card) return;
  _currentLiveUrl = "";
  if (!live || !live.live) { card.classList.add("hidden"); return; }
  const cover = document.getElementById("userLiveCover");
  if (cover) {
    cover.src = thumbUrl(live.cover, 320) || normalizeImageUrl(live.cover) || "";
    cover.style.display = "";
  }
  const title = document.getElementById("userLiveTitle");
  if (title) title.textContent = live.title || "直播中";
  _currentLiveUrl = live.url || (live.roomid ? `https://live.bilibili.com/${live.roomid}` : "");
  card.classList.remove("hidden");
}

function openLiveRoom() {
  if (!_currentLiveUrl) return;
  window.open(_currentLiveUrl, "_blank", "noopener");
}

// 用户卡片右上角「监控」按钮：与自动化下载列表共用 autoUpList
function syncMonitorBtn() {
  const btn = document.getElementById("userMonitorBtn");
  if (!btn) return;
  const uid = String(currentUid || "");
  const inList = !!uid && autoUpList.some(u => String(u.uid) === uid);
  btn.textContent = inList ? "已监控" : "+ 监控";
  btn.classList.toggle("added", inList);
  btn.disabled = !uid;
}

async function toggleMonitorCurrentUp() {
  const uid = String(currentUid || "");
  if (!uid) return;
  // 先确保拿到服务端真实监控列表：否则空列表上操作会被 openAutoModal 的 loadAutoData 覆盖，
  // 表现为「点了监控，但自动下载列表里没有这个 UP」。
  if (!autoUidsLoaded) {
    const ok = await refreshAutoUids();
    if (!ok) { showToast("读取监控列表失败，请稍后重试", "err"); return; }
  }
  const idx = autoUpList.findIndex(u => String(u.uid) === uid);
  const before = autoUpList.slice();
  if (idx >= 0) {
    // 与监控列表里的「×」走同一套确认口径，避免两个入口一个问一个不问
    const uu = autoUpList[idx] || {};
    const lines2 = [];
    if (uu.enabled !== false) lines2.push("不再自动检查 / 下载他的新投稿与动态");
    if (uu.live_record) lines2.push("不再自动录制他的直播");
    const okDel = await askConfirm({
      title: "取消监控",
      message: `确定取消监控 ${uu.name || uid} 吗？`,
      lines: lines2,
      foot: "已下载的文件不受影响。",
      okText: "取消监控",
      danger: true,
    });
    if (!okDel) return;
    autoUpList.splice(idx, 1);
    try {
      await persistAutoUids();
    } catch (e) {
      autoUpList = before;
      syncMonitorBtn();
      if (typeof renderAutoList === "function") renderAutoList();
      showToast("取消监控失败：" + (e && e.message ? e.message : "网络异常"), "err");
      return;
    }
    showToast("已取消监控");
  } else {
    const usr = (currentData && currentData.user) || {};
    const name = usr.name || ("UID:" + uid);
    autoUpList.push({ uid, name, face: usr.face || "", enabled: true });
    try {
      await persistAutoUids();
    } catch (e) {
      autoUpList = before;
      syncMonitorBtn();
      if (typeof renderAutoList === "function") renderAutoList();
      showToast("加入监控失败：" + (e && e.message ? e.message : "网络异常"), "err");
      return;
    }
    showToast("已加入自动下载监控，可在「设置 → 自动下载」查看");
  }
  syncMonitorBtn();
  if (typeof renderAutoList === "function") renderAutoList();
  // 让自动化弹窗下次打开时拉到最新状态
  if (typeof autoStatus === "object") autoStatus = {};
  if (typeof autoStatusAt === "number") autoStatusAt = 0;
}

function renderCounts(videoCount, dynamicCount) {
  const vc = document.getElementById("videoCount");
  if (vc) vc.textContent = videoCount; // 视频标签已移除，元素可能不存在
  const dc = document.getElementById("dynamicCount");
  if (dc) dc.textContent = dynamicCount; // 「全部投稿」Tab 计数
}

// 显示/隐藏全选框：有内容(视频或动态)时显示。
// 单独成函数，供 switchTab 与 loadDynPage 完成后统一调用，
// 避免 switchTab 在筛选恢复分支 early return 时漏掉显示（selectAllArea 永远 display:none）。
function updateSelectAllVisibility(tab) {
  const selectAllArea = document.getElementById("selectAllArea");
  if (!selectAllArea) return;
  const hasContent = tab === "videos"
    ? (videoTotal > 0)
    : (dynLoaded > 0);
  selectAllArea.style.display = hasContent ? "flex" : "none";
}

function switchTab(tab) {
  currentTab = tab;
  // 点击「全部投稿」Tab 时，若正处于某类型筛选，则回到"全部"视图（该 Tab 即代表全部）
  if (tab === "dynamics" && dynTypeFilter !== "全部") {
    dynTypeFilter = "全部";
    updateDynFilterState();   // 同步清掉 sessionStorage 和 URL hash，避免筛选状态残留复发
    loadDynPage(1, true);
    return;
  }
  // 更新Tab样式
  document.querySelectorAll(".tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.tab === tab);
  });

  // 显示/隐藏全选框（视频或动态有内容时显示）
  updateSelectAllVisibility(tab);

  const content = document.getElementById("content");
  if (!currentData) return;

  if (tab === "videos") {
    content.innerHTML = renderVideos(currentData.videos);
  } else {
    content.innerHTML = renderDynamics(currentData.dynamics);
  }

  // 更新全选框状态
  updateSelectAllCheckbox();
  // 更新已选个数
  updateSelectedCount();
}

// 仅重渲染当前 Tab 内容：保留当前 dynTypeFilter，不重置筛选、不跳 Tab
// 注意：switchTab 在 dynamics 且 dynTypeFilter!=="全部" 时会把筛选重置为"全部"并重新加载，
// 因此"重渲染同一 Tab"（如全选/单一下载完成/历史移除）必须用本函数，否则筛选会被清掉跳回全部投稿
function rerenderCurrentTab() {
  const content = document.getElementById("content");
  if (!content || !currentData) return;
  if (currentTab === "videos") {
    content.innerHTML = renderVideos(currentData.videos);
  } else {
    content.innerHTML = renderDynamics(currentData.dynamics);
  }
  updateSelectAllCheckbox();
  updateSelectedCount();
}

// 下载去向在设置里切换保存后，让当前可见卡片的按钮/勾选框立即匹配新模式（不发起列表网络请求）。
function refreshCardsForDownloadMode() {
  updateLocalTargetBadge();
  if (typeof selfActive !== "undefined" && selfActive) {
    refreshSelfDownloadedBadges();
    return;
  }
  if (currentData) rerenderCurrentTab();
}

// 只更新视频卡的「已下载」徽标，不重建 content DOM、不跳页、不打断翻页。
// 供下载轮询(pollStatus)在视频 tab 下调用，替代整页 rerenderCurrentTab——
// 后者会用滞后的 currentData.videos / currentVideoPage 重绘，把深页翻页打回旧页或吞掉重试提示。
function refreshVideoDownloadedBadges() {
  if (currentTab !== "videos") return;
  const _loc = isLocalDownloadMode();
  document.querySelectorAll("#content .video-card").forEach((card) => {
    const bvid = card.dataset.bvid;
    if (!bvid || !isDownloadedCheck("0", bvid)) return;
    const btn = card.querySelector(".btn-download");
    if (_loc) {
      // 本地模式：服务器已下载的作品仍显示「下载」（可再次保存到本机）并参与勾选
      if (btn) {
        btn.classList.remove("downloaded");
        btn.disabled = false;
        btn.textContent = "下载";
        btn.title = "服务器已下载过，点此保存到当前设备";
      }
      return;
    }
    if (btn && !btn.classList.contains("downloaded")) {
      btn.classList.add("downloaded");
      btn.disabled = true;
      btn.textContent = "已下载";
    }
    const cb = card.querySelector(".item-checkbox");
    if (cb) cb.remove();
  });
}

// 只更新动态卡的「已下载」徽标，不重建 content DOM、不跳页、不打断翻页/筛选。
// 供下载轮询在 dynamics tab 下调用，替代整页 rerenderCurrentTab（同视频卡耦合 BUG）。
function refreshDynDownloadedBadges() {
  if (currentTab !== "dynamics") return;
  document.querySelectorAll("#content .dynamic-card").forEach((card) => {
    const dyid = card.dataset.dyid;
    const bvid = card.dataset.bvid;
    if (!dyid && !bvid) return;
    const done = isDownloadedCheck(dyid, bvid) || (bvid && isDownloadedCheck("0", bvid));
    if (!done) return;
    const dlBtn = card.querySelector(".btn-download");
    if (isLocalDownloadMode()) {
      if (dlBtn) {
        dlBtn.classList.remove("downloaded");
        dlBtn.disabled = false;
        dlBtn.textContent = "下载";
        dlBtn.title = "服务器已下载过，点此保存到当前设备";
      }
      return;
    }
    if (dlBtn && !dlBtn.classList.contains("downloaded")) {
      dlBtn.classList.add("downloaded");
      dlBtn.disabled = true;
      dlBtn.textContent = "已下载";
      dlBtn.removeAttribute("onclick");
    }
    // 已下载：把复选框换成占位，保持布局对齐（与 renderDyn 一致）
    const cb = card.querySelector(".item-checkbox");
    if (cb) {
      const ph = document.createElement("span");
      ph.className = "item-checkbox-placeholder";
      cb.replaceWith(ph);
    }
  });
}

// 只更新「我的」视图（稍后再看/收藏夹）视频卡的「已下载」徽标，不重建 selfContent DOM、不跳滚动。
// 供下载轮询在 selfActive 下调用，替代 switchSelfTab 整视图重建（后者还可能误触发网络重拉）。
function refreshSelfDownloadedBadges() {
  const box = document.getElementById("selfContent");
  if (!box) return;
  box.querySelectorAll(".self-card").forEach((card) => {
    const bvid = card.dataset.bvid;
    if (!bvid || !isDownloadedCheck("0", bvid)) return;
    const dlBtn = card.querySelector(".btn-download");
    if (isLocalDownloadMode()) {
      if (dlBtn) {
        dlBtn.classList.remove("downloaded");
        dlBtn.disabled = false;
        dlBtn.textContent = "下载";
      }
      return;
    }
    if (dlBtn && !dlBtn.classList.contains("downloaded")) {
      dlBtn.classList.add("downloaded");
      dlBtn.disabled = true;
      dlBtn.textContent = "已下载";
      dlBtn.removeAttribute("onclick");
    }
  });
}

function renderVideos(videos) {
  if (!videos || videos.length === 0) {
    // 区分「接口受限」与「真没有视频」：受限时提示去动态 Tab 或扫码登录
    if (currentData && currentData.video_limited) {
      return `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-alert"/></svg></div><div>视频列表接口受限，暂无可用视频<br><small style="color:var(--text-sub)">可前往【动态】标签查看/下载，或在右上角扫码登录后重试</small></div></div>`;
    }
    return `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>该UP主没有视频</div></div>`;
  }
  const cards = videos
    .map((v) => {
      const date = v.created
        ? new Date(v.created * 1000).toLocaleDateString("zh-CN")
        : "";
      videoTitleById[v.bvid] = v.title;
      videoMetaById[v.bvid] = { title: v.title, username: v.owner_name || undefined, dynType: getFolderDynType(v) };
      videoById[v.bvid] = v;
      const isDl = v.downloaded || isDownloadedCheck("0", v.bvid);
      // 充电专属角标：压在封面右上角，与动态卡共用 .charge-badge 样式
      const chargeBadge = v.charge_only
        ? `<span class="charge-badge">充电专属</span>`
        : "";
      const _loc = isLocalDownloadMode();
      const dlBtn = (isDl && !_loc)
        ? `<button class="btn-download downloaded" disabled>已下载</button>`
        : `<button class="btn-download" title="${isDl ? "服务器已下载过，点此保存到当前设备" : ""}" onclick='downloadVideo(${jsAttr(v.bvid)}, ${jsAttr(v.title)}, undefined, false, undefined, getFolderDynType(v))'>下载</button>`;
      const direct = v.bvid
        ? `<a class="btn-direct" href="https://www.bilibili.com/video/${encodeURIComponent(v.bvid)}" target="_blank" rel="noopener">直达</a>`
        : "";
      // 分P按钮：默认隐藏，revealMultiP 在后台探测到多P后才显示（单P不显示）
      const pagesBtn = `<button class="btn-pages" style="display:none" data-bvid="${escapeAttr(v.bvid)}" data-kind="v" data-key="${escapeAttr(v.bvid)}" onclick='openPagesModal("v",${jsAttr(v.bvid)},${jsAttr(v.bvid)})'>分P</button>`;
      // 复选框：服务器模式下已下载的不显示；本地模式下允许勾选服务器已下载作品。
      // 「下载设置里禁用了该类型」时仍不显示。
      const checkbox = ((isDl && !_loc) || !checkDownloadType("投稿视频", !!v.charge_only, true))
        ? ""
        : `<input type="checkbox" class="item-checkbox" data-bvid="${escapeAttr(v.bvid)}" ${selectedVideos.has(v.bvid) ? "checked" : ""} onchange='onVideoCheck(${jsAttr(v.bvid)}, this.checked)'>`;
      return `
      <div class="card video-card ${selectedVideos.has(v.bvid) ? "selected" : ""}" data-bvid="${escapeAttr(v.bvid)}">
        <div class="check-col">${checkbox}</div>
        <div class="vc-cover-wrap">
          <img class="thumb" src="${escapeAttr(thumbUrl(v.cover, 320))}" alt="${escapeAttr(v.title)}" title="${escapeAttr(v.title)}" loading="lazy"
               onerror="this.style.opacity=0.3">
          ${chargeBadge}
        </div>
        <div class="info">
          <div class="dy-content"><div class="vtitle">${escapeHtml(v.title)}</div></div>
          <div class="meta">
            <span><svg class="i"><use href="#ic-clock"/></svg>${v.duration}</span>
            <span>${date}</span>
          </div>
          <div class="dy-actions">${pagesBtn}${direct}${dlBtn}</div>
        </div>
      </div>`;
    })
    .join("");

  // 分页控件
  const totalPages = Math.ceil(videoTotal / videoPerPage);
  const pagination = renderPagination(currentVideoPage, totalPages, "loadVideoPage");
  // 后台探测哪些视频是多P，仅对多P显示 分P 按钮（microtask 在本次渲染写入 DOM 后执行）
  queueMicrotask(revealMultiP);
  // 降级提示条：视频列表接口受限时，当前展示的是动态流中的视频（非完整投稿）
  const fallbackBanner = (currentData && currentData.video_fallback)
    ? `<div class="video-fallback-banner"><svg class="i"><use href="#ic-alert"/></svg>视频列表接口受限，以下为近期视频动态（非完整投稿列表），可到【动态】标签查看全部</div>`
    : "";
  return fallbackBanner + `<div class="video-grid">${cards}</div>` + pagination;
}

// 联合投稿抓取关键词（与 server.py JOINT_SUBMISSION_KEYWORDS 一致）
const JOINT_KEYWORDS = ["合作视频", "联合投稿"];
function isJointSubmission(d) {
  const blob = `${d.title || ""}\n${d.text || ""}`;
  return JOINT_KEYWORDS.some((kw) => blob.includes(kw));
}
// 真实类型标签（不含联合投稿覆盖），用于服务端类型筛选 / 全选匹配，保持与 server._dyn_type_label 一致
function getDynRealType(d) {
  if (d.charge_only) return "充电专属";
  if (d.type_label === "视频" && d.dyn_video_type) return d.dyn_video_type;
  return d.type_label;
}
// 计算动态的类型徽章文字（与 dy-type 徽章一致）：充电专属 > 联合投稿 > 真实类型
function getDynTypeLabel(d) {
  if (d.charge_only) return "充电专属";
  if (isJointSubmission(d)) return "联合投稿";
  if (d.type_label === "视频" && d.dyn_video_type) return d.dyn_video_type;
  return d.type_label;
}
// 判断某条动态是否匹配指定筛选（联合投稿为互斥分类：联合动态不归入真实类型筛选）
function dynMatchesFilter(d, filter) {
  if (filter === "联合投稿") return isJointSubmission(d);
  if (isJointSubmission(d)) return false; // 联合投稿互斥：联合动态只在「联合投稿」筛选里出现
  return getDynRealType(d) === filter;
}
// 下载类型标签：联合投稿作为独立下载分类，与真实类型正交（充电专属仍最高优先级）
// 用于 checkDownloadType / 批量下载 / 下载全部 的下载许可判定。
function getDynDownloadLabel(d) {
  // 和卡片显示的 typeLabel 保持一致，直接用 getDynTypeLabel
  return getDynTypeLabel(d);
}

// 点击筛选按钮：TAB 级筛选——由服务端在整个已加载缓冲里过滤并重新分页（不是只筛当前页）
function setDynFilter(label) {
  // 再次点击当前已激活的胶囊 → 取消筛选，回到「全部」（避免筛选"卡住"无法退出）
  if (dynTypeFilter === label) {
    dynTypeFilter = "全部";
    updateDynFilterState();
    loadDynPage(1, true);
    return;
  }
  dynTypeFilter = label;
  updateDynFilterState();
  loadDynPage(1, true); // 切换筛选后回到第 1 页（强制请求，跳过"没有更多"守卫）
}

// 记住筛选状态到浏览器存储 + 同步 URL hash
function updateDynFilterState() {
  try {
    sessionStorage.setItem("dynTypeFilter", dynTypeFilter);
  } catch (e) { /* 忽略 */ }
  // URL hash 锚点同步（方便从外部直达）
  if (dynTypeFilter && dynTypeFilter !== "全部") {
    location.hash = encodeURIComponent(dynTypeFilter);
  } else {
    history.replaceState(null, "", location.pathname + location.search);
  }
}

// ===== 分类单一数据源：TAB 栏筛选胶囊 与 下载类型复选框 都从这里派生 =====
// 修改这里一处，TAB 栏和下载设置会自动同步，无需再改两处。
// 「转发」既用于 TAB 筛选也是可下载分类；分类列表与 TAB 栏完全一致（无「未知」兜底）。
const DYN_CATEGORIES = ["投稿视频", "动态视频", "充电专属", "图文", "文字", "专栏", "转发", "联合投稿", "未知"];

// 下载类型 = TAB 栏分类完全一致（同一份 DYN_CATEGORIES，含「转发」「未知」）
function getDownloadTypeCategories() {
  return [...DYN_CATEGORIES];
}

// 下载设置里「下载类型」勾选列表的展示顺序（独立于 TAB 筛选胶囊顺序）
const DL_TYPE_CHECK_ORDER = ["动态视频", "投稿视频", "充电专属", "图文", "文字", "联合投稿", "转发", "专栏", "未知"];

// 动态渲染下载类型复选框（按 DL_TYPE_CHECK_ORDER 排序；未列出的分类不参与勾选渲染）
function renderDownloadTypeCheckboxes(selectedTypes) {
  const group = document.getElementById("typeCheckGroup");
  if (!group) return;
  const allCats = getDownloadTypeCategories();
  const cats = DL_TYPE_CHECK_ORDER.filter(c => allCats.includes(c));
  // 必须区分「未传（首次渲染默认全选）」与「传了空数组（用户明确全部禁用）」；
  // 旧逻辑用 length 判断，把 download_types=[] 显示成全部勾选，用户以为已启用。
  const sel = new Set(Array.isArray(selectedTypes) ? selectedTypes : getDownloadTypeCategories());
  group.innerHTML = cats.map((c) =>
    `<label class="type-check-item"><input type="checkbox" value="${c}" ${sel.has(c) ? "checked" : ""}><span class="type-check-text">${c}</span></label>`
  ).join("");
}

function renderDynamics(dynamics) {
  dynamics = dynamics || [];
  // ===== 类型筛选栏（TAB 级）：计数来自整个已加载缓冲（服务端 type_counts），不是本页 =====
  const typeCounts = dynTypeCounts || {};
  // 动态展示：只显示当前缓冲里 count>0 的类型（避免 0 计数胶囊占位；类型随加载逐步出现）
  // 顺序取自单一数据源 DYN_CATEGORIES（与下载类型复选框同步）
  const preferredOrder = DYN_CATEGORIES;
  // 排除服务端可能漏出的退化标签（如空 dyn_video_type 退化出的「视频」、缺 type_label 的「其他」）
  const hiddenLabels = new Set(["视频", "其他"]);
  const labels = preferredOrder
    .filter((l) => !hiddenLabels.has(l) && (typeCounts[l] || 0) > 0)
    .concat(
      Object.keys(typeCounts).filter(
        (l) => !preferredOrder.includes(l) && !hiddenLabels.has(l) && (typeCounts[l] || 0) > 0
      )
    );
  // 当前选中的筛选即使本批缓冲计数为 0 也保留入口（避免高亮消失、可一键切回"全部"）
  if (dynTypeFilter !== "全部" && !labels.includes(dynTypeFilter)) {
    labels.unshift(dynTypeFilter);
  }
  // 筛选按钮渲染到 Tab 栏「全部投稿」右边的 #dynFilterTabs 容器（不占内容区）
  const filterTabs = document.getElementById("dynFilterTabs");
  if (filterTabs) {
    if (directLinkMode || labels.length === 0) {
      filterTabs.style.display = "none"; // 无任何有效类型时隐藏整条筛选栏
    } else {
      filterTabs.innerHTML = labels.map((label) => {
        const count = typeCounts[label] != null ? typeCounts[label] : 0;
        const active = dynTypeFilter === label ? " active" : "";
        return `<button class="dyn-filter-btn${active}" onclick="setDynFilter('${escapeAttr(label)}')">${escapeHtml(label)} <span class="f-count">${count}</span></button>`;
      }).join("");
      filterTabs.style.display = "flex"; // 仅动态标签激活时显示（renderDynamics 只在动态视图调用）
    }
  }
  // 主「全部投稿」Tab 仅在未选子筛选时高亮；选中某类型筛选时仅高亮对应胶囊，避免同时两个 active
  const mainTab = document.querySelector('.tab[data-tab="dynamics"]');
  if (mainTab && !directLinkMode) mainTab.classList.toggle("active", dynTypeFilter === "全部");
  // 本页数据已由服务端按筛选类型过滤好，直接渲染
  const shown = dynamics;

  const cards = shown
    .map((d) => {
      // 图片区保持固定 16:9（与视频封面等高）且不内部滚动：
      // 最多分两行展示前 8 张（列数按图片数量 2/3/4 自适应，确保 16:9 内放得下），
      // 其余图片点击图片或「查看全部」在弹层里查看（下载仍保存全部图片）。
      const allImages = d.images || [];
      const imgList = allImages.slice(0, 8);
      // 16:9 固定高度下能完整放下的列数：2~4 张一行，5~8 张四列两行（均不超出 16:9，不滚动）
      const imgCols = imgList.length <= 4 ? Math.max(2, imgList.length) : 4;
      // 单图：整张铺满 16:9（与投稿视频封面完全同款），不用九宫格。
      // 九宫格是 3 列布局，单图只占 1/3 宽、左边空出 2/3，
      // 而单图恰恰是「一张主图」的语义，铺满才对。
      const singleImage = imgList.length === 1 ? imgList[0] : "";
      const images = imgList.length > 1
        ? imgList.map((url, idx) => `<img src="${escapeAttr(thumbUrl(url))}" alt="" loading="lazy" onclick='openDynGallery(${jsAttr(d.id)}, ${idx})' onerror="this.style.opacity=0.3">`).join("")
        : "";
      const galleryBtn = allImages.length > imgList.length
        ? `<button type="button" class="dy-gallery-btn" onclick='openDynGallery(${jsAttr(d.id)}, 0)'>查看全部 ${allImages.length} 张</button>`
        : "";
      const dyTextRaw = (d.text || "").trim();
      // 正文有效性：非空、不是占位符 "-"、且不与标题逐字重复
      const hasText = dyTextRaw && dyTextRaw !== "-" && dyTextRaw !== (d.title || "").trim();
      // ===== 正文显示规则（按「这张卡有没有图」判断，而非只看类型）=====
      //   图文      → 即使有图也显示正文（文案是内容的一部分，不能再被图片隐藏）
      //   视频/转发有图 → 隐藏正文，图片/封面是内容主体
      //   无图      → 显示正文，并让它占据图片本应所在的区域（16:9）
      //   专栏      → 总是显示正文（专栏的摘要就是内容，且通常无图）
      // 踩过的坑：DYNAMIC_TYPE_DRAW 归类为 image，但 B站 允许发「零图纯文字」的
      // 图文动态（实测 opus.title="", opus.pics=[], summary.text="今日不播。"）。
      // 早先只按 d.type 判断，这类卡就变成「只有头部一行、正文图片全空」的空白卡。
      const willShowImage = !!(d.cover || (d.images && d.images.length));
      const isArticle = d.type === "article";
      const showText = hasText && (isArticle || !willShowImage || d.type === "image");
      // 有图的图文动态：把正文收进固定两行「文案区」，与标题共享高度。
      // 这样视频封面与图文图片容器始终从同一水平线开始，不会因为多一行正文被推下去。
      // 标题和正文同时存在时各占 1 行；只有其中一个时占满 2 行。
      const imageCaptionInHead = d.type === "image" && willShowImage && showText;
      const headTextHtml = imageCaptionInHead
        ? `<div class="dy-text dy-title-caption">${renderTextWithEmoji(d.text, d.emoji_map)}</div>`
        : "";
      const titleHtml = `
        <div class="dy-title-wrap${imageCaptionInHead ? " has-caption" : ""}${d.title ? " has-title" : ""}">
          ${d.title ? `<div class="dy-title">${renderTextWithEmoji(d.title, d.emoji_map)}</div>` : ""}
          ${headTextHtml}
        </div>`;
      // 无图且显示正文时，正文占用图片区高度（.dy-text-fill 带 16:9 约束），
      // 这样「无图的图文/文字/转发」与「有图的视频/图文」卡片高度一致。
      const textFillsImageArea = showText && !willShowImage && !isArticle;
      const textHtml = showText && !imageCaptionInHead
        ? `<div class="dy-text${textFillsImageArea ? " dy-text-fill" : ""}">${renderTextWithEmoji(d.text, d.emoji_map)}</div>`
        : "";
      // 视频动态显示封面图；充电专属在封面右上角加角标（模仿 B站 封面右上角标志）
      const durationHtml = (d.type === "video" && d.duration)
        ? `<span class="dy-duration">${formatDuration(d.duration)}</span>` : "";
      // 封面区：视频动态用 d.cover；图文的「单张图片」也走同一结构，
      // 从而与投稿视频的封面在高度、圆角、点击预览行为上完全一致。
      const coverSrc = (d.type === "video")
        ? (d.cover || "")
        : singleImage;   // 图文单图
      const coverHtml = coverSrc
        ? `<div class="dy-cover-wrap">
             <img class="dy-cover" src="${escapeAttr(thumbUrl(coverSrc, 320))}" alt="" loading="lazy" onclick='previewImage(${jsAttr(coverSrc)})' onerror="this.style.display='none'">
             ${d.charge_only ? `<span class="charge-badge">充电专属</span>` : ""}
             ${durationHtml}
           </div>`
        : "";
      // 动态视频卡片：除动态历史(dynamic id)外，若其 bvid 已在 video 历史中（任何路径下载过，
      // 含自动下载只写了 video 历史的旧数据），也应视为已下载，保证视频/动态 Tab 状态一致
      const isDl = d.downloaded || isDownloadedCheck(d.id, d.bvid)
        || (d.bvid && isDownloadedCheck("0", d.bvid));
      dynById[d.id] = d;
      if (d.bvid && d.type === "video") videoById[d.bvid] = d;
      // 类型徽章：充电专属优先（把"投稿视频"替换为"充电专属"）；否则视频动态显示 动态视频/投稿视频；其余用默认标签
      const typeLabel = getDynTypeLabel(d);
      const dyTypeCls = d.charge_only ? "charge" : d.type;
      const canDownload = ["video", "image", "text", "article"].includes(d.type);
      const dlBtnText = "下载";
      const _loc = isLocalDownloadMode();
      const dlBtn = (isDl && !_loc)
        ? `<button class="btn-download downloaded" disabled>已下载</button>`
        : (canDownload
            // 只传 id，由 downloadDynamic 从 dynById 取对象。
            ? `<button class="btn-download" title="${isDl ? "服务器已下载过，点此保存到当前设备" : ""}" onclick='downloadDynamic(${jsAttr(d.id)})'>${dlBtnText}</button>`
            : "");
      // 直达按钮：跳转到原动态页（t.bilibili.com/{动态ID}），新标签页打开
      const directUrl = d.id ? `https://t.bilibili.com/${encodeURIComponent(d.id)}` : "";
      const directBtn = directUrl
        ? `<a class="btn-direct" href="${directUrl}" target="_blank" rel="noopener">直达</a>`
        : "";
      // 复选框：已下载、类型本身不可下载、或「下载设置里被该类型禁用」时都不显示，
      // 用占位符保持布局对齐。以前只判前两者，于是充电专属（下载设置里关掉时）
      // 仍会显示可勾选复选框，勾上后批量下载却被静默跳过，用户以为功能坏了。
      const typeAllowed = checkDownloadType(getDynDownloadLabel(d), !!d.charge_only, true);
      const checkbox = (directLinkMode || (isDl && !_loc) || !canDownload || !typeAllowed)
        ? `<span class="item-checkbox-placeholder"></span>`
        : `<input type="checkbox" class="item-checkbox" data-dyid="${escapeAttr(d.id)}" ${selectedDynamics.has(d.id) ? "checked" : ""} onchange='onDynamicCheck(${jsAttr(d.id)}, this.checked)'>`;
      // 视频动态支持分P（懒加载，仅多P才显示按钮）
      const pagesBtn = (d.type === "video" && d.id && d.bvid)
        ? `<button class="btn-pages" style="display:none" data-bvid="${escapeAttr(d.bvid)}" data-kind="d" data-key="${escapeAttr(d.id)}" onclick='openPagesModal("d",${jsAttr(d.id)},${jsAttr(d.bvid)})'>分P</button>` : "";
      const timeStr = d.time_str || "";
      const shortTimeStr = timeStr ? timeStr.slice(0, 10) : "";

      return `
      <div class="card dynamic-card ${selectedDynamics.has(d.id) ? "selected" : ""}" data-dyid="${escapeAttr(d.id)}" data-bvid="${escapeAttr(d.bvid || '')}">
        <div class="dy-header-wrap"><div class="dy-header">
          ${checkbox}
          ${d.pinned ? `<span class="dy-pinned">置顶</span>` : ""}
          <span class="dy-type ${dyTypeCls}">${escapeHtml(typeLabel)}</span>
          <span class="dy-time" title="${escapeAttr(timeStr)}"><span class="dy-time-full">${escapeHtml(timeStr)}</span><span class="dy-time-compact">${escapeHtml(shortTimeStr)}</span></span>
        </div></div>
        <!-- 文案区始终渲染：固定占两行高度，是各卡封面/图片竖向对齐的基准。
             图文正文在标题旁共享这两行；无图时正文仍走下方填充区。 -->
        ${titleHtml}
        <!-- 正文：有图时已经收进文案区；无图时渲染，并按 textFillsImageArea 决定
             是否占用图片区高度（16:9），以保持各卡等高。 -->
        ${textHtml}
        ${coverHtml}
        ${images ? `<div class="dy-images-wrap"><div class="dy-images cols-${imgCols}">${images}</div>${galleryBtn}</div>` : ""}
        <div class="dy-actions-wrap"><div class="dy-actions">
          ${pagesBtn}
          ${directBtn}
          ${dlBtn}
        </div></div>
      </div>`;
    })
    .join("");
  if (directLinkMode) {
    queueMicrotask(revealMultiP);
    return shown.length > 0
      ? `<div class="dyn-grid">${cards}</div>`
      : `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-search"/></svg></div><div>没有可显示的内容</div></div>`;
  }
  // 分页控件（每页 dynPerPage 条，点下一页才向后拉一批）
  // 顶部 + 底部都放一份，顶部无需下拉即可翻页；输入 id 需唯一避免冲突
  // 筛选状态下按「筛选后的总条数」分页显示
  const effLoaded = dynTypeFilter === "全部" ? dynLoaded : dynFilteredLoaded;
  const topPagination = renderDynPagination(currentDynPage, dynHasMore, effLoaded, "dynPageInputTop", "top");
  const bottomPagination = renderDynPagination(currentDynPage, dynHasMore, effLoaded, "dynPageInput", "bottom");
  const gridHtml = shown.length > 0
    ? `<div class="dyn-grid">${cards}</div>`
    : (dynHasMore
        ? `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-search"/></svg></div><div>已加载的 ${dynLoaded} 条里暂无更多「${escapeHtml(dynTypeFilter)}」，点「下一页」继续向后查找</div></div>`
        : `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-search"/></svg></div><div>没有「${escapeHtml(dynTypeFilter)}」类型的动态</div></div>`);
  // 后台探测哪些视频动态是多P，仅对多P显示 分P 按钮
  queueMicrotask(revealMultiP);
  return topPagination + gridHtml + bottomPagination;
}

// ==================== 分页 ====================

function renderPagination(current, total, loadFunc) {
  if (total <= 1) return "";
  let html = `<div class="pagination">`;
  // 上一页
  html += `<button class="page-btn" onclick="${loadFunc}(${current - 1})" ${current <= 1 ? "disabled" : ""}>‹ 上一页</button>`;
  // 页码（最多显示7个，中间用省略号）
  const pages = getPageNumbers(current, total);
  for (const p of pages) {
    if (p === "...") {
      html += `<span class="page-ellipsis">···</span>`;
    } else if (p === current) {
      html += `<button class="page-btn active">${p}</button>`;
    } else {
      html += `<button class="page-btn" onclick="${loadFunc}(${p})">${p}</button>`;
    }
  }
  // 下一页
  html += `<button class="page-btn" onclick="${loadFunc}(${current + 1})" ${current >= total ? "disabled" : ""}>下一页 ›</button>`;
  // 总数信息
  html += `<span class="page-info">共 ${total} 页</span>`;
  html += `</div>`;
  return html;
}

function getPageNumbers(current, total) {
  if (total <= 7) {
    return Array.from({length: total}, (_, i) => i + 1);
  }
  if (current <= 4) {
    return [1, 2, 3, 4, 5, "...", total];
  }
  if (current >= total - 3) {
    return [1, "...", total - 4, total - 3, total - 2, total - 1, total];
  }
  return [1, "...", current - 1, current, current + 1, "...", total];
}

function renderDynPagination(current, hasMore, loaded, inputId, position) {
  inputId = inputId || "dynPageInput";
  const pagerPos = position === "top" ? "top" : "bottom";
  // .compact：动态流分页比视频/收藏分页更精简（上下各一份，出现频率高）
  let html = `<div class="pagination compact" data-pager-position="${pagerPos}">`;
  // 首页
  html += `<button class="page-btn" onclick="loadDynPage(1, false, this)" ${current <= 1 ? "disabled" : ""}>« 首页</button>`;
  // 上一页
  html += `<button class="page-btn" onclick="loadDynPage(${current - 1}, false, this)" ${current <= 1 ? "disabled" : ""}>‹ 上一页</button>`;
  const infoClass = hasMore ? "page-info" : "page-info all-loaded";
  html += `<span class="${infoClass}">第 ${current} 页</span>`;
  // 跳转到指定页
  html += `<input type="number" class="page-input" id="${inputId}" min="1" placeholder="页" onkeydown="if(event.key==='Enter') jumpDynPage('${inputId}', this)" />`;
  html += `<button class="page-btn" onclick="jumpDynPage('${inputId}', this)">跳转</button>`;
  // 下一页
  html += `<button class="page-btn" onclick="loadDynPage(${current + 1}, false, this)" ${hasMore ? "" : "disabled"}>下一页 ›</button>`;
  html += `</div>`;
  return html;
}

function _isBottomPager(trigger) {
  const pager = trigger && trigger.closest ? trigger.closest(".pagination") : null;
  return !!(pager && pager.dataset.pagerPosition === "bottom");
}

function jumpDynPage(inputId, trigger) {
  inputId = inputId || "dynPageInput";
  const input = document.getElementById(inputId);
  if (!input) return;
  let p = parseInt(input.value, 10);
  if (isNaN(p) || p < 1) return;
  loadDynPage(p, false, trigger);
}

function _setPagerLoading(on, page) {
  let el = document.getElementById("pagerLoading");
  if (!el) {
    el = document.createElement("div");
    el.id = "pagerLoading";
    el.className = "pager-loading-pill";
    document.body.appendChild(el);
  }
  el.textContent = on ? ("正在加载第 " + page + " 页…") : "";
  el.classList.toggle("show", !!on);
}

function _setPagerControlsDisabled(root, disabled) {
  if (!root) return;
  root.querySelectorAll(".pagination .page-btn, .pagination .page-input").forEach((el) => {
    el.disabled = !!disabled;
  });
}

async function loadDynPage(page, force, trigger) {
  if (!currentUid || page < 1) return;
  // 没有更多且已到末尾时不再请求（按当前筛选视图的条数判断；force=切换筛选时跳过）
  const effLoaded = dynTypeFilter === "全部" ? dynLoaded : dynFilteredLoaded;
  if (!force && !dynHasMore && page * dynPerPage > effLoaded) return;
  const content = document.getElementById("content");
  const reqSeq = ++dynReqSeq;
  const uidAtReq = currentUid;
  const filterAtReq = dynTypeFilter;
  _setPagerControlsDisabled(content, true);
  _setPagerLoading(true, page);
  try {
    const dtypeParam = filterAtReq !== "全部" ? `&dtype=${encodeURIComponent(filterAtReq)}` : "";
    const url = `/api/dynamics?uid=${encodeURIComponent(uidAtReq)}&page=${page}${dtypeParam}`;
    const resp = await fetch(url);
    const data = await resp.json();
    // 竞态保护：期间又点了别的页/切了筛选/换了 UP 主，丢弃过期响应
    if (reqSeq !== dynReqSeq || uidAtReq !== currentUid || filterAtReq !== dynTypeFilter) {
      if (reqSeq === dynReqSeq) _setPagerLoading(false);
      return;
    }
    if (data.error) {
      _setPagerLoading(false);
      _setPagerControlsDisabled(content, false);
      if (!content.childElementCount) content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      else showToast("加载失败：" + data.error, "err");
      return;
    }
    const dyns = data.dynamics || [];
    // 同步服务端状态（空页时也要更新，否则分页栏与后续加载判断会停在旧值）
    currentDynPage = data.page || page;
    dynHasMore = !!data.has_more;
    dynLoaded = data.loaded != null ? data.loaded : dynLoaded;
    dynImageText = data.image_text != null ? data.image_text : dynImageText;
    dynFilteredLoaded = data.filtered_loaded != null ? data.filtered_loaded : dynLoaded;
    if (data.type_counts) dynTypeCounts = data.type_counts;
    for (const d of dyns) {
      d.downloaded = d.downloaded || isDownloadedCheck(d.id, d.bvid);
    }
    currentData.dynamics = dyns;
    const dc = document.getElementById("dynamicCount");
    if (dc) dc.textContent = dynLoaded;
    // 无论本页有无内容都走 renderDynamics：空页时它会把筛选栏和分页控件一起渲染出来，
    // 用户才有「下一页」可点（旧实现空页直接 return，提示让点下一页却没有按钮）。
    content.innerHTML = renderDynamics(dyns);
    _setPagerLoading(false);
    updateSelectAllVisibility(currentTab);
    updateSelectAllCheckbox();
    updateSelectedCount();
    if (_isBottomPager(trigger)) scrollToPagerTop();
  } catch (e) {
    if (reqSeq !== dynReqSeq) return;
    _setPagerLoading(false);
    _setPagerControlsDisabled(content, false);
    if (!content.childElementCount) content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>加载失败: ${escapeHtml(e.message)}</div></div>`;
    else showToast("加载失败：" + (e.message || "网络异常"), "err");
  }
}


// 翻页后回到作者信息卡；作者卡隐藏时回退到标签栏或内容区顶部。
// 卡片图片/分P按钮异步加载会改变高度，下一帧再确认一次落点，避免被浏览器滚动锚定带偏。
function scrollToPagerTop() {
  try {
    const apply = () => {
      const content = document.getElementById("content");
      const tabs = document.getElementById("tabs");
      const userCard = document.getElementById("userCard");
      const cardVisible = !!(userCard && userCard.getBoundingClientRect().height > 0);
      const tabsVisible = !!(tabs && !tabs.classList.contains("hidden") && tabs.getBoundingClientRect().height > 0);
      const target = cardVisible ? userCard : (tabsVisible ? tabs : content);
      if (!target) { window.scrollTo(0, 0); return; }
      const nav = document.querySelector(".navbar");
      const navH = nav ? nav.getBoundingClientRect().height : 0;
      // 显式绝对坐标计算落点（避免 scrollIntoView 在动态容器内偏移），落点紧贴顶栏下方作者卡顶部
      const y = Math.max(0, window.scrollY + target.getBoundingClientRect().top - (navH + 8));
      window.scrollTo({ top: y, left: 0, behavior: "auto" });
    };
    apply();
    requestAnimationFrame(apply);
    setTimeout(apply, 120);
  } catch (e) {}
}

// 视频列表渲染后的收尾钩子：同步「全选栏显隐」。
function refreshSelectAllVisibility(content) {
  updateSelectAllVisibility(currentTab);
  return content || null;
}

async function loadVideoPage(page) {
  if (!currentUid || page < 1) return;
  const totalPages = Math.ceil(videoTotal / videoPerPage);
  if (page > totalPages) return;

  const content = document.getElementById("content");
  const reqSeq = ++videoReqSeq;
  const uidAtReq = currentUid;

  // 1) 命中缓存：直接渲染，零网络请求（深页重复浏览/失败兜底都不回退）
  if (videoPageCache[page] && videoPageCache[page].length) {
    currentVideoPage = page;
    currentData.videos = videoPageCache[page];
    content.innerHTML = renderVideos(currentData.videos);
    refreshSelectAllVisibility(content);
    updateSelectAllCheckbox();
    scrollToPagerTop();
    return;
  }

  // 显示加载中
  content.innerHTML = `<div class="loading"><div class="spinner"></div>正在加载第 ${page} 页...</div>`;

  try {
    // 带上最近一次已知有效总数，便于服务端在深页受限时沿用、避免前端误判到底
    const url = `/api/videos?uid=${encodeURIComponent(uidAtReq)}&page=${page}&last_total=${videoTotal}`;
    const resp = await fetch(url);
    const data = await resp.json();
    // 竞态保护：期间又点了别的页或换了 UP 主，丢弃过期响应
    if (reqSeq !== videoReqSeq || uidAtReq !== currentUid) return;

    // 2) 失败/受限但非首页：保留当前页与列表，仅显示可重试提示，不覆盖数据、不置 videoTotal=0
    //    判定条件：明确 error，或「本页无数据(partial/空 total)」——服务端深页受限会下发 partial=true
    const isEmptyFail = (data.error || data.partial || (data.total === 0 && (!data.videos || data.videos.length === 0)));
    if (isEmptyFail && page > 1) {
      const msg = data.error
        ? data.error
        : "本页加载失败（可能是B站风控或网络超时），已为你保留当前页面。";
      content.innerHTML = `
        <div class="empty">
          <div class="icon"><svg class="i"><use href="#ic-alert"/></svg></div>
          <div>${escapeHtml(msg)}</div>
          <button class="btn-pages" style="margin-top:12px" onclick="loadVideoPage(${page})">重试第 ${page} 页</button>
        </div>`;
      return;
    }
    if (data.error) {
      content.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }

    // 3) 正常：写入缓存 + 更新总数 + 渲染
    currentData.videos = data.videos;
    videoPageCache[page] = data.videos;   // 缓存本页，供重试/重复浏览命中
    currentVideoPage = page;
    // 记录降级状态（视频列表接口受限时后端从动态流兜底）
    currentData.video_limited = data.limited || false;
    currentData.video_fallback = data.fallback || false;
    if (data.total !== undefined && data.total > 0) videoTotal = data.total;  // 仅有效总数才更新
    // 标记已下载状态
    for (const v of data.videos) {
      v.downloaded = v.downloaded || isDownloadedCheck("0", v.bvid);
    }
    content.innerHTML = renderVideos(currentData.videos);
    refreshSelectAllVisibility(content);
    // 更新全选框状态
    updateSelectAllCheckbox();
    scrollToPagerTop();
  } catch (e) {
    if (reqSeq !== videoReqSeq) return;
    // 4) 网络异常：保留当前页，显示可重试提示（不回退）
    content.innerHTML = `
      <div class="empty">
        <div class="icon"><svg class="i"><use href="#ic-alert"/></svg></div>
        <div>加载失败: ${escapeHtml(e.message)}</div>
        <button class="btn-pages" style="margin-top:12px" onclick="loadVideoPage(${page})">重试第 ${page} 页</button>
      </div>`;
  }
}
