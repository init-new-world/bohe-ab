# bohe-ab

薄荷记账 Android 版（`melandru.lonicera`）的非官方离线备份解析器。直接读取 `.ab`，可导出 SQLite、CSV、月度 JSON 和逐笔 JSONL。适合个人分析、脚本和本地 Agent。

Offline Python CLI for Bohe bookkeeping backups. No runtime dependencies or network access. Supports the observed 2 / 3 / 52 format. Reports currently require CNY as the base currency.

## 快速开始

从 [GitHub Release](https://github.com/init-new-world/bohe-ab/releases/tag/v0.2.4) 安装预构建的 wheel，或直接从 GitHub 仓库通过 [uv](https://docs.astral.sh/uv/getting-started/installation/) 安装（同时提供 `bohe-ab` 与 `bohe` 命令）。无需手动配置虚拟环境。

```sh
uv tool install https://github.com/init-new-world/bohe-ab/releases/download/v0.2.4/bohe_ab-0.2.4-py3-none-any.whl
# 或直接从 Git 仓库安装最新提交（需要 Git）
uv tool install git+https://github.com/init-new-world/bohe-ab.git

bohe-ab --version
bohe info "backup.ab"
bohe summary "backup.ab" --last 3m
```

也可以用 `uvx` 临时运行，适合脚本和 Agent。

```sh
uvx --from https://github.com/init-new-world/bohe-ab/releases/download/v0.2.4/bohe_ab-0.2.4-py3-none-any.whl bohe "backup.ab" --summary
# 或直接从 Git 仓库临时运行
uvx --from git+https://github.com/init-new-world/bohe-ab.git bohe summary "backup.ab" --last 3m
```

如果终端提示找不到命令，运行 `uv tool update-shell` 并重新打开终端。已安装后可直接运行 `bohe update --check` 检查新版或 `bohe update` 自动下载校验 `SHA256SUMS` 并通过 `uv` 升级（也可手动用 `uv tool install --reinstall` 加上新版 wheel 或 Git 链接）。每个版本的下载页都附有 SHA256SUMS。

### 直接运行或从源码安装

需要 Python 3.11+，且内置 SQLite 支持 `serialize` 和 `deserialize`。下载仓库的 [bohe_ab.py](bohe_ab.py) 即可运行。

```sh
python bohe_ab.py "backup.ab" --check
python bohe_ab.py "backup.ab" --summary
```

也可从 GitHub 安装命令行工具（需要 Git），或在仓库目录运行 `python -m pip install .`。

```sh
python -m pip install git+https://github.com/init-new-world/bohe-ab.git
bohe-ab "backup.ab" --out ./output --details
```

**请仅处理可信的备份。** 原备份可被还原，导出文件与标准输出也可能含敏感财务信息。不要将实账、报表、终端输出或个人路径贴到公开 Issue。反馈问题时请使用虚构数据和脱敏错误信息。

## 命令

安装后可使用 `bohe` 或 `bohe-ab`。子命令默认仅在内存中解码、校验并输出结构化结果到 stdout（诊断信息写入 stderr）：

| 命令 | 结果 |
|---|---|
| `bohe info backup.ab` | 读取版本、SHA-256、账本 ID、记录数与起止日期（任意本位币） |
| `bohe verify backup.ab` | 内存中完整解码、完整性校验与账户/分类对账 |
| `bohe extract backup.ab -o book.sqlite` | 校验版本和 SQLite 完整性后单独导出原库，拒绝覆盖已有文件 |
| `bohe transactions backup.ab --format jsonl` | 读取交易明细（默认 `jsonl`，可选 `json` / `csv`，省略备注与坐标） |
| `bohe accounts backup.ab --format json` | 读取账户列表与余额（默认排除已删除/归档账户；支持 `--active-only` / `--all`，可选 `json` / `jsonl` / `csv`） |
| `bohe categories backup.ab --format json` | 读取分类树与统计（支持 `--type`，可选 `json` / `jsonl` / `csv`） |
| `bohe summary backup.ab --group-by month` | 汇总收支，支持 `month`/`day`/`year`/`category`/`parent-category`/`account`/`total` |
| `bohe query backup.ab "SELECT ..."` | 在内存中执行只读 SQL（默认查询脱敏分析库，`--db raw` 查询原库） |
| `bohe latest ./backups --book 0123456789` | 按文件名时间定位并校验指定账本最新备份（支持 `json` / `text`） |
| `bohe export backup.ab --out ./output` | 幂等导出 `analysis.sqlite` 与 CSV；SHA-256 未变化时跳过重写（可用 `--force` 强制） |
| `bohe update [--check]` | 仅有的联网命令：检查 GitHub Latest Release，校验 `SHA256SUMS` 后通过 `uv` 更新 |
| `bohe help [子命令]` | 查看命令帮助；加 `--all` 输出完整手册，加 `--json` 一次性输出供 AI Agent 读取的规范 JSON（含参数、口径、示例与 SQL 表结构） |

注：除显式调用 `bohe update` 外，其余全部备份读取、校验、查询与导出命令均 100% 离线运行。

同时保留旧版扁平参数兼容：`bohe-ab backup.ab --check`、`--summary`、`--jsonl`、`--extract work.db`、`--out ./output`（`--summary` 与 `--jsonl` 同样支持下文日期筛选参数）。

### 按日期与时段筛选

`transactions` 与 `summary`（以及旧版 `--summary` / `--jsonl`）支持以下互斥的日期/时段参数，默认按记账日 `day` 筛选（也可指定 `--date-field stat-month` 按统计月筛选）：

| 参数 | 含义与示例 |
|---|---|
| `--day` / `--date YYYY-MM-DD` | 读取指定某一天，如 `--day 2026-03-15` |
| `--from` / `--to DATE` | 闭区间起止范围，支持 `YYYY-MM-DD`、`YYYY-MM`、`YYYY`，如 `--from 2026-01-01 --to 2026-03-31` |
| `--month YYYY-MM` | 读取指定自然月，如 `--month 2026-03` |
| `--year YYYY` | 读取指定自然年，如 `--year 2026` |
| `--last N{d\|w\|m\|y}` | 最近 N 天/周/月/年，如 `--last 7d`、`--last 3m`、`--last 1y` |
| `--period NAME` | 日历时段：`today`、`yesterday`、`this-week`、`last-week`、`this-month`、`last-month`、`this-quarter`、`last-quarter`、`this-year`、`last-year` |
| `--as-of DATE\|latest` | 配合 `--last` / `--period` 的基准日；默认系统当天，传 `latest` 则以账本最新交易日为基准 |

常用分析示例：

```sh
# 读取某一天的所有交易
bohe transactions backup.ab --day 2026-03-15 --format json

# 读取最近三个月按父分类汇总的收支（适合 AI 分析近期消费结构）
bohe summary backup.ab --last 3m --group-by parent-category

# 以备份自身最新记账日为基准，看最近 7 天和上周总览
bohe summary backup.ab --last 7d --as-of latest --group-by day
bohe summary backup.ab --period last-week --as-of latest --group-by total

# 读取 2026 年第一季度某账户的支出明细（按日期倒序）
bohe transactions backup.ab --from 2026-01-01 --to 2026-03-31 --type expense --account 招商银行 --desc --format csv

# 在内存中用 SQL 直接分析原始表或分析视图
bohe query backup.ab "SELECT month, net_micro / 1e6 AS net FROM monthly ORDER BY month DESC LIMIT 6"
bohe query backup.ab "SELECT id, amount, note FROM UserTransaction LIMIT 10" --db raw
```

目录模式识别 `账本名-YYYYMMDDhhmm-0123456789.ab`。请将示例 ID 换成文件名末尾的完整十六进制片段。发现多份同一最新时间的备份时请指定文件。

导出模式下（`bohe export` 或旧版默认模式）可追加 `--details` 生成 `transactions.csv`，或 `--raw` 保存完整原库 `account_book_work.db`（可能含备注、位置和用户信息）。输出根目录下按账本 ID 前十位分目录。默认根目录是 Windows 的 `%LOCALAPPDATA%\BoheAB` 或其他平台的 `~/.local/share/BoheAB`。每次按全量快照重建；当目标库 `metadata.sha256` 与当前备份一致且目标文件均存在时直接返回 `status: "unchanged"`，否则逐文件原子替换。请勿在分析库里存放自己的表。使用单独目录处理旧备份。

标准输出是 UTF-8，错误写入标准错误，非零退出码表示失败。不要在日志中长期保留明细。可在本地用 Python 直接消费报表。

```python
import json
import subprocess
from decimal import Decimal

result = subprocess.run(
    ["bohe-ab", "backup.ab", "--summary"],
    capture_output=True, check=True, encoding="utf-8",
)
report = json.loads(result.stdout)
for item in report["months"]:
    print(item["month"], Decimal(item["net_micro"]) / report["scale"])
```

## 统计与校验

- 原表 UserTransaction 按 type 区分支出（1）、收入（2）和转账类（3）。月报统计 recorded=1 且 nIsHidden=0 的记录。支出正数作为发生月冲减，收入沿用源分类。转账类仅计笔数。收支结余与资产变化是不同指标。
- 使用历史本位金额 nBaseAmount。所有 `_micro` 列为对应币种的百万分之一。月报 CSV 汇总后四舍五入到分。原币浮点金额和汇率保留在交易表中；`Account.nBaseRealBalance`（外币账户本位币折算余额）四舍五入到微元，其余交易与原币余额保持严格六位小数校验。
- 记账日期使用 nYear、nMonth+1、nDay，统计月使用 nStatYear、nStatMonth+1。月份从 0 开始。无记录月份不补零。datePosted 是 Unix 秒，UTC+8 日期差异仅作提示。
- 按账户原币核对流水笔数、流入、流出和余额；已手动校准余额的账户（`balanceTime > 0`）以 `balance` 为锚点核对 `datePosted >= balanceTime` 的流水变动，笔数/流入/流出仍统计全量流水。`accounts.visibility` 中 `0` 为正常、非零（如 `1`）为已删除/归档；分析库 `accounts` 表继续保留全量账户以支撑历史流水对账，`bohe accounts` 默认排除已删除/归档账户（`--active-only` 仅显示活跃账户、`--all` 返回全量）。按分类核对笔数与金额，父分类包含子项。找不到账户的零变动引用保留在 unresolved_accounts。无法解释的非零变动或缓存不一致会中止报表生成。这时可用 `--extract` 单独检查原库。
- analysis.sqlite 提供 transactions、accounts、categories、links 表和 included、active_accounts、monthly、category_monthly、account_flows、account_check、category_check 等视图。关联表可能有一对多记录，直接连接再求和会重复计入。

```sql
SELECT month, income_micro / 1e6 AS income, expense_micro / 1e6 AS expense,
       net_micro / 1e6 AS net, transfer_rows
FROM monthly ORDER BY month DESC;
```

## 格式与适用范围

目前只验证过 dataDirVersion=2、accountBookVersion=3、workDatabaseVersion=52。版本不匹配或存在非空数据库附属日志时停止。其他平台、带密码的备份和不同应用版本可能有差异。附件不导出。主库解压上限 512 MiB，两个 JSON 各 1 MiB。解析和对账需要在内存中持有多份数据。

外层为 ZIP。按 `/data/work/account_book_work.db` 后缀定位主库，同一根目录下读取 `account_book.json` 和 `config.json`。每个成员先解压，再从零独立累加已还原的字节。完整实现见 [decode 和 unpack](bohe_ab.py)。

```python
total = 0
plain = bytearray()
for i, byte in enumerate(payload):
    value = byte ^ ((total + i + i // 10) & 255)
    plain.append(value)
    total += value
```

## 测试与许可

运行 `python -m unittest -v`。测试用虚构数据在本地构造 ZIP 和 SQLite。可选环境变量 `BOHE_TEST_FILE` 用于本地集成测试，测试会在系统临时目录生成明文副本，结束时清理。请勿向仓库提交真实备份。

[MIT](LICENSE) · 独立实现，与薄荷记账官方无隶属关系。
