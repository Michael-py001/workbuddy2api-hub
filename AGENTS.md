# AGENTS.md — AI / 智能体贡献者须知

处理本仓库的**提交 / 推送 / PR / Issue 等任务前**，必须先读取 [`CONTRIBUTING.md`](CONTRIBUTING.md)，并把其中的「⚡ AI / 智能体贡献者硬性规则」**注入你的执行约束（提示词）**，在任务全程严格遵循。

## 目录约定（改代码前先看这条）

网关本体全部在 `wb/`：`wb_proxy.py` 与其余 35 个 `wb_*.py`。**不要**给 `wb/` 加 `__init__.py` —— 模块之间是平铺导入（`import wb_settings`），靠 `sys.path` 而不是包导入，加了会一次性打断全部 import。

- 新增网关模块：放进 `wb/`，并登记到 `release/portable.txt`（`tests/_test_release_assets.py` 钉住，漏登记直接红）。
- 数据目录（`accounts/` `usage/` `catalog/` `media/` `pricing/`）、`dashboard.html` 与启动脚本都在**包根**。模块里要用包根时从 `__file__` 上溯一层（`wb_proxy.py` 里已有 `APP_ROOT` 常量，直接用）。
- 跑单个套件不需要额外设置：每个套件的引导行已经把 `wb/` 加进 `sys.path`。新写套件照抄任意一个 `_test_*.py` 的头部即可。

