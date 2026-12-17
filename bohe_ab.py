"""Local reader for Bohe .ab snapshots. Python 3.11+, standard library only."""
import argparse
import base64
import calendar
import csv
from datetime import date, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
import zlib
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP

DB_PATH = "data/work/account_book_work.db"
VERSIONS = {"dataDirVersion": 2, "accountBookVersion": 3, "workDatabaseVersion": 52}
SCALE = 1_000_000
__version__ = "0.2.4"
REPO_SLUG = "init-new-world/bohe-ab"
GITHUB_LATEST_RELEASE_API = f"https://api.github.com/repos/{REPO_SLUG}/releases/latest"

SUBCOMMANDS = {
    "info", "verify", "extract", "transactions", "accounts",
    "categories", "summary", "query", "latest", "export", "update", "help",
}
TYPE_ALIASES = {"1": 1, "2": 2, "3": 3, "expense": 1, "income": 2, "transfer": 3}
PERIODS = (
    "today", "yesterday", "this-week", "last-week",
    "this-month", "last-month", "this-quarter", "last-quarter",
    "this-year", "last-year",
)
RAW_TABLES = ("UserTransaction", "Account", "Category", "TransactionLink")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def decode(payload):
    """Start at zero for each ZIP member. Accumulate decoded bytes."""
    result = bytearray(len(payload))
    total = 0
    for i, byte in enumerate(payload):
        value = byte ^ ((total + i + i // 10) & 255)
        result[i] = value
        total = (total + value) & 255
    return bytes(result)


def choose(source, book):
    if source.is_file():
        return source
    require(source.is_dir(), f"找不到文件或目录 {source}")
    require(book, "读取目录需用 --book 指定文件名末尾的账本 ID 前缀")
    pattern = re.compile(r".+-(\d{12})-" + re.escape(book) + r"[0-9a-f]*\.ab$", re.I)
    matches = [(m[1], p) for p in source.iterdir()
               if (m := pattern.fullmatch(p.name)) and p.is_file()]
    require(matches, "未找到匹配的备份")
    newest = max(d for d, _ in matches)
    paths = [p for d, p in matches if d == newest]
    require(len(paths) == 1, "最新时刻有多份备份，请指定文件")
    return paths[0]


def unpack(path, book=None):
    with path.open("rb") as handle, zipfile.ZipFile(handle) as archive:
        handle.seek(0)
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        members = archive.namelist()
        roots = [n[:-len(DB_PATH)] for n in members if n.endswith("/" + DB_PATH)]
        require(len(roots) == 1, "备份必须含一个工作数据库")
        root = roots[0]

        # Names may start with '/'. Never turn archive names into disk paths.
        def read(name, limit=1024**2):
            key = root + name
            require(members.count(key) == 1, f"条目缺失或重复 {name}")
            info = archive.getinfo(key)
            require(info.file_size <= limit, f"条目过大 {name}")
            with archive.open(info) as stream:
                data = stream.read(limit + 1)
            require(len(data) <= limit, f"条目过大 {name}")
            return decode(data)

        for info in archive.infolist():
            if info.filename.startswith(root + DB_PATH) and info.filename != root + DB_PATH:
                require(not info.file_size,
                        f"数据库存在非空附属文件 {info.filename} ({info.file_size} bytes)，无法确认快照一致性")
                with archive.open(info) as extra:
                    require(not extra.read(1),
                            f"数据库存在非空附属文件 {info.filename}，无法确认快照一致性")
        config = json.loads(read("config.json"))
        meta = json.loads(read("account_book.json"))
        require(isinstance(meta, dict) and isinstance(config, dict), "元数据格式异常")
        require(all(config.get(k) == v for k, v in VERSIONS.items()), "备份版本变化，请先核查格式")
        require(isinstance(meta["id"], str) and re.fullmatch(r"[0-9a-f]{32}", meta["id"], re.I), "账本 ID 格式异常")
        require(not book or meta["id"].lower().startswith(book.lower()), "账本 ID 与所选前缀不符")
        raw = read(DB_PATH, 512 * 1024**2)
        require(raw.startswith(b"SQLite format 3\0"), "数据库文件头不匹配")
    return meta, config, raw, digest


def micro(value):
    """Use integer millionths, including for the fractional-cent adjustment."""
    scaled = Decimal(str(value)) * SCALE
    integer = scaled.to_integral_value(rounding=ROUND_HALF_UP)
    require(abs(scaled - integer) <= Decimal("0.01"), "出现金额精度超过六位小数的记录")
    return int(integer)


def micro_round(value):
    """Round FX-converted base balances to the nearest integer millionth."""
    scaled = Decimal(str(value)) * SCALE
    require(scaled.is_finite(), "出现非有限数值的账户本位币余额")
    return int(scaled.to_integral_value(rounding=ROUND_HALF_UP))


def connect_snapshot(raw):
    src = sqlite3.connect(":memory:")
    try:
        src.deserialize(raw)
        src.execute("PRAGMA trusted_schema=OFF")
        src.execute("PRAGMA query_only=ON")
        require(src.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "数据库完整性检查失败")
        require(src.execute("PRAGMA user_version").fetchone()[0] == 52, "数据库版本不匹配")
        src.create_function("micro", 1, micro)
        src.create_function("micro_round", 1, micro_round)
        return src
    except BaseException:
        src.close()
        raise


SCHEMA = """
CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE categories(
  id TEXT PRIMARY KEY, parent_id TEXT, name TEXT, type INTEGER,
  expected_count INTEGER, expected_micro INTEGER);
CREATE TABLE accounts(
  id TEXT PRIMARY KEY, name TEXT, currency TEXT, hidden INTEGER, kind INTEGER,
  opening_micro INTEGER, balance_micro INTEGER, base_balance_micro INTEGER,
  expected_count INTEGER, expected_in_micro INTEGER, expected_out_micro INTEGER,
  balance_time INTEGER, visibility INTEGER);
CREATE TABLE transactions(
  id TEXT PRIMARY KEY NOT NULL, posted_at INTEGER, day TEXT NOT NULL, stat_month TEXT NOT NULL,
  type INTEGER NOT NULL CHECK(type IN (1,2,3)), subtype INTEGER,
  category_id TEXT REFERENCES categories, category TEXT, parent_id TEXT REFERENCES categories,
  parent_category TEXT, project TEXT, merchant TEXT,
  currency TEXT, amount REAL, base_rate REAL, base_amount REAL, base_micro INTEGER NOT NULL,
  account_id TEXT, account TEXT, account_micro INTEGER,
  out_id TEXT, out_account TEXT, out_micro INTEGER,
  in_id TEXT, in_account TEXT, in_micro INTEGER,
  hidden INTEGER, recorded INTEGER, excluded_budget INTEGER);
CREATE INDEX tx_month ON transactions(stat_month,type);
CREATE INDEX tx_day ON transactions(day,type);
CREATE INDEX tx_category ON transactions(category_id);
CREATE TABLE links(
  id TEXT PRIMARY KEY, transaction_id TEXT REFERENCES transactions,
  linked_id TEXT REFERENCES transactions, type INTEGER, amount REAL);
CREATE VIEW account_entries AS
  SELECT id AS transaction_id, day, account_id, account_micro AS delta_micro
    FROM transactions WHERE type IN (1,2) AND account_id IS NOT NULL
  UNION ALL SELECT id,day,out_id,-out_micro FROM transactions WHERE type=3 AND out_id IS NOT NULL
  UNION ALL SELECT id,day,in_id,in_micro FROM transactions WHERE type=3 AND in_id IS NOT NULL;
CREATE VIEW account_flows AS SELECT * FROM account_entries WHERE account_id IN (SELECT id FROM accounts);
CREATE VIEW unresolved_accounts AS SELECT * FROM account_entries WHERE account_id NOT IN (SELECT id FROM accounts);
CREATE VIEW included AS
  SELECT * FROM transactions WHERE recorded=1 AND hidden=0;
CREATE VIEW active_accounts AS
  SELECT * FROM accounts WHERE coalesce(hidden,0)=0 AND coalesce(visibility,0)=0;
CREATE VIEW monthly AS
  SELECT stat_month AS month, count(*) AS rows,
    sum(CASE WHEN type=2 THEN base_micro ELSE 0 END) AS income_micro,
    sum(CASE WHEN type=1 AND base_micro<0 THEN -base_micro ELSE 0 END) AS gross_expense_micro,
    sum(CASE WHEN type=1 AND base_micro>0 THEN base_micro ELSE 0 END) AS offset_micro,
    sum(CASE WHEN type=1 THEN -base_micro ELSE 0 END) AS expense_micro,
    sum(CASE WHEN type IN (1,2) THEN base_micro ELSE 0 END) AS net_micro,
    sum(type=3) AS transfer_rows
  FROM included GROUP BY stat_month;
CREATE VIEW category_monthly AS
  SELECT stat_month AS month, type, category_id, parent_category, category,
         count(*) AS rows, sum(base_micro) AS signed_micro
  FROM included WHERE type IN (1,2)
  GROUP BY stat_month,type,category_id,parent_category,category;
CREATE VIEW account_check AS
  WITH f AS (SELECT af.account_id, count(*) AS n,
             sum(CASE WHEN coalesce(a2.balance_time,0)=0 OR coalesce(t.posted_at,0)>=a2.balance_time THEN af.delta_micro ELSE 0 END) AS delta,
             sum(max(af.delta_micro,0)) AS incoming, sum(min(af.delta_micro,0)) AS outgoing
             FROM account_flows af
             JOIN transactions t ON t.id=af.transaction_id
             JOIN accounts a2 ON a2.id=af.account_id
             GROUP BY af.account_id)
  SELECT a.id, expected_count-coalesce(n,0) AS count_diff,
         balance_micro-opening_micro-coalesce(delta,0) AS balance_diff,
         expected_in_micro-coalesce(incoming,0) AS in_diff,
         expected_out_micro-coalesce(outgoing,0) AS out_diff
  FROM accounts a LEFT JOIN f ON a.id=f.account_id;
CREATE VIEW category_check AS
  WITH items AS (SELECT category_id AS id,base_micro FROM transactions
                 UNION ALL SELECT parent_id,base_micro FROM transactions WHERE parent_id IS NOT NULL),
       sums AS (SELECT id,count(*) AS n,sum(base_micro) AS total FROM items GROUP BY id)
  SELECT c.id,expected_count-coalesce(n,0) AS count_diff,expected_micro-coalesce(total,0) AS amount_diff
  FROM categories c LEFT JOIN sums s ON c.id=s.id;
"""

QUERIES = {
    "categories": """SELECT id,CASE WHEN parentId>0 THEN parentId END,name,type,
                     nTransactionCount,micro(nTotalAmount) FROM Category""",
    "accounts": """SELECT id,name,currencyCode,isHidden,kind,micro(balance),micro(nRealBalance),
                 micro_round(nBaseRealBalance),nNumTransactions,micro(nFlowin),micro(nFlowout),
                 balanceTime,visibility FROM Account""",
    "transactions": """SELECT id,datePosted,printf('%04d-%02d-%02d',nYear,nMonth+1,nDay),
          printf('%04d-%02d',nStatYear,nStatMonth+1),type,subtype,
          categoryId,nCategoryName,CASE WHEN nParentCategoryId>0 THEN nParentCategoryId END,
          nParentCategoryName,nProjectName,nMerchant,currencyCode,amount,baseRate,nBaseAmount,
          micro(nBaseAmount),CASE WHEN accountId>0 THEN accountId END,nAccountName,micro(nAccountAmount),
          CASE WHEN outAccountId>0 THEN outAccountId END,nOutAccountName,micro(nOutAmount),
          CASE WHEN inAccountId>0 THEN inAccountId END,nInAccountName,micro(nInAmount),
          nIsHidden,recorded,notIncludedInBudget FROM UserTransaction""",
    "links": "SELECT id,transactionId,linkId,type,nAmount FROM TransactionLink",
}

SUMMARY_AGG_SQL = """
  count(*) AS rows,
  coalesce(sum(CASE WHEN type=2 THEN base_micro ELSE 0 END), 0) AS income_micro,
  coalesce(sum(CASE WHEN type=1 AND base_micro<0 THEN -base_micro ELSE 0 END), 0) AS gross_expense_micro,
  coalesce(sum(CASE WHEN type=1 AND base_micro>0 THEN base_micro ELSE 0 END), 0) AS offset_micro,
  coalesce(sum(CASE WHEN type=1 THEN -base_micro ELSE 0 END), 0) AS expense_micro,
  coalesce(sum(CASE WHEN type IN (1,2) THEN base_micro ELSE 0 END), 0) AS net_micro,
  coalesce(sum(CASE WHEN type=3 THEN 1 ELSE 0 END), 0) AS transfer_rows
"""

DETAIL_CSV_HEADERS = [
    "交易ID", "日期", "统计月", "类型", "子类型", "父分类", "分类", "商家", "项目",
    "账户", "转出账户", "转入账户", "原币", "原币金额", "本位金额_CNY",
    "隐藏", "已记录", "不计预算",
]


def build(src, dst, metadata):
    require(not src.execute("""SELECT 1 FROM UserTransaction WHERE baseCurrencyCode IS NOT 'CNY'
                OR nMonth NOT BETWEEN 0 AND 11 OR nStatMonth NOT BETWEEN 0 AND 11
                OR nStatYear IS NULL OR nStatMonth IS NULL OR nYear IS NULL
                OR nMonth IS NULL OR nDay IS NULL LIMIT 1""").fetchone(), "发现异常币种或日期")
    dst.execute("PRAGMA foreign_keys=ON")
    dst.executescript(SCHEMA)
    with dst:
        dst.executemany("INSERT INTO metadata VALUES (?,?)", metadata.items())
        for table, query in QUERIES.items():
            rows = src.execute(query)
            marks = ",".join("?" for _ in rows.description)
            dst.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)
    require(dst.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "分析库完整性检查失败")
    for table, fields in [("account_check", ("count_diff", "balance_diff", "in_diff", "out_diff")),
                          ("category_check", ("count_diff", "amount_diff"))]:
        predicate = " OR ".join(f"{field} IS NOT 0" for field in fields)
        errors = dst.execute(f"SELECT count(*) FROM {table} WHERE {predicate}").fetchone()[0]
        require(not errors, f"{table} 有 {errors} 项与账本缓存不一致，请复核")
    stats = {}
    require(not dst.execute("SELECT 1 FROM unresolved_accounts WHERE delta_micro IS NOT 0 LIMIT 1").fetchone(),
            "无法匹配账户的交易含非零账户变动，请先复核")
    for table in ("transactions", "included", "monthly", "categories", "accounts", "active_accounts",
                  "account_flows", "unresolved_accounts", "links"):
        stats[table] = dst.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    require(stats["transactions"] == src.execute("SELECT count(*) FROM UserTransaction").fetchone()[0],
            "交易数不一致")
    stats["first_day"], stats["last_day"] = dst.execute("SELECT min(day),max(day) FROM transactions").fetchone()
    stats["date_mismatches_utc8"] = dst.execute(
        "SELECT count(*) FROM transactions WHERE day IS NOT date(posted_at,'unixepoch','+8 hours')").fetchone()[0]
    stats["types"] = dict(dst.execute("SELECT type,count(*) FROM transactions GROUP BY type"))
    return stats


def yuan_decimal(n):
    return (Decimal(n) / SCALE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def yuan(n):
    return str(yuan_decimal(n))


def csv_string(head, rows):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(head)
    for row in rows:
        # Escape untrusted text for spreadsheets. SQL retains the exact source strings.
        writer.writerow("'" + x if isinstance(x, str) and x.lstrip().startswith(("=", "+", "-", "@"))
                        else x for x in row)
    return output.getvalue()


def csv_text(head, rows):
    return csv_string(head, rows).encode("utf-8-sig")


def emit_csv(head, rows):
    sys.stdout.write(csv_string(head, rows))


def json_safe(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "base64:" + base64.b64encode(bytes(value)).decode("ascii")
    return value


def emit_json(data):
    print(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2))


def emit_jsonl(rows):
    for row in rows:
        print(json.dumps(row, ensure_ascii=False, allow_nan=False))


def monthly_csv(db):
    return csv_text(["统计月", "笔数", "收入_CNY", "支出原额_CNY", "支出冲减_CNY", "净支出_CNY", "收支结余_CNY", "转账类笔数"],
                    ([m, n, *map(yuan_decimal, amounts), count] for m, n, *amounts, count in
                     db.execute("SELECT * FROM monthly ORDER BY month")))


def detail_rows(db, where_sql="", params=(), order_sql="posted_at,id", limit_sql=""):
    rows = db.execute(f"""SELECT 'tx_'||id,day,stat_month,type,subtype,parent_category,category,
            merchant,project,account,out_account,in_account,currency,amount,base_micro,
            hidden,recorded,excluded_budget FROM transactions {where_sql}
            ORDER BY {order_sql} {limit_sql}""", params)
    return ([*row[:14], Decimal(row[14]) / SCALE, *row[15:]] for row in rows)


def detail_csv(db):
    return csv_text(DETAIL_CSV_HEADERS, detail_rows(db))


def replace(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(content)
            f.close()
            temp.replace(path)
        finally:
            f.close()
            temp.unlink(missing_ok=True)


def parse_exact_day(text):
    require(isinstance(text, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", text),
            f"无效日期: {text}（应为 YYYY-MM-DD）")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无效日期: {text}（{exc}）") from exc


def parse_bound(text, *, is_end):
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        return parse_exact_day(text), "day"
    if re.fullmatch(r"\d{4}-\d{2}", text):
        year, month = map(int, text.split("-"))
        require(1 <= month <= 12, f"无效月份: {text}")
        day = calendar.monthrange(year, month)[1] if is_end else 1
        return date(year, month, day), "month"
    if re.fullmatch(r"\d{4}", text):
        year = int(text)
        require(1 <= year <= 9999, f"无效年份: {text}")
        return (date(year, 12, 31) if is_end else date(year, 1, 1)), "year"
    raise ValueError(f"无效日期: {text}（支持 YYYY-MM-DD、YYYY-MM、YYYY）")


def shift_months(anchor, months):
    total = (anchor.year * 12 + (anchor.month - 1)) + months
    year, month_zero = divmod(total, 12)
    require(1 <= year <= 9999, "日期超出有效年份范围")
    month = month_zero + 1
    return date(year, month, min(anchor.day, calendar.monthrange(year, month)[1]))


def resolve_window(args, *, latest_day=None, today=None):
    day = getattr(args, "day", None)
    month = getattr(args, "month", None)
    year = getattr(args, "year", None)
    from_date = getattr(args, "from_date", None)
    to_date = getattr(args, "to_date", None)
    last = getattr(args, "last", None)
    period = getattr(args, "period", None)
    as_of = getattr(args, "as_of", None)
    date_field = getattr(args, "date_field", "day") or "day"

    active = sum(bool(x) for x in (day, month, year, last, period, from_date or to_date))
    if not active:
        require(not as_of, "--as-of 仅能与 --last 或 --period 配合使用")
        return None
    require(active == 1, "--day/--month/--year/--last/--period 与 --from/--to 不能同时使用")
    if as_of:
        require(bool(last or period), "--as-of 仅能与 --last 或 --period 配合使用")

    anchor = None
    if last or period:
        if as_of == "latest":
            require(latest_day, "账本中没有可用交易日期，无法使用 --as-of latest")
            anchor = parse_exact_day(latest_day)
        elif as_of:
            anchor = parse_exact_day(as_of)
        else:
            anchor = today or date.today()

    start = end = None
    is_day_granular = False
    if day:
        start = end = parse_exact_day(day)
        is_day_granular = True
    elif month:
        require(re.fullmatch(r"\d{4}-\d{2}", month), f"无效月份: {month}（应为 YYYY-MM）")
        start, _ = parse_bound(month, is_end=False)
        end, _ = parse_bound(month, is_end=True)
    elif year:
        require(re.fullmatch(r"\d{4}", year), f"无效年份: {year}（应为 YYYY）")
        start, _ = parse_bound(year, is_end=False)
        end, _ = parse_bound(year, is_end=True)
    elif from_date or to_date:
        sg = eg = None
        if from_date:
            start, sg = parse_bound(from_date, is_end=False)
        if to_date:
            end, eg = parse_bound(to_date, is_end=True)
        if start and end:
            require(start <= end, "开始日期不能晚于结束日期")
        is_day_granular = (sg == "day" or eg == "day")
    elif last:
        match = re.fullmatch(r"([1-9]\d*)([dwmy])", last, re.I)
        require(match, "无效的 --last 格式，示例: 7d、2w、3m、1y")
        n, unit = int(match[1]), match[2].lower()
        try:
            if unit == "d":
                start, end = anchor - timedelta(days=n - 1), anchor
            elif unit == "w":
                start, end = anchor - timedelta(days=7 * n - 1), anchor
            elif unit == "m":
                start, end = shift_months(anchor, -n) + timedelta(days=1), anchor
            else:
                start, end = shift_months(anchor, -12 * n) + timedelta(days=1), anchor
        except OverflowError as exc:
            raise ValueError("日期超出有效范围") from exc
        is_day_granular = True
    elif period:
        try:
            if period == "today":
                start = end = anchor
                is_day_granular = True
            elif period == "yesterday":
                start = end = anchor - timedelta(days=1)
                is_day_granular = True
            elif period == "this-week":
                start = anchor - timedelta(days=anchor.weekday())
                end = start + timedelta(days=6)
                is_day_granular = True
            elif period == "last-week":
                start = anchor - timedelta(days=anchor.weekday() + 7)
                end = start + timedelta(days=6)
                is_day_granular = True
            elif period == "this-month":
                start = anchor.replace(day=1)
                end = date(anchor.year, anchor.month, calendar.monthrange(anchor.year, anchor.month)[1])
            elif period == "last-month":
                start = shift_months(anchor.replace(day=1), -1)
                end = date(start.year, start.month, calendar.monthrange(start.year, start.month)[1])
            elif period == "this-quarter":
                q1 = ((anchor.month - 1) // 3) * 3 + 1
                q3 = q1 + 2
                start = date(anchor.year, q1, 1)
                end = date(anchor.year, q3, calendar.monthrange(anchor.year, q3)[1])
            elif period == "last-quarter":
                cur_q1 = date(anchor.year, ((anchor.month - 1) // 3) * 3 + 1, 1)
                start = shift_months(cur_q1, -3)
                pq3 = start.month + 2
                end = date(start.year, pq3, calendar.monthrange(start.year, pq3)[1])
            elif period == "this-year":
                start, end = date(anchor.year, 1, 1), date(anchor.year, 12, 31)
            elif period == "last-year":
                start, end = date(anchor.year - 1, 1, 1), date(anchor.year - 1, 12, 31)
        except OverflowError as exc:
            raise ValueError("日期超出有效范围") from exc

    if date_field == "stat-month":
        require(not is_day_granular, "--date-field stat-month 仅支持按月/季/年粒度筛选，按日筛选请使用 --date-field day")
        sql_from = start.strftime("%Y-%m") if start else None
        sql_to = end.strftime("%Y-%m") if end else None
        column = "stat_month"
    else:
        sql_from = start.isoformat() if start else None
        sql_to = end.isoformat() if end else None
        column = "day"

    result = {"field": date_field, "column": column, "from": sql_from, "to": sql_to}
    if anchor is not None:
        result["anchor"] = anchor.isoformat()
    return result


def window_clause(window, prefix=""):
    if not window:
        return [], []
    clauses, params = [], []
    col = f"{prefix}{window['column']}"
    if window["from"] is not None:
        clauses.append(f"{col} >= ?")
        params.append(window["from"])
    if window["to"] is not None:
        clauses.append(f"{col} <= ?")
        params.append(window["to"])
    return clauses, params


def public_window(window):
    if not window:
        return None
    return {k: v for k, v in window.items() if k != "column" and v is not None}


def stream_report(db, mode, window=None):
    db.row_factory = sqlite3.Row
    clauses, params = window_clause(window)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    if mode == "summary":
        if window:
            sql = f"""SELECT stat_month AS month, {SUMMARY_AGG_SQL}
                      FROM included {where_sql} GROUP BY stat_month ORDER BY stat_month"""
        else:
            sql = "SELECT * FROM monthly ORDER BY month"
        months = [dict(row) for row in db.execute(sql, params)]
        payload = {"currency": "CNY", "scale": SCALE}
        if window:
            payload["window"] = public_window(window)
        payload["months"] = months
        print(json.dumps(payload, ensure_ascii=False, allow_nan=False))
    else:
        for row in db.execute(f"SELECT * FROM transactions {where_sql} ORDER BY posted_at,id", params):
            print(json.dumps(dict(row), ensure_ascii=False, allow_nan=False))


def export_snapshot(path, meta, raw, digest, dst, stats, out_root, *, details=False, raw_flag=False, force=False):
    out = out_root / meta["id"][:10]
    db_path = out / "analysis.sqlite"
    target_paths = [db_path, out / "monthly.csv"]
    if details:
        target_paths.append(out / "transactions.csv")
    if raw_flag:
        target_paths.append(out / "account_book_work.db")
    require(all(target.resolve() != path.resolve() for target in target_paths), "输出路径与备份重合")
    if db_path.exists():
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as previous:
            old = dict(previous.execute("SELECT key,value FROM metadata"))
            require(old.get("book_id") == meta["id"], "输出位置已有另一账本")
        if not force and old.get("sha256") == digest and all(target.exists() for target in target_paths):
            stats["status"] = "unchanged"
            stats["files"] = [str(target) for target in target_paths]
            return
        if old.get("sha256") and old.get("sha256") != digest:
            stats["previous_sha256"] = old["sha256"]
    out.mkdir(parents=True, exist_ok=True)
    files = {db_path: dst.serialize(), out / "monthly.csv": monthly_csv(dst)}
    if details:
        files[out / "transactions.csv"] = detail_csv(dst)
    if raw_flag:
        files[out / "account_book_work.db"] = raw
    for target, payload in files.items():
        replace(target, payload)
    stats["status"] = "updated"
    stats["files"] = [str(target) for target in target_paths]


def build_analysis(source, book):
    path = choose(source, book)
    meta, config, raw, digest = unpack(path, book)
    require(meta.get("currencyCode") == "CNY", "当前报表只支持 CNY 本位币，可用 extract 导出原库或 info 查看摘要")
    info = {"book_id": meta["id"], "currency": meta["currencyCode"],
            "sha256": digest, "source": path.name, **VERSIONS}
    src = connect_snapshot(raw)
    dst = sqlite3.connect(":memory:")
    try:
        stats = build(src, dst, info)
        return path, meta, config, raw, digest, dst, stats
    except BaseException:
        dst.close()
        raise
    finally:
        src.close()


def run(args):
    path = choose(args.source, args.book)
    meta, config, raw, digest = unpack(path, args.book)
    info = {"book_id": meta["id"], "currency": meta["currencyCode"],
            "sha256": digest, "source": path.name, **VERSIONS}
    with closing(connect_snapshot(raw)) as src, closing(sqlite3.connect(":memory:")) as dst:
        if args.extract:
            with args.extract.open("xb") as output:
                output.write(raw)
            print(json.dumps({"database": str(args.extract), "sha256": digest}))
            return
        require(meta["currencyCode"] == "CNY", "当前报表只支持 CNY 本位币，可用 --extract 导出原库")
        stats = build(src, dst, info)
        window = resolve_window(args, latest_day=stats["last_day"])
        if args.stream:
            stream_report(dst, args.stream, window=window)
            return
        require(window is None, "日期筛选仅支持 --summary、--jsonl 或对应子命令")
        if not args.check:
            out_root = (getattr(args, "out", None) or default_out_dir()).resolve()
            export_snapshot(
                path, meta, raw, digest, dst, stats, out_root,
                details=getattr(args, "details", False),
                raw_flag=getattr(args, "raw", False),
                force=getattr(args, "force", False),
            )
    print(json.dumps({"source": path.name, "sha256": digest, "versions": VERSIONS,
                      "currency": meta["currencyCode"], **stats}, ensure_ascii=False, indent=2))


def cmd_info(args):
    path = choose(args.source, args.book)
    meta, config, raw, digest = unpack(path, args.book)
    with closing(connect_snapshot(raw)) as src:
        counts = {
            "transactions": src.execute("SELECT count(*) FROM UserTransaction").fetchone()[0],
            "accounts": src.execute("SELECT count(*) FROM Account").fetchone()[0],
            "categories": src.execute("SELECT count(*) FROM Category").fetchone()[0],
            "links": src.execute("SELECT count(*) FROM TransactionLink").fetchone()[0],
        }
        first_day, last_day = src.execute("""
            SELECT min(printf('%04d-%02d-%02d', nYear, nMonth+1, nDay)),
                   max(printf('%04d-%02d-%02d', nYear, nMonth+1, nDay))
            FROM UserTransaction
            WHERE nYear IS NOT NULL AND nMonth BETWEEN 0 AND 11 AND nDay IS NOT NULL
        """).fetchone()
    emit_json({
        "source": path.name,
        "path": str(path),
        "sha256": digest,
        "book_id": meta["id"],
        "currency": meta.get("currencyCode"),
        "versions": config,
        "counts": counts,
        "first_day": first_day,
        "last_day": last_day,
    })


def cmd_verify(args):
    path, meta, config, _, digest, dst, stats = build_analysis(args.source, args.book)
    with closing(dst):
        emit_json({
            "source": path.name,
            "sha256": digest,
            "versions": config,
            "currency": meta["currencyCode"],
            **stats,
        })


def cmd_extract(args):
    path = choose(args.source, args.book)
    _, _, raw, digest = unpack(path, args.book)
    with closing(connect_snapshot(raw)):
        with args.output.open("xb") as output:
            output.write(raw)
    emit_json({"database": str(args.output), "sha256": digest})


def cmd_latest(args):
    path = choose(args.source, args.book)
    meta, _, _, digest = unpack(path, args.book)
    match = re.fullmatch(r".+-(\d{12})-[0-9a-f]+\.ab", path.name, re.I)
    timestamp = match[1] if match else None
    if args.format == "text":
        print(str(path))
        return
    emit_json({
        "path": str(path),
        "name": path.name,
        "book_id": meta["id"],
        "timestamp": timestamp,
        "sha256": digest,
    })


def cmd_transactions(args):
    if args.limit is not None:
        require(args.limit >= 0, "--limit 不能为负数")
    _, _, _, _, _, dst, stats = build_analysis(args.source, args.book)
    with closing(dst):
        window = resolve_window(args, latest_day=stats["last_day"])
        clauses, params = window_clause(window)
        if args.included_only:
            clauses.append("recorded = 1 AND hidden = 0")
        if args.tx_type is not None:
            tx_type = TYPE_ALIASES.get(args.tx_type.lower())
            require(tx_type is not None, f"无效交易类型: {args.tx_type}（支持 expense/income/transfer 或 1/2/3）")
            clauses.append("type = ?")
            params.append(tx_type)
        if args.category is not None:
            require(bool(args.category), "--category 不能为空")
            clauses.append("(category = ? OR parent_category = ? OR category_id = ? OR parent_id = ?)")
            params.extend([args.category] * 4)
        if args.account is not None:
            require(bool(args.account), "--account 不能为空")
            clauses.append("(account = ? OR out_account = ? OR in_account = ? OR account_id = ? OR out_id = ? OR in_id = ?)")
            params.extend([args.account] * 6)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_sql = "day DESC, posted_at DESC, id DESC" if args.desc else "posted_at, id"
        limit_sql = f"LIMIT {int(args.limit)}" if args.limit is not None else ""

        if args.format == "csv":
            emit_csv(DETAIL_CSV_HEADERS, detail_rows(dst, where_sql, params, order_sql, limit_sql))
            return

        dst.row_factory = sqlite3.Row
        rows = [dict(row) for row in dst.execute(
            f"SELECT * FROM transactions {where_sql} ORDER BY {order_sql} {limit_sql}", params)]
        if args.format == "jsonl":
            emit_jsonl(rows)
            return
        payload = {"currency": "CNY", "scale": SCALE}
        if window:
            payload["window"] = public_window(window)
        payload["count"] = len(rows)
        payload["transactions"] = rows
        emit_json(payload)


def cmd_accounts(args):
    _, _, _, _, _, dst, _ = build_analysis(args.source, args.book)
    with closing(dst):
        if args.active_only:
            sql = "SELECT * FROM active_accounts ORDER BY kind, name, id"
        elif args.all:
            sql = "SELECT * FROM accounts ORDER BY coalesce(visibility, 0), hidden, kind, name, id"
        else:
            sql = "SELECT * FROM accounts WHERE coalesce(visibility, 0) = 0 ORDER BY hidden, kind, name, id"
        dst.row_factory = sqlite3.Row
        rows = [dict(row) for row in dst.execute(sql)]
        if args.format == "jsonl":
            emit_jsonl(rows)
            return
        if args.format == "csv":
            emit_csv(
                ["账户ID", "账户名", "币种", "隐藏", "类型", "期初余额", "当前余额", "本位余额_CNY", "交易笔数", "总流入", "总流出"],
                ([r["id"], r["name"], r["currency"], r["hidden"], r["kind"],
                  Decimal(r["opening_micro"]) / SCALE,
                  Decimal(r["balance_micro"]) / SCALE,
                  Decimal(r["base_balance_micro"]) / SCALE,
                  r["expected_count"],
                  Decimal(r["expected_in_micro"]) / SCALE,
                  Decimal(r["expected_out_micro"]) / SCALE] for r in rows),
            )
            return
        emit_json({"currency": "CNY", "scale": SCALE, "count": len(rows), "accounts": rows})


def cmd_categories(args):
    _, _, _, _, _, dst, _ = build_analysis(args.source, args.book)
    with closing(dst):
        clauses, params = [], []
        if args.tx_type is not None:
            tx_type = TYPE_ALIASES.get(args.tx_type.lower())
            require(tx_type is not None, f"无效分类类型: {args.tx_type}（支持 expense/income/transfer 或 1/2/3）")
            clauses.append("c.type = ?")
            params.append(tx_type)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        dst.row_factory = sqlite3.Row
        rows = [dict(row) for row in dst.execute(f"""
            SELECT c.id, c.parent_id, p.name AS parent_name, c.name, c.type,
                   c.expected_count, c.expected_micro
            FROM categories c LEFT JOIN categories p ON c.parent_id = p.id
            {where_sql}
            ORDER BY c.type, coalesce(p.name, c.name), c.parent_id IS NOT NULL, c.name, c.id
        """, params)]
        if args.format == "jsonl":
            emit_jsonl(rows)
            return
        if args.format == "csv":
            emit_csv(
                ["分类ID", "父分类ID", "父分类", "分类名", "类型", "交易笔数", "合计金额_CNY"],
                ([r["id"], r["parent_id"], r["parent_name"], r["name"], r["type"],
                  r["expected_count"], Decimal(r["expected_micro"]) / SCALE] for r in rows),
            )
            return
        emit_json({"currency": "CNY", "scale": SCALE, "count": len(rows), "categories": rows})


def cmd_summary(args):
    _, _, _, _, _, dst, stats = build_analysis(args.source, args.book)
    with closing(dst):
        window = resolve_window(args, latest_day=stats["last_day"])
        clauses, params = window_clause(window)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        dst.row_factory = sqlite3.Row
        totals = dict(dst.execute(f"SELECT {SUMMARY_AGG_SQL} FROM included {where_sql}", params).fetchone())

        group_by = args.group_by
        if group_by == "month":
            rows = [dict(r) for r in dst.execute(
                f"SELECT stat_month AS month, {SUMMARY_AGG_SQL} FROM included {where_sql} GROUP BY stat_month ORDER BY stat_month",
                params)]
        elif group_by == "day":
            rows = [dict(r) for r in dst.execute(
                f"SELECT day, {SUMMARY_AGG_SQL} FROM included {where_sql} GROUP BY day ORDER BY day",
                params)]
        elif group_by == "year":
            expr = "substr(stat_month, 1, 4)" if window and window["field"] == "stat-month" else "substr(day, 1, 4)"
            rows = [dict(r) for r in dst.execute(
                f"SELECT {expr} AS year, {SUMMARY_AGG_SQL} FROM included {where_sql} GROUP BY {expr} ORDER BY year",
                params)]
        elif group_by == "category":
            cat_clauses = [*clauses, "type IN (1, 2)"]
            cat_where = f"WHERE {' AND '.join(cat_clauses)}"
            rows = [dict(r) for r in dst.execute(f"""
                SELECT type, category_id, parent_category, category,
                       count(*) AS rows, sum(base_micro) AS signed_micro,
                       abs(sum(base_micro)) AS amount_micro
                FROM included {cat_where}
                GROUP BY type, category_id, parent_category, category
                ORDER BY type, abs(sum(base_micro)) DESC, category, category_id
            """, params)]
        elif group_by == "parent-category":
            cat_clauses = [*clauses, "type IN (1, 2)"]
            cat_where = f"WHERE {' AND '.join(cat_clauses)}"
            rows = [dict(r) for r in dst.execute(f"""
                SELECT type, coalesce(parent_id, category_id) AS category_id,
                       CASE WHEN parent_id IS NOT NULL THEN coalesce(nullif(parent_category, ''), category) ELSE category END AS category,
                       count(*) AS rows, sum(base_micro) AS signed_micro,
                       abs(sum(base_micro)) AS amount_micro
                FROM included {cat_where}
                GROUP BY type, coalesce(parent_id, category_id),
                         CASE WHEN parent_id IS NOT NULL THEN coalesce(nullif(parent_category, ''), category) ELSE category END
                ORDER BY type, abs(sum(base_micro)) DESC, category, coalesce(parent_id, category_id)
            """, params)]
        elif group_by == "account":
            if window:
                t_clauses, t_params = window_clause(window, prefix="t.")
                t_where = f"WHERE {' AND '.join(t_clauses)}"
                rows = [dict(r) for r in dst.execute(f"""
                    SELECT a.id AS account_id, a.name AS account, a.currency,
                           count(*) AS rows,
                           sum(max(f.delta_micro, 0)) AS in_micro,
                           sum(min(f.delta_micro, 0)) AS out_micro,
                           sum(f.delta_micro) AS net_micro
                    FROM account_flows f
                    JOIN accounts a ON a.id = f.account_id
                    JOIN transactions t ON t.id = f.transaction_id
                    {t_where}
                    GROUP BY a.id, a.name, a.currency
                    ORDER BY abs(sum(f.delta_micro)) DESC, a.name, a.id
                """, t_params)]
            else:
                rows = [dict(r) for r in dst.execute("""
                    SELECT a.id AS account_id, a.name AS account, a.currency,
                           count(*) AS rows,
                           sum(max(f.delta_micro, 0)) AS in_micro,
                           sum(min(f.delta_micro, 0)) AS out_micro,
                           sum(f.delta_micro) AS net_micro
                    FROM account_flows f
                    JOIN accounts a ON a.id = f.account_id
                    GROUP BY a.id, a.name, a.currency
                    ORDER BY abs(sum(f.delta_micro)) DESC, a.name, a.id
                """)]
        else:
            rows = [totals]

        if args.format == "jsonl":
            emit_jsonl(rows)
            return
        if args.format == "csv":
            if group_by in ("month", "day", "year", "total"):
                money_cols = ("income_micro", "gross_expense_micro", "offset_micro", "expense_micro", "net_micro")
                if group_by == "total":
                    emit_csv(
                        ["笔数", "收入_CNY", "支出原额_CNY", "支出冲减_CNY", "净支出_CNY", "收支结余_CNY", "转账类笔数"],
                        ([r["rows"], *(yuan_decimal(r[c]) for c in money_cols), r["transfer_rows"]] for r in rows),
                    )
                else:
                    label = {"month": "统计月", "day": "日期", "year": "年份"}[group_by]
                    emit_csv(
                        [label, "笔数", "收入_CNY", "支出原额_CNY", "支出冲减_CNY", "净支出_CNY", "收支结余_CNY", "转账类笔数"],
                        ([r[group_by], r["rows"], *(yuan_decimal(r[c]) for c in money_cols), r["transfer_rows"]] for r in rows),
                    )
            elif group_by == "category":
                emit_csv(
                    ["类型", "分类ID", "父分类", "分类", "笔数", "净额_CNY", "金额_CNY"],
                    ([r["type"], r["category_id"], r["parent_category"], r["category"], r["rows"],
                      Decimal(r["signed_micro"]) / SCALE, Decimal(r["amount_micro"]) / SCALE] for r in rows),
                )
            elif group_by == "parent-category":
                emit_csv(
                    ["类型", "分类ID", "父分类", "笔数", "净额_CNY", "金额_CNY"],
                    ([r["type"], r["category_id"], r["category"], r["rows"],
                      Decimal(r["signed_micro"]) / SCALE, Decimal(r["amount_micro"]) / SCALE] for r in rows),
                )
            else:
                emit_csv(
                    ["账户ID", "账户名", "币种", "流水笔数", "流入", "流出", "净变动"],
                    ([r["account_id"], r["account"], r["currency"], r["rows"],
                      Decimal(r["in_micro"]) / SCALE, Decimal(r["out_micro"]) / SCALE,
                      Decimal(r["net_micro"]) / SCALE] for r in rows),
                )
            return

        payload = {"currency": "CNY", "scale": SCALE, "group_by": group_by}
        if window:
            payload["window"] = public_window(window)
        if group_by == "month":
            payload["months"] = rows
            payload["totals"] = totals
        elif group_by == "total":
            payload["totals"] = totals
        else:
            payload["rows"] = rows
            if group_by != "account":
                payload["totals"] = totals
        emit_json(payload)


def readonly_authorizer(action, arg1, arg2, db_name, trigger_name):
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
    recursive = getattr(sqlite3, "SQLITE_RECURSIVE", None)
    if recursive is not None:
        allowed.add(recursive)
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY


def cmd_query(args):
    if args.limit is not None:
        require(args.limit >= 0, "--limit 不能为负数")
    path = choose(args.source, args.book)
    meta, _, raw, digest = unpack(path, args.book)
    with closing(connect_snapshot(raw)) as src:
        dst = None
        try:
            if args.db == "raw":
                target = src
            else:
                require(meta.get("currencyCode") == "CNY",
                        "分析库仅支持 CNY 本位币，查询原始表请使用 --db raw")
                dst = sqlite3.connect(":memory:")
                info = {"book_id": meta["id"], "currency": meta["currencyCode"],
                        "sha256": digest, "source": path.name, **VERSIONS}
                build(src, dst, info)
                dst.execute("PRAGMA trusted_schema=OFF")
                dst.execute("PRAGMA query_only=ON")
                target = dst

            target.set_authorizer(readonly_authorizer)
            try:
                cur = target.execute(args.sql)
            except sqlite3.OperationalError as exc:
                msg = str(exc)
                if args.db == "analysis" and "no such table" in msg and any(t in args.sql for t in RAW_TABLES):
                    raise ValueError(f"{msg}（原始备份表请加 --db raw）") from exc
                raise
            require(cur.description is not None, "query 仅支持返回结果集的只读 SELECT 查询")
            cols = [desc[0] for desc in cur.description]
            raw_rows = cur.fetchmany(args.limit) if args.limit is not None else cur.fetchall()
            safe_rows = [[json_safe(v) for v in row] for row in raw_rows]
        finally:
            if dst is not None:
                dst.close()

    if args.format == "csv":
        emit_csv(cols, safe_rows)
        return
    dict_rows = [dict(zip(cols, row)) for row in safe_rows]
    if args.format == "jsonl":
        emit_jsonl(dict_rows)
        return
    emit_json({"db": args.db, "columns": cols, "count": len(dict_rows), "rows": dict_rows})


def cmd_export(args):
    path, meta, _, raw, digest, dst, stats = build_analysis(args.source, args.book)
    out_root = (args.out or default_out_dir()).resolve()
    with closing(dst):
        export_snapshot(
            path, meta, raw, digest, dst, stats, out_root,
            details=args.details, raw_flag=args.raw, force=args.force,
        )
    emit_json({
        "source": path.name,
        "sha256": digest,
        "versions": VERSIONS,
        "currency": meta["currencyCode"],
        **stats,
    })


def parse_semver(text):
    clean = text[1:] if isinstance(text, str) and text.startswith("v") else text
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", clean or "")
    require(match, f"无效版本号: {text}")
    return tuple(int(part) for part in match.groups())


def parse_sha256sums(text):
    sums = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = re.fullmatch(r"([0-9a-fA-F]{64})\s+\*?(\S+)", line)
        require(match, f"SHA256SUMS 格式异常: {line}")
        sums[match[2]] = match[1].lower()
    return sums


def fetch_bytes(url, *, limit=10 * 1024 * 1024, timeout=20, accept=None):
    require(isinstance(url, str) and url.startswith("https://"), f"仅允许 HTTPS 下载地址: {url}")
    headers = {"User-Agent": f"bohe-ab/{__version__}"}
    if accept:
        headers["Accept"] = accept
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            data = response.read(limit + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"网络请求失败: {exc}") from exc
    require(len(data) <= limit, f"响应体超出大小限制 ({limit} bytes)")
    return data


def find_release_assets(release_data):
    require(isinstance(release_data, dict), "Release 元数据格式异常")
    tag = release_data.get("tag_name")
    require(isinstance(tag, str) and tag.startswith("v"), "Release 缺少有效 tag_name")
    version = tag[1:]
    parse_semver(version)
    wheel_name = f"bohe_ab-{version}-py3-none-any.whl"
    expected_prefix = f"https://github.com/{REPO_SLUG}/releases/download/{tag}/"
    assets = {a.get("name"): a.get("browser_download_url")
              for a in release_data.get("assets", []) if isinstance(a, dict)}
    wheel_url = assets.get(wheel_name)
    sums_url = assets.get("SHA256SUMS")
    require(isinstance(wheel_url, str) and wheel_url.startswith(expected_prefix),
            f"Release 缺少有效 wheel 资源: {wheel_name}")
    require(isinstance(sums_url, str) and sums_url.startswith(expected_prefix),
            "Release 缺少有效 SHA256SUMS")
    return {
        "tag": tag,
        "version": version,
        "html_url": release_data.get("html_url") or f"https://github.com/{REPO_SLUG}/releases/tag/{tag}",
        "wheel_name": wheel_name,
        "wheel_url": wheel_url,
        "sums_url": sums_url,
    }


def cmd_update(args):
    require(args.timeout > 0, "--timeout 必须为正整数")
    release = json.loads(fetch_bytes(
        GITHUB_LATEST_RELEASE_API, limit=1024**2, timeout=args.timeout, accept="application/vnd.github+json",
    ))
    asset = find_release_assets(release)
    update_available = parse_semver(asset["version"]) > parse_semver(__version__)
    if args.check:
        emit_json({
            "status": "update_available" if update_available else "up_to_date",
            "current": __version__,
            "latest": asset["version"],
            "update_available": update_available,
            "release_url": asset["html_url"],
            "wheel_url": asset["wheel_url"],
        })
        return
    if not update_available and not args.force:
        emit_json({
            "status": "up_to_date",
            "current": __version__,
            "latest": asset["version"],
            "release_url": asset["html_url"],
        })
        return

    sums = parse_sha256sums(fetch_bytes(asset["sums_url"], limit=64 * 1024, timeout=args.timeout).decode("utf-8"))
    expected_sha256 = sums.get(asset["wheel_name"])
    require(expected_sha256, f"SHA256SUMS 未包含 {asset['wheel_name']}")
    wheel_bytes = fetch_bytes(asset["wheel_url"], limit=10 * 1024 * 1024, timeout=args.timeout)
    actual_sha256 = hashlib.sha256(wheel_bytes).hexdigest()
    require(actual_sha256 == expected_sha256,
            f"wheel SHA-256 校验失败: 期望 {expected_sha256}，实际 {actual_sha256}")

    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError(f"未找到 uv，请手动运行安装或下载 wheel: {asset['wheel_url']}")

    with tempfile.TemporaryDirectory() as tmp:
        wheel_path = Path(tmp) / asset["wheel_name"]
        wheel_path.write_bytes(wheel_bytes)
        proc = subprocess.run(
            [uv_bin, "tool", "install", "--force", "--reinstall", str(wheel_path)],
            capture_output=True, text=True, check=False,
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"uv 更新失败: {detail}")

    emit_json({
        "status": "updated",
        "previous": __version__,
        "current": asset["version"],
        "wheel": asset["wheel_name"],
        "sha256": expected_sha256,
        "release_url": asset["html_url"],
    })


def add_date_args(parser):
    parser.add_argument("--day", "--date", dest="day", metavar="YYYY-MM-DD", help="按指定记账日筛选")
    parser.add_argument("--from", dest="from_date", metavar="DATE", help="起始日期（YYYY-MM-DD / YYYY-MM / YYYY）")
    parser.add_argument("--to", dest="to_date", metavar="DATE", help="结束日期（YYYY-MM-DD / YYYY-MM / YYYY）")
    parser.add_argument("--month", metavar="YYYY-MM", help="按指定月份筛选")
    parser.add_argument("--year", metavar="YYYY", help="按指定年份筛选")
    parser.add_argument("--last", metavar="DURATION", help="最近一段时间（如 7d、2w、3m、1y）")
    parser.add_argument("--period", choices=PERIODS, help="常用日历时段（如 last-week、this-month、last-year）")
    parser.add_argument("--as-of", dest="as_of", metavar="DATE|latest", help="配合 --last/--period 的基准日（默认今天，可填 latest）")
    parser.add_argument("--date-field", choices=("day", "stat-month"), default="day",
                        help="筛选字段：记账日 day（默认）或统计月 stat-month")


def default_out_dir():
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "BoheAB"


AGENT_GUIDE = {
    "commands_aliases": ["bohe", "bohe-ab"],
    "engineering": {
        "offline": "all backup reading/export commands run 100% offline; only explicit `bohe update` accesses GitHub Releases over HTTPS with SHA-256 verification",
        "read_only": True,
        "stdout": "machine-readable JSON/JSONL/CSV or help text",
        "stderr": "diagnostics on error (non-zero exit code)",
        "in_memory_decode": True,
        "snapshot_semantics": "each .ab file is a full snapshot; export is SHA-256 idempotent",
    },
    "conventions": {
        "amount_unit": "*_micro fields are integer millionths of currency unit (divide by scale=1_000_000 for yuan)",
        "transaction_types": {"1": "expense", "2": "income", "3": "transfer"},
        "expense_sign": "expenses are negative in base_micro; positive type=1 rows are expense offsets (refunds/reimbursements)",
        "included_filter": "summary reports count rows where recorded=1 AND hidden=0; transactions returns all rows unless --included-only is set",
        "account_visibility": "accounts.visibility=0 means normal and non-zero (e.g. 1) means deleted/archived; accounts.hidden=1 means hidden from asset totals. Analysis DB retains all accounts for historical reconciliation; active_accounts view and 'bohe accounts --active-only' require hidden=0 AND visibility=0, while default 'bohe accounts' filters visibility=0 (pass --all to include deleted/archived accounts)",
        "date_fields": {
            "day": "accounting date YYYY-MM-DD (nYear, nMonth+1, nDay)",
            "stat_month": "statistics month YYYY-MM (nStatYear, nStatMonth+1)",
        },
        "privacy": "transactions and --db analysis omit sensitive note/address/coordinates; use --db raw or extract only when explicitly needed",
    },
    "date_filters": {
        "mutually_exclusive_selectors": ["--day/--date", "--month", "--year", "--from/--to", "--last", "--period"],
        "last_units": ["Nd (days)", "Nw (weeks)", "Nm (months)", "Ny (years)"],
        "periods": list(PERIODS),
        "as_of": "anchor date YYYY-MM-DD or 'latest' (uses latest transaction day in backup) for --last/--period",
        "date_field": ["day (default)", "stat-month (only month/quarter/year selectors)"],
    },
    "databases": {
        "analysis": {
            "tables": ["metadata", "categories", "accounts", "transactions", "links"],
            "views": {
                "included": "transactions where recorded=1 AND hidden=0",
                "active_accounts": "accounts where hidden=0 AND visibility=0 (excludes hidden and deleted/archived accounts)",
                "monthly": "monthly income/gross_expense/offset/expense/net/transfer_rows",
                "category_monthly": "monthly category breakdown",
                "account_entries": "per-account cash flow entries (includes transfers)",
                "account_flows": "account_entries matched to accounts",
                "unresolved_accounts": "account_entries with unmatched account_id",
                "account_check": "reconciliation diff against Account cache",
                "category_check": "reconciliation diff against Category cache",
            },
        },
        "raw": {
            "note": "use --db raw in query to read original Bohe SQLite tables",
            "tables": list(RAW_TABLES),
        },
    },
    "examples": [
        {"goal": "Inspect backup metadata and date range", "command": "bohe info backup.ab"},
        {"goal": "Verify checksum, integrity, and ledger reconciliation", "command": "bohe verify backup.ab"},
        {"goal": "Read transactions for one day", "command": "bohe transactions backup.ab --day 2026-03-15 --format json"},
        {"goal": "Analyze last 3 months by parent category", "command": "bohe summary backup.ab --last 3m --as-of latest --group-by parent-category"},
        {"goal": "Summarize last week by day", "command": "bohe summary backup.ab --period last-week --as-of latest --group-by day"},
        {"goal": "Query monthly view with SQL", "command": "bohe query backup.ab \"SELECT month, net_micro/1e6 AS net FROM monthly ORDER BY month DESC LIMIT 6\""},
        {"goal": "Check or install latest GitHub release", "command": "bohe update --check"},
        {"goal": "Fetch this guide as JSON for AI agents", "command": "bohe help --json"},
    ],
}


def introspect_parser(subparser, summary):
    positionals = []
    options = []
    for action in subparser._actions:
        if isinstance(action, argparse._HelpAction):
            continue
        default = None if action.default is argparse.SUPPRESS else (
            str(action.default) if isinstance(action.default, Path) else action.default
        )
        choices = list(action.choices) if action.choices is not None else None
        entry = {
            "dest": action.dest,
            "required": bool(action.required),
            "default": default,
            "choices": choices,
            "metavar": action.metavar,
            "help": action.help,
        }
        if action.option_strings:
            entry["flags"] = list(action.option_strings)
            options.append(entry)
        else:
            entry["name"] = action.dest
            entry["nargs"] = action.nargs
            positionals.append(entry)
    return {
        "summary": summary,
        "usage": subparser.format_usage().strip(),
        "positionals": positionals,
        "options": options,
    }


def build_help_payload(subparsers_map, help_summaries, command=None):
    if command is not None:
        return {
            "program": "bohe-ab",
            "version": __version__,
            "command": command,
            "spec": introspect_parser(subparsers_map[command], help_summaries[command]),
        }
    return {
        "program": "bohe-ab",
        "version": __version__,
        **AGENT_GUIDE,
        "commands": {
            name: introspect_parser(subparser, help_summaries[name])
            for name, subparser in subparsers_map.items()
        },
        "legacy_usage": "bohe-ab <backup.ab> [--check | --summary | --jsonl | --extract FILE | --out DIR] [date filters]",
    }


def format_all_help(parser, subparsers_map):
    lines = [
        f"bohe-ab {__version__} (aliases: bohe, bohe-ab)",
        "",
        parser.format_help().rstrip(),
        "",
        "=== 口径说明 (Conventions) ===",
        f"- 金额单位：{AGENT_GUIDE['conventions']['amount_unit']}",
        f"- 交易类型：1=支出(expense)，2=收入(income)，3=转账(transfer)；{AGENT_GUIDE['conventions']['expense_sign']}",
        f"- 统计口径：{AGENT_GUIDE['conventions']['included_filter']}",
        f"- 账户状态：accounts.visibility=0 为正常、非零（如 1）为已删除/归档，hidden=1 为隐藏账户；bohe accounts 默认排除已删除/归档账户（--active-only 仅保留活跃账户，--all 返回全量），SQL 可直接查 active_accounts 视图",
        f"- 日期字段：day=记账日(YYYY-MM-DD)，stat_month=统计月(YYYY-MM)；--date-field 默认 day",
        f"- 隐私保护：{AGENT_GUIDE['conventions']['privacy']}",
        "",
        "=== 分析库表与视图 (bohe query 默认 --db analysis) ===",
        f"- 分析表：{', '.join(AGENT_GUIDE['databases']['analysis']['tables'])}",
        f"- 分析视图：{', '.join(AGENT_GUIDE['databases']['analysis']['views'].keys())}",
        f"- 原始表 (--db raw)：{', '.join(AGENT_GUIDE['databases']['raw']['tables'])}",
        "",
        "=== 常用示例 ===",
        *(f"  {item['command']}  # {item['goal']}" for item in AGENT_GUIDE["examples"]),
    ]
    for name, subparser in subparsers_map.items():
        lines.extend(["", f"=== 子命令: {name} ===", subparser.format_help().rstrip()])
    return "\n".join(lines) + "\n"


def cmd_help(args, parser, subparsers_map, help_summaries):
    if args.command and args.all:
        raise ValueError("指定子命令时不需要 --all")
    if args.command is not None:
        require(args.command in subparsers_map,
                f"未知子命令: {args.command}（可用: {', '.join(sorted(subparsers_map))}）")
    if args.json:
        emit_json(build_help_payload(subparsers_map, help_summaries, args.command))
        return
    if args.all:
        sys.stdout.write(format_all_help(parser, subparsers_map))
        return
    if args.command:
        sys.stdout.write(subparsers_map[args.command].format_help())
        return
    sys.stdout.write(parser.format_help())
    sys.stdout.write("\n提示：运行 `bohe help <子命令>` 查看参数，`bohe help --all` 查看完整手册，`bohe help --json` 获取 Agent 机器可读规范。\n")


def build_subcommand_parser():
    parser = argparse.ArgumentParser(
        prog="bohe-ab",
        description="只读解析薄荷记账 .ab，支持按日期/时段筛选与 SQLite/JSON/CSV 导出",
        epilog="更多帮助：bohe help --all 或 bohe help --json；兼容旧版用法：bohe-ab <backup.ab> [--check | --summary | --jsonl | --extract FILE | --out DIR]",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="subcommand", required=True)
    subparsers_map = {}
    help_summaries = {}

    def add_sub(name, summary):
        p = sub.add_parser(name, help=summary)
        subparsers_map[name] = p
        help_summaries[name] = summary
        return p

    p_info = add_sub("info", "查看备份元数据、版本与日期范围（任意本位币）")
    p_info.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_info.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    p_info.set_defaults(handler=cmd_info)

    p_verify = add_sub("verify", "内存中完整解码、校验与对账")
    p_verify.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_verify.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    p_verify.set_defaults(handler=cmd_verify)

    p_extract = add_sub("extract", "校验后单独导出完整原始 SQLite（拒绝覆盖）")
    p_extract.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_extract.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    p_extract.add_argument("-o", "--output", type=Path, required=True, metavar="FILE", help="输出 SQLite 文件路径")
    p_extract.set_defaults(handler=cmd_extract)

    p_latest = add_sub("latest", "定位并校验目录中指定账本的最新备份")
    p_latest.add_argument("source", type=Path, help="备份目录（或单个 .ab 文件）")
    p_latest.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    p_latest.add_argument("--format", choices=("json", "text"), default="json", help="输出格式（默认 json）")
    p_latest.set_defaults(handler=cmd_latest)

    p_tx = add_sub("transactions", "读取交易明细，支持按日期、时段、分类和账户筛选")
    p_tx.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_tx.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    add_date_args(p_tx)
    p_tx.add_argument("--type", dest="tx_type", help="交易类型：expense/income/transfer 或 1/2/3")
    p_tx.add_argument("--category", help="按分类名、父分类名或分类 ID 筛选")
    p_tx.add_argument("--account", help="按账户名或账户 ID 筛选（含转出/转入账户）")
    p_tx.add_argument("--included-only", action="store_true", help="仅包含 recorded=1 且 hidden=0 的记录")
    p_tx.add_argument("--limit", type=int, help="最多返回条数")
    p_tx.add_argument("--desc", action="store_true", help="按日期倒序排列")
    p_tx.add_argument("--format", choices=("jsonl", "json", "csv"), default="jsonl", help="输出格式（默认 jsonl）")
    p_tx.set_defaults(handler=cmd_transactions)

    p_acc = add_sub("accounts", "读取账户列表与余额（默认排除已删除/归档账户）")
    p_acc.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_acc.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    acc_scope = p_acc.add_mutually_exclusive_group()
    acc_scope.add_argument("--active-only", action="store_true", help="仅显示活跃账户（hidden=0 且 visibility=0）")
    acc_scope.add_argument("--all", action="store_true", help="包含已删除/归档账户（visibility!=0，与分析库 accounts 全表一致）")
    p_acc.add_argument("--format", choices=("json", "jsonl", "csv"), default="json", help="输出格式（默认 json）")
    p_acc.set_defaults(handler=cmd_accounts)

    p_cat = add_sub("categories", "读取分类树与统计")
    p_cat.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_cat.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    p_cat.add_argument("--type", dest="tx_type", help="分类类型：expense/income/transfer 或 1/2/3")
    p_cat.add_argument("--format", choices=("json", "jsonl", "csv"), default="json", help="输出格式（默认 json）")
    p_cat.set_defaults(handler=cmd_categories)

    p_sum = add_sub("summary", "按月/日/年/分类/账户汇总收支，支持日期与时段筛选")
    p_sum.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_sum.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    add_date_args(p_sum)
    p_sum.add_argument("--group-by", choices=("month", "day", "year", "category", "parent-category", "account", "total"),
                       default="month", help="汇总维度（默认 month）")
    p_sum.add_argument("--format", choices=("json", "jsonl", "csv"), default="json", help="输出格式（默认 json）")
    p_sum.set_defaults(handler=cmd_summary)

    p_query = add_sub("query", "在内存中执行只读 SQL 查询")
    p_query.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_query.add_argument("sql", help="只读 SELECT SQL 语句")
    p_query.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    p_query.add_argument("--db", choices=("analysis", "raw"), default="analysis",
                         help="查询目标：analysis（默认，不含备注等敏感字段）或 raw（原库）")
    p_query.add_argument("--limit", type=int, help="最多返回行数")
    p_query.add_argument("--format", choices=("json", "jsonl", "csv"), default="json", help="输出格式（默认 json）")
    p_query.set_defaults(handler=cmd_query)

    p_exp = add_sub("export", "幂等导出 SQLite 分析库与 CSV（按 SHA-256 跳过未变更快照）")
    p_exp.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    p_exp.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    p_exp.add_argument("--out", type=Path, default=None, help="输出根目录，下设账本 ID 子目录（默认 ~/.local/share/BoheAB）")
    p_exp.add_argument("--details", action="store_true", help="额外写出交易明细 CSV")
    p_exp.add_argument("--raw", action="store_true", help="额外保存含敏感字段的完整原始 SQLite")
    p_exp.add_argument("--force", action="store_true", help="忽略 SHA-256 一致性检查，强制重写输出文件")
    p_exp.set_defaults(handler=cmd_export)

    p_upd = add_sub("update", "检查或拉取 GitHub Latest Release 并通过 uv 更新（校验 SHA256SUMS）")
    p_upd.add_argument("--check", action="store_true", help="仅检查是否有新版本，不执行安装")
    p_upd.add_argument("--force", action="store_true", help="即使当前已是最新版本也强制重新下载并重装")
    p_upd.add_argument("--timeout", type=int, default=20, help="网络请求超时秒数（默认 20）")
    p_upd.set_defaults(handler=cmd_update)

    p_help = add_sub("help", "显示命令帮助，支持 --all 完整手册与 --json 机器可读规范（适合 Agent）")
    p_help.add_argument("command", nargs="?", help="要查看的子命令名（可选）")
    help_mode = p_help.add_mutually_exclusive_group()
    help_mode.add_argument("--all", action="store_true", help="输出完整文本帮助、口径说明与 SQLite 表结构")
    help_mode.add_argument("--json", action="store_true", help="输出 JSON 格式的完整规范（适合 Agent 一次性读取）")
    p_help.set_defaults(handler=lambda a: cmd_help(a, parser, subparsers_map, help_summaries))

    return parser


def build_legacy_parser():
    parser = argparse.ArgumentParser(prog="bohe-ab", description="只读解析薄荷记账 .ab，生成已核对的 SQLite 分析库与月报")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    parser.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    parser.add_argument("--out", type=Path, default=None, help="输出根目录，下设账本 ID 子目录（默认 ~/.local/share/BoheAB）")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="仅在内存中解析和核对")
    mode.add_argument("--summary", dest="stream", action="store_const", const="summary", help="输出月报 JSON")
    mode.add_argument("--jsonl", dest="stream", action="store_const", const="jsonl", help="逐行输出全部交易 JSON")
    mode.add_argument("--extract", type=Path, metavar="FILE", help="仅导出完整原库，拒绝覆盖已有文件")
    parser.add_argument("--details", action="store_true", help="额外写出交易明细 CSV")
    parser.add_argument("--raw", action="store_true", help="额外保存含敏感字段的完整原始 SQLite")
    parser.add_argument("--force", action="store_true", help="忽略 SHA-256 一致性检查，强制重写输出文件")
    add_date_args(parser)
    return parser


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    args_list = list(sys.argv[1:] if argv is None else argv)
    if not all(hasattr(sqlite3.Connection, name) for name in ("deserialize", "serialize")):
        sys.stderr.write("需要支持 SQLite serialize/deserialize 的 Python 3.11+\n")
        raise SystemExit(2)

    if not args_list or args_list[0] in SUBCOMMANDS or args_list[0] in ("-h", "--help", "--version"):
        parser = build_subcommand_parser()
        args = parser.parse_args(args_list)
        try:
            args.handler(args)
        except (OSError, ValueError, KeyError, sqlite3.Error, zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
            parser.exit(1, f"解析或写入失败，{exc}\n")
        return

    parser = build_legacy_parser()
    args = parser.parse_args(args_list)
    args.out = (args.out or default_out_dir()).resolve()
    if (args.check or args.stream or args.extract) and (args.details or args.raw):
        parser.error("--raw 和 --details 仅适用于默认报表导出模式")
    try:
        run(args)
    except (OSError, ValueError, KeyError, sqlite3.Error, zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        parser.exit(1, f"解析或写入失败，{exc}\n")


if __name__ == "__main__":
    main()
