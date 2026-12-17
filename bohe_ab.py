"""Local reader for Bohe .ab snapshots. Python 3.11+, standard library only."""
import argparse
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import zipfile
import zlib
from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP

DB_PATH = "data/work/account_book_work.db"
VERSIONS = {"dataDirVersion": 2, "accountBookVersion": 3, "workDatabaseVersion": 52}
SCALE = 1_000_000
__version__ = "0.1.2"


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
    pattern = re.compile(r".+-(\d{12})-" + re.escape(book) + r"\.ab$", re.I)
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
            return decode(archive.read(info))

        for info in archive.infolist():
            if info.filename.startswith(root + DB_PATH) and info.filename != root + DB_PATH:
                require(not info.file_size, "数据库存在非空附属文件，无法确认快照一致性")
        config = json.loads(read("config.json"))
        meta = json.loads(read("account_book.json"))
        require(isinstance(meta, dict) and isinstance(config, dict), "元数据格式异常")
        require(all(config.get(k) == v for k, v in VERSIONS.items()), "备份版本变化，请先核查格式")
        require(isinstance(meta["id"], str) and re.fullmatch(r"[0-9a-f]{32}", meta["id"]), "账本 ID 格式异常")
        require(not book or meta["id"].startswith(book.lower()), "账本 ID 与所选前缀不符")
        raw = read(DB_PATH, 512 * 1024**2)
        require(raw.startswith(b"SQLite format 3\0"), "数据库文件头不匹配")
    return meta, config, raw, digest


def micro(value):
    """Use integer millionths, including for the fractional-cent adjustment."""
    scaled = Decimal(str(value)) * SCALE
    integer = scaled.to_integral_value(rounding=ROUND_HALF_UP)
    require(abs(scaled - integer) <= Decimal("0.01"), "出现金额精度超过六位小数的记录")
    return int(integer)


