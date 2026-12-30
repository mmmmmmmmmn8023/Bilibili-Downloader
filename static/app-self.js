// ==================== 我的：登录用户 / 稍后再看 / 收藏夹 ====================
let selfInfo = { login: false, uid: 0, name: "", face: "", level: 0 };
let selfActive = false;
let selfStab = "watchlater";
let wlItems = [];
let favFolders = [];
let favItems = [];          // 当前收藏夹当前页条目（服务端按夹/页懒加载）
let favHasMore = false;
let favReqSeq = 0;          // 收藏夹翻页请求序号（丢弃过期响应）
let selfTabSeq = 0;         // 我的页面 TAB 切换序号（丢弃旧 TAB 的慢响应）
const selfLoaded = { watchlater: false, favorites: false };
let wlPage = 1;          // 稍后再看当前页
let favPage = 1;         // 收藏夹当前页
const SELF_PER_PAGE = 12; // 我的视图每页条数（与 UP 页视觉同步）
let favFolderId = "";     // 当前选中的收藏夹子 TAB（"" = 全部收藏夹汇总）

// 打开页面时填充 navbar 头像（若已登录）——用户名 + 头像
async function loadSelfChip() {
  try {
    const resp = await fetch(`/api/self`);
    const data = await resp.json();
    selfInfo = data;
    if (data.login) {
      const chip = document.getElementById("selfChip");
      const av = document.getElementById("selfChipAvatar");
      const fb = document.getElementById("selfChipFallback");
      const nameEl = document.getElementById("selfChipName");
      if (av) { av.onerror = selfChipAvatarError; av.src = data.face ? (avatarImageUrl(data.face, 160) || data.face) : ""; av.style.display = data.face ? "block" : "none"; }
      if (fb) {
        fb.textContent = (data.name || "?").charAt(0);
        fb.style.display = data.face ? "none" : "flex";
      }
      if (nameEl) nameEl.textContent = data.name || "";
      if (chip) chip.style.display = "flex";
    }
  } catch (e) { /* 忽略 */ }
}

// 头像加载失败时回退为用户名首字符
function selfChipAvatarError() {
  const av = document.getElementById("selfChipAvatar");
  const fb = document.getElementById("selfChipFallback");
  if (av) av.style.display = "none";
  if (fb) {
    fb.textContent = (selfInfo && selfInfo.name) ? selfInfo.name.charAt(0) : "?";
    fb.style.display = "flex";
  }
}

function openSelfView() {
  // 登录态只存在服务端（扫码登录写入），前端不持有明文
  if (!serverHasCookie) {
    askNotice({ message: "请先在右上角「设置 → 账号设置」中扫码登录后再查看「我的」" });
    openAccountModal();
    return;
  }
  if (!selfInfo.login) {
    // 登录态可能刚更新，重新取一次
    loadSelfChip();
  }
  selfActive = true;
  const view = document.getElementById("selfView");
  if (view) view.style.display = "block";
  renderSelfHeader();
  switchSelfTab("watchlater");
}

function closeSelfView() {
  selfActive = false;
  const view = document.getElementById("selfView");
  if (view) view.style.display = "none";
}

function renderSelfHeader() {
  const av = document.getElementById("selfAvatar");
  const fb = document.getElementById("selfAvatarFallback");
  const nm = document.getElementById("selfName");
  const uid = document.getElementById("selfUid");
  if (selfInfo.face) {
    if (av) { av.src = avatarImageUrl(selfInfo.face, 160) || selfInfo.face; av.style.display = "block"; }
    if (fb) fb.style.display = "none";
  } else {
    if (av) av.style.display = "none";
    if (fb) { fb.textContent = (selfInfo.name || "?").charAt(0); fb.style.display = "flex"; }
  }
  if (nm) nm.textContent = selfInfo.name || "未登录";
  if (uid) uid.textContent = selfInfo.uid ? ("UID: " + selfInfo.uid) : "";
}

