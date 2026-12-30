// ==================== 通用工具层（最先加载） ====================
// 职责：HTML/JS 属性转义（escapeHtml / escapeAttr / jsAttr）、确认与提示弹窗（askConfirm/askNotice）、
// toast 提示（showToast）、全屏图片大图预览。业务模块（search/download/history 等）共用这些工具，
// 不再把通用函数散落在 app-history.js / app-account.js 里。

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

// ==================== 通用确认弹窗 ====================
// 替代浏览器原生 confirm()：样式随主题、不阻塞渲染、移动端表现一致。
// 用法：if (!(await askConfirm({...}))) return;
let _confirmResolver = null;
let _confirmReturnFocus = null;

function askConfirm(opts) {
  const o = opts || {};
  const modal = document.getElementById("confirmModal");
  if (!modal) {
    // 兜底：弹窗节点缺失时退回原生 confirm，避免功能直接失效
    return Promise.resolve(window.confirm(o.message || "确认操作？"));
  }
  // 前一个确认还开着：先按"取消"收掉，避免 Promise 悬挂
  if (_confirmResolver) {
    const r = _confirmResolver;
    _confirmResolver = null;
    try { r(false); } catch (e) {}
  }
  if (!modal.classList.contains("show")) _confirmReturnFocus = document.activeElement;
  const setText = (id, txt) => {
    const el = document.getElementById(id);
    if (el) el.textContent = txt || "";
  };
  setText("confirmTitle", o.title || "确认");
  setText("confirmMessage", o.message || "");
  const linesEl = document.getElementById("confirmLines");
  if (linesEl) {
    linesEl.innerHTML = (o.lines || [])
      .filter(Boolean)
      .map((t) => `<li>${escapeHtml(t)}</li>`)
      .join("");
  }
  setText("confirmFoot", o.foot || "");
  const okBtn = document.getElementById("confirmOkBtn");
  if (okBtn) {
    okBtn.textContent = o.okText || "确定";
    // 危险操作（删除/清空）用红色按钮，视觉上区别于普通确认
    okBtn.classList.toggle("danger", !!o.danger);
  }
  modal.classList.add("show");
  // 让「取消」先获得焦点：危险操作时回车不应直接触发"确定"
  const cancelBtn = modal.querySelector(".btn-secondary");
  if (cancelBtn) { try { cancelBtn.focus(); } catch (e) {} }
  return new Promise((resolve) => { _confirmResolver = resolve; });
}

function resolveConfirm(ok) {
  const modal = document.getElementById("confirmModal");
  if (modal) modal.classList.remove("show");
  const back = _confirmReturnFocus;
  _confirmReturnFocus = null;
  const r = _confirmResolver;
  _confirmResolver = null;
  if (back && back.isConnected && typeof back.focus === "function") {
    try { back.focus(); } catch (e) {}
  }
  if (r) { try { r(!!ok); } catch (e) {} }
}

// 站内提示弹窗：复用 confirmModal，但隐藏「取消」、只留一个「知道了」。
// 替代浏览器原生 alert() —— 样式随主题、不阻塞渲染、移动端表现一致。
// 与 askConfirm 的区别：只有一个出口，不需要用户做选择。
function askNotice(opts) {
  const o = opts || {};
  const modal = document.getElementById("confirmModal");
  if (!modal) {
    // 兜底：节点缺失时退回原生 alert
    window.alert(o.message || "");
    return Promise.resolve();
  }
  if (_confirmResolver) {
    const r = _confirmResolver;
    _confirmResolver = null;
    try { r(false); } catch (e) {}
  }
  if (!modal.classList.contains("show")) _confirmReturnFocus = document.activeElement;
  const setText = (id, txt) => {
    const el = document.getElementById(id);
    if (el) el.textContent = txt || "";
  };
  setText("confirmTitle", o.title || "提示");
  setText("confirmMessage", o.message || "");
  const linesEl = document.getElementById("confirmLines");
  if (linesEl) {
    linesEl.innerHTML = (o.lines || []).filter(Boolean)
      .map((t) => `<li>${escapeHtml(t)}</li>`).join("");
  }
  setText("confirmFoot", o.foot || "");
  const okBtn = document.getElementById("confirmOkBtn");
  const cancelBtn = document.getElementById("confirmCancelBtn");
  if (okBtn) {
    okBtn.textContent = o.okText || "知道了";
    okBtn.classList.remove("danger");
  }
  if (cancelBtn) cancelBtn.style.display = "none";   // 提示模式：隐藏取消
  modal.classList.add("show");
  // 必须在弹窗显示后再聚焦；隐藏元素无法获得焦点
  if (okBtn) { try { okBtn.focus(); } catch (e) {} }
  return new Promise((resolve) => {
    // 包一层，关闭后恢复「取消」按钮，避免影响后续 askConfirm
    _confirmResolver = (v) => {
      if (cancelBtn) cancelBtn.style.display = "";
      resolve(v);
    };
  });
}

