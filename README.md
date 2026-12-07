# Bitfinex 绿叶放贷机器人 🍃

自动化 Bitfinex funding（放贷）挂单，部署在 GitHub Actions 上长期运行。
每个工作长跑约 340 分钟（约 5.7 小时），期间每 60 秒按市场实际成交价检查并调整挂单。

**本仓库当前只启用 USDT**（API 币种代码为 `UST`），USD 已关闭。

公开看板：<https://xifeng008.github.io/bitfinex-lending-bot/>

**流动性红线：任何挂单天期都不超过 7 天**（程序写死，配置里设更大也会被压回）。在这个前提下追求更高年化。

机器人只会调用放贷挂单与撤单接口（`auth/w/funding/offer/submit`、`auth/w/funding/offer/cancel`），**不会**提现、转账或做现货交易。请给 API 密钥同样收紧权限。


## 代码结构

应用代码都在 `src/` 里，按职责分成四个子目录：生产包、测试、工具、前端源。根目录只放说明、配置、依赖声明和 GitHub Actions 工作流。公开看板由 Actions 构建并部署到 GitHub Pages，**构建产物不进仓库**。

本机推荐在仓库根目录设置 `PYTHONPATH=src`（或先 `pip install -e .`），再用 `python -m` 启动：

```
PYTHONPATH=src python -m lending.bot         # 放贷机器人
PYTHONPATH=src python -m lending.publish     # 把账户数据与前端写进本地 dashboard/
PYTHONPATH=src python -m lending.dashboard   # 本机只读看板（http://localhost:8899）
```

GitHub Actions 同样用 `PYTHONPATH=src python -m lending.bot` / `python -m lending.publish` 启动，再用 `upload-pages-artifact` + `deploy-pages` 发布。

```
.
├── README.md                            # 项目说明
├── config.json                          # 放贷参数
├── requirements.txt / pyproject.toml / pytest.ini
├── .github/workflows/lending-bot.yml    # Actions 长跑 + Pages 发布
├── src/                                 # 唯一的应用源码树
│   ├── lending/                         # 生产代码包（用 python -m lending.* 启动）
│   │   ├── bfx.py                       # REST 客户端、字段常量、日志、.env
│   │   ├── pricing.py                   # 定价纯函数（无网络 I/O）
│   │   ├── bot.py                       # 挂单编排与长跑循环
│   │   ├── dashboard.py + dashboard.html# 本机只读看板（localhost:8899）
│   │   └── publish.py                   # 写本地 dashboard/（gitignore），供 Actions 上传
│   ├── tests/                           # 单元测试
│   ├── tools/                           # backtest / export_history
│   └── web/                             # 公开看板前端源（index.html、css/、js/）
└── dashboard/                           # 本地/CI 构建输出（已 gitignore，不提交）
```

改公开看板请编辑 `src/web/`。`python -m lending.publish` 会把静态文件复制到本地 `dashboard/`，并写入 `dashboard/data.json`（不会用源码覆盖已有的 data.json）。公开地址仍是 <https://xifeng008.github.io/bitfinex-lending-bot/>，由 GitHub Actions 部署，不再使用仓库里的 `/docs` 目录。


---

# 挂单策略

## 一、每轮执行流程

长跑模式下每 60 秒做一遍（单次模式只做一遍）：

1. **读市场**：抓全市场最近 4 小时的实际成交，分别整理 **2 天期**与 **7 天期**两个市场的成交利率分布。若成交接口失败（例如 HTTP 5xx），不会退回订单簿最低价，而是沿用进程里上一份成交带，并跳过本轮对已有挂单的向下重挂。
2. **调整旧挂单**：每笔挂单按「已经挂了多久」算出目标价（越久越低），目前利率偏高超过 2% 就撤单重挂，新单继承旧单的年龄。
3. **处理零头**：可用余额不足最小挂单额（150）但还有挂单时，撤回最新的一笔，把零头并进去一起重挂。
4. **挂新资金**：可用余额 − `reserve_amount`，拆成多笔（见「三」），每笔在两个市场中挑**目标价较高的**挂出。
5. **决定天期**：按 7 天期市场定价的就是 7 天；按 2 天期定价的单，只有利率达到「近一周尖峰」才锁满 7 天，否则 2 天。

任一币种失败会以非零状态码结束，GitHub Actions 显示红灯，错误内容也会进看板的运行记录。

## 二、为什么这样定价

### 旧版实际表现：成交利率 7~9%，实现年化只有 5.2%