function switchSelfTab(tab) {
  selfTabSeq++;
  selfStab = tab;
  document.querySelectorAll("#selfTabs .self-tab").forEach((t) => {
    t.classList.toggle("active", t.dataset.stab === tab);
  });
  const ft = document.getElementById("favFolderTabs");
  if (ft) ft.style.display = (tab === "favorites") ? "flex" : "none";
  if (tab === "watchlater") {
    if (!selfLoaded.watchlater) loadWatchLater();
    else renderWatchLater();
  } else if (tab === "favorites") {
    if (!selfLoaded.favorites) loadFavorites();
    else { renderFavFolderTabs(); renderFavorites(); }
  }
}

async function loadWatchLater() {
  const box = document.getElementById("selfContent");
  const tabSeq = selfTabSeq;
  if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i i-spin"><use href="#ic-loading"/></svg></div><div>正在加载稍后再看…</div></div>`;
  try {
    const resp = await fetch(`/api/watchlater`);
    const data = await resp.json();
    if (tabSeq !== selfTabSeq || selfStab !== "watchlater") return;
    if (data.error) {
      if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }
    wlItems = data.items || [];
    selfLoaded.watchlater = true;
    wlPage = 1;
    renderWatchLater();
  } catch (e) {
    if (tabSeq !== selfTabSeq || selfStab !== "watchlater") return;
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>加载失败: ${escapeHtml(e.message)}</div></div>`;
  }
}

function renderWatchLater() {
  const box = document.getElementById("selfContent");
  const wlCount = document.getElementById("wlCount");
  if (wlCount) wlCount.textContent = wlItems.length;
  if (!wlItems.length) {
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>稍后再看列表为空</div></div>`;
    return;
  }
  const totalPages = Math.ceil(wlItems.length / SELF_PER_PAGE);
  if (wlPage > totalPages) wlPage = totalPages;
  if (wlPage < 1) wlPage = 1;
  const start = (wlPage - 1) * SELF_PER_PAGE;
  const pageItems = wlItems.slice(start, start + SELF_PER_PAGE);
  const grid = `<div class="self-grid">${pageItems.map(selfVideoCard).join("")}</div>`;
  const pagination = renderPagination(wlPage, totalPages, "loadWatchLaterPage");
  if (box) box.innerHTML = grid + pagination;
  // 分P按钮默认隐藏，这里异步探测本页哪些视频是多P再显示
  queueMicrotask(revealMultiP);
}

function loadWatchLaterPage(page) {
  wlPage = page;
  renderWatchLater();
  const sv = document.getElementById("selfView");
  if (sv) sv.scrollTop = 0;
}

