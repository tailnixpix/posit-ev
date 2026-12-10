"""Run: python3 tests/test_backup_picks.py -v   (no database needed)"""
import csv, io, os, sqlite3, subprocess, sys, tempfile, unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import backup_picks as b


def cmp_csv(db_rows):
    """Write rows the way the script does, read them back, and diff."""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(db_rows[0]))
    w.writeheader(); w.writerows(db_rows)
    back = list(csv.DictReader(io.StringIO(buf.getvalue())))
    return back


class Norm(unittest.TestCase):
    def test_bool_text(self):
        for t, v in (("True", True), ("false", False), ("TRUE", True)):
            self.assertEqual(b.norm(t), v)
        self.assertEqual(b.norm(False), b.norm("False"))

    def test_nan_and_none_text_are_missing(self):
        for t in ("nan", "NaN", "None", "", None, float("nan")):
            self.assertIsNone(b.norm(t))

    def test_numeric_strings(self):
        self.assertEqual(b.norm("-110"), b.norm(-110))
        self.assertEqual(b.norm("1.23456"), b.norm(1.2346))
        self.assertEqual(b.norm(Decimal("1.50")), b.norm("1.5"))

    def test_dates_and_utc(self):
        self.assertEqual(b.norm("2026-03-01"), b.norm(date(2026, 3, 1).isoformat()))
        tz = timezone(timedelta(hours=-5))
        self.assertEqual(b.norm(datetime(2026, 3, 1, 12, tzinfo=tz).isoformat()),
                         b.norm("2026-03-01T17:00:00+00:00"))


class Compare(unittest.TestCase):
    def rows(self):
        return [{"pick_date": "2026-03-01", "is_prop": False, "clv_pct": float("nan"),
                 "odds": -110, "point": None},
                {"pick_date": "2026-03-02", "is_prop": True, "clv_pct": 1.2,
                 "odds": 150, "point": 3.5}]

    def test_exact_csv_roundtrip_has_no_differences(self):
        r = self.rows()
        self.assertEqual(b.diff_rows(r, cmp_csv(r), r, b.same_csv), ([], []))

    def test_csv_text_bool_and_nan_are_format_only(self):
        r = self.rows()
        back = cmp_csv(r)
        back[0]["is_prop"] = "false"      # different text spelling of False
        back[0]["clv_pct"] = "NaN"        # different spelling of nan
        back[1]["odds"] = "150.0"         # numeric string
        real, fmt = b.diff_rows(r, back, r, b.same_csv)
        self.assertEqual(real, [])
        self.assertEqual({c for _, c, _, _ in fmt}, {"is_prop", "clv_pct", "odds"})

    def test_json_nan_row_is_not_a_difference(self):
        r = self.rows()
        self.assertEqual(b.diff_rows(r, [dict(x) for x in r], r, b.same_json), ([], []))

    def test_real_change_is_flagged_in_both_files(self):
        r = self.rows()
        j = [dict(x) for x in r]; j[1]["odds"] = 140
        real, _ = b.diff_rows(r, j, r, b.same_json)
        self.assertEqual([(d, c) for d, c, _, _ in real], [("2026-03-02", "odds")])
        back = cmp_csv(r); back[1]["odds"] = "140"
        real, _ = b.diff_rows(r, back, r, b.same_csv)
        self.assertEqual([(d, c) for d, c, _, _ in real], [("2026-03-02", "odds")])


class EndToEnd(unittest.TestCase):
    def test_both_tables_export_and_compare(self):
        with tempfile.TemporaryDirectory() as d:
            dbp = os.path.join(d, "t.db")
            c = sqlite3.connect(dbp)
            c.execute("create table daily_picks(id integer primary key,pick_date date,league text,"
                      "team text,odds integer,result text,ev_percent float,game_id text,"
                      "closing_odds integer,clv_pct float,is_prop boolean)")
            c.execute("insert into daily_picks(pick_date,league,team,odds,result,ev_percent,is_prop) "
                      "values('2026-03-01','nba','A',-110,'won',4.0,0),('2026-03-02','nhl','B',150,'lost',5.0,1)")
            c.execute("create table picks(id integer primary key,edition_date date,team text,odds integer,result text)")
            c.execute("insert into picks(edition_date,team,odds,result) values('2026-03-05','C',120,'pending')")
            c.commit(); c.close()
            out = os.path.join(d, "bk")
            p = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "backup_picks.py"), "--out", out],
                               env={**os.environ, "DATABASE_URL": f"sqlite:///{dbp}"},
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            for t in ("daily_picks", "picks"):
                self.assertIn(f"{t} JSON matches", p.stdout)
                self.assertIn(f"{t} CSV matches", p.stdout)
            self.assertIn("ALL VALUES MATCH", p.stdout)


if __name__ == "__main__":
    unittest.main()
