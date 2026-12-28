# 响应式与容器查询约定（BLD）

本文件记录 BLD 当前手写 CSS 的断点、移动优先写法和容器查询边界。不要按 Tailwind / Bootstrap 的默认断点直接替换现有数值；断点按组件和布局实际撑不住的位置定。

## 当前断点

| 条件 | 生效规则 |
|---|---|
| 默认（> 1100px） | 动态 / 视频 / 我的网格 4 列 |
| ≤ 1100px | 网格 3 列 |
| ≤ 900px | 网格 2 列，内容左右内边距 14px |
| 401–680px | 动态 / 视频 / 我的网格 2 列；动态卡手机紧凑样式；动态卡短日期 `YYYY-MM-DD`，完整时间放 `title`，头部 `flex-wrap: nowrap` |
| ≤ 680px | 手机布局规则（导航、弹窗、网格 2 列） |
| ≤ 400px | 网格 1 列；控件、头像、直播卡等超窄屏样式 |
| ≤ 365px | 监控胶囊进一步紧凑 |
| 最低支持 | 360px；不再为 < 360px 单独适配 |

说明：BLD 动态卡在 > 680px 和 ≤ 400px 使用完整时间；短日期只用于 401–680px 两列紧凑区间。

## 新增样式写法

- 现有 `max-width` 规则不整体重写；只在改到某个组件时逐步整理，避免一次改动影响所有布局。
- 新组件优先移动优先：先写小屏默认样式，再用 `@media (min-width: ...)` 逐级增强，例如：

```css
.panel-grid { display: grid; grid-template-columns: 1fr; gap: 12px; }
@media (min-width: 680px) { .panel-grid { grid-template-columns: repeat(2, 1fr); } }
@media (min-width: 1100px) { .panel-grid { grid-template-columns: repeat(4, 1fr); } }
```

- 新组件需要按容器宽度变化时优先用容器查询：给外层 wrapper 设 `container-type: inline-size`，内部用 `@container`；必要时保留媒体查询作为回退。
- 现有动态卡/视频卡仍使用视口媒体查询；不要在没有单独回归测试的情况下直接把现有卡片迁移为容器查询，以免和视口断点叠加改变桌面布局。
- 日期、标题、按钮等文本在窄卡片里必须允许省略或换行兜底，不靠固定宽度撑开卡片。

## 容器查询示例

```css
.widget-wrap { container-type: inline-size; }
@container (min-width: 420px) {
  .widget { grid-template-columns: repeat(2, 1fr); }
}
```

容器查询用于组件内部布局；页面级列数仍由当前视口断点控制。

## 回归测试宽度

至少覆盖：360 / 375 / 390 / 400 / 401 / 430 / 680 / 681 / 768 / 900 / 1024 / 1100 / 1280px。

手动测试请用 DevTools 设备工具栏或 Playwright 设置 viewport，不能只依赖拖动浏览器窗口（浏览器窗口有最小宽度限制）。