async function loadFavorites() {
  const box = document.getElementById("selfContent");
  const tabSeq = selfTabSeq;
  if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i i-spin"><use href="#ic-loading"/></svg></div><div>正在加载收藏夹…</div></div>`;
  try {
    // 先只拉收藏夹列表（不拉各夹全部分页），条目按当前夹分页懒加载
    const resp = await fetch(`/api/favorites`);
    const data = await resp.json();
    if (tabSeq !== selfTabSeq || selfStab !== "favorites") return;
    if (data.error) {
      if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>${escapeHtml(data.error)}</div></div>`;
      return;
    }
    // 去掉「全部」汇总 TAB 后，默认选中第一个收藏夹
    const folders = data.folders || [];
    favFolders = folders;
    favPage = 1;
    favItems = [];
    favHasMore = false;
    favFolderId = favFolders.length ? String(favFolders[0].id) : "";
    renderFavFolderTabs();
    if (favFolderId) {
      const okPage = await loadFavoritesPage(1);
      // 首屏条目失败时不能标成已加载，否则切走再回来不会重试。
      if (okPage && tabSeq === selfTabSeq) selfLoaded.favorites = true;
    } else {
      selfLoaded.favorites = true;
      renderFavorites();
    }
  } catch (e) {
    if (tabSeq !== selfTabSeq || selfStab !== "favorites") return;
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>加载失败: ${escapeHtml(e.message)}</div></div>`;
  }
}

function renderFavorites() {
  const box = document.getElementById("selfContent");
  const favCount = document.getElementById("favCount");
  const f = favFolderId ? favFolders.find((x) => String(x.id) === String(favFolderId)) : null;
  const totalVideos = favFolders.reduce((s, x) => s + (Number(x.media_count) || 0), 0);
  if (favCount) favCount.textContent = totalVideos;
  if (!favFolders.length) {
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>还没有创建收藏夹</div></div>`;
    return;
  }
  if (!favItems.length) {
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-inbox"/></svg></div><div>该收藏夹暂无内容</div></div>`;
    return;
  }
  const declared = f ? (Number(f.media_count) || 0) : 0;
  const totalCount = declared > 0 ? declared
    : (favPage - 1) * SELF_PER_PAGE + favItems.length + (favHasMore ? SELF_PER_PAGE : 0);
  const totalPages = Math.max(1, Math.ceil(totalCount / SELF_PER_PAGE));
  if (favPage > totalPages) favPage = totalPages;
  if (favPage < 1) favPage = 1;
  const grid = `<div class="self-grid">${favItems.map(v => selfVideoCard(v, f ? f.title : "")).join("")}</div>`;
  const pagination = renderPagination(favPage, totalPages, "loadFavoritesPage");
  if (box) box.innerHTML = grid + pagination;
  queueMicrotask(revealMultiP);
}

// 渲染收藏夹子 TAB 栏（仅各收藏夹分类，不含「全部」汇总），点击切换对应收藏夹
function renderFavFolderTabs() {
  const bar = document.getElementById("favFolderTabs");
  if (!bar) return;
  let html = "";
  for (const f of favFolders) {
    const cnt = Number(f.media_count) || 0;
    const active = String(f.id) === String(favFolderId) ? "active" : "";
    html += `<div class="fav-sub-tab ${active}" onclick='switchFavFolder(${jsAttr(f.id)})' title="${escapeAttr(f.title)}">${escapeHtml(f.title)} <span>${cnt}</span></div>`;
  }
  bar.innerHTML = html;
}

function switchFavFolder(id) {
  favFolderId = id;
  favPage = 1;
  favItems = [];
  favHasMore = false;
  renderFavFolderTabs();
  loadFavoritesPage(1);
}

async function fetchFavoritePage(folderId, page) {
  const url = `/api/favorites?folder_id=${encodeURIComponent(folderId)}&page=${encodeURIComponent(page)}&page_size=${SELF_PER_PAGE}`;
  const resp = await fetch(url);
  const data = await resp.json();
  if (!resp.ok || data.error) throw new Error(data.error || ("HTTP " + resp.status));
  return data;
}

async function loadFavoritesPage(page) {
  if (!favFolderId) { renderFavorites(); return true; }
  const seq = ++favReqSeq;
  const tabSeq = selfTabSeq;
  favPage = page;
  const box = document.getElementById("selfContent");
  try {
    const data = await fetchFavoritePage(favFolderId, page);
    if (seq !== favReqSeq || tabSeq !== selfTabSeq || selfStab !== "favorites") return false;
    favItems = data.items || [];
    favHasMore = !!data.has_more;
    const f = favFolders.find((x) => String(x.id) === String(favFolderId));
    if (f && data.media_count != null) f.media_count = data.media_count;
    renderFavFolderTabs();
    renderFavorites();
    const sv = document.getElementById("selfView");
    if (sv) sv.scrollTop = 0;
    return true;
  } catch (e) {
    if (seq !== favReqSeq || tabSeq !== selfTabSeq || selfStab !== "favorites") return false;
    if (box) box.innerHTML = `<div class="empty"><div class="icon"><svg class="i"><use href="#ic-error"/></svg></div><div>加载失败: ${escapeHtml(e.message)}</div></div>`;
    return false;
  }
}

// 切换/清除 B 站账号后清空本会话缓存，避免继续显示上一个账号的稍后再看/收藏夹
function invalidateSelfData() {
  selfLoaded.watchlater = false;
  selfLoaded.favorites = false;
  wlItems = [];
  favFolders = [];
  favItems = [];
  favHasMore = false;
  wlPage = 1;
  favPage = 1;
  favFolderId = "";
  if (selfActive) switchSelfTab(selfStab);
}

// 渲染一个视频卡片（稍后再看 / 收藏夹 共用）
// favName：收藏夹名字（仅 favorites 来源用，用于二级子目录；watchlater 传空）
function selfVideoCard(v, favName = "") {
  const dur = formatDuration(v.duration);
  const durHtml = dur ? `<span class="sc-duration">${dur}</span>` : "";
  const cover = v.cover
    ? `<div class="sc-cover-wrap"><img class="sc-cover" src="${escapeAttr(thumbUrl(v.cover, 320))}" alt="" loading="lazy" onerror="this.style.display='none'">${durHtml}</div>`
    : "";
  const ownerUid = String(v.owner_mid || "");
  const ownerFav = !!(ownerUid && Array.isArray(favUps) && favUps.some((u) => String(u.uid) === ownerUid));
  const ownerFavBtn = ownerUid
    ? `<button class="btn-favup sc-fav-btn${ownerFav ? " added" : ""}"${ownerFav ? " disabled" : ""} data-fav-uid="${escapeAttr(ownerUid)}" data-fav-name="${escapeAttr(v.owner_name || "")}" onclick="selfToggleFavUp(this)" title="${ownerFav ? "已收藏；如需移除请到「常用UP主」列表点 ×" : "把UP主加入常用UP主"}">${ownerFav ? "已收藏" : "收藏UP主"}</button>`
    : "";
  const owner = v.owner_name
    ? `<div class="sc-owner"><span class="sc-owner-name">UP: ${escapeHtml(v.owner_name)}</span></div>`
    : "";
  const direct = v.bvid
    ? `<a class="btn-direct" href="https://www.bilibili.com/video/${encodeURIComponent(v.bvid)}" target="_blank" rel="noopener">直达</a>`
    : "";
  // 分P按钮：与视频卡/动态卡同一套机制 —— 先隐藏，等 revealMultiP() 探测到
  // 「这条视频确实是多P」后才显示。单P视频不该出现这个按钮。
  const pagesBtn = v.bvid
    ? `<button class="btn-pages" style="display:none" data-bvid="${escapeAttr(v.bvid)}" data-kind="v" data-key="${escapeAttr(v.bvid)}" onclick='openPagesModal("v",${jsAttr(v.bvid)},${jsAttr(v.bvid)})'>分P</button>`
    : "";
  const isDl = v.bvid && (v.downloaded || isDownloadedCheck("0", v.bvid));
  const _loc = typeof isLocalDownloadMode === "function" && isLocalDownloadMode();
  const dl = v.bvid
    ? `<button class="btn-download${isDl && !_loc ? " downloaded" : ""}" ${isDl && !_loc ? "disabled" : ""} title="${isDl && _loc ? "服务器已下载过，点此保存到当前设备" : ""}" onclick='downloadVideo(${jsAttr(v.bvid)}, ${jsAttr(v.title)}, ${jsAttr(v.owner_name || "未知UP主")}, false, null, "", ${jsAttr(selfStab)}, ${jsAttr(favName)}, null, ${jsAttr(String(v.owner_mid || ""))})'>${isDl && !_loc ? "已下载" : "下载"}</button>`
    : "";
  // 移除按钮：稍后再看 / 收藏夹均支持；写操作需要服务端完整 Cookie（bili_jct）
  const aid = (v.aid !== undefined && v.aid !== null && String(v.aid) !== "") ? String(v.aid) : "";
  let removeBtn = "";
  if (aid) {
    if (selfStab === "watchlater") {
      removeBtn = `<button class="btn-remove" data-remove-kind="watchlater" data-aid="${escapeAttr(aid)}" onclick="removeSelfItem(this)">移除</button>`;
    } else if (selfStab === "favorites" && favFolderId) {
      removeBtn = `<button class="btn-remove" data-remove-kind="favorites" data-aid="${escapeAttr(aid)}" data-folder-id="${escapeAttr(String(favFolderId))}" onclick="removeSelfItem(this)">移除</button>`;
    }
  }
  // 分P弹窗下载时复用：标题/UP/来源（稍后再看或收藏夹）/收藏夹名
  if (v.bvid) {
    videoMetaById[v.bvid] = {
      title: v.title,
      username: v.owner_name || "未知UP主",
      dynType: "",
      source: selfStab,
      favName: favName || "",
      ownerUid: String(v.owner_mid || ""),
    };
  }
  return `<div class="self-card" data-bvid="${escapeAttr(v.bvid || '')}">
    ${cover}
    <div class="sc-body">
      <div class="sc-title">${escapeHtml(v.title)}</div>
      ${owner}
      <div class="dy-actions">${pagesBtn}${ownerFavBtn}${removeBtn}${direct}${dl}</div>
    </div>
  </div>`;
}

// 稍后再看 / 收藏夹卡片上的「收藏UP主 / 已收藏」按钮
function selfToggleFavUp(btn) {
  if (!btn) return;
  const uid = btn.dataset.favUid || "";
  if (!uid) return;
  const exists = favUps.some((u) => String(u.uid) === String(uid));
  // 已收藏后按钮禁用；移除只从「常用UP主」列表的 × 入口走
  if (exists) return;
  addUp(uid, btn.dataset.favName || "", "");
}

// 常用UP主变化后原地刷新「我的」卡片上的收藏按钮（不重渲染卡片）
function refreshSelfFavButtons() {
  const box = document.getElementById("selfContent");
  if (!box) return;
  const btns = box.querySelectorAll(".sc-fav-btn");
  for (const btn of btns) {
    const uid = String(btn.dataset.favUid || "");
    const on = !!uid && favUps.some((u) => String(u.uid) === uid);
    btn.classList.toggle("added", on);
    btn.disabled = on;
    btn.textContent = on ? "已收藏" : "收藏UP主";
    btn.title = on ? "已收藏；如需移除请到「常用UP主」列表点 ×" : "把UP主加入常用UP主";
  }
}

// 从稍后再看 / 收藏夹移除一个视频（只操作 B站账号列表，不动本地下载记录/文件）
async function removeSelfItem(btn) {
  if (!btn || btn.disabled) return;
  const kind = btn.dataset.removeKind || "";
  const aid = btn.dataset.aid || "";
  const folderId = btn.dataset.folderId || "";
  if (!aid) return;
  const isFav = kind === "favorites";
  const card = btn.closest ? btn.closest(".self-card") : null;
  const titleEl = card ? card.querySelector(".sc-title") : null;
  const title = (titleEl && titleEl.textContent) || "该视频";
  const ok = await askConfirm({
    title: isFav ? "取消收藏" : "移除稍后再看",
    message: isFav
      ? ("确定把「" + title + "」从当前收藏夹移除吗？")
      : ("确定把「" + title + "」从稍后再看移除吗？"),
    foot: isFav
      ? "只从 B站账号的收藏夹移除，不会删除本地下载记录/文件；取消收藏后需手动重新收藏。"
      : "只从 B站账号的稍后再看移除，不会删除本地下载记录/文件。",
    okText: "移除",
    danger: true,
  });
  if (!ok) return;
  btn.disabled = true;
  const oldText = btn.textContent;
  btn.textContent = "移除中…";
  try {
    const url = isFav ? "/api/favorites/remove" : "/api/watchlater/remove";
    const payload = isFav ? { folder_id: folderId, aid: aid } : { aid: aid };
    const resp = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await resp.json().catch(() => ({}));
    if (!resp.ok || d.ok === false || d.error) {
      const msg = d.error || ("HTTP " + resp.status);
      showToast("移除失败：" + msg, "err");
      btn.disabled = false;
      btn.textContent = oldText;
      if (d.code === "need_csrf") {
        askNotice({
          title: "需要重新授权",
          message: "移除操作需要有效的 B站登录态。请到「设置 → 账号设置」重新扫码登录后再试。",
        });
        if (typeof openAccountModal === "function") openAccountModal();
      }
      return;
    }
    showToast(isFav ? "已取消收藏" : "已从稍后再看移除");
    if (isFav) {
      const remain = favItems.filter((x) => String(x.aid) !== aid);
      favItems = remain;
      const f = favFolders.find((x) => String(x.id) === String(folderId));
      if (f && Number(f.media_count) > 0) f.media_count = Number(f.media_count) - 1;
      renderFavFolderTabs();
      let targetPage = favPage;
      if (!remain.length && favPage > 1) targetPage = favPage - 1;
      await loadFavoritesPage(targetPage);
    } else {
      wlItems = wlItems.filter((x) => String(x.aid) !== aid);
      renderWatchLater();
    }
  } catch (e) {
    showToast("移除失败：" + (e && e.message ? e.message : "网络异常"), "err");
    btn.disabled = false;
    btn.textContent = oldText;
  }
}

// ==================== 登录门（非回环部署，单用户固定账号）====================
// 账号/密码在数据库 app_config 表。登录成功后把令牌存 localStorage，
// fetch 包装器在每次 /api/ 请求上注入 X-Access-Token。
async function boot() {
  document.getElementById("loginOverlay").classList.remove("show");
  try {
    const resp = await fetch("/api/me");
    const d = await resp.json();
window.__imgAuthEnabled = !!d.auth_enabled;
window.__imgProxyKey = d.image_key || "";
window.__loginUser = d.user || "";
    // 以「本次请求是否已通过鉴权」为准，而不是「服务端有没有开鉴权」。
    // 旧字段 needs_login 曾被误当作后者使用，导致登录后刷新仍被弹窗。
    if (d.authenticated === true || d.needs_login === false) {
      await syncDownloadPrefs();
      initApp();
      return;
    }
  } catch (e) {
    // /api/me 免鉴权，正常不会到这里；保守起见继续弹登录框
  }
  document.getElementById("loginOverlay").classList.add("show");
}

async function submitLogin() {
  const u = document.getElementById("authUser");
  const p = document.getElementById("authPass");
  const err = document.getElementById("authErr");
  const username = (u.value || "").trim();
  const password = p.value || "";
  if (!username || !password) { err.textContent = "请输入账号和密码"; return; }
  err.textContent = "";
  try {
    const resp = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: username, password: password })
    });
    const d = await resp.json().catch(() => ({}));
    if (resp.ok && d.ok && d.token) {
      try { localStorage.setItem("bili_token_input", d.token); } catch (e) {}
      window.__imgAuthEnabled = true;
      window.__imgProxyKey = d.image_key || "";
      window.__loginUser = d.user || username;
      document.getElementById("loginOverlay").classList.remove("show");
      await syncDownloadPrefs();
      initApp();
      return;
    }
    err.textContent = d.error || "账号或密码错误";
  } catch (e) {
    err.textContent = "网络错误，请重试";
  }
}