// 操作提示 toast：type 可选 ok（默认，绿）/ info（蓝）/ warn（橙）/ err（红）。
// 支持用 \n 分行；停留时间按文案长度自适应（最长 9 秒），避免长提示来不及看。
function showToast(msg, type) {
  let el = document.getElementById("dlToast");
  if (!el) {
    el = document.createElement("div");
    el.id = "dlToast";
    el.className = "dl-toast";
    document.body.appendChild(el);
  }
  const t = type === "ok" ? "" : (type || "");
  const text = String(msg == null ? "" : msg);
  el.className = "dl-toast" + (t ? " " + t : "");
  el.setAttribute("role", t === "err" ? "alert" : "status");
  el.setAttribute("aria-live", t === "err" ? "assertive" : "polite");
  el.setAttribute("aria-atomic", "true");
  el.setAttribute("aria-hidden", "false");
  el.textContent = text;
  el.classList.add("show");
  clearTimeout(el._timer);
  const dur = Math.min(9000, Math.max(4000, text.length * 90));
  el._timer = setTimeout(() => {
    el.classList.remove("show");
    el.setAttribute("aria-hidden", "true");
  }, dur);
}

// ==================== 图片预览 ====================

// 全屏图片预览：单图预览与图文图片集共用同一层。
// 默认直接加载原图；协议统一升级为 https，避免 HTTPS 页面下 http 图片被 Mixed Content 拦成空白大图。
let previewImages = [];
let previewIndex = 0;
let previewSwiped = false;   // 刚发生过滑动时抑制紧随其后的 click 关闭
let previewLoadToken = 0;    // 异步加载序号：快速连点/关闭后丢弃过期回调
// 预加载缓存：url -> 已开始加载并尽量完成解码的 Image。
// 点下一张时若原图已在缓存里，img.src 切换基本是瞬时的，不会出现
// "停在旧图/空白，等新图下载完才整体显示" 的卡顿感。
const previewPreload = new Map();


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

// 只预取当前及紧邻的上一张/下一张原图（不再预取下下张，缓存上限 4 张）
function preloadPreviewAround(index) {
  const n = previewImages.length;
  if (!n) return;
  const at = ((index % n) + n) % n;
  const idxs = [at];
  if (n > 1) {
    idxs.push((at + 1) % n, (at - 1 + n) % n);
  }
  for (const idx of idxs) {
    const raw = normalizeImageUrl(previewImages[idx] || "");
    if (raw) preloadPreviewImage(raw);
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
  preloadPreviewAround(previewIndex);
  renderImagePreview();
  document.getElementById("imgPreview").classList.add("show");
}

function renderImagePreview() {
  const img = document.getElementById("imgPreviewImg");
  if (!img) return;
  const overlay = document.getElementById("imgPreview");
  const url = normalizeImageUrl(previewImages[previewIndex] || "");
  img.onload = null;
  img.onerror = null;
  preloadPreviewAround(previewIndex);
  const token = ++previewLoadToken;
  if (img.getAttribute("src") !== url) {
    // 新图完全加载+解码完成后才切换显示，避免出现半张图/旧图一闪的卡顿感。
    // 加载期间隐藏图片并显示加载指示（overlay.loading）。
    if (overlay) overlay.classList.add("loading");
    waitPreviewImage(url).then((im) => {
      if (token !== previewLoadToken) return;
      if (normalizeImageUrl(previewImages[previewIndex] || "") !== url) return;
      // 原图加载/解码失败也设置 src：交给浏览器显示占位文本，避免一直卡在加载中
      img.src = url;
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

function imagePreviewStep(delta) {
  if (previewImages.length <= 1) return;
  previewIndex = (previewIndex + delta + previewImages.length) % previewImages.length;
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
  for (const im of previewPreload.values()) {
    try { im.src = ""; } catch (e) {}
  }
  previewPreload.clear();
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

// ==================== 设置弹窗未保存状态标记 ====================
// 未保存状态仅作内部标记（供「立即检查」等逻辑判断），不弹窗拦截关闭，按钮文字固定为「保存设置」。
var _settingsDirtyState = {};
function _saveBtnOfModal(modalId) {
  var m = document.getElementById(modalId);
  return m ? m.querySelector('.modal-actions .btn-primary') : null;
}
function markSettingsDirty(modalId) {
  _settingsDirtyState[modalId] = true;
}
function clearSettingsDirty(modalId) {
  delete _settingsDirtyState[modalId];
  var btn = _saveBtnOfModal(modalId);
  if (btn) {
    if (btn.textContent !== '保存中…' && btn.textContent !== '保存中...') btn.textContent = '保存设置';
    btn.title = '';
  }
}
function isSettingsDirty(modalId) { return !!_settingsDirtyState[modalId]; }
(function bindSettingsDirtyTrackers() {
  ['dlModal', 'autoModal', 'syncModal', 'liveModal'].forEach(function (id) {
    var m = document.getElementById(id);
    if (!m) return;
    m.addEventListener('input', function (e) {
      if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA')) markSettingsDirty(id);
    });
    m.addEventListener('change', function (e) {
      if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'SELECT' || e.target.tagName === 'TEXTAREA')) markSettingsDirty(id);
    });
  });
})();
