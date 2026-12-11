"""Run: python3 tests/test_grade_picks.py -v   (scratch sqlite DB, fake scores feed)"""
import os, subprocess, sys, tempfile, unittest
from datetime import date, datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TMP = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/t.db"
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "scripts"))

import grade_picks as g                                   # noqa: E402
from db.database import Base, DailyPick, GradingLog, SessionLocal, engine  # noqa: E402
from web.grader import settle                              # noqa: E402
from web.record import bucket                              # noqa: E402

NOW = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
START = NOW - timedelta(hours=10)          # started 10h ago


def ev(eid, home, away, hs, as_, completed=True):
    sc = [{"name": home, "score": str(hs)}, {"name": away, "score": str(as_)}] if hs is not None else None
    return {"id": eid, "home_team": home, "away_team": away, "completed": completed, "scores": sc}


EVENTS = {
    "basketball_nba": [ev("nba1", "Celtics", "Knicks", 110, 100), ev("nba2", "Lakers", "Suns", 90, 100),
                       ev("nba3", "Heat", "Bulls", 100, 97),                       # spread push (Bulls +3)
                       ev("nba4", "Nets", "Jazz", 110, 100),                       # total 210
                       ev("nba5", "Kings", "Magic", 120, 110),                     # total 230
                       ev("nba6", "Hawks", "Spurs", 100, 99),
                       ev("nba7", "Wizards", "Pistons", None, None, completed=False)],
    "soccer_epl": [ev("epl1", "Arsenal", "Chelsea", 1, 1), ev("epl2", "Spurs", "Everton", 2, 2)],
}


def fake_fetch(calls):
    def fetch(sport):
        calls.append(sport)
        return {"events": EVENTS.get(sport, []), "last": 2, "remaining": 498, "error": None}
    return fetch


def pick(**kw):
    d = dict(pick_date=date(2026, 12, 10), league="basketball_nba", market="h2h", team="X",
             game="G", point=None, book="dk", odds=-110, commence_time=START, result="pending",
             game_id=None, is_prop=False)
    d.update(kw)
    return DailyPick(**d)


