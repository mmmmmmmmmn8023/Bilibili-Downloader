// ==================== 扫码登录（二维码）====================

let qrTimer = null;       // 轮询定时器
let qrCountdownTimer = null; // 倒计时定时器
let qrKey = "";            // 当前票据 key
// 轮询间隔（秒）：未扫/已扫均 2 秒，避免过频触发风控
const QR_POLL_INTERVAL = 2000;

function openQrModal() {
  // 先关闭 Cookie 弹窗，避免两个弹窗叠加 / 关 Cookie 弹窗时连带隐藏扫码弹窗
  closeAccountModal();
  document.getElementById("qrModal").classList.add("show");
  refreshQr();
}

function closeQrModal() {
  document.getElementById("qrModal").classList.remove("show");
  stopQrPolling();
}

function stopQrPolling() {
  if (qrTimer) { clearInterval(qrTimer); qrTimer = null; }
  if (qrCountdownTimer) { clearInterval(qrCountdownTimer); qrCountdownTimer = null; }
}

// 生成新二维码：调后端 /api/qr/generate，拿到 base64 PNG + key，启动轮询
async function refreshQr() {
  stopQrPolling();
  const loading = document.getElementById("qrLoading");
  const img = document.getElementById("qrImg");
  const expiredTip = document.getElementById("qrExpiredTip");
  const statusEl = document.getElementById("qrStatus");
  const cdEl = document.getElementById("qrCountdown");
  loading.style.display = "block";
  img.style.display = "none";
  expiredTip.style.display = "none";
  statusEl.textContent = "正在生成二维码…";
  cdEl.textContent = "";
  try {
    const resp = await fetch("/api/qr/generate", { method: "POST" });
    if (!resp.ok) throw new Error("HTTP " + resp.status);
    const d = await resp.json();
    if (d.qr_unavailable) {
      statusEl.textContent = d.error || "二维码不可用";
      loading.style.display = "none";
      return;
    }
    if (!d.ok) {
      statusEl.textContent = d.error || "生成失败";
      loading.style.display = "none";
      return;
    }
    qrKey = d.qrcode_key;
    img.src = "data:image/png;base64," + d.image;
    img.style.display = "block";
    loading.style.display = "none";
    statusEl.textContent = "等待扫码…";
    startQrPolling();
    startQrCountdown(d.expires_in || 180);
  } catch (e) {
    loading.style.display = "none";
    statusEl.textContent = "生成失败: " + e.message;
  }
}

function startQrPolling() {
  stopQrPolling();
  qrTimer = setInterval(pollQr, QR_POLL_INTERVAL);
}

// 倒计时显示（从 /api/qr/status 取剩余秒数，保证与服务端一致）
async function startQrCountdown(initial) {
  let remain = initial;
  const cdEl = document.getElementById("qrCountdown");
  if (cdEl) cdEl.textContent = `二维码有效剩余 ${remain}s`;
  try {
    const r = await fetch("/api/qr/status");
    if (!r.ok) throw new Error("HTTP " + r.status);
    const s = await r.json();
    if (typeof s.expires_in === "number" && s.expires_in > 0) remain = s.expires_in;
  } catch (e) { /* 取不到则用 initial */ }
  if (qrCountdownTimer) clearInterval(qrCountdownTimer);
  qrCountdownTimer = setInterval(() => {
    remain--;
    if (remain <= 0) {
      if (cdEl) cdEl.textContent = "二维码已失效";
      stopQrPolling();
      const expiredTip = document.getElementById("qrExpiredTip");
      const img = document.getElementById("qrImg");
      if (img) img.style.display = "none";
      if (expiredTip) expiredTip.style.display = "block";
      const statusEl = document.getElementById("qrStatus");
      if (statusEl) statusEl.textContent = "二维码已失效，请刷新";
      return;
    }
    if (cdEl) cdEl.textContent = `二维码有效剩余 ${remain}s`;
  }, 1000);
}

