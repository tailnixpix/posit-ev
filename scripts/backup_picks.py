"""Read-only audit + backup of the Posit+EV pick history.

Usage:
    DATABASE_URL=postgresql://... python3 scripts/backup_picks.py [--out backups]

Only SELECTs are issued (the session is also set READ ONLY on Postgres).
Exports every row/column of `daily_picks` (and `picks`, if present) to
CSV + JSON, then recomputes the record from the DB rows and again from the
exported JSON file and prints both side by side. Exit code 1 on any mismatch.
"""
import argparse, csv, json, os, sys
from collections import defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import create_engine, inspect, text

UNIT, BANKROLL = 20.0, 1000.0


def central_now():
    """Current time in US Central (America/Chicago)."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Chicago"))
    except ImportError:                     # Python < 3.9
        import pytz
        return datetime.now(pytz.timezone("America/Chicago"))


def unique_base(out_dir, table, now=None):
    """<out>/<table>_backup_YYYY-MM-DD_HHMM (Central time). If any file with
    that name already exists, add -2, -3, ... so earlier backups are never
    overwritten, even within the same minute."""
    now = now or central_now()
    stem = os.path.join(out_dir, f"{table}_backup_{now:%Y-%m-%d_%H%M}")
    base, n = stem, 1
    while os.path.exists(base + ".csv") or os.path.exists(base + ".json"):
        n += 1
        base = f"{stem}-{n}"
    return base


def jsonable(v):
    """Lossless conversion for JSON: dates -> ISO strings, Decimal -> exact
    string. Floats (incl. NaN/inf) are kept as-is; json writes NaN literally."""
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, Decimal):
        return str(v)
    return v


MISSING_TEXT = {"", "nan", "none", "null"}


def norm(v):
    """Comparison-only normalization (never used for what is saved).
    Missing = None, '', NaN, 'nan', 'None'. 'True'/'False' (any case) -> bool.
    Numeric strings and numbers -> float rounded to 4 decimals. ISO dates ->
    date string; ISO timestamps -> UTC. Works on DB/JSON values and CSV text."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, Decimal):
        v = float(v)
    if isinstance(v, float):
        return None if v != v else round(v, 4)
    if isinstance(v, int):
        return round(float(v), 4)
    if isinstance(v, str):
        t = v.strip()
        if t.lower() in MISSING_TEXT:
            return None
        if t.lower() in ("true", "false"):
            return t.lower() == "true"
        try:                                   # ISO timestamp -> UTC / date
            dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
            if "T" in t or " " in t:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(timezone.utc).isoformat()
            return dt.date().isoformat()
        except ValueError:
            pass
        try:
            f = float(t)
            return None if f != f else round(f, 4)
        except ValueError:
            return t
    return v


def same_json(va, vb):
    """Exact match for the JSON file (NaN-safe: NaN equals NaN)."""
    return va == vb or (va != va and vb != vb)


def same_csv(va, vb):
    """Exact match for the CSV file: the cell must be exactly what csv wrote."""
    return ("" if va is None else str(va)) == vb


def diff_rows(db_rows, file_rows, raw_db, same=same_json):
    """Return (real, format_only) lists of (pick_date, column, db_raw, file_value)."""
    real, fmt = [], []
    for drow, frow, raw in zip(db_rows, file_rows, raw_db):
        for col in drow:
            va, vb = drow[col], frow.get(col)
            if same(va, vb):
                continue
            item = (drow.get("pick_date"), col, raw.get(col), vb)
            (fmt if norm(va) == norm(vb) else real).append(item)
    return real, fmt


def report(label, real, fmt):
    """Print one result block for one file and return True if it passed."""
    print(f"-- {label}: {len(real)} REAL differences, {len(fmt)} format-only")
    for title, items in (("REAL", real), ("format-only", fmt)):
        for d, col, dv, fv in items[:10]:
            print(f"    [{title}] {d} | {col}: db={dv!r} ({type(dv).__name__})  file={fv!r} ({type(fv).__name__})")
    print(f"{'OK  ' if not real else 'DIFF'} {label} matches the database"
          + (" (format-only differences; saved values unchanged)" if fmt and not real else ""))
    return not real