// 登出：通知服务端（带 token），无论结果都清本地凭证并显示登录门。
async function logout() {
  try {
    await fetch("/api/logout", { method: "POST" });
  } catch (e) { /* 网络失败也要清本地凭证 */ }
  _bldAuthLost = true;
  try { stopBackgroundPolls(); } catch (e) {}
  try { localStorage.removeItem("bili_token_input"); } catch (e) {}
  window.__imgProxyKey = "";
  window.__loginUser = "";
  serverHasCookie = false;
  const loginOverlay = document.getElementById("loginOverlay");
  if (loginOverlay) loginOverlay.classList.add("show");
}

// 登出前确认：点「取消」不退出；点「确认登出」才执行原 logout()
async function confirmLogout() {
  // 先收起设置下拉菜单，避免浮在确认弹窗后面
  var m = document.getElementById('navSettingsMenu'); if (m) m.style.display = 'none';
  var ok = false;
  if (typeof askConfirm === 'function') {
    ok = await askConfirm({
      title: '确认登出',
      message: '确定要退出当前账号登录吗？',
      lines: ['退出后当前浏览器需重新登录才能继续使用。', '服务器上的下载与监控任务照常运行，不受退出影响。'],
      okText: '确认登出',
      danger: true,
    });
  } else {
    ok = window.confirm('确定要退出当前账号登录吗？');
  }
  if (ok) await logout();
}

