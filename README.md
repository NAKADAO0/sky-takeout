<h1 align="center">苍穹外卖</h1>

<p align="center"><strong>顾客点餐 · 商家接单 · 平台管理</strong></p>

<p align="center">
  <a href="./docs/verification.md#怎么核对工作流生成的代码">工作流来源</a> ·
  <a href="#快速开始">快速开始</a> ·
  <a href="#三端试用">三端试用</a> ·
  <a href="#版本迭代">版本迭代</a> ·
  <a href="./docs/verification.md">验收记录</a> ·
  <a href="https://github.com/NAKADAO0/SE_TeamWork#送审">SE Studio 送审材料</a>
</p>

**苍穹外卖由第十二组自研的 [SE Studio 多智能体工作流](https://github.com/NAKADAO0/SE_TeamWork) 生成并持续迭代。** 本仓库保存工作流交付的 Web 应用、测试和原始 Git 历史。团队提供需求和项目规则，确认关键决策并参与复核。Studio 组织圆桌讨论、拆分任务，再按工作包生成、检查和合并代码。

[查看五次工作流运行记录](https://github.com/NAKADAO0/SE_TeamWork/tree/main/送审/苍穹外卖) · [交付文件清单 PROVENANCE.json](./PROVENANCE.json) · [对照 Git 核验来源](./docs/verification.md#怎么核对工作流生成的代码)

顾客选店、下单、确认收货，商家在后厨看板接单和配送，管理员审核门店、查看已完成订单额和异常订单。支付和退款均在本地模拟。

**当前版本 [V1.3.1](https://github.com/NAKADAO0/sky-takeout/tree/v1.3.1)**　·　[169 项测试通过](./docs/verification.md)　·　[查看从 V1.0 开始的代码变化](https://github.com/NAKADAO0/sky-takeout/compare/v1.0...v1.3.1)

| 顾客选餐 | 确认地址和金额 | 已完成订单再购 |
| :---: | :---: | :---: |
| <img src="./docs/screens/menu.jpg" width="216" alt="川味人家川菜馆，购物袋中有三份菜，共 88 元"> | <img src="./docs/screens/checkout.jpg" width="216" alt="选择本机地址簿或填写新地址，确认 88 元订单"> | <img src="./docs/screens/reorder.jpg" width="216" alt="再来一单时先核对菜品和数量，再确认加入购物车"> |

## 快速开始

后端使用 FastAPI 和 SQLite，前端由同一进程提供，无需单独构建。下面以 Python 3.12 和 PowerShell 为例。

```powershell
git clone https://github.com/NAKADAO0/sky-takeout.git
cd sky-takeout
python -m venv ../sky-venv
..\sky-venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

首次启动时，给演示数据库取一个新文件名，设置本地演示口令的后缀。

```powershell
$env:APP_ENV = "demo"
$env:APP_DEMO_PASSWORD_SUFFIX = "-local"
$env:APP_DB_PATH = "sky-demo.db"
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

<details>
<summary>macOS / Linux 启动命令</summary>

```bash
git clone https://github.com/NAKADAO0/sky-takeout.git
cd sky-takeout
python3 -m venv ../sky-venv
source ../sky-venv/bin/activate
python -m pip install -r requirements.txt
export APP_ENV=demo APP_DEMO_PASSWORD_SUFFIX=-local APP_DB_PATH=sky-demo.db
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

</details>

打开 [店铺首页](http://127.0.0.1:8000/) 或 [接口文档](http://127.0.0.1:8000/docs)。[健康检查](http://127.0.0.1:8000/health)应返回 `{"status":"ok"}`。

| 角色 | 用户名 | 上述配置生成的演示口令 | 登录后可以做什么 |
| --- | --- | --- | --- |
| 顾客 | `customer1` | `customer-local` | 选店、结算、查看订单和确认收货 |
| 商家 | `merchant1` | `merchant-local` | 管理川味人家川菜馆的菜品、接单和配送 |
| 管理员 | `admin` | `admin-local` | 审核待审小铺，查看门店排行和审计记录 |

口令仅供本地演示。[初始化逻辑](./app/db.py)只在创建账号时设置口令。已有数据库会保留原口令，想重新演示可将 `APP_DB_PATH` 指向另一个新文件。

## 三端试用

可以用不同浏览器配置文件分别登录，也可以退出当前账号再切换角色。下面的截图来自 V1.3.1 本地验收。

1. **顾客下单。** 在[店铺首页](./docs/screens/storefront.jpg)搜索“夫妻肺片”，进入川味人家川菜馆。两份宫保鸡丁共 56 元，一份夫妻肺片 32 元，合计 88 元。填写演示地址和联系方式，提交并完成模拟支付。
2. **商家配送。** 找到这笔待接单订单，点击“接单”，再点“开始配送”。订单会从待接单移到已接单，再进入配送中。
3. **顾客收货。** 在“我的订单”中确认收货。点“再来一单”可以核对菜品，确认后再加入购物车。
4. **平台查看结果。** 管理员在门店排行中查看已完成订单额。取消的订单单独统计。

| 商家 · 后厨看板 | 管理员 · 门店排行与异常订单 |
| :---: | :---: |
| [![按订单状态分列的商家看板](./docs/screens/merchant.jpg)](./docs/screens/merchant.jpg) | [![管理员查看已完成订单额和取消数量](./docs/screens/admin.jpg)](./docs/screens/admin.jpg) |

## 版本迭代

五个标签分别指向 SE Studio 工作流验收的原始提交。点击版本号看当时代码，点击最右侧链接查看本次修改。

| 版本 | 本次交付 | 测试通过 | Git 记录 |
| --- | --- | ---: | --- |
| [V1.0](https://github.com/NAKADAO0/sky-takeout/tree/v1.0) | 17 项任务分成 8 个工作包，完成点餐、接单配送、收货和门店审核 | 113 | [首次交付](https://github.com/NAKADAO0/sky-takeout/commits/v1.0/) |
| [V1.1](https://github.com/NAKADAO0/sky-takeout/tree/v1.1) | 首页支持店铺描述搜索和分类筛选，只改了三个前端文件 | 113 | [对比 V1.0](https://github.com/NAKADAO0/sky-takeout/compare/v1.0...v1.1) |
| [V1.2](https://github.com/NAKADAO0/sky-takeout/tree/v1.2) | 管理员可新建商家，初始数据扩充到 8 家已审核门店 | 113 | [对比 V1.1](https://github.com/NAKADAO0/sky-takeout/compare/v1.1...v1.2) |
| [V1.3](https://github.com/NAKADAO0/sky-takeout/tree/v1.3) | 顾客可保存地址、再购和催单，商家看板增加提醒，平台展示门店排行 | 145 | [对比 V1.2](https://github.com/NAKADAO0/sky-takeout/compare/v1.2...v1.3) |
| [V1.3.1](https://github.com/NAKADAO0/sky-takeout/tree/v1.3.1) | 修复同时启停同一家店时的数据库写入冲突，补充 24 项回归测试 | 169 | [对比 V1.3](https://github.com/NAKADAO0/sky-takeout/compare/v1.3...v1.3.1) |

[各版验收数据和测试命令](./docs/verification.md) · [完整 Git 历史](https://github.com/NAKADAO0/sky-takeout/commits/main/) · [需求、设计与任务计划](https://github.com/NAKADAO0/SE_TeamWork/tree/main/送审/苍穹外卖) · [工程笔记](https://github.com/NAKADAO0/SE_TeamWork/tree/main/送审/工程笔记)
