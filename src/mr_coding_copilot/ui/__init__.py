"""UI 路由与模板 —— 浏览器 4 栏协同审核工作台。

包结构（仅本轮已落盘部分）：

- :mod:`mr_coding_copilot.ui.templates` 下的 Jinja2 模板：
  - :file:`base.html` 顶部 toolbar + 4 栏 CSS Grid 骨架 + 字典版本/哈希/抓取时间状态栏
  - :file:`case.html`（Task 16）继承 base.html，4 栏 section div + EventSource 客户端脚本
- :mod:`mr_coding_copilot.ui.static` 静态资源（Task 16）：
  - :file:`grid.css` 4 栏 CSS Grid 真实布局 + 改码红字 / 采纳绿高亮动画 + 响应式折叠
  - :file:`sse.js` EventSource 订阅 /events 端点 + 按 event_type dispatch

不在本轮范围（避免过度发散）：

- UI 路由（:mod:`mr_coding_copilot.ui.routes`）属 Task 17 范畴；本包只先放下
  模板与静态资源的"骨架层"，让 Task 16 / 17 能直接挂载 FastAPI ``templates``
  与 ``static`` mount。
- 任何业务校验 / 模型调用 / 字典 / 病案首页库客户端 **不** 在 UI 包内；UI 只
  调路由 + 渲染，不允许反向耦合。
"""

from __future__ import annotations

__all__: list[str] = []
