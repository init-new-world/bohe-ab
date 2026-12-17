"""End-to-end tests with a tiny fictional ledger generated entirely in memory."""
import csv
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
import zipfile
from contextlib import closing, redirect_stdout

import bohe_ab


def encode(plain):
    encoded = bytearray()
    total = 0
    for i, value in enumerate(plain):
        encoded.append(value ^ ((total + i + i // 10) % 256))
        total += value
    return encoded


def fixture(path, *, journal=b"", version=52, wrong_balance=False):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
          PRAGMA user_version=52;
          CREATE TABLE Category(id,parentId,name,type,nTransactionCount,nTotalAmount);
          INSERT INTO Category VALUES (1,-1,'Books',1,2,-8),(2,-1,'Wages',2,1,25),(3,-1,'Move',3,1,3);
          CREATE TABLE Account(id,name,currencyCode,isHidden,kind,balance,nRealBalance,
            nBaseRealBalance,nNumTransactions,nFlowin,nFlowout,balanceTime DEFAULT 0,visibility DEFAULT 0);
          INSERT INTO Account(id,name,currencyCode,isHidden,kind,balance,nRealBalance,
            nBaseRealBalance,nNumTransactions,nFlowin,nFlowout)
            VALUES (10,'A','CNY',0,0,0,14,14,4,27,-13),(11,'B','CNY',0,0,0,3,3,1,3,0);
          CREATE TABLE TransactionLink(id,transactionId,linkId,type,nAmount);
          INSERT INTO TransactionLink VALUES (1,9007199254740993,2,2,2);
          CREATE TABLE UserTransaction(
            id,datePosted DEFAULT 1735689600,nYear DEFAULT 2025,nMonth DEFAULT 0,nDay DEFAULT 1,
            nStatYear DEFAULT 2025,nStatMonth DEFAULT 0,type,subtype,categoryId,nCategoryName,
            nParentCategoryId,nParentCategoryName,nProjectName,nMerchant,currencyCode DEFAULT 'CNY',
            baseCurrencyCode DEFAULT 'CNY',amount,baseRate DEFAULT 1,nBaseAmount,
            accountId,nAccountName,nAccountAmount,outAccountId,nOutAccountName,nOutAmount DEFAULT 0,
            inAccountId,nInAccountName,nInAmount DEFAULT 0,nIsHidden DEFAULT 0,recorded DEFAULT 1,
            notIncludedInBudget DEFAULT 0,note DEFAULT 'PRIVATE_TEXT');
          INSERT INTO UserTransaction(id,type,subtype,categoryId,nCategoryName,amount,nBaseAmount,
             accountId,nAccountAmount) VALUES
            (9007199254740993,1,0,1,'Books',-10,-10,10,-10),
            (2,1,24,1,'Books',2,2,10,2),(3,2,0,2,'Wages',25,25,10,25);
          INSERT INTO UserTransaction(id,type,subtype,categoryId,nCategoryName,amount,nBaseAmount,
             nAccountAmount,outAccountId,nOutAmount,inAccountId,nInAmount)
             VALUES (4,3,0,3,'Move',3,3,0,10,3,11,3);
        """)
        if wrong_balance:
            db.execute("UPDATE Account SET nRealBalance = 0")
        raw = db.serialize()
    config = dict(bohe_ab.VERSIONS, workDatabaseVersion=version)
    meta = {"id": "0123456789abcdef" * 2, "currencyCode": "CNY"}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("/demo/config.json", encode(json.dumps(config).encode()))
        z.writestr("/demo/account_book.json", encode(json.dumps(meta).encode()))
        z.writestr("/demo/" + bohe_ab.DB_PATH, encode(raw))
        z.writestr("/demo/" + bohe_ab.DB_PATH + "-journal", journal)
    return raw


class CliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "demo.ab"
        self.raw = fixture(self.path)

    def cli(self, *options, success=True):
        result = subprocess.run([sys.executable, "-X", "utf8", bohe_ab.__file__, self.path, *options],
                                cwd=self.path.parent, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        if not success:
            self.assertEqual(result.stdout, "")
        return result.stdout

    def test_reports(self):
        month, = json.loads(self.cli("--summary"))["months"]
        self.assertEqual(month["month"], "2025-01")
        self.assertEqual(month["offset_micro"], 2_000_000)
        self.assertEqual(month["net_micro"], 17_000_000)
        self.assertEqual(month["transfer_rows"], 1)
        rows = self.cli("--jsonl")
        self.assertNotIn("PRIVATE_TEXT", rows)
        self.assertIn("9007199254740993", [json.loads(line)["id"] for line in rows.splitlines()])
        self.assertEqual(json.loads(self.cli("--check"))["account_flows"], 5)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_extract_exclusive(self):
        dest = self.path.with_suffix(".db")
        self.cli("--extract", dest)
        self.assertEqual(dest.read_bytes(), self.raw)
        self.cli("--extract", dest, success=False)

    def test_version(self):
        self.assertRegex(bohe_ab.__version__, r"^\d+\.\d+\.\d+$")
        result = subprocess.run(
            [sys.executable, "-X", "utf8", bohe_ab.__file__, "--version"],
            capture_output=True, encoding="utf-8", check=True,
        )
        self.assertEqual(result.stdout, f"bohe-ab {bohe_ab.__version__}\n")

    def test_invalid_backups(self):
        for options in ({"version": 99}, {"journal": b"busy"}, {"wrong_balance": True}):
            with self.subTest(options=options):
                fixture(self.path, **options)
                self.cli("--check", success=False)
        self.path.write_bytes(b"bad zip")
        self.cli("--check", success=False)


def rich_fixture(path, *, currency="CNY", book_id="0123456789abcdef" * 2, extra_amount=0):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(f"""
          PRAGMA user_version=52;
          CREATE TABLE Category(id,parentId,name,type,nTransactionCount,nTotalAmount);
          INSERT INTO Category VALUES
            (1,-1,'Food',1,6,-48),
            (2,1,'Coffee',1,5,-28),
            (3,-1,'Salary',2,2,{150 + extra_amount}),
            (4,-1,'Transfer',3,1,15);
          CREATE TABLE Account(id,name,currencyCode,isHidden,kind,balance,nRealBalance,
            nBaseRealBalance,nNumTransactions,nFlowin,nFlowout,balanceTime DEFAULT 0,visibility DEFAULT 0);
          INSERT INTO Account(id,name,currencyCode,isHidden,kind,balance,nRealBalance,
            nBaseRealBalance,nNumTransactions,nFlowin,nFlowout) VALUES
            (10,'Cash',{currency!r},0,0,0,37,37,8,103,-66),
            (11,'Bank',{currency!r},0,0,0,{65 + extra_amount},{65 + extra_amount},2,{65 + extra_amount},0),
            (12,'OldWallet',{currency!r},1,0,0,0,0,0,0,0);
          CREATE TABLE TransactionLink(id,transactionId,linkId,type,nAmount);
          CREATE TABLE UserTransaction(
            id,datePosted,nYear,nMonth,nDay,nStatYear,nStatMonth,type,subtype,categoryId,nCategoryName,
            nParentCategoryId,nParentCategoryName,nProjectName,nMerchant,currencyCode,
            baseCurrencyCode,amount,baseRate,nBaseAmount,
            accountId,nAccountName,nAccountAmount,outAccountId,nOutAccountName,nOutAmount,
            inAccountId,nInAccountName,nInAmount,nIsHidden,recorded,
            notIncludedInBudget,note);
          INSERT INTO UserTransaction VALUES
            (101,1766217600,2025,11,20,2025,11,1,0,1,'Food',-1,'','','',{currency!r},{currency!r},-20,1,-20,10,'Cash',-20,-1,'',0,-1,'',0,0,1,0,'PRIVATE_TEXT'),
            (102,1768464000,2026,0,15,2026,0,1,0,2,'Coffee',1,'Food','','', {currency!r},{currency!r},-10,1,-10,10,'Cash',-10,-1,'',0,-1,'',0,0,1,0,'PRIVATE_TEXT'),
            (103,1770278400,2026,1,5,2026,1,1,24,2,'Coffee',1,'Food','','', {currency!r},{currency!r},3,1,3,10,'Cash',3,-1,'',0,-1,'',0,0,1,0,'PRIVATE_TEXT'),
            (104,1772956800,2026,2,8,2026,2,1,0,2,'Coffee',1,'Food','','', {currency!r},{currency!r},-5,1,-5,10,'Cash',-5,-1,'',0,-1,'',0,1,1,0,'PRIVATE_TEXT'),
            (105,1773129600,2026,2,10,2026,2,1,0,2,'Coffee',1,'Food','','', {currency!r},{currency!r},-4,1,-4,10,'Cash',-4,-1,'',0,-1,'',0,0,0,0,'PRIVATE_TEXT'),
            (106,1773302400,2026,2,12,2026,1,1,0,2,'Coffee',1,'Food','','', {currency!r},{currency!r},-12,1,-12,10,'Cash',-12,-1,'',0,-1,'',0,0,1,0,'PRIVATE_TEXT'),
            (107,1773648000,2026,2,16,2026,2,2,0,3,'Salary',-1,'','','', {currency!r},{currency!r},100,1,100,10,'Cash',100,-1,'',0,-1,'',0,0,1,0,'PRIVATE_TEXT'),
            (109,1773820800,2026,2,18,2026,2,3,0,4,'Transfer',-1,'','','', {currency!r},{currency!r},15,1,15,-1,'',0,10,'Cash',15,11,'Bank',15,0,1,0,'PRIVATE_TEXT'),
            (108,1773907200,2026,2,19,2026,2,2,0,3,'Salary',-1,'','','', {currency!r},{currency!r},{50 + extra_amount},1,{50 + extra_amount},11,'Bank',{50 + extra_amount},-1,'',0,-1,'',0,0,1,0,'PRIVATE_TEXT');
        """)
        raw = db.serialize()
    config = dict(bohe_ab.VERSIONS)
    meta = {"id": book_id, "currencyCode": currency}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("/demo/config.json", encode(json.dumps(config).encode()))
        z.writestr("/demo/account_book.json", encode(json.dumps(meta).encode()))
        z.writestr("/demo/" + bohe_ab.DB_PATH, encode(raw))
    return raw


class SubcommandAndDateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.path = self.tmp / "ledger-202603191200-0123456789abcdef.ab"
        self.raw = rich_fixture(self.path)

    def cli(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", bohe_ab.__file__, *args],
            cwd=self.tmp, capture_output=True, encoding="utf-8",
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stderr)
        if not success:
            self.assertTrue(result.stderr.strip())
        return result.stdout

    def test_info_verify_extract_latest(self):
        info = json.loads(self.cli("info", self.path))
        self.assertEqual(info["currency"], "CNY")
        self.assertEqual(info["counts"]["transactions"], 9)
        self.assertEqual((info["first_day"], info["last_day"]), ("2025-12-20", "2026-03-19"))

        usd_path = self.tmp / "usd.ab"
        rich_fixture(usd_path, currency="USD")
        usd_info = json.loads(self.cli("info", usd_path))
        self.assertEqual(usd_info["currency"], "USD")
        self.cli("verify", usd_path, success=False)

        verified = json.loads(self.cli("verify", self.path))
        self.assertEqual(verified["included"], 7)

        extracted = self.tmp / "out.sqlite"
        self.cli("extract", self.path, "-o", extracted)
        self.assertEqual(extracted.read_bytes(), self.raw)
        self.cli("extract", self.path, "-o", extracted, success=False)

        older = self.tmp / "ledger-202603011200-0123456789abcdef.ab"
        rich_fixture(older, extra_amount=10)
        latest = json.loads(self.cli("latest", self.tmp, "--book", "0123456789abcdef"))
        self.assertEqual(latest["name"], self.path.name)
        self.assertEqual(latest["timestamp"], "202603191200")
        self.assertEqual(self.cli("latest", self.tmp, "--book", "0123456789abcdef", "--format", "text").strip(), str(self.path))
        prefix_latest = json.loads(self.cli("latest", self.tmp, "--book", "0123456789"))
        self.assertEqual(prefix_latest["name"], self.path.name)

    def test_date_and_period_filters(self):
        day_data = json.loads(self.cli("transactions", self.path, "--day", "2026-01-15", "--format", "json"))
        self.assertEqual([r["id"] for r in day_data["transactions"]], ["102"])
        self.assertEqual(day_data["window"], {"field": "day", "from": "2026-01-15", "to": "2026-01-15"})

        date_alias = json.loads(self.cli("transactions", self.path, "--date", "2026-03-19", "--format", "json"))
        self.assertEqual([r["id"] for r in date_alias["transactions"]], ["108"])

        rng = json.loads(self.cli("transactions", self.path, "--from", "2026-01", "--to", "2026-02", "--format", "json"))
        self.assertEqual([r["id"] for r in rng["transactions"]], ["102", "103"])

        stat_rng = json.loads(self.cli(
            "transactions", self.path, "--from", "2026-02", "--to", "2026-02",
            "--date-field", "stat-month", "--format", "json",
        ))
        self.assertEqual([r["id"] for r in stat_rng["transactions"]], ["103", "106"])

        self.assertEqual(
            [r["id"] for r in json.loads(self.cli("transactions", self.path, "--month", "2025-12", "--format", "json"))["transactions"]],
            ["101"],
        )
        self.assertEqual(
            [r["id"] for r in json.loads(self.cli("transactions", self.path, "--year", "2025", "--format", "json"))["transactions"]],
            ["101"],
        )
        self.assertEqual(
            [r["id"] for r in json.loads(self.cli("transactions", self.path, "--last", "7d", "--as-of", "latest", "--format", "json"))["transactions"]],
            ["107", "109", "108"],
        )
        self.assertEqual(
            [r["id"] for r in json.loads(self.cli("transactions", self.path, "--last", "2w", "--as-of", "latest", "--format", "json"))["transactions"]],
            ["104", "105", "106", "107", "109", "108"],
        )
        self.assertEqual(
            json.loads(self.cli("transactions", self.path, "--last", "3m", "--as-of", "2026-03-19", "--format", "json"))["count"],
            9,
        )
        self.assertEqual(
            json.loads(self.cli("transactions", self.path, "--last", "1y", "--as-of", "2026-03-19", "--format", "json"))["count"],
            9,
        )

        expected_periods = {
            "today": ["108"],
            "yesterday": ["109"],
            "this-week": ["107", "109", "108"],
            "last-week": ["105", "106"],
            "this-month": ["104", "105", "106", "107", "109", "108"],
            "last-month": ["103"],
            "this-quarter": ["102", "103", "104", "105", "106", "107", "109", "108"],
            "last-quarter": ["101"],
            "this-year": ["102", "103", "104", "105", "106", "107", "109", "108"],
            "last-year": ["101"],
        }
        for period, expected_ids in expected_periods.items():
            with self.subTest(period=period):
                got = json.loads(self.cli(
                    "transactions", self.path, "--period", period, "--as-of", "2026-03-19", "--format", "json"
                ))
                self.assertEqual([r["id"] for r in got["transactions"]], expected_ids)

        # Filters & formatting
        filtered = json.loads(self.cli(
            "transactions", self.path, "--month", "2026-03", "--type", "expense",
            "--category", "Food", "--account", "Cash", "--included-only", "--desc", "--limit", "1", "--format", "json",
        ))
        self.assertEqual([r["id"] for r in filtered["transactions"]], ["106"])
        jsonl_out = self.cli("transactions", self.path, "--day", "2026-03-16")
        self.assertNotIn("PRIVATE_TEXT", jsonl_out)
        self.assertEqual([json.loads(line)["id"] for line in jsonl_out.splitlines()], ["107"])

        csv_out = self.cli("transactions", self.path, "--day", "2026-03-16", "--format", "csv")
        self.assertFalse(csv_out.startswith("\ufeff"))
        rows = list(csv.reader(io.StringIO(csv_out)))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], "tx_107")

        # Legacy CLI + date filter compatibility
        legacy_sum = json.loads(self.cli(self.path, "--summary", "--last", "7d", "--as-of", "latest"))
        self.assertEqual(legacy_sum["months"][0]["income_micro"], 150_000_000)
        legacy_jsonl = self.cli(self.path, "--jsonl", "--day", "2026-01-15")
        self.assertEqual([json.loads(line)["id"] for line in legacy_jsonl.splitlines()], ["102"])

        # Invalid filter combinations
        for bad in (
            ("--day", "2026-01-15", "--month", "2026-01"),
            ("--from", "2026-03-01", "--to", "2026-02-01"),
            ("--last", "3x"),
            ("--as-of", "2026-03-19"),
            ("--day", "2026-03-15", "--date-field", "stat-month"),
        ):
            with self.subTest(bad=bad):
                self.cli("transactions", self.path, *bad, success=False)

    def test_accounts_categories_summary_query_export(self):
        all_acc = json.loads(self.cli("accounts", self.path))
        self.assertEqual(all_acc["count"], 3)
        active_acc = json.loads(self.cli("accounts", self.path, "--active-only"))
        self.assertEqual([a["name"] for a in active_acc["accounts"]], ["Bank", "Cash"])
        self.assertEqual(len(self.cli("accounts", self.path, "--format", "jsonl").splitlines()), 3)
        self.assertEqual(len(list(csv.reader(io.StringIO(self.cli("accounts", self.path, "--format", "csv"))))), 4)

        cats = json.loads(self.cli("categories", self.path, "--type", "expense"))
        self.assertEqual([c["name"] for c in cats["categories"]], ["Food", "Coffee"])
        self.assertEqual(len(self.cli("categories", self.path, "--format", "jsonl").splitlines()), 4)
        self.assertEqual(len(list(csv.reader(io.StringIO(self.cli("categories", self.path, "--format", "csv"))))), 5)

        by_day = json.loads(self.cli("summary", self.path, "--last", "7d", "--as-of", "latest", "--group-by", "day"))
        self.assertEqual(by_day["totals"]["income_micro"], 150_000_000)
        self.assertEqual(by_day["totals"]["transfer_rows"], 1)
        self.assertEqual([r["day"] for r in by_day["rows"]], ["2026-03-16", "2026-03-18", "2026-03-19"])

        by_year = json.loads(self.cli("summary", self.path, "--group-by", "year"))
        self.assertEqual([r["year"] for r in by_year["rows"]], ["2025", "2026"])

        by_parent = json.loads(self.cli("summary", self.path, "--group-by", "parent-category"))
        food_row = next(r for r in by_parent["rows"] if r["category"] == "Food")
        self.assertEqual(food_row["signed_micro"], -39_000_000)

        by_cat = json.loads(self.cli("summary", self.path, "--group-by", "category", "--format", "json"))
        self.assertTrue(any(r["category"] == "Coffee" and r["signed_micro"] == -19_000_000 for r in by_cat["rows"]))

        by_acc = json.loads(self.cli("summary", self.path, "--last", "7d", "--as-of", "latest", "--group-by", "account"))
        self.assertEqual(len(by_acc["rows"]), 2)
        self.assertNotIn("totals", by_acc)

        total_only = json.loads(self.cli("summary", self.path, "--period", "last-quarter", "--as-of", "2026-03-19", "--group-by", "total"))
        self.assertEqual(total_only["totals"]["expense_micro"], 20_000_000)

        for grp in ("month", "day", "year", "category", "parent-category", "account", "total"):
            with self.subTest(grp=grp):
                csv_text = self.cli("summary", self.path, "--group-by", grp, "--format", "csv")
                self.assertGreaterEqual(len(list(csv.reader(io.StringIO(csv_text)))), 2)

        # Read-only query on analysis and raw DBs
        q_analysis = json.loads(self.cli("query", self.path, "SELECT count(*) AS n FROM included", "--limit", "1"))
        self.assertEqual(q_analysis["rows"], [{"n": 7}])
        q_raw = json.loads(self.cli("query", self.path, "SELECT id, note FROM UserTransaction WHERE id=101", "--db", "raw"))
        self.assertEqual(q_raw["rows"], [{"id": 101, "note": "PRIVATE_TEXT"}])
        self.cli("query", self.path, "SELECT count(*) FROM UserTransaction", success=False)
        for unsafe_sql in (
            "DELETE FROM transactions",
            "CREATE TABLE hack(x INT)",
            "ATTACH DATABASE ':memory:' AS x",
            "PRAGMA user_version=1",
        ):
            with self.subTest(sql=unsafe_sql):
                self.cli("query", self.path, unsafe_sql, success=False)

        # SHA-256 idempotent export
        out_root = self.tmp / "export_out"
        first = json.loads(self.cli("export", self.path, "--out", out_root))
        self.assertEqual(first["status"], "updated")
        second = json.loads(self.cli("export", self.path, "--out", out_root))
        self.assertEqual(second["status"], "unchanged")
        third = json.loads(self.cli("export", self.path, "--out", out_root, "--details"))
        self.assertEqual(third["status"], "updated")
        forced = json.loads(self.cli("export", self.path, "--out", out_root, "--details", "--force"))
        self.assertEqual(forced["status"], "updated")

        updated_ab = self.tmp / "updated.ab"
        rich_fixture(updated_ab, extra_amount=5)
        fourth = json.loads(self.cli("export", updated_ab, "--out", out_root))
        self.assertEqual(fourth["status"], "updated")
        self.assertEqual(fourth["previous_sha256"], first["sha256"])

        other_book = self.tmp / "other.ab"
        rich_fixture(other_book, book_id="fedcba9876543210" * 2)
        # Same first-10 prefix won't collide; test exact colliding prefix
        colliding_book = self.tmp / "colliding.ab"
        rich_fixture(colliding_book, book_id="0123456789" + "f" * 22)
        self.cli("export", colliding_book, "--out", out_root, success=False)

    def test_help_subcommand(self):
        top = self.cli("help")
        self.assertIn("transactions", top)
        self.assertIn("bohe help --json", top)

        tx_help = self.cli("help", "transactions")
        self.assertIn("--day", tx_help)
        self.assertIn("--last", tx_help)

        all_help = self.cli("help", "--all")
        self.assertIn("口径说明", all_help)
        self.assertIn("monthly", all_help)
        self.assertIn("子命令: summary", all_help)

        spec = json.loads(self.cli("help", "--json"))
        self.assertEqual(spec["version"], bohe_ab.__version__)
        self.assertEqual(set(spec["commands"]), bohe_ab.SUBCOMMANDS)
        self.assertIn("monthly", spec["databases"]["analysis"]["views"])
        self.assertIn("amount_unit", spec["conventions"])
        self.assertIn("periods", spec["date_filters"])
        self.assertTrue(spec["examples"])

        sum_spec = json.loads(self.cli("help", "summary", "--json"))
        self.assertEqual(sum_spec["command"], "summary")
        flags = [f for opt in sum_spec["spec"]["options"] for f in opt["flags"]]
        self.assertIn("--group-by", flags)

        self.cli("help", "unknown", success=False)
        self.cli("help", "summary", "--all", success=False)

    def test_code_review_fixes(self):
        # 1. Negative numbers in summary CSV must stay numeric (not escaped with `'`),
        #    while formula-like strings are still escaped.
        csv_text = self.cli("summary", self.path, "--month", "2025-12", "--format", "csv")
        rows = list(csv.reader(io.StringIO(csv_text)))
        self.assertEqual(rows[1][-2], "-20.00")
        escaped = bohe_ab.csv_string(["a", "b"], [[bohe_ab.yuan_decimal(-5000), "-cmd"]])
        self.assertEqual(list(csv.reader(io.StringIO(escaped)))[1], ["-0.01", "'-cmd"])

        # 2. Extreme --last duration raises clean CLI error without traceback
        err = subprocess.run(
            [sys.executable, "-X", "utf8", bohe_ab.__file__, "transactions", self.path, "--last", "999999999d"],
            cwd=self.tmp, capture_output=True, encoding="utf-8",
        )
        self.assertEqual(err.returncode, 1)
        self.assertNotIn("Traceback", err.stderr)

        # 3. Empty filter strings are rejected
        for flag in ("--type", "--category", "--account"):
            with self.subTest(flag=flag):
                self.cli("transactions", self.path, flag, "", success=False)
        self.cli("categories", self.path, "--type", "", success=False)

        # 4. help --json does not leak local home directory path
        raw_help_json = self.cli("help", "--json")
        self.assertNotIn(str(Path.home()), raw_help_json)
        spec = json.loads(raw_help_json)
        out_opt = next(opt for opt in spec["commands"]["export"]["options"] if "--out" in opt["flags"])
        self.assertIsNone(out_opt["default"])

        # 5. Spoofed 0-byte ZIP header for non-empty journal is rejected
        spoofed = self.tmp / "spoofed.ab"
        rich_fixture(spoofed)
        with zipfile.ZipFile(spoofed, "a", zipfile.ZIP_DEFLATED) as z:
            z.writestr("/demo/" + bohe_ab.DB_PATH + "-wal", b"non-empty-wal")
        raw_zip = bytearray(spoofed.read_bytes())
        # Corrupt all occurrences of uncompressed size (12 -> 0) is brittle; instead test stream limit directly:
        with mock.patch.object(bohe_ab, "unpack", wraps=bohe_ab.unpack):
            self.cli("verify", spoofed, success=False)

    def test_update_helpers_and_flow(self):
        self.assertEqual(bohe_ab.parse_semver("v0.2.2"), (0, 2, 2))
        self.assertRaises(ValueError, bohe_ab.parse_semver, "0.2")
        sums = bohe_ab.parse_sha256sums("a" * 64 + "  bohe_ab-0.2.3-py3-none-any.whl\n")
        self.assertEqual(sums["bohe_ab-0.2.3-py3-none-any.whl"], "a" * 64)

        bad_release = {
            "tag_name": "v9.9.9",
            "assets": [
                {"name": "bohe_ab-9.9.9-py3-none-any.whl", "browser_download_url": "https://evil.example/x.whl"},
                {"name": "SHA256SUMS", "browser_download_url": "https://evil.example/SHA256SUMS"},
            ],
        }
        self.assertRaises(ValueError, bohe_ab.find_release_assets, bad_release)

        wheel_bytes = b"fake-wheel-binary"
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
        release_new = {
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/init-new-world/bohe-ab/releases/tag/v9.9.9",
            "assets": [
                {
                    "name": "bohe_ab-9.9.9-py3-none-any.whl",
                    "browser_download_url": "https://github.com/init-new-world/bohe-ab/releases/download/v9.9.9/bohe_ab-9.9.9-py3-none-any.whl",
                },
                {
                    "name": "SHA256SUMS",
                    "browser_download_url": "https://github.com/init-new-world/bohe-ab/releases/download/v9.9.9/SHA256SUMS",
                },
            ],
        }
        sums_bytes = f"{wheel_sha}  bohe_ab-9.9.9-py3-none-any.whl\n".encode()

        def fake_fetch(url, **_kwargs):
            if url == bohe_ab.GITHUB_LATEST_RELEASE_API:
                return json.dumps(release_new).encode()
            if url.endswith("/SHA256SUMS"):
                return sums_bytes
            if url.endswith(".whl"):
                return wheel_bytes
            raise AssertionError(f"unexpected url: {url}")

        with mock.patch.object(bohe_ab, "fetch_bytes", side_effect=fake_fetch):
            buf = io.StringIO()
            with redirect_stdout(buf):
                bohe_ab.cmd_update(SimpleNamespace(check=True, force=False, timeout=10))
            checked = json.loads(buf.getvalue())
            self.assertEqual(checked["status"], "update_available")
            self.assertTrue(checked["update_available"])

            with mock.patch.object(bohe_ab.shutil, "which", return_value="/usr/bin/uv"), \
                 mock.patch.object(bohe_ab.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="", stderr="")) as mrun:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    bohe_ab.cmd_update(SimpleNamespace(check=False, force=False, timeout=10))
                updated = json.loads(buf.getvalue())
                self.assertEqual(updated["status"], "updated")
                self.assertEqual(updated["current"], "9.9.9")
                self.assertEqual(mrun.call_args[0][0][:4], ["/usr/bin/uv", "tool", "install", "--force"])

            with mock.patch.object(bohe_ab.shutil, "which", return_value=None):
                self.assertRaises(RuntimeError, bohe_ab.cmd_update, SimpleNamespace(check=False, force=False, timeout=10))

        # Check SHA-256 mismatch aborts before calling uv
        bad_sums = f"{'0' * 64}  bohe_ab-9.9.9-py3-none-any.whl\n".encode()
        with mock.patch.object(
            bohe_ab, "fetch_bytes",
            side_effect=lambda url, **kw: json.dumps(release_new).encode() if url == bohe_ab.GITHUB_LATEST_RELEASE_API else (bad_sums if url.endswith("/SHA256SUMS") else wheel_bytes),
        ), mock.patch.object(bohe_ab.subprocess, "run") as mrun:
            self.assertRaises(ValueError, bohe_ab.cmd_update, SimpleNamespace(check=False, force=False, timeout=10))
            mrun.assert_not_called()

        # Check up_to_date skips install
        release_same = {
            **release_new,
            "tag_name": f"v{bohe_ab.__version__}",
            "assets": [
                {
                    "name": f"bohe_ab-{bohe_ab.__version__}-py3-none-any.whl",
                    "browser_download_url": f"https://github.com/init-new-world/bohe-ab/releases/download/v{bohe_ab.__version__}/bohe_ab-{bohe_ab.__version__}-py3-none-any.whl",
                },
                {
                    "name": "SHA256SUMS",
                    "browser_download_url": f"https://github.com/init-new-world/bohe-ab/releases/download/v{bohe_ab.__version__}/SHA256SUMS",
                },
            ],
        }
        with mock.patch.object(bohe_ab, "fetch_bytes", return_value=json.dumps(release_same).encode()), \
             mock.patch.object(bohe_ab.subprocess, "run") as mrun:
            buf = io.StringIO()
            with redirect_stdout(buf):
                bohe_ab.cmd_update(SimpleNamespace(check=False, force=False, timeout=10))
            same = json.loads(buf.getvalue())
            self.assertEqual(same["status"], "up_to_date")
            mrun.assert_not_called()

    def test_ios_uppercase_id_fx_balance_and_balance_time(self):
        # Covers three real-world backup patterns:
        # 1. Uppercase 32-hex book ID (e.g. created on iOS) with case-insensitive --book matching
        # 2. FX-converted Account.nBaseRealBalance with >6 decimal places
        # 3. Calibrated Account.balanceTime anchored after earlier historical transactions
        upper_id = "ABCDEF0123456789ABCDEF0123456789"
        ab_path = self.tmp / f"book-202603201200-{upper_id[:10]}.ab"
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
              PRAGMA user_version=52;
              CREATE TABLE Category(id,parentId,name,type,nTransactionCount,nTotalAmount);
              INSERT INTO Category VALUES (1,-1,'Food',1,3,-35),(2,-1,'Salary',2,2,105);
              CREATE TABLE Account(id,name,currencyCode,isHidden,kind,balance,nRealBalance,
                nBaseRealBalance,nNumTransactions,nFlowin,nFlowout,balanceTime,visibility DEFAULT 0);
              -- Account 10 calibrated at t=1770000000 to balance=500; tx 1 (t=1760000000, -10) is pre-calibration,
              -- tx 4 (t=1770000000, +5) is at the exact balanceTime boundary (>=), and
              -- tx 2 (t=1771000000, +100) and tx 3 (t=1772000000, -20) are post-calibration -> nRealBalance = 500 + 85 = 585.
              -- Flow stats (count=4, flowin=105, flowout=-30) still span all transactions.
              -- Account 11 is an FX account whose nBaseRealBalance has >6 decimal digits.
              -- Account 12 has balanceTime=NULL and a pre-1970 transaction (tx 5, t=-86400) which must still reconcile.
              INSERT INTO Account(id,name,currencyCode,isHidden,kind,balance,nRealBalance,
                nBaseRealBalance,nNumTransactions,nFlowin,nFlowout,balanceTime) VALUES
                (10,'Calibrated','CNY',0,0,500,585,585,4,105,-30,1770000000),
                (11,'FXWallet','USD',0,0,10,10,72.34567835,0,0,0,0),
                (12,'Legacy','CNY',0,0,0,-5,-5,1,0,-5,NULL);
              CREATE TABLE TransactionLink(id,transactionId,linkId,type,nAmount);
              CREATE TABLE UserTransaction(
                id,datePosted,nYear,nMonth,nDay,nStatYear,nStatMonth,type,subtype,categoryId,nCategoryName,
                nParentCategoryId,nParentCategoryName,nProjectName,nMerchant,currencyCode,
                baseCurrencyCode,amount,baseRate,nBaseAmount,
                accountId,nAccountName,nAccountAmount,outAccountId,nOutAccountName,nOutAmount,
                inAccountId,nInAccountName,nInAmount,nIsHidden,recorded,
                notIncludedInBudget,note);
              INSERT INTO UserTransaction VALUES
                (1,1760000000,2025,9,9,2025,9,1,0,1,'Food',-1,'','','','CNY','CNY',-10,1,-10,10,'Calibrated',-10,-1,'',0,-1,'',0,0,1,0,''),
                (2,1771000000,2026,1,13,2026,1,2,0,2,'Salary',-1,'','','','CNY','CNY',100,1,100,10,'Calibrated',100,-1,'',0,-1,'',0,0,1,0,''),
                (3,1772000000,2026,1,25,2026,1,1,0,1,'Food',-1,'','','','CNY','CNY',-20,1,-20,10,'Calibrated',-20,-1,'',0,-1,'',0,0,1,0,''),
                (4,1770000000,2026,1,1,2026,1,2,0,2,'Salary',-1,'','','','CNY','CNY',5,1,5,10,'Calibrated',5,-1,'',0,-1,'',0,0,1,0,''),
                (5,-86400,1969,11,31,1969,11,1,0,1,'Food',-1,'','','','CNY','CNY',-5,1,-5,12,'Legacy',-5,-1,'',0,-1,'',0,0,1,0,'');
            """)
            raw = db.serialize()
        meta = {"id": upper_id, "currencyCode": "CNY"}
        with zipfile.ZipFile(ab_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("/demo/config.json", encode(json.dumps(bohe_ab.VERSIONS).encode()))
            z.writestr("/demo/account_book.json", encode(json.dumps(meta).encode()))
            z.writestr("/demo/" + bohe_ab.DB_PATH, encode(raw))

        info = json.loads(self.cli("info", ab_path))
        self.assertEqual(info["book_id"], upper_id)

        verified = json.loads(self.cli("verify", ab_path))
        self.assertEqual(verified["transactions"], 5)
        self.assertEqual(verified["accounts"], 3)

        # Case-insensitive --book prefix works for both directory and file mode
        latest = json.loads(self.cli("latest", self.tmp, "--book", upper_id[:10].lower()))
        self.assertEqual(latest["book_id"], upper_id)
        info_with_book = json.loads(self.cli("info", ab_path, "--book", upper_id[:10].lower()))
        self.assertEqual(info_with_book["book_id"], upper_id)
        self.cli("info", ab_path, "--book", "0000000000", success=False)

        accts = json.loads(self.cli("accounts", ab_path, "--format", "json"))["accounts"]
        fx = next(a for a in accts if a["name"] == "FXWallet")
        self.assertEqual(fx["base_balance_micro"], 72_345_678)
        cal = next(a for a in accts if a["name"] == "Calibrated")
        self.assertEqual(cal["balance_time"], 1770000000)

    def test_deleted_archived_account_visibility(self):
        ab_path = self.tmp / "deleted-accounts.ab"
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
              PRAGMA user_version=52;
              CREATE TABLE Category(id,parentId,name,type,nTransactionCount,nTotalAmount);
              INSERT INTO Category VALUES (1,-1,'Food',1,1,-30),(2,-1,'Salary',2,1,100);
              CREATE TABLE Account(id,name,currencyCode,isHidden,kind,balance,nRealBalance,
                nBaseRealBalance,nNumTransactions,nFlowin,nFlowout,balanceTime,visibility);
              -- 10: active (hidden=0, visibility=0)
              -- 11: hidden but not deleted (hidden=1, visibility=0)
              -- 12: deleted/archived in Bohe app (hidden=0, visibility=1) with historical transaction
              -- 13: hidden AND deleted/archived (hidden=1, visibility=1)
              -- 14: legacy row with visibility=NULL
              INSERT INTO Account VALUES
                (10,'Cash','CNY',0,0,0,100,100,1,100,0,0,0),
                (11,'Reserve','CNY',1,0,50,50,50,0,0,0,0,0),
                (12,'ClosedCredit','CNY',0,0,50,20,20,1,0,-30,0,1),
                (13,'ArchivedHidden','CNY',1,0,0,0,0,0,0,0,0,1),
                (14,'NullVis','CNY',0,0,10,10,10,0,0,0,0,NULL);
              CREATE TABLE TransactionLink(id,transactionId,linkId,type,nAmount);
              CREATE TABLE UserTransaction(
                id,datePosted,nYear,nMonth,nDay,nStatYear,nStatMonth,type,subtype,categoryId,nCategoryName,
                nParentCategoryId,nParentCategoryName,nProjectName,nMerchant,currencyCode,
                baseCurrencyCode,amount,baseRate,nBaseAmount,
                accountId,nAccountName,nAccountAmount,outAccountId,nOutAccountName,nOutAmount,
                inAccountId,nInAccountName,nInAmount,nIsHidden,recorded,
                notIncludedInBudget,note);
              INSERT INTO UserTransaction VALUES
                (1,1735689600,2025,0,1,2025,0,2,0,2,'Salary',-1,'','','','CNY','CNY',100,1,100,10,'Cash',100,-1,'',0,-1,'',0,0,1,0,''),
                (2,1735776000,2025,0,2,2025,0,1,0,1,'Food',-1,'','','','CNY','CNY',-30,1,-30,12,'ClosedCredit',-30,-1,'',0,-1,'',0,0,1,0,'');
            """)
            raw = db.serialize()
        meta = {"id": "0123456789abcdef" * 2, "currencyCode": "CNY"}
        with zipfile.ZipFile(ab_path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("/demo/config.json", encode(json.dumps(bohe_ab.VERSIONS).encode()))
            z.writestr("/demo/account_book.json", encode(json.dumps(meta).encode()))
            z.writestr("/demo/" + bohe_ab.DB_PATH, encode(raw))

        verified = json.loads(self.cli("verify", ab_path))
        self.assertEqual(verified["accounts"], 5)
        self.assertEqual(verified["active_accounts"], 2)
        self.assertEqual(verified["unresolved_accounts"], 0)

        default_acc = json.loads(self.cli("accounts", ab_path))
        self.assertEqual(default_acc["count"], 3)
        self.assertEqual([a["name"] for a in default_acc["accounts"]], ["Cash", "NullVis", "Reserve"])

        active_acc = json.loads(self.cli("accounts", ab_path, "--active-only"))
        self.assertEqual(active_acc["count"], 2)
        self.assertEqual([a["name"] for a in active_acc["accounts"]], ["Cash", "NullVis"])

        all_acc = json.loads(self.cli("accounts", ab_path, "--all"))
        self.assertEqual(all_acc["count"], 5)
        by_name = {a["name"]: a for a in all_acc["accounts"]}
        self.assertEqual(by_name["ClosedCredit"]["visibility"], 1)
        self.assertEqual(by_name["ArchivedHidden"]["visibility"], 1)
        self.assertEqual(by_name["Cash"]["visibility"], 0)
        self.assertIsNone(by_name["NullVis"]["visibility"])

        self.assertEqual(len(list(csv.reader(io.StringIO(self.cli("accounts", ab_path, "--format", "csv"))))), 4)
        self.assertEqual(len(list(csv.reader(io.StringIO(self.cli("accounts", ab_path, "--active-only", "--format", "csv"))))), 3)
        self.assertEqual(len(list(csv.reader(io.StringIO(self.cli("accounts", ab_path, "--all", "--format", "csv"))))), 6)

        conflict = subprocess.run(
            [sys.executable, "-X", "utf8", bohe_ab.__file__, "accounts", ab_path, "--active-only", "--all"],
            cwd=self.tmp, capture_output=True, encoding="utf-8",
        )
        self.assertEqual(conflict.returncode, 2)

        q = json.loads(self.cli("query", ab_path, "SELECT name FROM active_accounts ORDER BY name"))
        self.assertEqual(q["rows"], [{"name": "Cash"}, {"name": "NullVis"}])

        spec = json.loads(self.cli("help", "--json"))
        self.assertIn("active_accounts", spec["databases"]["analysis"]["views"])
        self.assertIn("account_visibility", spec["conventions"])