依据 2026-08-21 ~ 09-21 的一笔真实账务回看：成交加权日利率 0.0205%（年化 7.5%），
但以钱包余额算的实现年化只有 **5.2%**。差距主要来自资金闲置：

| 时间去哪了 | 占比 | 原因 |
|---|---|---|
| 放贷中生息 | 66% | — |
| 挂单等成交 | 6% | 正常代价 |
| **完全没挂单** | **27%** | 见下 |

没挂单的 27% 有三个来源，现行策略各有对策：

| 来源 | 证据 | 对策 |
|---|---|---|
| GitHub 排程 `*/15` 实际上**每 4 小时才跑一次**（中位约 231 分钟） | 近 50 次执行间隔 102~413 分钟；放贷回流到下一笔挂单中位数约 2 小时 | **长跑模式**：每个工作跑 340 分钟、每 60 秒检查一次，不再依赖排程准时 |
| 近 50 次执行里有多次挂单失败 | `Invalid offer: not enough … balance`：等分金额的浮点尾差让最后一笔略大于余额 | 金额一律无条件舍去到 0.01 |
| 部分成交留下 **< 150 的零头**，挂不出去 | 例如挂 155.9 成交 30.5，剩 125.4 闲置到下一笔回流 | 零头并单：撤回最新一笔挂单一起重挂 |

### 7 天期市场通常比 2 天期更贵

Bitfinex 的 funding 成交按天期分市场。同一时刻，借 7 天的人付的利率往往高于借 2 天的（近两年多数月份倍数约 1.1~3.3）。7 天期市场较薄、挂高容易空转，所以新资金按 `fast_fill_share`（默认 0.5）**约一半挂到较短天期市场（通常 2 天）加快成交，其余挂到目标价较高的市场（通常 7 天）**；只有一个市场有成交时整笔都走那个市场。`fast_fill_share=0` 可退回「每笔都挑最高目标价」的旧行为。

借方可以提前还款（2 天期放贷实际持有时间中位数往往只有数小时），所以 7 天只是**上限**，不是保证锁 7 天；但资金最慢 7 天一定回来，这就是流动性红线的意义。

### 按年龄递减定价，而不是固定阶梯

每笔挂单刚送出时挂在近 4 小时成交的**第 70 分位**，之后随时间线性往下走，**90 分钟**降到**第 40 分位**。多笔阶梯用 `rung_spread_percentile` **向下**错开（后续笔分位更低、更好成交）。偏高超过容差（默认 0.5%）再撤单重挂，新单继承年龄，不会每次都从最高分位重来。

### 不用 FRR，也不用订单簿最低价

ticker 的 FRR 是「已提供资金」的加权平均，含过去锁进去的长天期高利单，通常系统性高于当下短天期成交价，挂在那里几乎不成交。订单簿最低报价等于当全市场最便宜的钱。本仓库只按**真正成交过的价格**定价；成交接口暂时失败时，沿用进程内上一份成交带，**不会**砸到订单簿最佳价。

### 回测（模型估计，看相对差距）

`python src/tools/backtest.py` 用 fUSD 2 天期与 7 天期的 15 分钟 K 线重播（公开接口，第一次会缓存到 `.cache/`）。成交条件是「该市场该 15 分钟的最高成交价 ≥ 挂单利率」；借方持有时间按内置的经验分布抽样。

一次两年回测的相对结果（绝对值偏乐观，未计入 API 失败与排队优先权）：

| 策略 | 机器人间隔 | 放贷中 | 等成交 | 成交加权利率 | **实现年化** |
|---|---|---|---|---|---|
| 旧版（2 天期阶梯） | 240 分钟（旧排程实况） | 75% | 18% | 0.0201% | 5.7% |
| 旧版（2 天期阶梯） | 15 分钟 | 85% | 15% | 0.0185% | 5.8% |
| **现行（双市场递减）** | 240 分钟 | 88% | 7% | 0.0224% | 7.6% |
| **现行（双市场递减）** | **15 分钟（近似长跑）** | **95%** | **5%** | **0.0224%** | **8.5%** |

参数扫描（起始分位 75~99、最低分位 30~50、递减 120~720 分钟）结果大致落在平坦区间，默认值不是过度拟合的尖点。

## 三、金额怎么拆

```
n = min(num_ladder_steps, 可用资金 ÷ min_offer_size)   ← 每笔不低于交易所最小额
n = max(n, ⌈可用资金 ÷ max_offer_size⌉)                ← 每笔不超过单笔上限
n = max(1, min(n, 可用资金 ÷ min_offer_size))          ← 防呆
每笔金额 = ⌊可用资金 ÷ n⌋（无条件舍去到 0.01）
```

