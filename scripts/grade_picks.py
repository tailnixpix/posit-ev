"""Grade pending daily_picks from The Odds API final scores.

Standalone: does not import web.main, so it runs while the site is in
maintenance mode. Dry-run by default; nothing is written without --apply.

    DATABASE_URL=<postgres url> python3 scripts/grade_picks.py                 # dry run
    DATABASE_URL=<postgres url> python3 scripts/grade_picks.py --validate 10   # read-only check
    DATABASE_URL=<postgres url> python3 scripts/grade_picks.py --apply         # writes

ODDS_API_KEY is read from .env. Only rows whose result is still pending are
ever changed, all writes for a run are one transaction, and every change is
recorded in the grading_log table.
"""
import argparse
import contextlib
import io
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(ROOT, ".env"))

SCORES_URL = "https://api.the-odds-api.com/v4/sports/{sport}/scores/"
LOOKBACK_DAYS = 3                       # the scores endpoint's maximum daysFrom
FLAG_AFTER = timedelta(hours=48)
GAME_MARKETS = ("h2h", "spreads", "totals")
UNIT, BANKROLL = 20.0, 1000.0
PENDING_VALUES = (None, "", "pending")


# --------------------------------------------------------------------------
# helpers (no database or network)
# --------------------------------------------------------------------------

