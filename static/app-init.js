// ==================== 启动初始化 ====================

// Esc 关闭可关闭的弹窗（登录门不可用 Esc 绕过）
document.addEventListener("keydown", function (e) {
  if (e.key !== "Escape" && e.key !== "Esc") return;
  // 焦点在「下载记录」搜索框且有内容时，Esc 先清空关键词而不是直接关面板，
  // 避免用户想清空搜索却误关整个面板；再按一次才关闭。
  const ae = document.activeElement;
  if (ae && ae.id === "historySearchInput" && ae.value) {
    e.preventDefault();
    clearHistorySearch();
    return;
  }
  // 确认框永远在业务弹窗之上，必须最先处理；其余按层级从高到低。
  const closers = [
    ["confirmModal", () => resolveConfirm(false)],
    ["historyView", closeHistoryView],
    ["selfView", closeSelfView],
    ["accountModal", closeAccountModal], ["dlModal", closeDlModal],
    ["syncModal", closeSyncModal], ["autoModal", closeAutoModal],
    ["qrModal", closeQrModal], ["pagesModal", closePagesModal],
    ["dlAllModal", closeDlAllModal], ["liveModal", closeLiveModal],
    ["imgPreview", closeImagePreview]
  ];
  // 判断弹层是否打开：多数弹层用 .show 类，但 #historyView 是用内联
  // style.display 控制的（.hidden 只是初始态），只认 .show 会导致 Esc 对它失效。
  const isOpen = (el) => {
    if (!el) return false;
    if (el.classList.contains("show")) return true;
    // display 为空串（没设过内联样式）也算关闭
    const d = el.style.display;
    return !!d && d !== "none";
  };
  for (const [id, fn] of closers) {
    if (isOpen(document.getElementById(id))) { fn(); break; }
  }
});

// 弹窗开合时同步 body 状态（锁背景滚动 / 提示条挪顶部，样式见 index.html）。
// 用 MutationObserver 而不是在每个 open/close 里手动改，以后新增弹窗就不会漏。
// 注意 #historyView 是用内联 style.display 控制的，不是 .show，所以要连 style 一起观察。
(function watchModalState() {
  const sync = () => {
    const modalOpen = !!document.querySelector('.modal-overlay.show, .img-preview-overlay.show');
    const hv = document.getElementById('historyView');
    const historyOpen = !!hv && getComputedStyle(hv).display !== 'none';
    const sv = document.getElementById('selfView');
    const selfOpen = !!sv && getComputedStyle(sv).display !== 'none';
    document.body.classList.toggle('modal-open', modalOpen || historyOpen || selfOpen);
    // 未登录时登录框盖住整页，底栏和右上角设置按钮会从框边上露出来，很难看，直接藏掉。
    document.body.classList.toggle('logged-out', !!document.querySelector('#loginOverlay.show'));
  };
  const obs = new MutationObserver(sync);
  document.querySelectorAll('.modal-overlay, .img-preview-overlay').forEach((el) => {
    obs.observe(el, { attributes: true, attributeFilter: ['class'] });
  });
  const hv = document.getElementById('historyView');
  if (hv) obs.observe(hv, { attributes: true, attributeFilter: ['class', 'style'] });
  const sv = document.getElementById('selfView');
  if (sv) obs.observe(sv, { attributes: true, attributeFilter: ['class', 'style'] });
  sync();
})();

/* ===== 手机系统返回键 / 浏览器后退：关弹窗而不是退出网页 =====
   原先没有接管 history，手机上按返回手势会直接离开整个页面（看起来像"退不回去"）。
   做法：有弹层打开时往 history 压一条守卫状态；用户按返回触发 popstate 时，
   关掉最顶层弹层并留在原页面。用户主动点关闭按钮时，把守卫状态回收掉，
   避免下次返回"空转"一次。

   用「守卫层数」而不是布尔值：嵌套弹层（如确认框盖在设置弹窗上）需要多层守卫，
   每关一层消费一条。back() 触发的 popstate 用 _selfPopping 标记区分，
   避免与"用户主动关闭 → 回收守卫"互相触发成死循环。 */