| 可用余额 | 拆成 | 每笔金额 |
|---|---|---|
| 100 | 不挂单 | 低于交易所最小额 150 |
| 160 | 1 笔 | 160 |
| 623 | 4 笔 | 155.75 × 4 |
| 6,000 | 4 笔 | 1,500 × 4 |
| 25,000 | 5 笔 | 5,000 × 5 |
| 120,000 | 24 笔 | 5,000 × 24 |

每笔独立定价、独立递减。想拉开价位可以设 `rung_spread_percentile`（向下错开）；想调整 2 天/7 天资金比例可以设 `fast_fill_share`。

## 四、天期：最长 7 天

| 情况 | 天期 |
|---|---|
| 按 7 天期市场定价成交 | 7 天 |
| 按 2 天期市场定价，利率 ≥ 近一周 2 天期收盘价第 `spike_percentile`（90）分位 | `max_period_days`（7）天，尖峰锁仓 |
| 按 2 天期市场定价，一般行情 | 2 天 |

`MAX_PERIOD_DAYS = 7` 写在 `src/lending/bfx.py` 里，`max_period_days` 设更大也会被压回 7，送单前还有 `clamp_period` 检查。放贷一旦成交就不能提前收回，所以这条红线保证**资金最慢 7 天全部回到钱包**。

## 五、请在交易所关掉原生自动放贷

Bitfinex 网页里的 Auto-Renew 会用「利率 0（跟随 FRR）」把整笔余额挂出，和机器人抢同一笔钱：机器人把它当过时旧单取消、改挂自己的价，两套系统互相拆台。

**本仓库的代码不会通过 API 开关 Auto-Renew**，请到 Bitfinex 的 funding / 自动放贷设置里手动关闭。确认方式：挂单记录里不应再出现「利率 0.0000%/日」的整笔大额挂单。

---

# 配置文件 config.json

所有利率单位都是**每日利率 %**（0.02 = 0.02%/日 ≈ 年化 7.3%）。

本仓库当前相关默认值：

| 字段 | 本仓库当前值 | 说明 |
|---|---|---|
| `paused` | `false` | **暂停挂单**（全局）。`true` = 收回所有未成交挂单、不再挂新单 |
| `loop_interval_seconds` | 60 | 长跑模式每隔几秒检查一次 |
| `publish_every_minutes` | **2** | 长跑模式每隔几分钟发布一次看板，并重读工作目录里的 `config.json` |
| `enabled` | UST `true`，USD `false` | 是否启用该币种。USDT 在 API 里叫 `UST` |
| `min_offer_size` | 150 | 最小挂单金额（Bitfinex 对 USD/UST 规定最少 150） |
| `max_offer_size` | 5000 | 单笔挂单上限，资金多时自动拆更多笔 |
| `num_ladder_steps` | 4 | 最多拆成几笔 |
| `rung_spread_percentile` | 8 | 每多一笔，起始分位**往下**错开几分位（0 = 各笔同价；夹在 floor~99） |
| `fast_fill_share` | 0.5 | 新资金挂到较短天期市场的比例（0 = 全挑最高目标价；1 = 全走短天期） |
| `markets` | [2, 7] | 定价参考哪几个天期的成交市场（> 7 会被压回 7） |
| `band_hours` | 4 | 成交带回看几小时 |
| `start_percentile` | 70 | 新挂单挂在成交带第几分位 |
| `floor_percentile` | 40 | 递减到的最低分位 |
| `decay_minutes` | 90 | 几分钟从起始分位降到最低分位（0 = 不递减） |
| `reprice_tolerance_pct` | 0.5 | 目前利率比目标高超过几 % 才撤单重挂 |
| `min_daily_rate_pct` | 0.01 | 利率地板，目标价不低于此 |
| `max_period_days` | 7 | 天期上限，**程序硬性 ≤ 7** |
| `spike_percentile` | 90 | 2 天期单利率达近一周收盘第几分位就锁满天期（100 = 不锁） |
| `spike_lookback_hours` | 168 | 尖峰门槛回看几小时 |
| `consolidate_dust` | true | 零头不足最小额时撤回最新挂单并入 |
| `max_lend_amount` | 0 | **最大放贷总额**（生息中 + 挂单中），达到就停止新增。0 = 不限 |
| `reserve_amount` | 0 | 保留在钱包不挂出的金额 |

## 想调整策略时

