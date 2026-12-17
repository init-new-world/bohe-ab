"""Unit tests plus an optional integration check against a local snapshot."""
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from types import SimpleNamespace

import bohe_ab as bohe


class ReaderTests(unittest.TestCase):
    def test_header(self):
        encoded = bytes.fromhex("53 05 ea 9a 29 b7 18 3f af 42 c9 73 00 c9 39 3e")
        self.assertEqual(bohe.decode(encoded), b"SQLite format 3\0")

    def test_precision_and_csv(self):
        self.assertEqual(bohe.micro(-0.01234500000001), -12345)
        self.assertEqual(bohe.micro_round(12.3456786), 12345679)
        self.assertEqual(bohe.micro_round(-12.3456785), -12345679)
        self.assertEqual(bohe.yuan(-5000), "-0.01")
        self.assertRaises(ValueError, bohe.micro, 0.0000005)
        self.assertRaises(ValueError, bohe.micro_round, float("nan"))
        self.assertRaises(ValueError, bohe.micro_round, float("inf"))
        row = bohe.csv_text(["x","y"], [["=1+1",-2]]).decode("utf-8-sig")
        self.assertEqual(list(csv.reader(io.StringIO(row)))[1], ["'=1+1","-2"])

    def test_latest(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            for name in ("a-202501012300-abc", "a-202502010000-abc", "b-202503010000-def"):
                (d / (name + ".ab")).touch()
            self.assertEqual(bohe.choose(d, "abc").name, "a-202502010000-abc.ab")
            self.assertRaises(ValueError, bohe.choose, d, None)
            (d / "c-202502010000-abc.ab").touch()
            self.assertRaises(ValueError, bohe.choose, d, "abc")

    @unittest.skipUnless(os.getenv("BOHE_TEST_FILE"), "set BOHE_TEST_FILE for integration test")
    def test_backup(self):
        source = Path(os.environ["BOHE_TEST_FILE"])
        before = hashlib.sha256(source.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(source=source, out=Path(tmp), book=None, check=False, stream=None, extract=None, raw=True, details=True)
            for _ in range(2):
                with redirect_stdout(io.StringIO()) as report:
                    bohe.run(args)
                stats = json.loads(report.getvalue())
                self.assertEqual(stats["sha256"], before)
            folder = Path(stats["files"][0]).parent
            with closing(sqlite3.connect(folder / "analysis.sqlite")) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
                db.execute("ATTACH DATABASE ? AS src", (str(folder / "account_book_work.db"),))
                self.assertEqual(db.execute("PRAGMA src.integrity_check").fetchall(), [("ok",)])
                self.assertEqual(db.execute("SELECT count(*) FROM transactions").fetchone(),
                                 db.execute("SELECT count(*) FROM src.UserTransaction").fetchone())
                expected = db.execute("""
                    SELECT printf('%04d-%02d',nStatYear,nStatMonth+1),count(*),
                    sum(CASE WHEN type=2 THEN round(nBaseAmount*1e6) ELSE 0 END),
                    sum(CASE WHEN type=1 THEN -round(nBaseAmount*1e6) ELSE 0 END),
                    sum(CASE WHEN type!=3 THEN round(nBaseAmount*1e6) ELSE 0 END)
                    FROM src.UserTransaction WHERE recorded=1 AND nIsHidden=0 GROUP BY 1 ORDER BY 1
                """).fetchall()
                self.assertEqual(expected, db.execute(
                    "SELECT month,rows,income_micro,expense_micro,net_micro FROM monthly ORDER BY month"
                ).fetchall())
                self.assertEqual(db.execute("SELECT count(*) FROM account_check WHERE balance_diff!=0").fetchone(), (0,))
                self.assertEqual(db.execute("SELECT count(*) FROM category_check WHERE amount_diff!=0").fetchone(), (0,))
            for name, count in [("monthly", stats["monthly"]), ("transactions", stats["transactions"])]:
                with (folder / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
                    self.assertEqual(len(list(csv.reader(f))), count + 1)
            args.book = "invalid"
            self.assertRaises(ValueError, bohe.run, args)
        self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), before)


if __name__ == "__main__":
    unittest.main()
