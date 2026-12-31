# 苍穹外卖验收记录

[返回案例首页](../README.md) · [各版本数据摘要](./versions.json) · [查看 SE Studio 的工程笔记](https://github.com/NAKADAO0/SE_TeamWork/tree/main/送审/工程笔记)

## 怎么核对工作流生成的代码

[SE Studio](https://github.com/NAKADAO0/SE_TeamWork) 是生成平台，`sky-takeout` 是五次工作流运行交付的项目。以 V1.1 的店铺搜索和分类筛选为例，可以从 Studio 的一次运行直接查到这三个文件的改动。

| 在哪里看 | 能核对什么 |
| --- | --- |
| [Studio 运行记录](https://github.com/NAKADAO0/SE_TeamWork/blob/main/送审/苍穹外卖/workflow-runs.json) | 搜索 `RUN-c2d5df80af39`。这次运行从 V1.0 的 `2d41ad1` 开始，前端 WP6 的任务编号是 `T-MSG-VII`。 |
| [Studio 工作包验证记录](https://github.com/NAKADAO0/SE_TeamWork/blob/main/送审/苍穹外卖/verified-workstreams.csv) | 搜索 `76ed095`。WP6 的审查事件为 `38120`，验证事件为 `38125`。 |
| [前端代码提交](https://github.com/NAKADAO0/sky-takeout/commit/76ed0954f25f00824718ed87e5d2d430dbe8589a) | Git 提交标题中的 `WP6` 和方括号里的修订值与记录一致。改动涉及 `static/index.html`、`static/styles.css` 和 `static/app.js`。 |
| [合并 WP6](https://github.com/NAKADAO0/sky-takeout/commit/74e8fcd3af037accc451215ac5790ef542222c7d) · [V1.1 验收提交](https://github.com/NAKADAO0/sky-takeout/commit/6704f3570c85a308137b31f8a714a58c80ac060e) | WP6 的提交是合并记录的第二个父提交。随后 WP7、WP8 完成检查，Studio 最终验收的 `6704f35` 就是标签 `v1.1` 指向的提交。 |

[交付文件清单](../PROVENANCE.json)记录五个版本的运行编号、计划编号、提交和文件摘要。清单中的 `files_sha256` 对应 Studio 原始交付包里的文件（Windows 换行 CRLF），`git_files_sha256` 对应 Git 标签中的原始文件（LF）。五版共 139 条文件记录，逐个核对后，差异仅为换行符。首页、截图和来源说明在交付后补入主分支。项目有人工决策、复核和修订记录，验证事件只对应带有工作包标记的提交。

### 在本地核对两个仓库

将两个仓库完整克隆到同一目录下，进入 `SE_TeamWork` 运行下面的命令。使用 Python 3.11+ 和 Git 即可，无需安装项目依赖或调用模型。

```bash
python tools/verify_sky_takeout.py ../sky-takeout
```

[核对脚本](https://github.com/NAKADAO0/SE_TeamWork/blob/main/tools/verify_sky_takeout.py)会比对五次运行、版本标签、82 条工作包验证提交、合并关系和交付文件内容。只有两个主分支的 ZIP 时，在解压后的 `SE_TeamWork-main` 目录运行 `python tools/verify_sky_takeout.py ../sky-takeout-main --snapshot`，核对导出记录和当前交付文件。

## 五次交付

每行对应一次 Studio 最终集成验收。点击提交号可以查看当次合并记录。每次验收都记录了 8 个工作包的结果，其中包括从上版沿用的工作包。各版均通过 11 项集成检查，测试失败和跳过均为 0。表里的 10 个冒烟场景已计入测试总数。

| 版本 | Studio 运行 | Git 提交 | 测试通过 | 综合覆盖率 | 冒烟场景 |
| --- | --- | --- | ---: | ---: | ---: |
| V1.0 | `RUN-dee4024f8c5c` | [`2d41ad1`](https://github.com/NAKADAO0/sky-takeout/commit/2d41ad1cbd161e51b445e07ac23aefc24915baac) | 113 | 83.50% | 10/10 |
| V1.1 | `RUN-c2d5df80af39` | [`6704f35`](https://github.com/NAKADAO0/sky-takeout/commit/6704f3570c85a308137b31f8a714a58c80ac060e) | 113 | 83.50% | 10/10 |
| V1.2 | `RUN-42830cad4578` | [`57f01eb`](https://github.com/NAKADAO0/sky-takeout/commit/57f01ebf7b66a5634dfc0e0a47603e5514d8b058) | 113 | 82.29% | 10/10 |
| V1.3 | `RUN-8a2d819e9937` | [`fa9621f`](https://github.com/NAKADAO0/sky-takeout/commit/fa9621f2a8734e614723e3fc13bc4a2984a1e727) | 145 | 93.40% | 10/10 |
| V1.3.1 | `RUN-9910e5a09283` | [`b51fe32`](https://github.com/NAKADAO0/sky-takeout/commit/b51fe329f5cd0cfd8d822de6a2f9ab369f835eb2) | 169 | 93.78% | 10/10 |

[数据摘要](./versions.json)保留各次运行的编号、提交完整 SHA、验收记录编号和原始数值。表中综合覆盖率保留两位小数。Studio 按迭代序号将最后一次运行显示为 V1.4，项目任务名为“V1.3 修订 1”，这里沿用交付版本号 V1.3.1。

### 怎样对照预答辩数据

- [随源码保留的早期报告](./acceptance-report.md)记录的是 [`3946587`](https://github.com/NAKADAO0/sky-takeout/commit/3946587) 当时的 96 项测试。
- [预答辩材料](https://github.com/NAKADAO0/SE_TeamWork/tree/main/送审/苍穹外卖)采用 V1.0 最终集成结果，共 113 项。V1.1 和 V1.2 沿用了这组测试。
- V1.3 新增 32 项，达到 145 项。V1.3.1 再增加 [24 项数据库回归测试](../tests/test_iteration_5f676b9999a9_1.py)，共 169 项。复验和检查过程中重复执行的用例只计算一次。

## V1.3.1 修了什么

在 V1.3 的本地预览中，两个客户端同时把同一家店设为启用或停用。8 轮里有 7 轮出现一次 HTTP 500。普通连接在打开数据库时也会重建分类触发器，两边同时写入 SQLite 就可能报错。

[对比 V1.3 与 V1.3.1](https://github.com/NAKADAO0/sky-takeout/compare/v1.3...v1.3.1)，只有 [数据库模块](../app/db.py) 和 [回归测试](../tests/test_iteration_5f676b9999a9_1.py) 发生变化。管理员接口根据同一个目标状态处理重复请求，具体逻辑见 [`toggle_merchant`](../app/routers/admin.py)。

| 复核步骤 | 结果 |
| --- | --- |
| 先跑原有 145 项测试 | 用例全部通过，分支覆盖率为 76.35%（733/960），未达 80% 的验收要求 |
| 补充 24 项回归测试后重新集成 | 169 项全部通过，综合覆盖率 93.78%，分支覆盖率 90.625%（870/960） |
| 在修订版预览中再做 24 轮并发启停 | 48 次请求均返回 HTTP 200，每轮只发生一次状态变更，共 24 条成功审计记录 |

并发操作是预览中的独立复核。交付范围为源码，支付与退款均采用本地模拟。可查看 [顾客首页](./screens/storefront.jpg)、[商家看板](./screens/merchant.jpg) 和 [管理员统计](./screens/admin.jpg)。

## 复跑最新版本

使用 Python 3.12，在新终端中克隆仓库，切到验收标签。测试会创建临时数据库并启动本机服务，无需启动演示服。请保持 `APP_DB_PATH`、`APP_ENV`、`APP_DEMO_PASSWORD_SUFFIX` 和 `LIVE_HTTP_BASE_URL` 未设置。

```powershell
git clone --branch v1.3.1 https://github.com/NAKADAO0/sky-takeout.git sky-check
cd sky-check
python -m venv ../sky-check-venv
..\sky-check-venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt "playwright==1.66.1" "pytest-cov==7.1.0" "httpx2==2.18.1"
python -m playwright install chromium
python -m pytest -v -o addopts= --strict-markers
```

在 macOS 或 Linux 下，用 `source ../sky-check-venv/bin/activate` 激活虚拟环境。Playwright 用于浏览器检查，pytest-cov 用于覆盖率检查，httpx2 供此版本的 Starlette 测试客户端使用。执行到 [覆盖率用例](../tests/test_smoke.py)时会启动子进程重跑测试，期间终端可能几分钟没有新输出。

## 核对版本历史

在案例仓库中运行下列命令，依次查看交付标签、主线合并顺序，以及两次改版涉及的文件。

```bash
git tag --list "v*" --sort=version:refname
git log --first-parent --oneline v1.0..v1.3.1
git diff --name-only v1.0 v1.1
git diff --name-only v1.3 v1.3.1
```

截至 `v1.3.1`，开发历史共有 188 个提交，其中 83 个为合并提交。首页、截图和此验收汇总在交付后补入主分支。五个标签均保留原始代码快照。