| 目标 | 怎么做 |
|---|---|
| 更快成交、减少等待 | `start_percentile` 调低、`decay_minutes` 调短、`reprice_tolerance_pct` 收紧、`fast_fill_share` 调高 |
| 更贪心等高利率 | `start_percentile` 调高（如 95）、`floor_percentile` 调高（如 50）、`decay_minutes` 拉长 |
| 资金一定要 2 天内回来 | `max_period_days` 设 2、`markets` 设 `[2]`（年化通常会低一些） |
| 拒绝低利率行情 | `min_daily_rate_pct` 调高（过高会大量空转） |
| 限制总投入金额 | `max_lend_amount` |
| 留一笔钱不放贷 | `reserve_amount` |
| 加开币种 | 把对应币种的 `enabled` 改为 `true`，或按相同格式新增 |

改完可以先跑 `python src/tools/backtest.py` 看回测影响（见「本机测试」）。

## 暂停与恢复

`config.json` 最上层的 `paused` 控制全局暂停：

```json
{ "paused": true, ... }
```

暂停时机器人每轮只做两件事：**收回所有未成交的挂单**，然后停手不挂新单。
看板照常更新，运行记录会显示「挂单已暂停」。

长跑作业会按 `publish_every_minutes`（本仓库为 2 分钟）重读工作目录里的 `config.json`；发布前会尝试 `git fetch` 并只更新远程的 `config.json`，因此你在 GitHub 上提交的配置，通常在下一轮之后生效。公开站在每个 Actions 作业结束时由 Pages 部署更新。注意：正在跑的作业用的是启动时检出的 Python 代码（`src/lending/`），**改 Python 代码需要重新派发作业**才会生效。

**已经成交的放贷无法提前收回**，但天期上限 7 天，暂停后最慢一周资金全部回到钱包。可在看板「明细 → 放贷中」里看到期时间。

恢复：把 `paused` 改回 `false`。

若想连 GitHub Actions 都不跑，到仓库的 Actions → Bitfinex Lending Bot → 右上 `⋯` → Disable workflow；这样看板也会停止更新，通常没必要。

## 从看板修改参数

看板有「**参数设置**」区块，可以用表单调整字段（利率字段会即时换算成年化），下方会同步生成新的 `config.json`。流程：