async function pollQr() {
  const statusEl = document.getElementById("qrStatus");
  try {
    const resp = await fetch("/api/qr/poll", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ qrcode_key: qrKey }),
    });
    const d = await resp.json();
    if (!d.ok && d.error) {
      statusEl.textContent = d.error;
      stopQrPolling();
      return;
    }
    const status = d.status;
    if (status === "scanning") {
      statusEl.textContent = "等待扫码…";
    } else if (status === "confirming") {
      statusEl.textContent = "已扫码，请在手机上确认登录";
    } else if (status === "expired") {
      statusEl.textContent = "二维码已失效，请刷新";
      stopQrPolling();
      const expiredTip = document.getElementById("qrExpiredTip");
      const img = document.getElementById("qrImg");
      if (img) img.style.display = "none";
      if (expiredTip) expiredTip.style.display = "block";
    } else if (status === "success") {
      // 登录成功：后端已把 SESSDATA 写入数据库，**不再回传明文**。
      // 前端不保存 cookie，后续请求由后端兜底；这里只刷新状态与用户信息。
      stopQrPolling();
      cookie = "";
      serverHasCookie = d.has_sessdata !== false;
      _lsDel("bilibili_sessdata");
      // 先提示用户“登录成功”，延迟再关弹窗，避免成功提示一闪而过
      statusEl.textContent = "登录成功，正在刷新…";
      setTimeout(async () => {
        closeQrModal();
        updateCookieStatus();
        await verifyCookie();
        // 换账号登录成功后清掉「我的」里上一个账号的稍后再看/收藏夹缓存
        if (typeof invalidateSelfData === "function") invalidateSelfData();
        await loadSelfChip();
        if (typeof selfActive !== "undefined" && selfActive) renderSelfHeader();
        if (d.self && d.self.name) {
          const chip = document.getElementById("selfChip");
          if (chip) chip.style.display = "flex";
        }
      }, 1200);
    }
  } catch (e) {
    // 轮询失败（网络抖动）忽略，下一轮继续
  }
}

// ==================== 图片预览 ====================

// 全屏图片预览：单图预览与图文图片集共用同一层。
// 默认显示服务端 1280px WebP 预览图，原图仅点「查看原图」时按需加载；
// 协议统一升级为 https，避免 HTTPS 页面下 http 图片被 Mixed Content 拦成空白大图。
let previewImages = [];
let previewIndex = 0;
let previewSwiped = false;   // 刚发生过滑动时抑制紧随其后的 click 关闭
let previewLoadToken = 0;    // 异步加载序号：快速连点/关闭后丢弃过期回调
let previewShowingRaw = false; // 当前是否已切换到原图（默认用 1280 预览）
// 预加载缓存：url -> 已开始加载并尽量完成解码的 Image。
// 点下一张时若原图已在缓存里，img.src 切换基本是瞬时的，不会出现
// "停在旧图/空白，等新图下载完才整体显示" 的卡顿感。
const previewPreload = new Map();

// 全屏默认显示 1280px 本地代理预览图；原图只在点「查看原图」时加载。
function previewDisplayUrl(raw) {
  const local = (typeof localImageUrl === "function") ? localImageUrl(raw, 1280) : "";
  return local || normalizeImageUrl(raw);
}

function preloadPreviewImage(url) {
  if (!url) return null;
  let im = previewPreload.get(url);
  if (im) return im;
  im = new Image();
  im.decoding = "async";
  if (typeof im.addEventListener === "function") {
    im.addEventListener("error", () => {
      if (previewPreload.get(url) === im) previewPreload.delete(url);
    }, { once: true });
  }
  im.src = url;
  if (typeof im.decode === "function") {
    try { im.decode().catch(() => {}); } catch (e) {}
  }
  previewPreload.set(url, im);
  // 只保留当前/相邻共 3~4 张预览位图，避免翻很多图后常驻大量已解码图像占内存
  while (previewPreload.size > 4) {
    const oldest = previewPreload.keys().next().value;
    previewPreload.delete(oldest);
  }
  return im;
}

// 只预取当前及紧邻的上一张/下一张（预览图，不预取原图）
function preloadPreviewAround(index) {
  const n = previewImages.length;
  if (!n) return;
  const at = ((index % n) + n) % n;
  const idxs = [at];
  if (n > 1) {
    idxs.push((at + 1) % n, (at - 1 + n) % n);
  }
  for (const idx of idxs) {
    const raw = previewImages[idx] || "";
    const disp = previewDisplayUrl(raw);
    if (disp) preloadPreviewImage(disp);
  }
}

// 等待图片真正加载并解码完成（失败时 resolve(null)，不阻塞界面）
function waitPreviewImage(url) {
  const im = preloadPreviewImage(url);
  if (!im) return Promise.resolve(null);
  return new Promise((resolve) => {
    const finish = () => {
      if (typeof im.decode === "function") {
        try {
          im.decode().then(
            () => resolve(im.naturalWidth > 0 ? im : null),
            () => resolve(im.naturalWidth > 0 ? im : null)
          );
          return;
        } catch (e) {}
      }
      resolve(im);
    };
    if (im.complete) {
      if (im.naturalWidth > 0) finish();
      else { previewPreload.delete(url); resolve(null); }
      return;
    }
    if (typeof im.addEventListener === "function") {
      im.addEventListener("load", finish, { once: true });
      im.addEventListener("error", () => {
        previewPreload.delete(url);   // 失败不留在缓存里，下次可重试
        resolve(null);
      }, { once: true });
    } else {
      finish();
    }
  });
}