class Base_(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(engine, tables=[DailyPick.__table__, GradingLog.__table__])
        Base.metadata.create_all(engine, tables=[DailyPick.__table__, GradingLog.__table__])
        self.db = SessionLocal()

    def tearDown(self):
        self.db.close()

    def seed(self, **kw):
        # pick_date is UNIQUE in production (one pick per day): give each row its own date
        self._n = getattr(self, "_n", 0) + 1
        kw.setdefault("pick_date", date(2026, 11, 1) + timedelta(days=self._n))
        p = pick(**kw); self.db.add(p); self.db.commit(); return p

    def plan(self):
        calls = []
        rep = g.plan(self.db, DailyPick, settle, fake_fetch(calls), NOW)
        return rep, calls

    def graded(self, rep):
        return {x["pick"].id: x["new"] for x in rep["graded"]}


class Grading(Base_):
    def test_moneyline_win_and_loss(self):
        w = self.seed(team="Celtics", game_id="nba1")
        l = self.seed(team="Lakers", game_id="nba2")          # Lakers lost 90-100
        rep, _ = self.plan()
        self.assertEqual(self.graded(rep), {w.id: "won", l.id: "lost"})

    def test_soccer_draw_pick_wins_only_on_draw(self):
        d = self.seed(league="soccer_epl", team="Draw", game_id="epl1")
        d2 = self.seed(league="soccer_epl", team="Draw", game_id="nba1")  # not in soccer feed
        t = self.seed(league="soccer_epl", team="Spurs", game_id="epl2")   # team pick on a draw loses
        rep, _ = self.plan()
        out = self.graded(rep)
        self.assertEqual(out[d.id], "won"); self.assertEqual(out[t.id], "lost")
        self.assertNotIn(d2.id, out)
        non_draw = self.seed(league="basketball_nba", team="Draw", game_id="nba1")
        self.assertEqual(settle(non_draw, "Celtics", "Knicks", 110, 100), "lost")

    def test_spread_push_win_loss(self):
        push = self.seed(market="spreads", team="Bulls", point=3.0, game_id="nba3")
        win = self.seed(market="spreads", team="Bulls", point=3.5, game_id="nba3")
        loss = self.seed(market="spreads", team="Bulls", point=2.5, game_id="nba3")
        out = self.graded(self.plan()[0])
        self.assertEqual((out[push.id], out[win.id], out[loss.id]), ("push", "won", "lost"))

    def test_totals_push_over_under(self):
        push = self.seed(market="totals", team="Over", point=210.0, game_id="nba4")
        over = self.seed(market="totals", team="Over 225.5", point=225.5, game_id="nba5")
        under = self.seed(market="totals", team="Under", point=225.5, game_id="nba5")
        out = self.graded(self.plan()[0])
        self.assertEqual((out[push.id], out[over.id], out[under.id]), ("push", "won", "lost"))

    def test_postponed_left_pending_and_flagged_after_48h(self):
        young = self.seed(team="Wizards", game_id="nba7")
        old = self.seed(team="Wizards", game_id="nba7", commence_time=NOW - timedelta(hours=60))
        rep, _ = self.plan()
        self.assertEqual(rep["graded"], [])
        self.assertEqual({p.id for p, _ in rep["not_done"]}, {young.id, old.id})
        self.assertEqual([p.id for p, _ in rep["flagged"]], [old.id])

    def test_missing_game_id_stays_pending(self):
        p = self.seed(team="Celtics", game_id=None, commence_time=NOW - timedelta(hours=70))
        rep, _ = self.plan()
        self.assertEqual(rep["graded"], [])
        self.assertEqual([x.id for x, why in rep["flagged"]], [p.id])
        self.assertIn("game_id", rep["flagged"][0][1])

    def test_props_and_futures_skipped(self):
        pr = self.seed(team="Player Over", is_prop=True, game_id="nba1")
        fu = self.seed(league="basketball_nba_championship_winner", team="Celtics", game_id="x",
                       commence_time=NOW + timedelta(days=100))
        rep, calls = self.plan()
        self.assertEqual([p.id for p in rep["props"]], [pr.id])
        self.assertEqual([p.id for p in rep["futures"]], [fu.id])
        self.assertEqual(rep["graded"], [])
        self.assertEqual(calls, [])                        # nothing gradeable -> no API call

    def test_one_api_call_per_sport(self):
        for i in range(3):
            self.seed(team="Celtics", game_id="nba1")
        self.seed(league="soccer_epl", team="Draw", game_id="epl1")
        rep, calls = self.plan()
        self.assertEqual(sorted(calls), ["basketball_nba", "soccer_epl"])
        self.assertEqual(rep["credits"], 4)

    def test_unstarted_game_is_ignored(self):
        self.seed(team="Celtics", game_id="nba1", commence_time=NOW + timedelta(hours=3))
        rep, calls = self.plan()
        self.assertEqual((rep["graded"], rep["not_done"], calls), ([], [], []))


class Safety(Base_):
    def test_already_graded_pick_is_never_touched(self):
        done = self.seed(team="Celtics", game_id="nba1", result="lost")       # API says won
        rep, _ = self.plan()
        self.assertEqual(rep["graded"], [])
        g.apply_changes(self.db, DailyPick, GradingLog, rep, NOW)
        self.db.expire_all()
        self.assertEqual(self.db.query(DailyPick).get(done.id).result, "lost")
        self.assertEqual(self.db.query(GradingLog).count(), 0)

    def test_dry_run_plan_writes_nothing(self):
        p = self.seed(team="Celtics", game_id="nba1")
        self.plan()
        self.db.expire_all()
        self.assertEqual(self.db.query(DailyPick).get(p.id).result, "pending")
        self.assertEqual(self.db.query(GradingLog).count(), 0)

    def test_apply_updates_and_logs(self):
        p = self.seed(team="Celtics", game_id="nba1")
        rep, _ = self.plan()
        changed, skipped = g.apply_changes(self.db, DailyPick, GradingLog, rep, NOW)
        self.assertEqual((changed, skipped), (1, 0))
        self.db.expire_all()
        self.assertEqual(self.db.query(DailyPick).get(p.id).result, "won")
        row = self.db.query(GradingLog).one()
        self.assertEqual((row.pick_id, row.old_result, row.new_result, row.source,
                          row.home_score, row.away_score), (p.id, "pending", "won", "odds_api", 110.0, 100.0))

    def test_row_graded_by_hand_between_plan_and_apply_is_skipped(self):
        p = self.seed(team="Celtics", game_id="nba1")
        rep, _ = self.plan()
        self.db.query(DailyPick).filter(DailyPick.id == p.id).update({"result": "lost"})
        self.db.commit()
        changed, skipped = g.apply_changes(self.db, DailyPick, GradingLog, rep, NOW)
        self.assertEqual((changed, skipped), (0, 1))
        self.db.expire_all()
        self.assertEqual(self.db.query(DailyPick).get(p.id).result, "lost")

    def test_apply_is_one_transaction(self):
        a = self.seed(team="Celtics", game_id="nba1")
        b = self.seed(team="Lakers", game_id="nba2")
        rep, _ = self.plan()
        real_add = self.db.add
        n = {"c": 0}
        def boom(obj):
            n["c"] += 1
            if n["c"] == 2:
                raise RuntimeError("boom")
            real_add(obj)
        self.db.add = boom
        with self.assertRaises(RuntimeError):
            g.apply_changes(self.db, DailyPick, GradingLog, rep, NOW)
        self.db.add = real_add
        self.db.expire_all()
        self.assertEqual({self.db.query(DailyPick).get(x.id).result for x in (a, b)}, {"pending"})
        self.assertEqual(self.db.query(GradingLog).count(), 0)

    def test_record_projection(self):
        self.seed(team="Celtics", game_id="nba1", odds=100)
        rep, _ = self.plan()
        rows = self.db.query(DailyPick).all()
        before = g.record_of(rows, bucket)
        self.assertEqual((before["w"], before["l"], before["p"]), (0, 0, 0))
        from types import SimpleNamespace as S
        after = g.record_of([S(result="won", odds=r.odds, clv_pct=None) for r in rows], bucket)
        self.assertEqual((after["w"], after["dollars"], after["units"]), (1, 20.0, 1.0))


class Validate(Base_):
    def run_v(self, n=10):
        return g.validate(self.db, DailyPick, settle, fake_fetch([]), NOW, n)

    def test_agreement_and_disagreement(self):
        ok = self.seed(team="Celtics", game_id="nba1", result="won")
        bad = self.seed(team="Lakers", game_id="nba2", result="won")        # API: lost
        old = self.seed(team="Celtics", game_id="nba1", result="won",
                        commence_time=NOW - timedelta(days=5))
        rep = self.run_v()
        self.assertEqual({p.id for p in rep["checked"]}, {ok.id, bad.id})
        self.assertEqual([d["pick"].id for d in rep["disagree"]], [bad.id])
        self.assertEqual([p.id for p in rep["outside"]], [old.id])
        self.db.expire_all()
        self.assertEqual(self.db.query(DailyPick).get(bad.id).result, "won")   # nothing written
        self.assertEqual(self.db.query(GradingLog).count(), 0)

    def test_all_agree(self):
        self.seed(team="Celtics", game_id="nba1", result="won")
        rep = self.run_v()
        self.assertEqual((len(rep["checked"]), rep["disagree"]), (1, []))


class CliEndToEnd(Base_):
    """main() with the scores feed stubbed: dry-run writes nothing, --apply writes."""
    def run_main(self, *argv):
        import contextlib, io
        os.environ["ODDS_API_KEY"] = "dummy"
        orig = g.make_fetcher
        g.make_fetcher = lambda key: fake_fetch([])
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = g.main(list(argv))
        finally:
            g.make_fetcher = orig
        return code, out.getvalue()

    def test_dry_run_then_apply(self):
        p = self.seed(team="Celtics", game_id="nba1", odds=100)
        self.seed(team="Player Over", is_prop=True, game_id="nba1")
        code, text = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN", text); self.assertIn("Re-run with --apply", text)
        self.assertIn("Record if applied:  1-0-0  profit $+20.00  +1.00u", text)
        self.assertIn("needs manual grading (1)", text); self.assertIn("2 credits used", text)
        self.db.expire_all()
        self.assertEqual(self.db.query(DailyPick).get(p.id).result, "pending")
        self.assertEqual(self.db.query(GradingLog).count(), 0)
        code, text = self.run_main("--apply")
        self.assertIn("Wrote 1 result(s)", text)
        self.db.expire_all()
        self.assertEqual(self.db.query(DailyPick).get(p.id).result, "won")
        self.assertEqual(self.db.query(GradingLog).count(), 1)

    def test_validate_exit_codes(self):
        self.seed(team="Celtics", game_id="nba1", result="won", commence_time=datetime.now(timezone.utc) - timedelta(hours=10))
        # stubbed feed has no such live game in window logic -> uses NOW-relative window; just assert it runs read-only
        code, text = self.run_main("--validate", "5")
        self.assertIn("VALIDATE (read-only)", text)
        self.assertIn(code, (0, 2, 3))
        self.assertEqual(self.db.query(GradingLog).count(), 0)


class CliGuards(unittest.TestCase):
    def run_cli(self, env, *a):
        e = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "ODDS_API_KEY")}
        e.update(env)
        return subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "grade_picks.py"), *a],
                              capture_output=True, text=True, env=e)

    def test_refuses_without_database_url(self):
        p = self.run_cli({"DATABASE_URL": ""})
        self.assertNotEqual(p.returncode, 0); self.assertIn("DATABASE_URL", p.stdout + p.stderr)

    def test_apply_conflicts_with_validate(self):
        p = self.run_cli({"DATABASE_URL": f"sqlite:///{_TMP}/x.db"}, "--apply", "--validate", "5")
        self.assertEqual(p.returncode, 2)


if __name__ == "__main__":
    unittest.main()
