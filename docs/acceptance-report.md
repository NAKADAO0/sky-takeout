# 苍穹外卖 Web 系统（V1）验收报告

## 1. 基本信息

- 运行 ID：`RUN-dee4024f8c5c`
- 规则基线：`sky-takeout-rules/2.0`
- 代码主干：`main`（HEAD `3946587`）
- 验收环境：Windows / Python（`wf-venv`） / FastAPI + SQLite (WAL) / 原生 HTML+JS+CSS 单页应用

## 2. 工作流合并状态

| 泳道 | 模块 | 状态 |
| --- | --- | --- |
| WP1 | 基座契约、静态门禁与配置脚手架 | merged |
| WP2 | 审计、鉴权、商家与管理员路由 | merged |
| WP3 | SQLite 九表数据库、分类、店铺与购物车路由 | merged |
| WP4 | 订单服务、支付服务与订单路由 | merged |
| WP5 | 全量路由综合联调与端到端冒烟 | merged |
| WP6 | 三角色同源单页前端（`static/index.html`、`app.js`、`styles.css`） | merged |
| WP7 | 全量 QA 验收测试集（鉴权、订单、冒烟、静态检查） | merged |
| WP8 | 最终验收报告与交付封包 | pending final merge |

## 3. 自动化门禁与验收证据

1. **静态规范与安全扫描**：
   - `python scripts/static_check.py security`：退出码 `0`，12 个 `app/` 文件，0 issues。
   - `python scripts/static_check.py tests`：退出码 `0`，6 个 `tests/` 文件，0 issues。
   - 消除 `SAVEPOINT` 动态 f-string SQL，改为固定常量 `wp4_pay` / `wp4_cancel`。
2. **单元测试与分支覆盖率（GATE-04）**：
   - `pytest` 全量四文件测试集（`tests/test_auth.py`、`tests/test_static_check.py`、`tests/test_orders.py`、`tests/test_smoke.py`）：**96/96 通过，0 失败，0 跳过**。
   - 分支覆盖率：`TOTAL 80%`（1833 statements, 514 branches），满足 `>= 80%` 门禁要求。
3. **关键并发与事务缺陷修复**：
   - `app/db.py`：`get_connection()` 的 WAL / schema / seed 初始化段增加进程级 `threading.RLock()`，解决 `test_ac_auth_01_2` 高并发注册偶发锁竞争（5/5 连续压测通过）。
   - `app/payment_service.py`：严格遵循外部事务所有权，并使用精确读取状态执行乐观锁更新与参数化 `cancel_reason`。
4. **端到端冒烟与浏览器 UI 验收**：
   - `SCEN-01`–`SCEN-10` 全部闭环用例（`test_ac_smoke_scen_*` 与 `test_scen_*` 映射）真实 HTTP 验证通过。
   - `browser_qa` Playwright Chromium 真实浏览器 UI 用例 `UI-01.1`、`UI-02.1`、`UI-03.1`、`UI-03.2`、`UI-04.1`、`UI-05.1` 全部补齐并通过。
5. **诚实边界说明**：
   - 当前版本聚焦 V1 本地单机 SQLite (WAL) 与模拟支付闭环，未接入真实第三方支付网关、外部对象存储或分布式多实例部署。
   - 最终交付 ZIP 将在 `WP8` 合并与 Studio 全流程 `complete` 后重新导出，并在干净目录独立冷启动复验 `/health`、`/` 与 `/api/v1/stores`。
   - `GATE-06.1` 冷启动 HTTP 验证仅覆盖 `/health`、`/` 与 `/api/v1/stores` 三个公开端点，未覆盖真实进程重启后的全链路持久化恢复及其他业务接口。