(function handleBackButton() {
  // 与 ESC 处理共用同一份关闭器与开合判断，避免两处逻辑漂移
  const closers = () => ([
    ["accountModal", closeAccountModal], ["dlModal", closeDlModal],
    ["syncModal", closeSyncModal], ["autoModal", closeAutoModal],
    ["qrModal", closeQrModal], ["pagesModal", closePagesModal],
    ["dlAllModal", closeDlAllModal], ["liveModal", closeLiveModal],
    ["imgPreview", closeImagePreview],
    ["confirmModal", () => resolveConfirm(false)],
    ["historyView", closeHistoryView],
    // 「我的」页面（稍后再看 / 收藏夹）也是全屏层，返回键同样要先关它回主页
    ["selfView", closeSelfView]
  ]);
  const isOpen = (el) => {
    if (!el) return false;
    if (el.classList.contains("show")) return true;
    const d = el.style.display;
    return !!d && d !== "none";
  };
  // 记录每个弹层"变成打开"的时刻，用于判断谁在最上层（后开的先关）。
  // 只靠 closers 的固定顺序会错：selfView 排在 historyView 后面，
  // 用户在「我的」里打开下载记录后按返回，会先关掉「我的」而不是下载记录。
  const openedAt = new Map();
  const openList = () => {
    const now = Date.now();
    const opened = [];
    for (const [id, fn] of closers()) {
      const el = document.getElementById(id);
      const open = isOpen(el);
      if (open) {
        if (!openedAt.has(id)) openedAt.set(id, now);   // 首次观测到打开，记时刻
        opened.push([id, fn, openedAt.get(id)]);
      } else if (openedAt.has(id)) {
        openedAt.delete(id);                            // 已关闭，清记录
      }
    }
    // 按打开时刻升序：越晚打开越靠后 → 返回时取最后一个 = 最上层
    opened.sort((a, b) => a[2] - b[2]);
    return opened;
  };

  let guardDepth = 0;      // 已压入的守卫层数
  let selfPopping = false; // true = 本次 popstate 由我们主动 back() 触发

  // 弹层数量变化时，补齐/回收守卫层
  const syncGuard = () => {
    const want = openList().length;
    if (want > guardDepth) {
      // 新开弹层：补压守卫
      for (let k = guardDepth; k < want; k++) {
        try { history.pushState({ __modalGuard: 1 }, ""); } catch (e) {}
        guardDepth++;
      }
    } else if (want < guardDepth) {
      // 弹层被主动关闭：回收多余的守卫（标记为自身触发，popstate 里不再处理）
      const drop = guardDepth - want;
      guardDepth = want;
      selfPopping = true;
      try { history.go(-drop); } catch (e) { selfPopping = false; }
    }
  };

  window.addEventListener("popstate", () => {
    if (selfPopping) {
      // 这是我们自己 back()/go() 造成的，守卫已同步，忽略
      selfPopping = false;
      return;
    }
    const opened = openList();
    if (!opened.length) return;   // 无弹层：正常后退，不干预
    // 有关闭中的弹层：关掉最顶层，并消费一层守卫
    const [, fn] = opened[opened.length - 1];
    guardDepth = Math.max(0, guardDepth - 1);
    try { fn(); } catch (err) {}
    // 若还有其它弹层，补回守卫，保证下一次返回继续关下一个
    if (openList().length > guardDepth) {
      try { history.pushState({ __modalGuard: 1 }, ""); } catch (err) {}
      guardDepth++;
    }
  });

  // 监听弹层开合，自动维护守卫
  const obs = new MutationObserver(syncGuard);
  document.querySelectorAll('.modal-overlay, .img-preview-overlay').forEach((el) => {
    obs.observe(el, { attributes: true, attributeFilter: ['class'] });
  });
  ['historyView', 'selfView'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) obs.observe(el, { attributes: true, attributeFilter: ['class', 'style'] });
  });
  syncGuard();
})();

boot();

// 点击顶部导航栏空白/logo 区域平滑回到页面最顶（栏内按钮与下拉菜单项只执行自身动作）
(function bindNavbarBackToTop() {
  const bar = document.querySelector(".navbar");
  if (!bar || bar.dataset.backTopBound === "1") return;
  bar.dataset.backTopBound = "1";
  bar.addEventListener("click", function (e) {
    if (e.target && e.target.closest && e.target.closest("button, a, input, .nav-settings-menu, #autoFloat, #localTargetBadge, #selfChip")) return;
    window.scrollTo({ top: 0, left: 0, behavior: "smooth" });
  });
})();
