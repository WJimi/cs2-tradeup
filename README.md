# CS2 Trade-Up Forge

以预算、真实库存和四平台行情为输入的 CS2 量化汰换决策与执行工作台（Local-first Web UI + Python 精确分数/Decimal 引擎 + SQLite 数据层）。

## 核心能力

- **精确数学引擎**：使用 `Fraction` / `Decimal` 跨层传递原始精确磨损，不重归一化分支到达概率，严格分离期望成本与峰值需备现金 `peak_cash_required`。
- **统一多层决策**：预算推荐、单层复算、机会扫描器和库存诊断共享统一决策上下文，支持 1～4 层阶梯、跨 2 池保守清算、仅 BUFF 执行、0% 费率模拟和 7 天/多层资金占用。
- **双源行情与监控**：CSQAQ 全库报价与公开库存监控提供粗筛和异动信号，Firepulse 仅用于热集四平台实时复核、双源偏差对账和集中持仓信息；C5/ECO 保持按需补拉，不虚标全站分钟级覆盖。
- **执行闭环**：明亮/暗黑 Web 工作台、10/5 槽配方、反向磨损上限、采购清单、BUFF 半自动单件关注、冷却复盘与结果归档。

主要入口：

- `src/cs2_tradeup/web/`：本地 HTTP 服务与原生 JavaScript 前端（无需前端构建）。
- `src/cs2_tradeup/engine/`、`planner/`、`valuation/`：汰换规则、搜索、阶梯链和估值。
- `src/cs2_tradeup/storage/`：SQLite 业务表、统一报价视图、监控任务与 M2 汇总及本地持久化。
- `src/cs2_tradeup/tui/`：终端工作台与命令行入口。
- `CS2-Forge-接手资料/数据字典/`：五张原始 CSV 与字段说明，禁止改写原始 CSV。
- `tests/`：离线验收、字典审计、SQLite 生命周期和 Web API 回归测试。

## Windows 快速启动

环境要求：Windows 10/11、Python 3.11 或更高版本。运行 Web 主界面不需要 Node.js；Node.js 只用于检查前端 JavaScript 语法。

在项目根目录执行一次安装。脚本会创建新的 Windows `.venv`（如检测到从 Linux 复制的无效 `.venv` 会自动替换），安装项目、Textual 和 Playwright 依赖，并确保 Chromium 可用：

```powershell
.\setup_windows.cmd
```

启动本地网页服务：

```powershell
.\run_web.cmd
```

然后在浏览器打开 <http://127.0.0.1:8765/>。也可以指定数据库和端口，或让服务启动后自动打开默认浏览器：

```powershell
.\run_web.cmd forge.db 8765
.\run_web.cmd forge.db 8765 -Open
```

`.cmd` 入口只对子进程使用 `-ExecutionPolicy Bypass` 启动随项目提供的 `.ps1`，不修改系统执行策略，因此即使 PowerShell 拦截了未签名的本地 `.ps1` 也能运行。

启动终端工作台：

```powershell
.\run.cmd
.\run.cmd --db forge.db --no-clear
```

## 网页工作区

- **概览首页**：指数、实盘报价覆盖、库存估值、采购单与冷却解锁日历。
- **库存查询 / 库存监控**：SteamID 查询、BUFF 库存同步和成本维护。
- **配方工作台**：输入目标饰品生成最优方案，载入 10/5 槽配方，计算产物概率、净回款、峰值现金和单件磨损上限。
- **机会榜与诊断**：统一 1～4 层机会扫描、跨 2 池预算约束、全库存三态诊断、Firepulse 榜首热集核验和暗黑模式。
- **采购清单与关注**：采纳配方、精确挂单锁定、BUFF 人工确认辅助、售出结盈与冷却复盘。

## 验证命令（Windows PowerShell）

```powershell
node --check src\cs2_tradeup\web\static\app.js
.\.venv\Scripts\python.exe -m py_compile src\cs2_tradeup\web\server.py
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

`verify-cs2-tradeup` 脚本和浏览器验收步骤见 [.agents/skills/verify-cs2-tradeup/SKILL.md](.agents/skills/verify-cs2-tradeup/SKILL.md)。

## Linux / WSL

虚拟环境不可跨操作系统复用，且 `.venv/` 已被 Git 忽略。在 Linux/WSL 中重新创建即可：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[tui,browser]"
./run_web.sh forge.db 8765
```

## 本地数据与密钥

`.env`、`forge.db`、`filters.json`、`.venv/`、`.buff_profile/` 和验证证据属于本机状态，不进入 Git。`.env` 可配置 `CSQAQ_API_TOKEN` 与 `FIREPULSE_API_KEY`，切勿提交或打印密钥。现有 `forge.db` 保存了本机行情、库存和监控业务数据；新克隆的环境会按表结构初始化空库，需要时请通过 SQLite 在线备份迁移数据库或重新同步行情。