// ==================== 修改密码 ====================
// 改密由后端校验原密码并写库，成功后返回新令牌（令牌按库内账号密码现算，
// 改完旧令牌立刻失效），这里换掉 localStorage 里的值即可继续使用。
// 打开账号设置时清空密码输入，避免上次残留（账号默认填当前登录名）。
function clearPwdForm() {
  const u = document.getElementById("pwdUser");
  const o = document.getElementById("pwdOld");
  const n = document.getElementById("pwdNew");
  const err = document.getElementById("pwdErr");
  if (u) u.value = window.__loginUser || (document.getElementById("authUser") || {}).value || "";
  for (const el of [o, n]) if (el) el.value = "";
  if (err) err.textContent = "";
}

let pwdSaving = false;
async function submitPwd() {
  if (pwdSaving) return;
  const u = (document.getElementById("pwdUser") || {}).value || "";
  const oldP = (document.getElementById("pwdOld") || {}).value || "";
  const newP = (document.getElementById("pwdNew") || {}).value || "";
  const err = document.getElementById("pwdErr");
  const btn = document.getElementById("pwdSubmitBtn");
  const setErr = (t) => { if (err) err.textContent = t; };
  if (!u.trim()) { setErr("账号不能为空"); return; }
  if (!oldP) { setErr("请输入原密码"); return; }
  // 新密码留空 = 只改账号、密码不动；但「填了却全是空格」是真的错误，
  // 后端会拒绝（空密码等于不设防），这里提前提示，省一次往返。
  if (newP && !newP.trim()) {
    setErr("新密码不能全为空格；只想改账号请把新密码留空");
    return;
  }
  if (newP.length > 256) { setErr("新密码过长（最多 256 个字符）"); return; }
  if (u.trim().length > 128) { setErr("账号过长（最多 128 个字符）"); return; }
  setErr("");
  pwdSaving = true;
  if (btn) btn.disabled = true;
  try {
    const resp = await fetch("/api/change_password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: u.trim(), old_password: oldP, new_password: newP })
    });
    const d = await resp.json().catch(() => ({}));
    if (resp.ok && d.ok && d.token) {
      try { localStorage.setItem("bili_token_input", d.token); } catch (e) {}
      window.__imgProxyKey = d.image_key || "";
      window.__loginUser = d.user || u.trim();
      showToast("账号密码已保存，本次登录继续有效");
      clearPwdForm();
      return;
    }
    setErr(d.error || ("修改失败（HTTP " + resp.status + "）"));
  } catch (e) {
    setErr("网络错误，请重试");
  } finally {
    pwdSaving = false;
    if (btn) btn.disabled = false;
  }
}
