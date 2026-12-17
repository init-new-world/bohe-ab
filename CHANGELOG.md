# Changelog

All notable changes to this project will be documented in this file.

## [v0.2.4] - 2026-12-17

#### Fixed
- 映射原始表 `Account.visibility` 字段至分析库 `accounts.visibility`；修复 `bohe accounts` 默认与 `--active-only` 漏过滤 `visibility != 0`（薄荷 App 已删除/归档账户）导致已删账户被误算入活跃资产的问题（`accounts` 原表继续保留全量账户以确保历史交易对账不中断）。

#### Added
- 分析库新增 `active_accounts` 视图（`coalesce(hidden, 0) = 0 AND coalesce(visibility, 0) = 0`），`bohe verify` / `export` 统计新增 `active_accounts` 计数。
- `bohe accounts` 新增 `--all` 参数（与 `--active-only` 互斥），用于查看含已删除/归档在内的全量账户。

#### Tests & Docs
- 新增已删除/归档账户与历史流水对账端到端回归测试，并同步更新 `bohe help --json` / `--all` 与 `README.md` 账户状态口径说明。

## [v0.2.3] - 2026-12-17

#### Fixed / 兼容修复
- **支持大小写不敏感的 32 位十六进制账本 ID**：兼容 iOS 端创建的大写十六进制 `book_id`（`account_book.json`）及 `--book` 前缀大小写不敏感匹配（#1，感谢 @ZireaelK）。
- **外币账户本位币折算余额精度处理**：新增 `micro_round()` 仅用于 `Account.nBaseRealBalance`（仍拒绝 `NaN`/`Inf`），解决浮动汇率折算超过 6 位小数导致解析中断的问题；交易金额与原币余额继续保持严格 `micro()` 六位小数校验（#1）。
- **兼容手动校准余额账户的 `balanceTime` 对账口径**：`accounts` 表新增 `balance_time` 列，`account_check` 视图对已校准账户（`balanceTime > 0`）按 `datePosted >= balanceTime` 累计余额变动，同时笔数/流入/流出维持全量统计；并对未校准账户（`balanceTime` 为 `0` 或 `NULL`）兼容早于 1970 年的时间戳记录（#1，`b98f86c`）。

#### Tests & Docs
- 新增并扩展单元测试，覆盖大写账本 ID（目录/文件模式及错误前缀拒绝）、外币 `nBaseRealBalance` 四舍五入与 `NaN`/`Inf` 边界、`datePosted == balanceTime` 边界、`balanceTime = NULL` 含 1969 年记录的对账校验，以及 `accounts` JSON 的 `balance_time` 字段输出。
- 同步更新 `README.md` 版本下载链接与统计校验口径说明。

## [v0.2.2] - 2026-12-17

#### Added
- 新增 `bohe update` 命令（支持 `--check` / `--force` / `--timeout`），从 GitHub Latest Release 拉取并校验 `SHA256SUMS` 后通过 `uv` 自动升级。

#### Fixed / Hardening
- 加固 ZIP 校验（检测压缩包中伪造 0 字节头部的非空数据库附属日志流）。
- 修复 CSV 导出负数金额被误当作公式转义的问题，并严格区分数值与公式前缀字符串。
- 修复极端 `--last` 时间跨度触发 `OverflowError`、空筛选参数报错信息及 `help --json` 泄露本地用户主目录路径等问题。

## [v0.2.1] - 2026-12-17

#### Added
- 新增 Agent 友好的 `bohe help` 子命令，支持 `bohe help <子命令>`、`--all` 完整中文手册与 `--json` 机器可读规范（含参数 schema、统计口径、示例与 SQL 表结构）。

## [v0.2.0] - 2026-12-17

#### Added
- 新增结构化子命令体系：`info`、`verify`、`extract`、`latest`、`transactions`、`accounts`、`categories`、`summary`、`query`、`export`，并保留旧版扁平参数兼容。
- 新增丰富日期与时段筛选参数：`--day`/`--date`、`--from`/`--to`、`--month`、`--year`、`--last`、`--period`、`--as-of` 与 `--date-field`（`day` / `stat-month`）。
- 支持 `export` 按源文件 SHA-256 幂等跳过未变更快照。

## [v0.1.2] - 2026-12-17

#### Changed
- 版本号改为单一数据源（`bohe_ab.__version__` 动态同步至 `pyproject.toml`）。
- 整理 GitHub Release 工作流，校验构建标签与 `bohe_ab.__version__` 一致并验证已安装命令。

## [v0.1.1] - 2026-12-17

#### Added
- 新增 `uv` / `uvx` 安装支持与 GitHub Release 自动构建发布流水线（输出 wheel、源码包及 `SHA256SUMS`）。