function previewImage(url) {
  const safe = normalizeImageUrl(url);
  openImagePreview(safe ? [safe] : [], 0);
}

// 图文图片集：传动态 id 与起始序号，打开该动态的全部图片
function openDynGallery(dynId, startIndex) {
  const d = (typeof dynById !== "undefined") ? dynById[dynId] : null;
  const imgs = (d && Array.isArray(d.images) ? d.images : [])
    .map(normalizeImageUrl).filter(Boolean);
  if (!imgs.length) return;
  openImagePreview(imgs, startIndex);
}

function openImagePreview(images, startIndex) {
  if (!images || !images.length) return;
  previewImages = images;
  previewIndex = Math.max(0, Math.min(images.length - 1, Number(startIndex) || 0));
  previewShowingRaw = false;
  preloadPreviewAround(previewIndex);
  renderImagePreview();
  document.getElementById("imgPreview").classList.add("show");
}

function renderImagePreview() {
  const img = document.getElementById("imgPreviewImg");
  if (!img) return;
  const overlay = document.getElementById("imgPreview");
  const raw = previewImages[previewIndex] || "";
  const url = previewDisplayUrl(raw);
  previewShowingRaw = false;
  img.onload = null;
  img.onerror = null;
  preloadPreviewAround(previewIndex);
  const token = ++previewLoadToken;
  const rawBtn = document.getElementById("imgPreviewRaw");
  if (rawBtn) rawBtn.style.display = (raw && url && url !== normalizeImageUrl(raw)) ? "" : "none";
  if (img.getAttribute("src") !== url) {
    // 新图完全加载+解码完成后才切换显示，避免出现半张图/旧图一闪的卡顿感。
    // 加载期间隐藏图片并显示加载指示（overlay.loading）。
    if (overlay) overlay.classList.add("loading");
    waitPreviewImage(url).then((im) => {
      if (token !== previewLoadToken) return;
      if (previewDisplayUrl(previewImages[previewIndex] || "") !== url) return;
      // 预览失败时回退原图地址，避免一直卡在加载中或空白
      img.src = im ? url : normalizeImageUrl(raw);
      if (overlay) overlay.classList.remove("loading");
    });
  } else if (overlay) {
    overlay.classList.remove("loading");
  }
  const count = document.getElementById("imgPreviewCount");
  if (count) count.textContent = previewImages.length > 1
    ? `${previewIndex + 1} / ${previewImages.length}` : "";
  const prev = document.getElementById("imgPreviewPrev");
  const next = document.getElementById("imgPreviewNext");
  const single = previewImages.length <= 1;
  if (prev) prev.style.display = single ? "none" : "";
  if (next) next.style.display = single ? "none" : "";
}

function showPreviewOriginal(e) {
  if (e) e.stopPropagation();
  const raw = previewImages[previewIndex] || "";
  const full = normalizeImageUrl(raw);
  const img = document.getElementById("imgPreviewImg");
  if (!full || !img) return;
  previewShowingRaw = true;
  const overlay = document.getElementById("imgPreview");
  if (overlay) overlay.classList.add("loading");
  img.onload = function () {
    img.onload = null;
    if (overlay) overlay.classList.remove("loading");
  };
  img.onerror = function () {
    img.onerror = null;
    if (overlay) overlay.classList.remove("loading");
  };
  img.src = full;
  const rawBtn = document.getElementById("imgPreviewRaw");
  if (rawBtn) rawBtn.style.display = "none";
}

function imagePreviewStep(delta) {
  if (previewImages.length <= 1) return;
  previewIndex = (previewIndex + delta + previewImages.length) % previewImages.length;
  previewShowingRaw = false;
  renderImagePreview();
}

function closeImagePreview() {
  const overlay = document.getElementById("imgPreview");
  if (overlay) overlay.classList.remove("show");
  if (overlay) overlay.classList.remove("loading");
  previewLoadToken++;
  const img = document.getElementById("imgPreviewImg");
  if (img) {
    img.onload = null;
    img.onerror = null;
    img.removeAttribute("src");
  }
  const rawBtn = document.getElementById("imgPreviewRaw");
  if (rawBtn) rawBtn.style.display = "none";
  for (const im of previewPreload.values()) {
    try { im.src = ""; } catch (e) {}
  }
  previewPreload.clear();
  previewShowingRaw = false;
  previewImages = [];
  previewIndex = 0;
}