def aware(dt):
    """SQLite returns naive datetimes; the app stores UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_pending(result):
    return (result or "") in ("", "pending")


def classify(p):
    """'future' | 'prop' | 'manual' | 'gradeable' for a pending pick."""
    if (p.league or "").endswith("_winner"):
        return "future"
    if p.is_prop:
        return "prop"
    if p.market not in GAME_MARKETS:
        return "manual"
    if p.market in ("spreads", "totals") and p.point is None:
        return "manual"
    return "gradeable"


def final_score(event):
    """(home, away, home_score, away_score) if the API marks the game
    completed and has both scores, else None."""
    if not event or not event.get("completed"):
        return None
    scores = {s.get("name"): s.get("score") for s in (event.get("scores") or [])}
    home, away = event.get("home_team"), event.get("away_team")
    try:
        return home, away, float(scores[home]), float(scores[away])
    except (KeyError, TypeError, ValueError):
        return None


def regrade(p, event, settle):
    """Return ('ok', result, home, away, hs, as_) or (reason, ...None)."""
    if not p.game_id:
        return ("no game_id",) + (None,) * 5
    if event is None:
        return ("game not found in scores feed",) + (None,) * 5
    fs = final_score(event)
    if fs is None:
        return ("not completed (or postponed/cancelled)",) + (None,) * 5
    home, away, hs, as_ = fs
    res = settle(p, home, away, hs, as_)
    if res is None:
        return ("could not match picked side to home/away",) + (None,) * 5
    return ("ok", res, home, away, hs, as_)


def make_fetcher(api_key):
    """fetch(sport) -> {'events': list|None, 'last': int, 'remaining': int|None, 'error': str|None}"""
    import requests

    def fetch(sport):
        try:
            r = requests.get(SCORES_URL.format(sport=sport),
                             params={"apiKey": api_key, "daysFrom": LOOKBACK_DAYS}, timeout=20)
        except requests.RequestException as exc:
            return {"events": None, "last": 0, "remaining": None, "error": type(exc).__name__}
        last = r.headers.get("x-requests-last")
        rem = r.headers.get("x-requests-remaining")
        out = {"events": None, "last": int(last) if (last or "").isdigit() else 0,
               "remaining": int(rem) if (rem or "").isdigit() else None, "error": None}
        if r.status_code != 200:
            out["error"] = f"HTTP {r.status_code}"
        else:
            out["events"] = r.json()
        return out

    return fetch


def record_of(rows, bucket):
    """W-L-P, dollars and units using the shared web/record.py math."""
    b = bucket([r for r in rows if r.result in ("won", "lost", "push")])
    return {"w": b["won"], "l": b["lost"], "p": b["push"],
            "dollars": b["dollars"], "units": b["units"]}


def fmt_record(r):
    return f"{r['w']}-{r['l']}-{r['p']}  profit ${r['dollars']:+,.2f}  {r['units']:+.2f}u"


# --------------------------------------------------------------------------
# planning (read-only)
# --------------------------------------------------------------------------

def plan(db, DailyPick, settle, fetch, now):
    from sqlalchemy import or_
    pend = (db.query(DailyPick)
            .filter(or_(DailyPick.result.is_(None), DailyPick.result.in_(("", "pending"))))
            .order_by(DailyPick.pick_date).all())
    rep = {"graded": [], "futures": [], "props": [], "manual": [], "not_done": [],
           "flagged": [], "errors": [], "credits": 0, "remaining": None, "calls": 0}
    by_sport = {}
    for p in pend:
        kind = classify(p)
        if kind == "future":
            rep["futures"].append(p)
            continue
        start = aware(p.commence_time)
        if start is None:
            rep["manual"].append((p, "no commence_time"))
            continue
        if start >= now:
            continue                                    # game hasn't started
        if kind == "prop":
            rep["props"].append(p)
        elif kind == "manual":
            rep["manual"].append((p, f"market '{p.market}' / missing line"))
        else:
            by_sport.setdefault(p.league, []).append(p)

    for sport, picks in by_sport.items():
        feed = fetch(sport)
        rep["calls"] += 1
        rep["credits"] += feed["last"]
        if feed["remaining"] is not None:
            rep["remaining"] = feed["remaining"]
        events = {e["id"]: e for e in (feed["events"] or [])}
        if feed["error"]:
            rep["errors"].append(f"{sport}: {feed['error']}")
        for p in picks:
            if feed["error"]:
                reason, res, home, away, hs, as_ = f"scores fetch failed ({feed['error']})", None, None, None, None, None
            else:
                reason, res, home, away, hs, as_ = regrade(p, events.get(p.game_id), settle)
            if reason == "ok":
                rep["graded"].append({"pick": p, "old": p.result or "pending", "new": res,
                                      "home": home, "away": away, "hs": hs, "as": as_})
            else:
                rep["not_done"].append((p, reason))
                if now - aware(p.commence_time) > FLAG_AFTER:
                    rep["flagged"].append((p, reason))
    return rep


def validate(db, DailyPick, settle, fetch, now, n):
    """Re-grade the last n settled picks without writing. Returns report dict."""
    rows = (db.query(DailyPick).filter(DailyPick.result.in_(("won", "lost", "push")))
            .order_by(DailyPick.pick_date.desc(), DailyPick.id.desc()).limit(n).all())
    rep = {"checked": [], "outside": [], "unverifiable": [], "disagree": [],
           "credits": 0, "remaining": None, "errors": [], "total": len(rows)}
    window_start = now - timedelta(days=LOOKBACK_DAYS)
    by_sport = {}
    for p in rows:
        start = aware(p.commence_time)
        if classify(p) != "gradeable" or not p.game_id or start is None:
            rep["unverifiable"].append((p, "prop/future/other market or missing game_id/commence_time"))
        elif start < window_start:
            rep["outside"].append(p)
        else:
            by_sport.setdefault(p.league, []).append(p)
    for sport, picks in by_sport.items():
        feed = fetch(sport)
        rep["credits"] += feed["last"]
        if feed["remaining"] is not None:
            rep["remaining"] = feed["remaining"]
        if feed["error"]:
            rep["errors"].append(f"{sport}: {feed['error']}")
            rep["unverifiable"].extend((p, f"fetch failed ({feed['error']})") for p in picks)
            continue
        events = {e["id"]: e for e in (feed["events"] or [])}
        for p in picks:
            reason, res, home, away, hs, as_ = regrade(p, events.get(p.game_id), settle)
            if reason != "ok":
                rep["unverifiable"].append((p, reason))
                continue
            rep["checked"].append(p)
            if res != p.result:
                rep["disagree"].append({"pick": p, "stored": p.result, "api": res,
                                        "home": home, "away": away, "hs": hs, "as": as_})
    return rep


# --------------------------------------------------------------------------
# apply (the only code path that writes)
# --------------------------------------------------------------------------

def apply_changes(db, DailyPick, GradingLog, rep, now):
    """One transaction: update still-pending rows, log each change."""
    from sqlalchemy import or_
    GradingLog.__table__.create(bind=db.connection(), checkfirst=True)
    changed, skipped = 0, 0
    try:
        for g in rep["graded"]:
            p = g["pick"]
            n = (db.query(DailyPick)
                 .filter(DailyPick.id == p.id,
                         or_(DailyPick.result.is_(None), DailyPick.result.in_(("", "pending"))))
                 .update({"result": g["new"]}, synchronize_session=False))
            if n != 1:
                skipped += 1               # changed by someone else since we read it
                continue
            db.add(GradingLog(pick_id=p.id, pick_date=p.pick_date, team=p.team,
                              market=p.market, point=p.point, old_result=g["old"],
                              new_result=g["new"], home_score=g["hs"], away_score=g["as"],
                              source="odds_api", note=f"{g['away']} @ {g['home']}",
                              graded_at=now))
            changed += 1
        db.commit()
    except Exception:
        db.rollback()
        raise
    return changed, skipped


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------

def line(p, extra=""):
    pt = f" {p.point:+g}" if p.point is not None else ""
    return f"  {p.pick_date}  {p.league}  {p.market}  {p.team}{pt} ({p.odds})  {extra}".rstrip()


def print_plan(rep, before, after, apply_mode):
    print(f"\n{'APPLYING' if apply_mode else 'DRY RUN — nothing will be written'}")
    print(f"\n== Would grade: {len(rep['graded'])}" if not apply_mode else f"\n== To grade: {len(rep['graded'])}")
    for g in rep["graded"]:
        print(line(g["pick"], f"{g['old']} -> {g['new'].upper()}   final {g['away']} {g['as']:g} – {g['home']} {g['hs']:g}"))
    print(f"\n== Skipped: open futures ({len(rep['futures'])})")
    for p in rep["futures"]:
        print(line(p))
    print(f"== Skipped: needs manual grading ({len(rep['props']) + len(rep['manual'])})")
    for p in rep["props"]:
        print(line(p, "[prop]"))
    for p, why in rep["manual"]:
        print(line(p, f"[{why}]"))
    print(f"== Skipped: not completed / not found, left pending ({len(rep['not_done'])})")
    for p, why in rep["not_done"]:
        print(line(p, f"[{why}]"))
    print(f"== FLAGGED: still pending 48h+ after start ({len(rep['flagged'])})")
    for p, why in rep["flagged"]:
        print(line(p, f"[{why}]"))
    for e in rep["errors"]:
        print("!! scores error:", e)
    rem = rep["remaining"] if rep["remaining"] is not None else "unknown"
    print(f"\nOdds API: {rep['calls']} call(s), {rep['credits']} credits used, {rem} remaining")
    print(f"Record now:       {fmt_record(before)}")
    print(f"Record {'after' if apply_mode else 'if applied'}:  {fmt_record(after)}")


def print_validation(rep, n):
    print(f"\nVALIDATE (read-only): last {rep['total']} settled picks requested={n}")
    print(f"  re-graded and checked: {len(rep['checked'])}")
    print(f"  outside the {LOOKBACK_DAYS}-day scores window (cannot verify): {len(rep['outside'])}")
    print(f"  unverifiable (props/futures/missing id/not in feed): {len(rep['unverifiable'])}")
    for p, why in rep["unverifiable"]:
        print(line(p, f"[{why}]"))
    for e in rep["errors"]:
        print("!! scores error:", e)
    rem = rep["remaining"] if rep["remaining"] is not None else "unknown"
    print(f"  Odds API credits used: {rep['credits']}  ({rem} remaining)")
    if rep["disagree"]:
        print(f"\n!! {len(rep['disagree'])} DISAGREEMENT(S) — STOP, do NOT run --apply")
        for d in rep["disagree"]:
            print(line(d["pick"], f"stored={d['stored']} api={d['api']}  final {d['away']} {d['as']:g} – {d['home']} {d['hs']:g}"))
    elif rep["checked"]:
        print(f"\nOK: all {len(rep['checked'])} re-graded picks agree with the stored results.")
    else:
        print("\nNOT VALIDATED: no stored picks were inside the lookback window to compare.")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="default; print changes, write nothing")
    ap.add_argument("--apply", action="store_true", help="write the grades (one transaction)")
    ap.add_argument("--validate", type=int, metavar="N",
                    help="re-grade the last N settled picks (read-only) and compare")
    args = ap.parse_args(argv)
    if args.apply and (args.dry_run or args.validate):
        ap.error("--apply cannot be combined with --dry-run or --validate")

    if not os.environ.get("DATABASE_URL", "").strip():
        sys.exit("Set DATABASE_URL to the production Postgres URL "
                 "(refusing to fall back to the local sqlite file).")
    with contextlib.redirect_stdout(io.StringIO()):          # db.database prints a URL prefix
        from db.database import DailyPick, GradingLog, SessionLocal, engine
        from web.grader import settle
        from web.record import bucket
    key = os.environ.get("ODDS_API_KEY", "").strip()
    if not key:
        sys.exit("ODDS_API_KEY is not set (add it to .env).")
    fetch = make_fetcher(key)
    now = datetime.now(timezone.utc)

    db = SessionLocal()
    try:
        print(f"Database: {engine.dialect.name}   daily_picks rows: {db.query(DailyPick).count()}")
        if args.validate:
            rep = validate(db, DailyPick, settle, fetch, now, args.validate)
            print_validation(rep, args.validate)
            return 2 if rep["disagree"] else (0 if rep["checked"] else 3)

        rep = plan(db, DailyPick, settle, fetch, now)
        all_rows = db.query(DailyPick).all()
        before = record_of(all_rows, bucket)
        overlay = {g["pick"].id: g["new"] for g in rep["graded"]}
        after = record_of([SimpleNamespace(result=overlay.get(r.id, r.result), odds=r.odds,
                                           clv_pct=r.clv_pct) for r in all_rows], bucket)
        if args.apply:
            changed, skipped = apply_changes(db, DailyPick, GradingLog, rep, now)
            print_plan(rep, before, after, True)
            print(f"\nWrote {changed} result(s) and {changed} grading_log row(s); "
                  f"{skipped} skipped because they were no longer pending.")
        else:
            print_plan(rep, before, after, False)
            print("\nRe-run with --apply to write these changes.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