1. 改好字段 → 按「**复制设置**」
2. 按「**在 GitHub 编辑**」打开
   [config.json 编辑器](https://github.com/xifeng008/bitfinex-lending-bot/edit/master/config.json)
3. 全选（Ctrl+A）粘贴 → Commit
4. 一般在下一轮看板发布后生效；运行记录里可以看到新参数的效果

表单只会改它认得的字段。网页**不会、也不能**直接改仓库。

### 为什么设置不直接从网页存档

如果让网页拿一个 GitHub Token 直接 commit，就必须给 Token `contents: write` 权限，也就能改放贷代码。而机器人代码在 Actions 里带着 `BFX_API_KEY` / `BFX_API_SECRET` 执行。**公开网页上的 Token 一旦泄漏，等于交出放贷账户。**

所以写入权限只走你自己的 GitHub 登录：网页负责把参数算好、生成 JSON，真正的「存档」由你在 GitHub 按下 Commit。

---

# 部署

## 1. 建立 Bitfinex API 密钥

到 [Bitfinex API Keys](https://setting.bitfinex.com/api) 建立密钥，权限**只勾**：

- Margin Funding → **Get funding statuses and info**（读取）
- Margin Funding → **Offer, cancel and close funding**（挂单 / 撤单）

不要勾提现（Withdraw）或交易权限。

同时请在 Bitfinex 网页关闭原生自动放贷（见上文第五节）。

## 2. 设置 GitHub Secrets

仓库 → Settings → Secrets and variables → Actions → New repository secret：

| 名称 | 内容 |
|---|---|
| `BFX_API_KEY` | API Key |
| `BFX_API_SECRET` | API Secret |
| `DASHBOARD_PASSWORD` | 仅用于看板「参数设置」解锁（看板资金页本身不需要密码） |

> 用 PowerShell 管道写入 Secrets 可能在值前面加上看不见的 BOM，导致 API 签名失败。请直接在 GitHub 网页粘贴，或用 Bash。机器人会自动去掉密钥开头的 BOM 与空白。

## 3. 排程与长跑模式

[`.github/workflows/lending-bot.yml`](.github/workflows/lending-bot.yml) 大约每 15 分钟**尝试**启动一个工作，但真正的检查频率不靠排程本身：每个工作在 `LOOP_MINUTES=340` 分钟内每 60 秒检查一次。`concurrency` 保证同时只有一个工作在跑，前一个结束后下一个接手。

- **公开仓库**：Actions 分钟数通常足够 24 小时长跑
- **私人仓库**：每月免费分钟有限，往往不够全天长跑。需要把排程触发的 `LOOP_MINUTES` 改成 `0`，或改在自己的机器上跑 `LOOP_MINUTES=1440 PYTHONPATH=src python -m lending.bot`

手动触发（workflow_dispatch）时，请显式填写 `loop_minutes`（本仓库正式运行用 340），并保持 `dry_run=false`。若填 0，则只跑一轮就结束，适合测试。

## 4. 测试

仓库 → Actions → Bitfinex Lending Bot → **Run workflow**，勾选 `dry_run` 先跑一次，确认日志里的挂单计划合理，再取消勾选正式执行。

---

# 收益看板

网址：<https://xifeng008.github.io/bitfinex-lending-bot/>

每个 Actions 作业结束时，会把「账户状态 + 配置 + 运行日志」写入本地 `dashboard/data.json`，同步 `src/web` 前端，再通过 GitHub Pages（Actions 部署）发布。长跑过程中也会按 `publish_every_minutes` 刷新本地构建并重读 `config.json`；线上看板在作业成功部署后更新。页面本身大约每 60 秒自动刷新一次（请硬刷新一次以加载最新前端；GitHub Pages 对 `index.html` 仍有约 10 分钟缓存）。

> **这份数据是公开的。** 仓库和 GitHub Pages 都公开，任何人打开网址都能看到钱包余额、每日利息、放贷部位与运行日志，而且可能被搜索引擎索引。这是刻意的选择（看板公开，只有设置区要密码）。旧版曾把明文 `data.json` 提交进仓库，那些内容仍可能留在 git 历史里。

显示内容包括：钱包总额与分配（放贷中 / 挂单中 / 闲置）、总收益（已发布账本的累计实领，并标明日期范围）、每日实领折线、明细折叠列表，以及最近若干次机器人运行记录。

## 设置区的密码

「参数设置」要输入密码才会展开。比对方式：

1. workflow 用 Secret `DASHBOARD_PASSWORD` 算出 PBKDF2-HMAC-SHA256（30 万次 + 随机 salt）哈希
2. 哈希随 `data.json` 一起发布（**密码本身不会出现在任何文件里**）
3. 网页把你输入的密码用同样参数算一次，比对哈希是否相同

解锁状态记在浏览器的 `sessionStorage`，关闭标签页即失效。

这道锁只是防手滑，不是安全边界：哈希是公开的，密码必须足够长、足够乱；检查只在浏览器端执行，打开开发者工具就能绕过。真正的写入权限仍然只来自你自己的 GitHub 登录。

若本次发布没有带上密码哈希，设置页会提示无法解锁，直到 Secrets 里配置了 `DASHBOARD_PASSWORD` 并成功发布一版 `data.json`。

## 本机看板

```
PYTHONPATH=src python -m lending.dashboard
```

会在本机打开 <http://localhost:8899>，数据直接来自 Bitfinex API，不经过第三方、不对外公开，每 60 秒更新。需要本机 `.env` 或环境变量里的读取权限密钥。

---

# 本机测试

```
pip install -r requirements.txt
```

在项目目录建立 `.env`（已被 `.gitignore` 排除）：

```
BFX_API_KEY=你的key
BFX_API_SECRET=你的secret
DRY_RUN=1
```

执行 `PYTHONPATH=src python -m lending.bot`。`DRY_RUN=1` 只会打印将要执行的动作，不会真正下单或取消。

单元测试（纯函数：定价、拆单、天期上限）：

```
python -m pytest -q
```

如果没有安装 pytest，也可以：

```
PYTHONPATH=src python -c "import tests.test_pricing as t; import traceback
for n in dir(t):
    if n.startswith('test_'):
        getattr(t, n)()
"
```

回测（第一次会从公开 API 下载约 2 年的 15 分钟 K 线并缓存到 `.cache/`）：

```
python src/tools/backtest.py           # 旧版 vs 现行策略、不同执行频率
python src/tools/backtest.py --grid    # 加上参数扫描
```

长跑模式本机试跑（DRY_RUN 下只打印动作）：

```
DRY_RUN=1 LOOP_MINUTES=5 PYTHONPATH=src python -m lending.bot
```

导出历史账务（可选，结果默认写到本机 `history/`，该目录已加入 `.gitignore`，不要提交到公开仓库）：

```
python src/tools/export_history.py            # 导出配置里的币种
python src/tools/export_history.py UST        # 只导出 USDT
```