// 全屏预览的左右滑动切换（只在横向位移足够大且明显大于纵向位移时触发）
(function bindImagePreviewSwipe() {
  const overlay = document.getElementById("imgPreview");
  if (!overlay) return;
  let sx = 0, sy = 0, tracking = false;
  overlay.addEventListener("touchstart", (e) => {
    if (e.touches.length !== 1) return;
    sx = e.touches[0].clientX;
    sy = e.touches[0].clientY;
    tracking = true;
  }, { passive: true });
  overlay.addEventListener("touchend", (e) => {
    if (!tracking) return;
    tracking = false;
    const t = e.changedTouches[0];
    const dx = t.clientX - sx;
    const dy = t.clientY - sy;
    if (Math.abs(dx) > 40 && Math.abs(dx) > Math.abs(dy) * 1.2) {
      previewSwiped = true;
      setTimeout(() => { previewSwiped = false; }, 400);
      imagePreviewStep(dx < 0 ? 1 : -1);
    }
  }, { passive: true });
})();

// 遮罩点击关闭：刚滑动切换完的那一下 click 不关闭
function onImagePreviewBackdropClick() {
  if (previewSwiped) { previewSwiped = false; return; }
  closeImagePreview();
}

// ==================== 工具函数 ====================

// 把文字里的 [表情名] 占位符替换成真正的表情图片（emoji_map 由后端从 rich_text_nodes 提取）
function renderTextWithEmoji(text, emojiMap) {
  let html = escapeHtml(text);
  if (!emojiMap || typeof emojiMap !== "object") return html;
  for (const [name, url] of Object.entries(emojiMap)) {
    if (!name || !url) continue;
    // 表情 icon_url 由后端原样透传，B站 可能给 http:// —— HTTPS 页面下会被
    // Mixed Content 拦成破图，这里与封面统一升到 https。
    const safeUrl = normalizeImageUrl(url);
    if (!safeUrl) continue;
    // 文字已被 escapeHtml，占位符里的特殊字符（如 &）也要转义后再匹配
    const escapedName = escapeHtml(name);
    const _emojiSrc = (typeof localImageUrl === "function" ? localImageUrl(safeUrl, 64) : "") || safeUrl;
    const imgTag = `<img class="dy-emoji" src="${escapeAttr(_emojiSrc)}" alt="${escapeAttr(name)}" title="${escapeAttr(name)}" loading="lazy">`;
    html = html.split(escapedName).join(imgTag);
  }
  return html;
}

function escapeHtml(str) {
  const div = document.createElement("div");
  div.textContent = str || "";
  // textContent→innerHTML 已转义 &<>；这里补转义引号，使其可安全用于属性位。
  // 先转 & 产生的 &amp; 里的 & 不受影响；只把字面引号转成实体，不会重复转义。
  return div.innerHTML.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function escapeAttr(str) {
  // 场景：`onclick="fn('${escapeAttr(val)}')"`——双引号属性里的单引号 JS 字符串。
  // 必须同时满足两层：JS 层（\ 和 ' 要转义）+ HTML 属性层（" 和 & 要转义）。
  // 以前漏了反斜杠：标题以 \ 结尾时会把结尾的 ' 吃掉，轻则语法错误点不动，重则可注入。
  const s = (str == null) ? "" : String(str);
  return s.replace(/&/g, "&amp;")     // 必须最先，否则会二次转义后面前面产生的实体
          .replace(/\\/g, "\\\\")
          .replace(/'/g, "\\'")
          .replace(/"/g, "&quot;")
          .replace(/\r?\n/g, " ");
}

// 安全地把值编码为「单引号 HTML 属性内的 JS 字符串字面量」：
// 先用 JSON.stringify 得到双引号包裹的 JS 字符串（自动转义 " \ 等），
// 再做一轮 HTML 属性转义（先 & 后引号，顺序不能反）。
// 关键点：JSON.stringify 不转义 & 和 "，而浏览器会「先解 HTML 实体、再交给 JS 引擎」，
// 所以只把 ' 换成 &#39; 是不够的——攻击者用标题 x&quot;});evil()// 就能闭合字符串并执行。
// 必须像 escapeAttr 那样把 & " ' < > 全部转成实体，让解码后仍是等价的字符串内容。
function jsAttr(s) {
  return JSON.stringify(s == null ? "" : s)
    .replace(/&/g, "&amp;")   // 必须最先
    .replace(/'/g, "&#39;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

// 视频时长格式化：支持秒数（数字或纯数字字符串）或已格式化的 "MM:SS" / "H:MM:SS"
function formatDuration(dur) {
  if (dur == null || dur === "") return "";
  // 已是 MM:SS / H:MM:SS 形式，直接用
  if (typeof dur === "string" && /^\d{1,2}(:\d{2}){1,2}$/.test(dur.trim())) return dur.trim();
  const sec = parseInt(dur, 10);
  if (isNaN(sec) || sec <= 0) return "";
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  const pad = (x) => String(x).padStart(2, "0");
  return h > 0 ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}