def connect_snapshot(raw):
    src = sqlite3.connect(":memory:")
    try:
        src.deserialize(raw)
        src.execute("PRAGMA trusted_schema=OFF")
        src.execute("PRAGMA query_only=ON")
        require(src.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "数据库完整性检查失败")
        require(src.execute("PRAGMA user_version").fetchone()[0] == 52, "数据库版本不匹配")
        src.create_function("micro", 1, micro)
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
  expected_count INTEGER, expected_in_micro INTEGER, expected_out_micro INTEGER);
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
  WITH f AS (SELECT account_id, count(*) AS n, sum(delta_micro) AS delta,
             sum(max(delta_micro,0)) AS incoming, sum(min(delta_micro,0)) AS outgoing
             FROM account_flows GROUP BY account_id)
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
                 micro(nBaseRealBalance),nNumTransactions,micro(nFlowin),micro(nFlowout) FROM Account""",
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
    for table in ("transactions", "included", "monthly", "categories", "accounts", "account_flows",
                  "unresolved_accounts", "links"):
        stats[table] = dst.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    require(stats["transactions"] == src.execute("SELECT count(*) FROM UserTransaction").fetchone()[0],
            "交易数不一致")
    stats["first_day"], stats["last_day"] = dst.execute("SELECT min(day),max(day) FROM transactions").fetchone()
    stats["date_mismatches_utc8"] = dst.execute(
        "SELECT count(*) FROM transactions WHERE day IS NOT date(posted_at,'unixepoch','+8 hours')").fetchone()[0]
    stats["types"] = dict(dst.execute("SELECT type,count(*) FROM transactions GROUP BY type"))
    return stats


def yuan(n):
    return str((Decimal(n) / SCALE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def csv_text(head, rows):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(head)
    for row in rows:
        # Escape untrusted text for spreadsheets. SQL retains the exact source strings.
        writer.writerow("'" + x if isinstance(x, str) and x.lstrip().startswith(("=", "+", "-", "@"))
                        else x for x in row)
    return output.getvalue().encode("utf-8-sig")


def monthly_csv(db):
    return csv_text(["统计月", "笔数", "收入_CNY", "支出原额_CNY", "支出冲减_CNY", "净支出_CNY", "收支结余_CNY", "转账类笔数"],
                    ([m, n, *map(yuan, amounts), count] for m, n, *amounts, count in
                     db.execute("SELECT * FROM monthly ORDER BY month")))


def detail_csv(db):
    rows = db.execute("""SELECT 'tx_'||id,day,stat_month,type,subtype,parent_category,category,
            merchant,project,account,out_account,in_account,currency,amount,base_micro,
            hidden,recorded,excluded_budget FROM transactions ORDER BY posted_at,id""")
    return csv_text(["交易ID", "日期", "统计月", "类型", "子类型", "父分类", "分类", "商家", "项目",
                     "账户", "转出账户", "转入账户", "原币", "原币金额", "本位金额_CNY",
                     "隐藏", "已记录", "不计预算"],
                    ([*row[:14], Decimal(row[14]) / SCALE, *row[15:]] for row in rows))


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


def stream_report(db, mode):
    db.row_factory = sqlite3.Row
    if mode == "summary":
        months = [dict(row) for row in db.execute("SELECT * FROM monthly ORDER BY month")]
        print(json.dumps({"currency": "CNY", "scale": SCALE, "months": months}))
    else:
        for row in db.execute("SELECT * FROM transactions ORDER BY posted_at,id"):
            print(json.dumps(dict(row), ensure_ascii=False, allow_nan=False))


def run(args):
    path = choose(args.source, args.book)
    meta, config, raw, digest = unpack(path, args.book)
    out = args.out / meta["id"][:10]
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
        if args.stream:
            stream_report(dst, args.stream)
            return
        if not args.check:
            out.mkdir(parents=True, exist_ok=True)
            db_path = out / "analysis.sqlite"
            if db_path.exists():
                with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as previous:
                    old = dict(previous.execute("SELECT key,value FROM metadata"))
                    require(old.get("book_id") == meta["id"], "输出位置已有另一账本")
            files = {db_path: dst.serialize(), out / "monthly.csv": monthly_csv(dst)}
            if args.details:
                files[out / "transactions.csv"] = detail_csv(dst)
            if args.raw:
                files[out / "account_book_work.db"] = raw
            require(all(target.resolve() != path.resolve() for target in files), "输出路径与备份重合")
            for target, payload in files.items():
                replace(target, payload)
            stats["files"] = [str(p) for p in files]
    print(json.dumps({"source": path.name, "sha256": digest, "versions": VERSIONS,
                      "currency": meta["currencyCode"], **stats}, ensure_ascii=False, indent=2))


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="bohe-ab", description="只读解析薄荷记账 .ab，生成已核对的 SQLite 分析库与月报")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("source", type=Path, help=".ab 文件，或备份目录")
    parser.add_argument("--book", help="目录模式下指定文件名末尾的账本 ID 前缀")
    default = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local/share")) / "BoheAB"
    parser.add_argument("--out", type=Path, default=default, help="输出根目录，下设账本 ID 子目录")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="仅在内存中解析和核对")
    mode.add_argument("--summary", dest="stream", action="store_const", const="summary", help="输出月报 JSON")
    mode.add_argument("--jsonl", dest="stream", action="store_const", const="jsonl", help="逐行输出全部交易 JSON")
    mode.add_argument("--extract", type=Path, metavar="FILE", help="仅导出完整原库，拒绝覆盖已有文件")
    parser.add_argument("--details", action="store_true", help="额外写出交易明细 CSV")
    parser.add_argument("--raw", action="store_true", help="额外保存含敏感字段的完整原始 SQLite")
    args = parser.parse_args()
    args.out = args.out.resolve()
    if (args.check or args.stream or args.extract) and (args.details or args.raw):
        parser.error("--raw 和 --details 仅适用于默认报表导出模式")
    if not all(hasattr(sqlite3.Connection, name) for name in ("deserialize", "serialize")):
        parser.error("需要支持 SQLite serialize/deserialize 的 Python 3.11+")
    try:
        run(args)
    except (OSError, ValueError, KeyError, sqlite3.Error, zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
        parser.exit(1, f"解析或写入失败，{exc}\n")


if __name__ == "__main__":
    main()