def dump(conn, table):
    res = conn.execute(text(f'SELECT * FROM "{table}" ORDER BY 1'))
    cols = list(res.keys())
    raw = [dict(zip(cols, r)) for r in res.fetchall()]
    rows = [{c: jsonable(v) for c, v in d.items()} for d in raw]
    return cols, rows, raw


def win_profit(odds):
    return UNIT * odds / 100 if odds > 0 else UNIT * 100 / abs(odds)


def metrics(rows):
    """Record math identical to web/main.py admin (_compute_pick_record)."""
    m = dict(total=len(rows), won=0, lost=0, push=0, pending=0, other=0,
             profit=0.0, clv=[], sport=defaultdict(lambda: [0, 0, 0, 0.0]))
    for r in rows:
        res = (r.get("result") or "").lower()
        o = r.get("odds")
        s = m["sport"][r.get("league") or "other"]
        if res == "won":
            m["won"] += 1; s[0] += 1
            if o:
                m["profit"] += win_profit(o); s[3] += win_profit(o)
        elif res == "lost":
            m["lost"] += 1; s[1] += 1
            m["profit"] -= UNIT; s[3] -= UNIT
        elif res == "push":
            m["push"] += 1; s[2] += 1
        elif res in ("", "pending"):
            m["pending"] += 1
        else:
            m["other"] += 1
        if r.get("clv_pct") is not None:
            m["clv"].append(r["clv_pct"])
    settled = m["won"] + m["lost"] + m["push"]
    m["profit"] = round(m["profit"], 2)
    m["units"] = round(m["profit"] / UNIT, 2)
    m["roi"] = round(m["profit"] / BANKROLL * 100, 2) if settled else 0.0
    m["avg_clv"] = round(sum(m["clv"]) / len(m["clv"]), 2) if m["clv"] else None
    dates = sorted(str(r["pick_date"]) for r in rows if r.get("pick_date"))
    m["first"], m["last"] = (dates[0], dates[-1]) if dates else (None, None)
    m["sport"] = {k: (v[0], v[1], v[2], round(v[3], 2), round(v[3] / UNIT, 2))
                  for k, v in sorted(m["sport"].items())}
    del m["clv"]
    return m


def landing_variant(rows):
    """Landing-page formula (web/main.py landing): skips rows with no odds,
    including LOSSES with no odds. Printed so any divergence is visible."""
    pl = 0.0
    for r in rows:
        if not r.get("odds"):
            continue
        res = r.get("result")
        if res == "won":
            pl += win_profit(r["odds"])
        elif res == "lost":
            pl -= UNIT
    return round(pl, 2), round(pl / UNIT, 2), round(pl / BANKROLL * 100, 1)


