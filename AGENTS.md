# AGENTS.md — CS2 Trade-Up Forge

项目级高频约束与按需参考索引。细节与数学推导已下沉到独立文档，按触发条件读取。

## 项目总目标（北极星）

本项目不是“靠人工搜饰品、查图鉴、自己拼 10/5 槽”的静态百科工具，而是一个**以预算与行情为驱动的 CS2 量化决策与执行闭环终端**：

1. **输入极简**：用户只需要提供**预算**（以及当前真实可用的个人库存），不需要事先盯盘知道“该去合哪一把枪”。
2. **后台自动算概率树与去向**：引擎在 BUFF / UU / C5 / ECO 四平台约束下，用精确磨损与求购/流动性折扣自动评估多条概率分支——高净利且能真实成交的产物直接卖，低价“炉渣”分支自动寻找能把它低成本复用到下一层的配方，比自己合更便宜的中间材料自动跳层外购，同时严格分离**期望成本**与**峰值需备现金**（不做概率重归一化）。
3. **前端只给决策与动作**：页面隐藏晦涩算法词，直接回答——值不值得做、峰值要备多少钱、哪些分支直卖/哪些续合复用、单件磨损上限是多少。
4. **落地到执行与复盘**：锁定配方后精准定位具体磨损区间与单件挂单（BUFF 半自动关注与人工确认边界），并在 7 天冷却结束后自动读取库存，重新判断该“继续汰换”还是“逢高抛出”。

## 硬约束（每次改动必守）

- 禁止修改 `CS2-Forge-接手资料/数据字典/` 下原始 CSV；禁止打印或提交 `.env` 中的 `CSQAQ_API_TOKEN`。
- 禁止绕过验证码、Cloudflare、付费墙或平台风控；平台执行边界：**目前仅 BUFF 支持网页端半自动单件关注与人工确认**（`data-target-type="3"`）；**UU 有品网页端不支持单件关注**（仅条件筛选查看）；**C5GAME 限制中国大陆外 IP（严禁开 VPN 绕过）**，单件收藏需先点缩略图再点 `<i class="iconfont icon-wodeshoucang">收藏</i>`。
- 交易平台范围：**仅 BUFF / UU / C5 / ECO**（暂不接入 Steam / IGXE）。严守 27 款仅 BUFF 号单款隔离与 `uu_goods="0"` 跳过规则。
- 覆盖度诚实：`api-187131776` 批量接口仅含 BUFF+UU；C5/ECO 走 `api-187131780`（~1.05s/次）按需补拉，严禁虚标全站分钟级覆盖。
- 算法三条红线：精确磨损原值传递（禁用中点与提前截断）、绑定精确磨损估值（禁用外观档最低价代替复用值）、禁止分支到达概率重归一化且单列 `peak_cash_required`。
- 界面布局准则：含 5+ 列或长文本的明细表一律使用全宽纵向堆叠（`.stack-col` + `.td-wrap`），禁止塞进 `.split-2col` 制造横向滚轮；`深度决策分析` 已合并进 `配方工作台` 与 `采购清单` 的折叠 `<details>` 抽屉（统一走 `loadAnalysisInto()`）。

## 已锁定视觉规范

- 明亮默认 + 暗黑切换（`body.theme-dark`，含 `color-scheme: dark`，暗黑主按钮 `#2563eb`）；保留 50px 对齐侧栏/顶栏与无密度切换按钮。
- 品质色：`隐秘 #eb4b46` · `保密 #d32ce6` · `受限 #8847ff` · `军规级 #4069ff` · `工业级 #4d98d9` · `消费级 #6ba6d9`。
- 外观色：`崭新出厂 #347439` · `略有磨损 #3e8b48` · `久经沙场 #f1ad48` · `破损不堪 #b76254` · `战痕累累 #99363c`。
- 工作台产出卡片按**当前净卖报价降序**排列，仅盈利概率数字与进度条标绿，不给整卡染绿；投入槽用多选清空（无逐行 `×`），严格限制 `10/5` 槽位。

## 常用验证命令

Windows PowerShell（先运行 `\.\setup_windows.cmd` 创建本机虚拟环境）：

```powershell
node --check src\cs2_tradeup\web\static\app.js
.\.venv\Scripts\python.exe -m py_compile src\cs2_tradeup\web\server.py
$env:PYTHONPATH = "src"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Linux / WSL：

```bash
node --check src/cs2_tradeup/web/static/app.js
.venv/bin/python -m py_compile src/cs2_tradeup/web/server.py
PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
```

启动 Web 服务：Windows 用 `.\run_web.cmd forge.db 8765`（可加 `-Open` 自动打开浏览器），Linux/WSL 用 `./run_web.sh forge.db 8765`。本地测试用 `http.client.HTTPConnection("127.0.0.1", 8765)`，避免 `urllib` 走代理报 502。

## 按需参考指针

- **改汰换公式、跨层磨损反推、自动阶梯链生成器、DP/跳层剪枝或风险模型时** → 读 [docs/tradeup-math-architecture.md](docs/tradeup-math-architecture.md)
- **改 SQLite 表结构或核对静态字典字段时** → 读 [CS2-Forge-接手资料/数据字典/重构数据层0.md](CS2-Forge-接手资料/数据字典/重构数据层0.md) 与 [src/cs2_tradeup/storage/schema.sql](src/cs2_tradeup/storage/schema.sql)
- **核对一期交付基线与已知字典偏差时** → 读 [docs/delivery_report.md](docs/delivery_report.md)

## 纠错规则表（`/correct` 持续维护）

| 反复出现的错误类型 | 强制约束与验证方式 |
| --- | --- |
| 把 5+ 列或长文本表塞进 `.split-2col` 产生横向滚轮 | 详情区一律用 `.stack-col` + `.td-wrap`；由 `verify-cs2-tradeup` 浏览器核查 `scrollWidth <= clientWidth` |
| 在核心业务页堆低效“查字典式”工具卡（如独立深度分析页、全库磨损溯源卡） | 已删除 `#view-analysis` 与 `#btn-trace-float`；新工具必须直接服务“买/合/卖”决策，禁止无闭环查表卡 |
| 跨平台卖出估值取 `max(lowest_ask)` 被冷门平台天价虚挂单污染 | `_best_sell_net_for_sku` 强制取竞争平台 `min(lowest_ask)` 净到手；由单测与 `budget-ladders` 实测校验 |
| BUFF 自动化只等固定 `sleep`、不限定 `data-target-type="3"` 或不回查关注结果 | `buff_actions.py` 强制 `wait_for_selector("tr.selling td")`、点击 `span.add-bookmark[data-target-type="3"] i.icon_focus` 并回查 `delete-bookmark` / `bookmarked === true` |
| `node --check` 漏查 `const` 声明顺序 TDZ 报错 | 共享颜色表（如 `EXT_HEX_MAP`）置顶声明，每次前端改动必须经真实浏览器零 console error 验收 |
| 后端 JSON 字段名改动后前端静默渲染空表（如 `sourcing.rows` vs `comparison`） | `verify_smoke.py --mode full` 直接断言 `sourcing.rows` 非空与核心字段结构 |
| 用 Lagrangian 松弛解离散 10/5 槽配料漏掉内点最优解 | `_solve_optimal_blend_for_tau` 采用带重数支配剪枝 + 精确分支限界，由 `test_pareto_frontier_prunes_dominated_and_matches_bruteforce_blend` 穷举断言 |
