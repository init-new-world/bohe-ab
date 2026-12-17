"""End-to-end tests with a tiny fictional ledger generated entirely in memory."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing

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
            nBaseRealBalance,nNumTransactions,nFlowin,nFlowout);
          INSERT INTO Account VALUES (10,'A','CNY',0,0,0,14,14,4,27,-13),(11,'B','CNY',0,0,0,3,3,1,3,0);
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