def quality(rows):
    issues = defaultdict(list)
    futures = []  # open futures (league key ends in "_winner"): pending by design, not stale
    seen = defaultdict(list)
    for r in rows:
        tag = f'{r.get("pick_date")} {r.get("team")}'
        seen[str(r.get("pick_date"))].append(r.get("id"))
        res = (r.get("result") or "pending").lower()
        if res not in ("won", "lost", "push", "pending"):
            issues["unexpected result value"].append(f'{tag} -> {res!r}')
        if res == "pending" and r.get("pick_date") and str(r["pick_date"]) < date.today().isoformat():
            if str(r.get("league") or "").endswith("_winner"):
                futures.append(f'{r.get("pick_date")} | {r.get("team")} | odds {r.get("odds")}')
            else:
                issues["past pick still pending"].append(tag)
        if res in ("won", "lost", "push") and not r.get("odds"):
            issues["settled but odds missing"].append(f'{tag} ({res})')
        if not r.get("league"):
            issues["league missing"].append(tag)
        if res in ("won", "lost", "push") and r.get("closing_odds") is None:
            issues["settled, closing_odds missing"].append(tag)
        if res in ("won", "lost", "push") and r.get("clv_pct") is None:
            issues["settled, clv_pct missing"].append(tag)
        if not r.get("game_id"):
            issues["game_id missing (CLV cannot be computed)"].append(tag)
        if r.get("ev_percent") is None:
            issues["ev_percent missing"].append(tag)
    for d, ids in seen.items():
        if len(ids) > 1:
            issues["duplicate pick_date"].append(f"{d}: ids {ids}")
    return issues, futures


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="backups")
    args = parser.parse_args()
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        sys.exit("Set DATABASE_URL to the production (public) Postgres URL.")
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    eng = create_engine(url)
    now = central_now()
    os.makedirs(args.out, exist_ok=True)

    with eng.connect() as conn:
        if eng.dialect.name == "postgresql":
            conn.execute(text("SET TRANSACTION READ ONLY"))
        tables = set(inspect(conn).get_table_names())
        targets = [t for t in ("daily_picks", "picks") if t in tables]
        print("Host/dialect:", eng.dialect.name, "| tables exported:", targets)
        dumped = {t: dump(conn, t) for t in targets}
        data = {t: (c, r) for t, (c, r, _) in dumped.items()}
        raws = {t: raw for t, (_, _, raw) in dumped.items()}

    bases = {}
    for t, (cols, rows) in data.items():
        base = bases[t] = unique_base(args.out, t, now)
        with open(base + ".csv", "x", newline="") as f:          # "x": never overwrite
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader(); w.writerows(rows)
        with open(base + ".json", "x") as f:
            json.dump({"table": t, "exported_at": datetime.now(timezone.utc).isoformat(),
                       "columns": cols, "rows": rows}, f, indent=1)
        print(f"wrote {base}.csv / .json  ({len(rows)} rows, {len(cols)} cols)")

    # ---- verify: DB rows vs the exported JSON and CSV files ----
    ok = True
    for t, (cols, db_rows) in data.items():
        base = bases[t]
        file_rows = json.load(open(base + ".json"))["rows"]
        with open(base + ".csv", newline="") as f:
            csv_rows = list(csv.DictReader(f))
        print(f"\n=== {t}: database vs exported files ===")
        if t == "daily_picks":
            a_m, b_m = metrics(db_rows), metrics(file_rows)
            for k in a_m:
                same = a_m[k] == b_m[k]
                ok &= same
                print(f"{'OK ' if same else 'DIFF'} {k:8} db={a_m[k]}  file={b_m[k]}")
            print("landing-page formula (pl, units, roi%):", landing_variant(db_rows))
        same_n = len(db_rows) == len(file_rows) == len(csv_rows)
        ok &= same_n
        print(f"{'OK ' if same_n else 'DIFF'} row counts db={len(db_rows)} json={len(file_rows)} csv={len(csv_rows)}")
        ok &= report(f"{t} JSON", *diff_rows(db_rows, file_rows, raws[t], same_json))
        ok &= report(f"{t} CSV", *diff_rows(db_rows, csv_rows, raws[t], same_csv))

    if "daily_picks" in data:
        print("\n=== data-quality issues (report only, nothing changed) ===")
        q, futures = quality(data["daily_picks"][1])
        for k, v in q.items():
            print(f"- {k}: {len(v)}")
            for x in v[:15]:
                print("    ", x)
        if not q:
            print("none found")
        if futures:
            print(f"- open futures — not stale: {len(futures)}")
            for x in futures:
                print("    ", x)
        sizes = {r.get("odds") for r in data["daily_picks"][1]}
        print("\nUnit model used by every formula: $%.0f flat unit, $%.0f bankroll" % (UNIT, BANKROLL))

    print("\nRESULT:", "ALL VALUES MATCH" if ok else "MISMATCH - STOP AND REVIEW")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
