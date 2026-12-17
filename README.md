# bohe-ab

薄荷记账 Android 版（`melandru.lonicera`）的非官方离线备份解析器。直接读取 `.ab`，可导出 SQLite、CSV、月度 JSON 和逐笔 JSONL。适合个人分析、脚本和本地 Agent。

Offline Python CLI for Bohe bookkeeping backups. No runtime dependencies or network access. Supports the observed 2 / 3 / 52 format. Reports currently require CNY as the base currency.

## 快速开始

从 [GitHub Release](https://github.com/init-new-world/bohe-ab/releases/tag/v0.1.2) 安装预构建的 wheel，或直接从 GitHub 仓库通过 [uv](https://docs.astral.sh/uv/getting-started/installation/) 安装。无需手动配置虚拟环境。

```sh
uv tool install https://github.com/init-new-world/bohe-ab/releases/download/v0.1.2/bohe_ab-0.1.2-py3-none-any.whl
# 或直接从 Git 仓库安装最新提交（需要 Git）
uv tool install git+https://github.com/init-new-world/bohe-ab.git

bohe-ab --version
bohe-ab "backup.ab" --check
bohe-ab "backup.ab" --summary
```

也可以用 `uvx` 临时运行，适合脚本和 Agent。

```sh
uvx --from https://github.com/init-new-world/bohe-ab/releases/download/v0.1.2/bohe_ab-0.1.2-py3-none-any.whl bohe-ab "backup.ab" --summary
# 或直接从 Git 仓库临时运行
uvx --from git+https://github.com/init-new-world/bohe-ab.git bohe-ab "backup.ab" --summary
```

如果终端提示找不到命令，运行 `uv tool update-shell` 并重新打开终端。升级时可用 `uv tool install --reinstall` 加上新版 wheel 或 Git 链接。每个版本的下载页都附有 SHA256SUMS。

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

| 命令 | 结果 |
|---|---|
| `bohe-ab backup.ab --check` | 内存中解析和对账，输出版本、源文件摘要、日期范围与记录数 |
| `bohe-ab backup.ab --summary` | 标准输出为一个 JSON 对象，含 currency、scale、months |
| `bohe-ab backup.ab --jsonl` | 每行一笔交易，保留隐藏和未记录标志，ID 为字符串，省略备注、地址和坐标 |
| `bohe-ab backup.ab --extract work.db` | 校验版本和 SQLite 完整性后单独导出原库，任意本位币，目标文件必须不存在 |
| `bohe-ab backup.ab --out ./output` | 写出 analysis.sqlite 和 monthly.csv，返回结果路径及统计 JSON |
| `bohe-ab ./backups --book 0123456789 --check` | 按文件名时间选取指定账本的最新备份，再核对内部 ID |

目录模式识别 `账本名-YYYYMMDDhhmm-0123456789.ab`。请将示例 ID 换成文件名末尾的完整十六进制片段。发现多份同一最新时间的备份时请指定文件。

默认导出模式下可追加 `--details` 生成 transactions.csv，或 `--raw` 保存完整原库 account_book_work.db（可能含备注、位置和用户信息）。输出根目录下按账本 ID 前十位分目录。默认根目录是 Windows 的 `%LOCALAPPDATA%\BoheAB` 或其他平台的 `~/.local/share/BoheAB`。每次按快照重建并逐文件替换，只更新本次选择的文件。请勿在分析库里存放自己的表。使用单独目录处理旧备份。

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
- 使用历史本位金额 nBaseAmount。所有 `_micro` 列为对应币种的百万分之一。月报 CSV 汇总后四舍五入到分。原币浮点金额和汇率保留在交易表中。
- 记账日期使用 nYear、nMonth+1、nDay，统计月使用 nStatYear、nStatMonth+1。月份从 0 开始。无记录月份不补零。datePosted 是 Unix 秒，UTC+8 日期差异仅作提示。
- 按账户原币核对流水笔数、流入、流出和余额。按分类核对笔数与金额，父分类包含子项。找不到账户的零变动引用保留在 unresolved_accounts。无法解释的非零变动或缓存不一致会中止报表生成。这时可用 `--extract` 单独检查原库。
- analysis.sqlite 提供 transactions、accounts、categories、links 表和 monthly、category_monthly、account_flows、account_check、category_check 等视图。关联表可能有一对多记录，直接连接再求和会重复计入。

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
