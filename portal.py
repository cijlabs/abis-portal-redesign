"""
ABIS H2 Portal  —  py -3.12 portal.py
Opens a desktop dashboard at http://localhost:5050
"""
import sys, os, io, json, subprocess, threading, time, webbrowser

# Windows cp1252 fix — match the fix documented in uk_horse_model_h2.py
if sys.stdout.encoding and sys.stdout.encoding.lower() != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
from datetime import date, datetime, timezone as _UTC
from pathlib import Path
from collections import defaultdict

# ── UK timezone (BST/GMT) support — bulletproof ──────────────────────────────
# Previously: if zoneinfo failed (Railway Linux without tzdata pkg) we
# silently returned UTC but still labelled it "BST" in the PDF → Chris
# has complained 5+ times about "UTC times showing on the PDF". Fix is
# three-layer:
#   layer 1: zoneinfo + tzdata (the correct path, works on any OS)
#   layer 2: pytz (if installed)
#   layer 3: manual BST rule — last-Sun-Mar 01:00 UTC → last-Sun-Oct 01:00 UTC
#            (matches UK civil time precisely — has been stable since 1996).
# The manual rule never fails, so we can never display UTC mislabelled BST.
from datetime import timedelta as _timedelta
_UK_TZ = None
try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    try:
        _UK_TZ = _ZoneInfo('Europe/London')
        # Self-test: verify DST is actually resolved (catches the "no tzdata"
        # case where ZoneInfo constructs but has no rules loaded).
        _t = datetime(2026, 7, 1, 12, 0, tzinfo=_UTC.utc).astimezone(_UK_TZ)
        if _t.strftime('%Z') not in ('BST', 'GMT'):
            _UK_TZ = None
    except Exception:
        _UK_TZ = None
except ImportError:
    _UK_TZ = None

if _UK_TZ is None:
    try:
        import pytz as _pytz   # second-tier fallback
        _UK_TZ = _pytz.timezone('Europe/London')
    except Exception:
        _UK_TZ = None


def _manual_uk(dt_utc):
    """Layer-3 fallback: convert UTC datetime to UK civil time using the
    manual EU rule. BST starts last Sunday of March 01:00 UTC, ends last
    Sunday of October 01:00 UTC. Used only if both zoneinfo and pytz fail."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=_UTC.utc)

    def _last_sunday(year, month):
        d = datetime(year, month, 31)
        # 6 = Sunday in .weekday(); walk back to the last Sunday
        return d - _timedelta(days=(d.weekday() + 1) % 7)
    yr = dt_utc.year
    dst_start = _last_sunday(yr, 3).replace(hour=1, tzinfo=_UTC.utc)
    dst_end   = _last_sunday(yr, 10).replace(hour=1, tzinfo=_UTC.utc)
    in_bst = dst_start <= dt_utc < dst_end
    offset = _timedelta(hours=1) if in_bst else _timedelta(0)
    # Fake .strftime('%Z') via a proper tzinfo subclass
    from datetime import tzinfo as _tzinfo_base
    class _FixedTZ(_tzinfo_base):
        def __init__(self, name, off): self._name = name; self._off = off
        def utcoffset(self, dt): return self._off
        def dst(self, dt): return _timedelta(hours=1) if self._off.total_seconds() else _timedelta(0)
        def tzname(self, dt): return self._name
    local = (dt_utc + offset).replace(tzinfo=_FixedTZ('BST' if in_bst else 'GMT', offset))
    return local


def _now_uk():
    """Current time in UK civil zone (BST in summer, GMT in winter)."""
    now_utc = datetime.now(_UTC.utc)
    if _UK_TZ is not None:
        try:
            return now_utc.astimezone(_UK_TZ)
        except Exception:
            pass
    return _manual_uk(now_utc)


def _iso_to_uk(iso_str, fmt_str="%d/%m/%Y %H:%M"):
    """Parse an ISO datetime string and return it formatted in UK civil time
    (BST or GMT as appropriate). Never returns UTC silently."""
    if not iso_str:
        return "n/a"
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_UTC.utc)
        if _UK_TZ is not None:
            try:
                dt = dt.astimezone(_UK_TZ)
            except Exception:
                dt = _manual_uk(dt.astimezone(_UTC.utc))
        else:
            dt = _manual_uk(dt.astimezone(_UTC.utc))
        return dt.strftime(fmt_str)
    except Exception:
        return str(iso_str)

try:
    from flask import Flask, jsonify, request, Response
except ImportError:
    print("Installing flask...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "flask"], stdout=subprocess.DEVNULL)
    from flask import Flask, jsonify, request, Response


# ── INVESTOR-GRADE PDF THEME ─────────────────────────────────────────────────
# Single source of truth for colours, fonts, spacing. Every Table / Paragraph
# in the PDF builder pulls from this dict so the document reads like a proper
# tear-sheet (navy/ivory palette, consistent kerning, no pitch-black headers).
PDF_THEME = {
    # Colours (investor-deck palette — navy / slate / ivory / amber accent)
    "navy":         "#1f3a5f",   # primary header background
    "navy_dark":    "#15263d",   # section-divider rules
    "slate":        "#4a5c75",   # secondary text
    "ivory":        "#fbfaf5",   # page-tint / soft band
    "amber":        "#c8a951",   # accent rule / key figures
    "amber_soft":   "#f2e9cf",   # sub-header highlight
    "grey_line":    "#d7dce3",   # cell borders (soft)
    "grey_soft":    "#f2f4f8",   # zebra-stripe row
    "red":          "#a0392e",   # negative numbers
    "green":        "#2f6d4f",   # positive numbers
    "text_body":    "#1a1a1a",
    "text_muted":   "#64728a",
    # Fonts / sizes
    "font":         "Helvetica",
    "font_bold":    "Helvetica-Bold",
    "title_sz":     16,
    "section_sz":   11,
    "sub_sz":       9.5,
    "header_sz":    8,
    "body_sz":      7.5,
    "small_sz":     7,
    # Spacing
    "row_pad":      5,
    "col_pad":      5,
    "line_w":       0.3,
    "box_w":        0.6,
}

import math as _math
def _sanitize_json(obj):
    """Recursively replace NaN / inf floats with None so jsonify produces
    strict-valid JSON (Flask default jsonify emits literal NaN token which
    browsers' JSON.parse rejects)."""
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    if isinstance(obj, float):
        if _math.isnan(obj) or _math.isinf(obj):
            return None
    return obj

try:
    from sports.horse_racing.accumulator_engine import compute_full_baseline as _acc_baseline
    from sports.horse_racing.accumulator_engine import compute_live_today as _acc_live
except Exception:
    try:
        from accumulator_engine import compute_full_baseline as _acc_baseline
        from accumulator_engine import compute_live_today as _acc_live
    except Exception:
        _acc_baseline = None
        _acc_live = None

BASE = Path(__file__).parent
PREDICTIONS_DIR = BASE / "predictions"
app = Flask(__name__)

# Fallback-aware paths: prefer H3 output, fall back to legacy names
BETSLIP_CANDIDATES = ["predictions/uk_h3_betslip.json", "uk_h3_betslip.json", "uk_betslip.json"]
PREDS_CANDIDATES   = ["predictions/uk_h3_predictions.json", "uk_h3_predictions.json", "uk_predictions.json"]


# ── JSON helpers ──────────────────────────────────────────────────────────────
def load_json(path, default=None):
    p = BASE / path
    if p.exists():
        try:
            with open(p, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default
    return default


def load_first_json(candidates, default=None):
    """Return the first existing JSON file from a list of relative paths."""
    for rel in candidates:
        p = BASE / rel
        if p.exists():
            try:
                with open(p, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                continue
    return default

def save_json(path, data):
    with open(BASE / path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

# ── API routes ────────────────────────────────────────────────────────────────
@app.after_request
def _strict_json_headers(resp):
    # Belt-and-braces: Flask 3+ allows NaN in JSON. We sanitize the payload
    # in _sanitize_json (called from each route). This hook just sets the
    # content-type correctly for consumers.
    return resp


@app.route("/api/betslip")
def api_betslip():
    raw = _sanitize_json(load_first_json(BETSLIP_CANDIDATES, {}) or {})
    return jsonify(_normalise_betslip(raw))


@app.route("/api/predictions")
def api_predictions():
    raw = load_first_json(PREDS_CANDIDATES, {}) or {}
    return jsonify(_sanitize_json(_normalise_predictions(raw)))


def _normalise_betslip(raw):
    """Map live H3 betslip JSON into the shape the UI expects.

    Critical: PLACE bets use place_odds + prob_place (NOT back_price + prob_h3).
    Mixing those is the "82% prob vs 22% implied" bug that mis-framed Aberama
    Gold in the earlier PDF.
    """
    if not raw:
        return {"generated": None, "bankroll": 0, "bets": []}
    out_bets = []
    for b in (raw.get("bets") or []):
        bt = str(b.get("bet_type","back")).lower()
        if bt == "place":
            prob = b.get("prob_place") or b.get("prob") or 0.0
            odds = b.get("place_odds") or b.get("odds") or 2.0
        elif bt == "longshot":
            prob = b.get("prob") or b.get("prob_longshot") or 0.0
            odds = b.get("odds") or b.get("back_price") or 2.0
        else:  # back / win
            prob = b.get("prob_h3") or b.get("prob") or 0.0
            odds = b.get("back_price") or b.get("odds") or 2.0
        market_prob = b.get("market_prob")
        edge = b.get("edge")
        if edge is None: edge = 0.0
        if abs(edge) <= 1: edge = edge * 100
        kelly = b.get("kelly_frac")
        if kelly is None:
            try: kelly = max(0.0, prob - (1 - prob) / max(odds - 1, 1e-6))
            except Exception: kelly = 0.0
        out_bets.append({
            "race_id": b.get("race_id"),
            "race_time": b.get("off") or b.get("race_time"),
            "course": b.get("course"),
            "horse": b.get("horse"),
            "jockey": b.get("jockey"),
            "trainer": b.get("trainer"),
            "bet_type": bt,
            "odds": odds,            # now MATCHES the market being bet
            "win_odds": b.get("back_price"),   # kept for reference
            "place_odds": b.get("place_odds"),
            "prob": prob,            # always matches the market being bet
            "market_prob": market_prob,
            "edge": edge,
            "stake": b.get("recommended_stake") or b.get("stake") or 0,
            "kelly_frac": kelly,
            "is_aw": bool(b.get("is_aw")),
            "exp_pnl": b.get("expected_pnl"),
            "market_pick": b.get("market_pick"),
            "head_used": b.get("head_used"),
        })
        # Accumulator bets carry extra keys consumed by the PDF brain-table
        # (legs, combined_odds, joint_prob_*, joint_ev_*). Preserve them.
        if bt.startswith("accumulator"):
            for k in ("legs", "combined_odds", "n_legs",
                     "joint_prob_brain", "joint_prob_naive",
                     "joint_ev_brain", "joint_ev_naive"):
                if k in b:
                    out_bets[-1][k] = b[k]
    return {
        "generated": raw.get("generated"),
        "bankroll": raw.get("bankroll_now_gbp") or raw.get("bankroll") or 0,
        "phase": raw.get("phase"),
        "total_stake": raw.get("total_stake_gbp"),
        "expected_pnl": raw.get("expected_pnl_gbp"),
        "bets": out_bets,
    }


def _normalise_predictions(raw):
    """Accept H3 shape {races:[{race_id, off, course, runners:[...]}]} OR legacy
    dict keyed by race_id — return the legacy-style dict either way."""
    if not raw:
        return {}
    if isinstance(raw, dict) and "races" in raw and isinstance(raw["races"], list):
        out = {}
        for race in raw["races"]:
            rid = str(race.get("race_id", ""))
            runners = race.get("runners", [])
            preds = []
            for r in runners:
                prob = r.get("prob_h3") or 0.0
                implied = r.get("implied_prob") or 0.0
                preds.append({
                    "horse": r.get("horse"),
                    "jockey": r.get("jockey"),
                    "trainer": r.get("trainer"),
                    "or": r.get("or_num"),
                    "sp": r.get("sp_decimal"),
                    "prob_a": None,
                    "prob_b": r.get("prob_place"),
                    "prob_win": prob,
                    "edge": (prob - implied) * 100,
                    "horse_elo": r.get("horse_elo"),
                    "head_used": r.get("head_used"),
                    "n_tipsters_agree": r.get("n_tipsters_agree", 0),
                })
            preds.sort(key=lambda x: -(x["prob_win"] or 0))
            out[rid] = {
                "race_time": race.get("off") or race.get("race_time"),
                "course": race.get("course"),
                "race_name": race.get("race_name", ""),
                "runners": race.get("n_runners") or len(runners),
                "is_aw": bool(race.get("is_aw")),
                "predictions": preds,
            }
        return out
    return raw if isinstance(raw, dict) else {}

@app.route("/api/ledger")
def api_ledger():
    return jsonify(load_json("bet_ledger.json", {"bets": []}))

@app.route("/api/ledger/settle", methods=["POST"])
def api_settle():
    body = request.get_json()
    ledger = load_json("bet_ledger.json", {"bets": []})
    updated = 0
    for bet in ledger["bets"]:
        if bet.get("date") == body.get("date") and bet.get("horse") == body.get("horse"):
            res = body.get("result", "?").upper()
            bet["result"] = res
            stake = bet.get("stake") or 0
            sp    = bet.get("sp") or 0
            if res == "W":
                bet["pnl"] = round(stake * (sp - 1), 2)
            elif res == "L":
                bet["pnl"] = round(-stake, 2)
            updated += 1
    save_json("bet_ledger.json", ledger)
    return jsonify({"ok": True, "updated": updated})

@app.route("/api/ledger/add", methods=["POST"])
def api_add_bet():
    body = request.get_json()
    ledger = load_json("bet_ledger.json", {"bets": []})
    # prevent exact duplicate
    for b in ledger["bets"]:
        if b.get("date") == body.get("date") and b.get("horse") == body.get("horse"):
            return jsonify({"ok": False, "msg": "duplicate"})
    ledger["bets"].append(body)
    save_json("bet_ledger.json", ledger)
    return jsonify({"ok": True})

@app.route("/api/strategy-roi")
def api_strategy_roi():
    """Return per-strategy ROI stats for the last 7 days (including today)."""
    ledger = load_json("bet_ledger.json", {"bets": []})
    bets = ledger.get("bets", [])
    today = date.today()
    cutoff = today - _timedelta(days=6)

    filtered = []
    for b in bets:
        d = b.get("date", "")
        if not d:
            continue
        try:
            bd = datetime.strptime(str(d), "%Y-%m-%d").date()
        except Exception:
            continue
        if cutoff <= bd <= today:
            filtered.append(b)

    strategies = {}
    all_stats = {"bets": 0, "wins": 0, "total_stake": 0.0, "total_pnl": 0.0}

    for b in filtered:
        bt = str(b.get("bet_type", "unknown")).lower().strip() or "unknown"
        if bt not in strategies:
            strategies[bt] = {"bets": 0, "wins": 0, "total_stake": 0.0, "total_pnl": 0.0}

        stake = float(b.get("stake") or 0)
        pnl = float(b.get("pnl") or 0)
        result = b.get("result", "")

        strategies[bt]["bets"] += 1
        strategies[bt]["total_stake"] += stake
        strategies[bt]["total_pnl"] += pnl
        if result == "W":
            strategies[bt]["wins"] += 1

        all_stats["bets"] += 1
        all_stats["wins"] += 1 if result == "W" else 0
        all_stats["total_stake"] += stake
        all_stats["total_pnl"] += pnl

    def _build(s):
        bets = s["bets"]
        wins = s["wins"]
        stake = s["total_stake"]
        pnl = s["total_pnl"]
        return {
            "bets": bets,
            "wins": wins,
            "strike_pct": round(wins / bets * 100, 1) if bets else 0.0,
            "total_stake": round(stake, 2),
            "total_pnl": round(pnl, 2),
            "roi_pct": round(pnl / stake * 100, 1) if stake else 0.0,
        }

    out = {k: _build(v) for k, v in strategies.items()}
    out["all"] = _build(all_stats)
    return jsonify({"ok": True, "strategies": _sanitize_json(out)})

@app.route("/api/bankroll-history")
def api_bankroll_history():
    """Return daily cumulative P&L and 7-day rolling average."""
    ledger = load_json("bet_ledger.json", {"bets": []})
    bets = [b for b in ledger.get("bets", []) if b.get("pnl") is not None and b.get("date")]
    from collections import defaultdict
    by_date = defaultdict(lambda: {"daily_pnl": 0.0, "daily_stake": 0.0})
    for b in bets:
        d = str(b.get("date", ""))
        try:
            datetime.strptime(d, "%Y-%m-%d")
        except Exception:
            continue
        by_date[d]["daily_pnl"] += float(b.get("pnl", 0))
        by_date[d]["daily_stake"] += float(b.get("stake", 0))
    dates = sorted(by_date.keys())
    if not dates:
        return jsonify({"ok": True, "series": []})
    series = []
    cum = 0.0
    daily_pnls = []
    for d in dates:
        dp = by_date[d]["daily_pnl"]
        ds = by_date[d]["daily_stake"]
        cum += dp
        daily_pnls.append(dp)
        window = daily_pnls[-7:]
        rolling = sum(window) / len(window) if window else 0.0
        series.append({
            "date": d,
            "daily_pnl": round(dp, 2),
            "cumulative_pnl": round(cum, 2),
            "daily_stake": round(ds, 2),
            "rolling_7d": round(rolling, 2),
        })
    today = date.today().isoformat()
    if today not in by_date:
        series.append({
            "date": today,
            "daily_pnl": 0.0,
            "cumulative_pnl": round(cum, 2),
            "daily_stake": 0.0,
            "rolling_7d": round(rolling, 2),
        })
    return jsonify({"ok": True, "series": _sanitize_json(series)})

@app.route("/api/exposure")
def api_exposure():
    """Return real-time exposure metrics for unsettled bets."""
    raw = _sanitize_json(load_first_json(BETSLIP_CANDIDATES, {}) or {})
    bets = _normalise_betslip(raw).get("bets", [])
    ledger = load_json("bet_ledger.json", {"bets": []})

    seen = set()
    unsettled = []

    # All bets in today's betslip are considered open
    for b in bets:
        key = (str(b.get("horse") or "").lower(), str(b.get("course") or "").lower(), str(b.get("race_time") or ""), str(b.get("bet_type") or "back").lower())
        if key not in seen:
            seen.add(key)
            unsettled.append(b)

    # Ledger bets with missing/unknown result are also open
    for b in ledger.get("bets", []):
        result = str(b.get("result") or "").strip().upper()
        if result in ("W", "L"):
            continue
        key = (str(b.get("horse") or "").lower(), str(b.get("course") or "").lower(), str(b.get("race_time") or ""), str(b.get("bet_type") or "back").lower())
        if key in seen:
            continue
        seen.add(key)
        stake = float(b.get("stake") or 0)
        sp = float(b.get("sp") or 0)
        prob = b.get("prob")
        if prob is None and sp > 1:
            prob = 1.0 / sp
        exp_pnl = b.get("expected_pnl") or b.get("exp_pnl")
        if exp_pnl is None and prob is not None and sp > 1:
            exp_pnl = round(stake * (prob * sp - 1), 2)
        unsettled.append({
            "horse": b.get("horse"),
            "course": b.get("course"),
            "race_time": b.get("race_time"),
            "bet_type": str(b.get("bet_type") or "back").lower(),
            "stake": stake,
            "odds": sp,
            "prob": prob or 0,
            "edge": b.get("edge") or 0,
            "exp_pnl": exp_pnl,
        })

    total_stake_at_risk = sum(float(b.get("stake") or 0) for b in unsettled)
    n_open_bets = len(unsettled)
    expected_pnl = sum(float(b.get("exp_pnl") or 0) for b in unsettled)
    max_loss = total_stake_at_risk
    max_win = sum(float(b.get("stake") or 0) * max(float(b.get("odds") or 0) - 1, 0) for b in unsettled)

    breakdown_by_type = {}
    breakdown_by_course = {}
    next_race = None

    for b in unsettled:
        bt = str(b.get("bet_type") or "back").lower()
        if bt not in breakdown_by_type:
            breakdown_by_type[bt] = {"stake": 0.0, "count": 0, "expected_pnl": 0.0}
        breakdown_by_type[bt]["stake"] += float(b.get("stake") or 0)
        breakdown_by_type[bt]["count"] += 1
        breakdown_by_type[bt]["expected_pnl"] += float(b.get("exp_pnl") or 0)

        c = str(b.get("course") or "Unknown")
        if c not in breakdown_by_course:
            breakdown_by_course[c] = {"stake": 0.0, "count": 0}
        breakdown_by_course[c]["stake"] += float(b.get("stake") or 0)
        breakdown_by_course[c]["count"] += 1

        rt = str(b.get("race_time") or "").strip()
        if rt:
            try:
                if 'T' in rt:
                    dt = datetime.fromisoformat(rt.replace("Z", "+00:00"))
                else:
                    dt = datetime.strptime(rt, "%H:%M").replace(year=date.today().year, month=date.today().month, day=date.today().day, tzinfo=_UTC.utc)
                if _UK_TZ is not None:
                    try:
                        dt = dt.astimezone(_UK_TZ)
                    except Exception:
                        dt = _manual_uk(dt.astimezone(_UTC.utc) if dt.tzinfo else dt.replace(tzinfo=_UTC.utc))
                else:
                    dt = _manual_uk(dt.astimezone(_UTC.utc) if dt.tzinfo else dt.replace(tzinfo=_UTC.utc))
                if next_race is None or dt < next_race:
                    next_race = dt
            except Exception:
                pass

    for bt in breakdown_by_type:
        breakdown_by_type[bt]["stake"] = round(breakdown_by_type[bt]["stake"], 2)
        breakdown_by_type[bt]["expected_pnl"] = round(breakdown_by_type[bt]["expected_pnl"], 2)
    for c in breakdown_by_course:
        breakdown_by_course[c]["stake"] = round(breakdown_by_course[c]["stake"], 2)

    exposure = {
        "total_stake_at_risk": round(total_stake_at_risk, 2),
        "n_open_bets": n_open_bets,
        "expected_pnl": round(expected_pnl, 2),
        "max_loss": round(max_loss, 2),
        "max_win": round(max_win, 2),
        "breakdown_by_type": breakdown_by_type,
        "breakdown_by_course": breakdown_by_course,
        "next_race": next_race.isoformat() if next_race else None,
        "bets": unsettled,
    }
    return jsonify({"ok": True, "exposure": _sanitize_json(exposure)})

@app.route("/api/models")
def api_models():
    """List production model artefacts with real filenames (includes new heads)."""
    model_dir = BASE / "models" / "uk_h3"
    info = {}
    files = [
        # Win head (legacy but still referenced)
        "brain_a.txt",
        # v2 win head (the real primary win head)
        "brain_a_v2.txt", "brain_a_v2_cal.joblib",
        # Handicap head (PROMOTED this session — the slim 100-feature version)
        "brain_a_handicap_v1.txt", "brain_a_handicap_v1_platt.pkl",
        # All-races wide-net head (non-handicap, not traded by default)
        "brain_a_v3_slim_bf.txt", "brain_a_v3_slim_bf_cal.joblib",
        # PLACE head
        "brain_a_place.txt", "brain_a_place_v2.txt", "brain_a_place_v2_cal.joblib",
        # Longshot head
        "brain_a_longshot.txt", "brain_a_longshot_cal.joblib",
        # State files (actual extensions on disk are .joblib, not .pkl)
        "elo_state.joblib", "aptitude_state.joblib", "jt_state.joblib",
        # features + calibration
        "features.json", "calibration_stack.joblib",
    ]
    for f in files:
        p = model_dir / f
        if p.exists():
            mtime = datetime.fromtimestamp(p.stat().st_mtime)
            info[f] = {"exists": True, "size_kb": round(p.stat().st_size/1024, 1), "modified": mtime.strftime("%Y-%m-%d %H:%M")}
        else:
            info[f] = {"exists": False}
    return jsonify(info)


@app.route("/api/baseline")
def api_baseline():
    """H3 baseline metrics loaded from docs/H3_BASELINE.json if present."""
    bl_path = BASE.parents[1] / "docs" / "H3_BASELINE.json"
    bl = None
    if bl_path.exists():
        try:
            with open(bl_path, encoding="utf-8") as f:
                bl = json.load(f)
        except Exception:
            bl = None
    if not bl:
        bl = {
            "val_runners": 71811, "val_races": 8103,
            "win":   {"auc": 0.7884, "log_loss": 1.7416, "brier": 0.0940, "top1_pct": 35.49, "ece": 0.0111},
            "place": {"auc": 0.7723, "log_loss": 0.0902, "brier": 0.2596, "top3_mrr": 1.0,    "ece": 0.0665},
            "market_win": {"top1_pct": 33.69, "ece": 0.0188},
            "disagreement_edge_pp": 8.24,
        }
    return jsonify(bl)


@app.route("/api/whatsapp/status")
def api_whatsapp_status():
    return jsonify({
        "configured": bool(os.environ.get("WHATSAPP_TOKEN")
                           and os.environ.get("WHATSAPP_PHONE_ID")
                           and os.environ.get("WHATSAPP_RECIPIENT")),
    })


@app.route("/api/course-performance")
def api_course_performance():
    ledger = load_json("bet_ledger.json", {"bets": []})
    bets = ledger.get("bets", [])
    raw = defaultdict(lambda: {"display": None, "bets": 0, "wins": 0, "total_stake": 0.0, "total_pnl": 0.0, "edges": [], "form": []})

    sorted_bets = []
    for b in bets:
        date_val = b.get("date") or ""
        sorted_bets.append((date_val, b))
    sorted_bets.sort(key=lambda x: x[0])

    for _, b in sorted_bets:
        res = b.get("result")
        if res not in ("W", "L"):
            continue
        course_raw = str(b.get("course") or "").strip()
        if not course_raw:
            course_raw = "Unknown"
        course_key = course_raw.lower()
        if raw[course_key]["display"] is None:
            raw[course_key]["display"] = course_raw
        raw[course_key]["bets"] += 1
        raw[course_key]["total_stake"] += float(b.get("stake") or 0)
        raw[course_key]["total_pnl"] += float(b.get("pnl") or 0)
        if res == "W":
            raw[course_key]["wins"] += 1
        edge = b.get("edge")
        if edge is not None:
            try:
                e = float(edge)
                raw[course_key]["edges"].append(e)
            except (TypeError, ValueError):
                pass
        raw[course_key]["form"].append(res)

    courses = []
    for key, data in raw.items():
        n_bets = data["bets"]
        if n_bets == 0:
            continue
        wins = data["wins"]
        strike_pct = (wins / n_bets * 100) if n_bets else 0.0
        total_stake = data["total_stake"]
        total_pnl = data["total_pnl"]
        roi_pct = (total_pnl / total_stake * 100) if total_stake else 0.0
        avg_edge = (sum(data["edges"]) / len(data["edges"])) if data["edges"] else 0.0
        recent_form = " ".join(data["form"][-5:]) if data["form"] else ""
        courses.append({
            "course": data["display"] or key.title(),
            "bets": n_bets,
            "wins": wins,
            "strike_pct": round(strike_pct, 2),
            "total_stake": round(total_stake, 2),
            "total_pnl": round(total_pnl, 2),
            "roi_pct": round(roi_pct, 2),
            "avg_edge": round(avg_edge, 2),
            "recent_form": recent_form,
        })

    courses.sort(key=lambda x: x["total_pnl"], reverse=True)
    return jsonify(_sanitize_json({"ok": True, "courses": courses}))


@app.route("/api/course-bias")
def api_course_bias():
    ledger = load_json("bet_ledger.json", {"bets": []})
    bets = ledger.get("bets", [])
    raw = defaultdict(lambda: {"display": None, "bets": 0, "wins": 0, "total_stake": 0.0, "total_pnl": 0.0, "edges": []})

    for b in bets:
        res = b.get("result")
        if res not in ("W", "L"):
            continue
        pnl = b.get("pnl")
        if pnl is None:
            continue
        course_raw = str(b.get("course") or "").strip()
        if not course_raw:
            course_raw = "Unknown"
        course_key = course_raw.lower()
        if raw[course_key]["display"] is None:
            raw[course_key]["display"] = course_raw
        raw[course_key]["bets"] += 1
        if res == "W":
            raw[course_key]["wins"] += 1
        raw[course_key]["total_stake"] += float(b.get("stake") or 0)
        raw[course_key]["total_pnl"] += float(pnl)
        edge = b.get("edge")
        if edge is not None:
            try:
                e = float(edge)
                if abs(e) <= 1:
                    e = e * 100
                raw[course_key]["edges"].append(e)
            except (TypeError, ValueError):
                pass

    biases = []
    for key, data in raw.items():
        n_bets = data["bets"]
        if n_bets < 3:
            continue
        wins = data["wins"]
        strike_pct = (wins / n_bets * 100) if n_bets else 0.0
        total_stake = data["total_stake"]
        total_pnl = data["total_pnl"]
        actual_roi = (total_pnl / total_stake * 100) if total_stake else 0.0
        avg_edge = (sum(data["edges"]) / len(data["edges"])) if data["edges"] else 0.0
        expected_roi = avg_edge
        bias = actual_roi - expected_roi
        biases.append({
            "course": data["display"] or key.title(),
            "bets": n_bets,
            "wins": wins,
            "strike_pct": round(strike_pct, 2),
            "avg_edge": round(avg_edge, 2),
            "actual_roi": round(actual_roi, 2),
            "expected_roi": round(expected_roi, 2),
            "bias": round(bias, 2),
        })

    biases.sort(key=lambda x: abs(x["bias"]), reverse=True)
    return jsonify(_sanitize_json({"ok": True, "biases": biases}))


@app.route("/api/stable-money/top-today")
def api_stable_money_top_today():
    """Return top-10 horses by stable_money_score for today's races.

    Loads today's predictions JSON, joins with v3_stable_money_score.parquet on
    (race_id, horse_norm), returns top-10 sorted by stable_money_score desc.

    PAPER DISPLAY ONLY. stable_money_score_v1 verdict = UNDERPOWERED_BIASED.
    Not used for bet sizing.

    Returns:
      {
        "as_of": "<ISO timestamp>",
        "verdict": "UNDERPOWERED_BIASED",
        "paper_display_only": true,
        "top10": [ { race_id, course, off, horse, stable_money_score,
                     steam_component, stable_conf_component, ... } ]
      }
      OR {"error": "no coverage"} if parquet doesn't cover today's races.
    """
    import re as _re
    _CO_RE_LCL = _re.compile(r"\s*\(\s*[A-Za-z]{2,4}\s*\)\s*$")
    def _norm_local(s):
        if not isinstance(s, str): return ""
        return _CO_RE_LCL.sub("", s).strip().lower()

    SCORE_PATH = BASE / "data" / "_cache" / "v3_stable_money_score.parquet"
    if not SCORE_PATH.exists():
        return jsonify({"error": "no coverage", "reason": "v3_stable_money_score.parquet not built"})

    try:
        import pandas as pd
    except ImportError:
        return jsonify({"error": "pandas not available"})

    # Load today's predictions
    preds_raw = load_first_json(PREDS_CANDIDATES, {}) or {}
    if not preds_raw or "races" not in preds_raw:
        return jsonify({"error": "no coverage", "reason": "predictions file empty or missing"})

    races = preds_raw.get("races", [])
    if not races:
        return jsonify({"error": "no coverage", "reason": "no races in predictions today"})

    # Build runner rows from predictions
    rows = []
    for race in races:
        rid = str(race.get("race_id", ""))
        course = race.get("course", "")
        off = race.get("off") or race.get("race_time", "")
        for runner in race.get("runners", []):
            horse = runner.get("horse", "")
            rows.append({
                "race_id": rid,
                "course": course,
                "off": off,
                "horse": horse,
                "horse_norm": _norm_local(horse),
                "jockey": runner.get("jockey", ""),
                "trainer": runner.get("trainer", ""),
                "sp_decimal": runner.get("sp_decimal"),
                "prob_h3": runner.get("prob_h3"),
            })

    if not rows:
        return jsonify({"error": "no coverage", "reason": "no runners found in predictions"})

    df_today = pd.DataFrame(rows)
    df_today["race_id"] = df_today["race_id"].astype("string")
    df_today["horse_norm"] = df_today["horse_norm"].astype("string")

    # Load score parquet
    try:
        scores = pd.read_parquet(SCORE_PATH,
                                 columns=["race_id", "horse_norm", "stable_money_score",
                                          "steam_component", "stable_conf_component",
                                          "liquidity_ok_bool"])
        scores["race_id"] = scores["race_id"].astype("string")
        scores["horse_norm"] = scores["horse_norm"].astype("string")
    except Exception as e:
        return jsonify({"error": "no coverage", "reason": f"parquet read failed: {e}"})

    # Join
    merged = df_today.merge(scores, on=["race_id", "horse_norm"], how="left")
    merged["stable_money_score"] = merged["stable_money_score"].fillna(0.0)
    merged["steam_component"] = merged["steam_component"].fillna(0.0)
    merged["stable_conf_component"] = merged["stable_conf_component"].fillna(0.0)
    merged["liquidity_ok_bool"] = merged["liquidity_ok_bool"].fillna(False)

    # Check coverage: how many horses have actual scores (non-zero)
    covered = merged[merged["stable_money_score"] > 0]
    if len(covered) == 0:
        return jsonify({"error": "no coverage",
                        "reason": "today's race_ids not found in v3_stable_money_score.parquet. "
                                  "Run build_stable_money_score.py to refresh."})

    # Top-10 by score
    top10 = merged.sort_values("stable_money_score", ascending=False).head(10)
    result_rows = []
    for _, row in top10.iterrows():
        result_rows.append({
            "race_id": str(row["race_id"]),
            "course": str(row["course"]),
            "off": str(row["off"]),
            "horse": str(row["horse"]),
            "jockey": str(row["jockey"]),
            "trainer": str(row["trainer"]),
            "sp_decimal": float(row["sp_decimal"]) if pd.notna(row["sp_decimal"]) else None,
            "prob_h3": float(row["prob_h3"]) if pd.notna(row.get("prob_h3")) else None,
            "stable_money_score": round(float(row["stable_money_score"]), 4),
            "steam_component": round(float(row["steam_component"]), 4),
            "stable_conf_component": round(float(row["stable_conf_component"]), 4),
            "liquidity_ok": bool(row["liquidity_ok_bool"]),
        })

    return jsonify({
        "as_of": preds_raw.get("generated", "unknown"),
        "verdict": "UNDERPOWERED_BIASED",
        "paper_display_only": True,
        "coverage_note": (
            "Signal validated on 2025 hold-out but betfair promo data has severe coverage "
            "bias. Pair accuracy within covered runners: 0.417 (below 0.50 random). "
            "Display only, not used for bet sizing."
        ),
        "n_runners_with_scores": int(len(covered)),
        "top10": result_rows,
    })


def _build_pdf_bytes():
    """Generate today's betslip + race-card PDF. Installs reportlab on demand."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                        Table, TableStyle, PageBreak, KeepTogether)
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "reportlab"], stdout=subprocess.DEVNULL)
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                        Table, TableStyle, PageBreak, KeepTogether)

    betslip = _normalise_betslip(load_first_json(BETSLIP_CANDIDATES, {}) or {})
    preds = _normalise_predictions(load_first_json(PREDS_CANDIDATES, {}) or {})
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14*mm, rightMargin=14*mm,
                            topMargin=14*mm, bottomMargin=16*mm)
    styles = getSampleStyleSheet()
    story = []
    T = PDF_THEME  # shorthand
    now_uk = _now_uk()
    today_s = now_uk.strftime("%d %B %Y")
    tz_label = now_uk.strftime('%Z') or 'BST'

    # ── Shared styles (investor tear-sheet palette) ──────────────────────
    title_s = ParagraphStyle(
        name='pdf_title', parent=styles['Normal'],
        fontName=T["font_bold"], fontSize=T["title_sz"],
        textColor=colors.HexColor(T["navy_dark"]),
        spaceAfter=2, leading=T["title_sz"]+2)
    subhead_s = ParagraphStyle(
        name='pdf_subhead', parent=styles['Normal'],
        fontName=T["font"], fontSize=T["sub_sz"]-0.5,
        textColor=colors.HexColor(T["text_muted"]),
        spaceAfter=6, leading=T["sub_sz"]+1)
    section_s = ParagraphStyle(
        name='pdf_section', parent=styles['Normal'],
        fontName=T["font_bold"], fontSize=T["section_sz"],
        textColor=colors.HexColor(T["navy_dark"]),
        spaceBefore=4, spaceAfter=3, leading=T["section_sz"]+2)
    stat_s = ParagraphStyle(
        name='pdf_stats', parent=styles['Normal'],
        fontName=T["font"], fontSize=T["sub_sz"],
        textColor=colors.HexColor(T["text_body"]),
        spaceAfter=4)
    cell_s = ParagraphStyle(
        name='pdf_cell', parent=styles['Normal'],
        fontName=T["font"], fontSize=T["body_sz"],
        leading=T["body_sz"]+1.5, wordWrap='CJK',
        textColor=colors.HexColor(T["text_body"]),
        spaceBefore=0, spaceAfter=0)
    small_s = ParagraphStyle(
        name='pdf_small', parent=styles['Normal'],
        fontName=T["font"], fontSize=T["small_sz"],
        textColor=colors.HexColor(T["text_muted"]),
        leading=T["small_sz"]+1.5, alignment=1)
    white_bold_s = ParagraphStyle(
        name='white_bold', parent=styles['Normal'],
        fontName=T["font_bold"], fontSize=T["sub_sz"],
        textColor=colors.white, leading=T["sub_sz"]+2)
    card_body_s = ParagraphStyle(
        name='card_body', parent=styles['Normal'],
        fontName=T["font"], fontSize=T["body_sz"]+0.5,
        textColor=colors.HexColor(T["text_body"]),
        leading=T["body_sz"]+2.5, spaceAfter=3)
    card_meta_s = ParagraphStyle(
        name='card_meta', parent=styles['Normal'],
        fontName=T["font"], fontSize=T["small_sz"],
        textColor=colors.HexColor(T["text_muted"]),
        leading=T["small_sz"]+2, spaceAfter=0)

    def _themed_style(n_header_rows=1, n_cols=None):
        """Return a TableStyle list for an investor-grade table.
        - Row 0..n_header_rows-1 = navy header with white bold text.
        - Remaining rows = zebra-striped body with soft grey grid lines.
        """
        s = [
            # Header
            ("BACKGROUND", (0,0), (-1,n_header_rows-1), colors.HexColor(T["navy"])),
            ("TEXTCOLOR",  (0,0), (-1,n_header_rows-1), colors.white),
            ("FONTNAME",   (0,0), (-1,n_header_rows-1), T["font_bold"]),
            ("FONTSIZE",   (0,0), (-1,n_header_rows-1), T["header_sz"]),
            ("ALIGN",      (0,0), (-1,n_header_rows-1), "CENTER"),
            ("VALIGN",     (0,0), (-1,n_header_rows-1), "MIDDLE"),
            ("TOPPADDING",    (0,0), (-1,n_header_rows-1), T["row_pad"]+1),
            ("BOTTOMPADDING", (0,0), (-1,n_header_rows-1), T["row_pad"]+1),
            ("LEFTPADDING",   (0,0), (-1,-1), T["col_pad"]),
            ("RIGHTPADDING",  (0,0), (-1,-1), T["col_pad"]),
            # Body
            ("FONTNAME", (0,n_header_rows), (-1,-1), T["font"]),
            ("FONTSIZE", (0,n_header_rows), (-1,-1), T["body_sz"]),
            ("TEXTCOLOR",(0,n_header_rows), (-1,-1), colors.HexColor(T["text_body"])),
            ("VALIGN",   (0,n_header_rows), (-1,-1), "MIDDLE"),
            ("TOPPADDING",    (0,n_header_rows), (-1,-1), T["row_pad"]),
            ("BOTTOMPADDING", (0,n_header_rows), (-1,-1), T["row_pad"]),
            ("ROWBACKGROUNDS",(0,n_header_rows), (-1,-1),
                [colors.white, colors.HexColor(T["grey_soft"])]),
            ("GRID",(0,0),(-1,-1), T["line_w"], colors.HexColor(T["grey_line"])),
            ("LINEBELOW",(0,n_header_rows-1),(-1,n_header_rows-1),
                0.8, colors.HexColor(T["amber"])),  # amber accent rule under header
        ]
        return s

    # ── TITLE BLOCK ─────────────────────────────────────────────────────────────
    story.append(Paragraph("ABIS QUANT FUND", title_s))
    story.append(Table([[""]], colWidths=[180*mm], rowHeights=[1.2*mm],
        style=TableStyle([
            ("BACKGROUND", (0,0), (-1,-1), colors.HexColor(T["amber"])),
        ])))
    story.append(Spacer(1, 1.5*mm))
    story.append(Paragraph(
        f"Daily Betting Tear-Sheet &middot; {today_s} &middot; "
        f"Phase {betslip.get('phase', 0)} &middot; H3 Brain &middot; {now_uk.strftime('%H:%M')} {tz_label}",
        subhead_s))

    bets = betslip.get("bets", [])
    n_bets = len(bets)
    tot_stake = sum(float(b.get('stake') or 0) for b in bets)
    tot_exp = sum(float(b.get('exp_pnl') or 0) for b in bets)
    exp_colour = T["green"] if tot_exp >= 0 else T["red"]

    # ── KPI RIBBON ──────────────────────────────────────────────────────────────
    kpi_val_style = ParagraphStyle(name='kpi_v', parent=styles['Normal'],
        fontName=T["font_bold"], fontSize=16, textColor=colors.HexColor(T["navy_dark"]), alignment=1)
    kpi_lab_style = ParagraphStyle(name='kpi_l', parent=styles['Normal'],
        fontName=T["font"], fontSize=7, textColor=colors.HexColor(T["text_muted"]), alignment=1)
    kpi_rows = [[
        Paragraph(str(n_bets), kpi_val_style),
        Paragraph(f"£{tot_stake:.2f}", kpi_val_style),
        Paragraph(f"<font color='{exp_colour}'>£{tot_exp:+.2f}</font>", kpi_val_style),
        Paragraph(f"£{betslip.get('bankroll', 0):.2f}", kpi_val_style),
        Paragraph(f"{now_uk.strftime('%H:%M')}", kpi_val_style),
    ], [
        Paragraph("BETS TODAY", kpi_lab_style),
        Paragraph("TOTAL STAKE", kpi_lab_style),
        Paragraph("EXPECTED P&amp;L", kpi_lab_style),
        Paragraph("BANKROLL", kpi_lab_style),
        Paragraph("GENERATED (UK)", kpi_lab_style),
    ]]
    kpi = Table(kpi_rows, colWidths=[36*mm]*5, hAlign="LEFT")
    kpi.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,-1), colors.HexColor(T["ivory"])),
        ("BOX", (0,0), (-1,-1), T["box_w"], colors.HexColor(T["navy"])),
        ("LINEAFTER", (0,0), (-2,-1), T["line_w"], colors.HexColor(T["grey_line"])),
        ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
        ("ALIGN", (0,0), (-1,-1), "CENTER"),
        ("TOPPADDING", (0,0), (-1,0), 10),
        ("BOTTOMPADDING", (0,0), (-1,0), 2),
        ("TOPPADDING", (0,1), (-1,1), 2),
        ("BOTTOMPADDING", (0,1), (-1,1), 8),
    ]))
    story.append(kpi)
    story.append(Spacer(1, 6*mm))

    # Load raw betslip once so it's available for both bets and preds sections
    raw_betslip = load_first_json(BETSLIP_CANDIDATES, {}) or {}

    if bets:
        # ── Main bets table ──────────────────────────────────────────────
        story.append(Paragraph("Today's Positions", section_s))
        # NOTE: use plain strings for header cells so the TableStyle's
        # white-on-navy formatting applies. Wrapping in Paragraph(cell_s)
        # forces the black body-text colour → invisible on navy.
        rows = [[
            "Race (UK Time · Course)",
            "Horse",
            "Type", "Odds", "Model", "Market", "Edge", "Stake",
        ]]
        for b in bets:
            model_pct = f"{(b.get('prob') or 0) * 100:.0f}%"
            mkt_pct   = f"{(b.get('market_prob') or 0) * 100:.0f}%" if b.get('market_prob') else "—"
            race_time = str(b.get('race_time','') or '').strip()
            course    = str(b.get('course','')    or '').strip()
            race_txt  = f"{race_time}  {course}".strip()
            horse_txt = str(b.get('horse','') or '')
            edge_val  = float(b.get('edge', 0) or 0)
            edge_col  = T["green"] if edge_val > 0 else T["red"]
            bt_label = str(b.get("bet_type", "")).upper().replace("_", " ")
            rows.append([
                Paragraph(race_txt, cell_s),
                Paragraph(horse_txt, cell_s),
                bt_label,
                f"{b.get('odds', '')}",
                model_pct, mkt_pct,
                Paragraph(f"<font color='{edge_col}'>{edge_val:+.1f}%</font>", cell_s),
                f"£{b.get('stake', 0):.2f}",
            ])
        t = Table(rows, repeatRows=1,
                  colWidths=[32*mm, 38*mm, 22*mm, 14*mm, 14*mm, 14*mm, 14*mm, 14*mm])
        t.setStyle(TableStyle(_themed_style(n_header_rows=1) + [
            ("ALIGN", (2,1), (-1,-1), "CENTER"),
            ("ALIGN", (0,1), (1,-1), "LEFT"),
        ]))
        story.append(t)
        story.append(Spacer(1, 5*mm))

        # ── ACCUMULATORS right under the picks table (paper-only) ──────────
        # Chris asked for the accumulator list to be immediately under the
        # picks. Rationale for each leg is synthesized from the raw betslip.
        try:
            if _acc_live is not None:
                _live = _acc_live(stake=1.0, max_legs=6)
                _by_prob = (_live.get("display") or {}).get("by_prob") or {}
                _raw_betslip_early = load_first_json(BETSLIP_CANDIDATES, {}) or {}
                _raw_by_key_acc = {
                    f"{str(_b.get('race_id','')):s}|{str(_b.get('horse','')).strip().lower()}": _b
                    for _b in (_raw_betslip_early.get("bets", []) or [])
                }
                def _leg_reason_inline(leg):
                    hname = str(leg.get("horse", "?"))
                    raw_ = None
                    for rk, rv in _raw_by_key_acc.items():
                        if rk.endswith("|" + hname.strip().lower()):
                            raw_ = rv; break
                    if raw_ is None:
                        return f"{hname} @{leg.get('sp','?')}"
                    bt_ = str(raw_.get("bet_type", "back")).upper()
                    if bt_ == "PLACE":
                        mo_ = raw_.get("place_odds") or raw_.get("odds") or 0
                        mp_ = raw_.get("prob_place") or raw_.get("prob") or 0
                    elif bt_ == "LONGSHOT":
                        mo_ = raw_.get("odds") or raw_.get("back_price") or 0
                        mp_ = raw_.get("prob") or 0
                    else:
                        mo_ = raw_.get("back_price") or raw_.get("odds") or 0
                        mp_ = raw_.get("prob_h3") or raw_.get("prob") or 0
                    e_ = raw_.get("edge")
                    e_pp = float(e_)*100 if e_ is not None and abs(float(e_))<=1 else float(e_ or 0)
                    return f"{hname} {bt_.lower()} @{mo_} (model {mp_*100:.1f}%, edge {e_pp:+.1f}pp)"

                if _by_prob:
                    story.append(Paragraph("Accumulators (Paper, Ranked by Landing Probability)", section_s))
                    story.append(Paragraph(
                        f"Auto-built from today's {_live.get('n_bets',0)}-bet slip. "
                        f"{_live.get('n_accs',0)} combinations enumerated. Paper-only — not placed. "
                        f"Each accumulator below lists its legs with horse, bet type, "
                        f"odds, model probability, and edge.",
                        subhead_s))

                    def _leg_row(l):
                        """Return a list of cells for one leg row inside the acc table."""
                        hname = str(l.get("horse", "?"))
                        raw_ = None
                        for rk, rv in _raw_by_key_acc.items():
                            if rk.endswith("|" + hname.strip().lower()):
                                raw_ = rv; break
                        if raw_ is None:
                            return [Paragraph(hname, cell_s), "—",
                                    f"{l.get('sp','?')}", "—", "—"]
                        bt_ = str(raw_.get("bet_type", "back")).upper()
                        if bt_ == "PLACE":
                            mo_ = raw_.get("place_odds") or raw_.get("odds") or 0
                            mp_ = raw_.get("prob_place") or raw_.get("prob") or 0
                        elif bt_ == "LONGSHOT":
                            mo_ = raw_.get("odds") or raw_.get("back_price") or 0
                            mp_ = raw_.get("prob") or 0
                        else:
                            mo_ = raw_.get("back_price") or raw_.get("odds") or 0
                            mp_ = raw_.get("prob_h3") or raw_.get("prob") or 0
                        e_ = raw_.get("edge")
                        e_pp = float(e_)*100 if e_ is not None and abs(float(e_))<=1 else float(e_ or 0)
                        try: _odds_txt = f"{float(mo_):.2f}"
                        except Exception: _odds_txt = str(mo_)
                        edge_col = T["green"] if e_pp > 0 else T["red"]
                        return [
                            Paragraph(hname, cell_s),
                            bt_.lower().replace("_", " "),
                            _odds_txt,
                            f"{mp_*100:.1f}%",
                            Paragraph(f"<font color='{edge_col}'>{e_pp:+.1f}pp</font>", cell_s),
                        ]

                    # Column widths total 162mm (fits page margin)
                    _acc_col_widths = [10*mm, 60*mm, 24*mm, 18*mm, 22*mm, 28*mm]

                    # Import KeepTogether to stop single combos from splitting
                    # across a page boundary (the root cause of the "fragmented"
                    # look Chris kept seeing).
                    from reportlab.platypus import KeepTogether

                    for _nlegs in sorted(_by_prob.keys(), key=lambda x: int(x)):
                        _items = (_by_prob[_nlegs] or [])[:3]
                        if not _items: continue
                        story.append(Paragraph(
                            f"{_nlegs}-Leg Accumulators (Top 3 by Landing Probability)",
                            ParagraphStyle(name=f"acc_h_top_{_nlegs}",
                                           parent=section_s, fontSize=T["sub_sz"]+0.5,
                                           spaceBefore=5, spaceAfter=3)))

                        for _i, _a in enumerate(_items, 1):
                            _legs_list = _a.get("legs") or []
                            _legs_str = " + ".join(l.get("horse", "?") for l in _legs_list)
                            _combined = f"{_a.get('combined_odds',0):.2f}x"
                            _land = f"{(_a.get('joint_prob_model',0)*100):.2f}% land"
                            _profit_val = _a.get('potential_profit_gbp',0)
                            # Use amber on navy bar (high contrast) — profit
                            # values in the accumulator summary are always positive.
                            _profit = (f"<font color='{T['amber']}'><b>£{_profit_val:+.2f}</b>"
                                       "</font>")

                            # Summary row (spans all cols) — navy bar with white
                            # text for combo name, amber for the profit stat
                            _summary_para = Paragraph(
                                f"<font color='white'><b>#{_i}. {_legs_str}</b> "
                                f"&nbsp;&nbsp;&nbsp; {_combined} &nbsp; {_land} "
                                f"&nbsp; {_profit}</font>",
                                ParagraphStyle(name=f"acc_sum_{_nlegs}_{_i}",
                                               parent=cell_s,
                                               fontName=T["font_bold"],
                                               fontSize=T["header_sz"]+0.5,
                                               textColor=colors.white,
                                               leading=T["header_sz"]+3))
                            _rows = [
                                [_summary_para, "", "", "", "", ""],
                                ["#", "Horse", "Bet Type", "Odds", "Model", "Edge"],
                            ]
                            for _j, _l in enumerate(_legs_list, 1):
                                _rows.append([str(_j)] + _leg_row(_l))

                            _tt = Table(_rows, colWidths=_acc_col_widths, hAlign="LEFT")
                            _tt.setStyle(TableStyle([
                                # Row 0 — summary (navy bar spans full width)
                                ("SPAN", (0,0), (-1,0)),
                                ("BACKGROUND", (0,0), (-1,0), colors.HexColor(T["navy"])),
                                ("LEFTPADDING", (0,0), (-1,0), 8),
                                ("RIGHTPADDING", (0,0), (-1,0), 8),
                                ("TOPPADDING", (0,0), (-1,0), 5),
                                ("BOTTOMPADDING", (0,0), (-1,0), 5),
                                ("LINEBELOW", (0,0), (-1,0),
                                    1.0, colors.HexColor(T["amber"])),
                                # Row 1 — column header (amber-soft highlight)
                                ("BACKGROUND", (0,1), (-1,1), colors.HexColor(T["amber_soft"])),
                                ("FONTNAME", (0,1), (-1,1), T["font_bold"]),
                                ("FONTSIZE", (0,1), (-1,1), T["small_sz"]+0.5),
                                ("TEXTCOLOR", (0,1), (-1,1), colors.HexColor(T["navy_dark"])),
                                ("ALIGN", (0,1), (-1,1), "CENTER"),
                                # Leg rows
                                ("FONTSIZE", (0,2), (-1,-1), T["body_sz"]),
                                ("TEXTCOLOR", (0,2), (-1,-1), colors.HexColor(T["text_body"])),
                                ("VALIGN", (0,0), (-1,-1), "MIDDLE"),
                                ("ALIGN", (0,2), (0,-1), "CENTER"),
                                ("ALIGN", (2,2), (-1,-1), "CENTER"),
                                ("ALIGN", (1,2), (1,-1), "LEFT"),
                                ("ROWBACKGROUNDS", (0,2), (-1,-1),
                                    [colors.white, colors.HexColor(T["grey_soft"])]),
                                # Borders
                                ("GRID", (0,1), (-1,-1), T["line_w"],
                                    colors.HexColor(T["grey_line"])),
                                ("BOX", (0,0), (-1,-1), T["box_w"],
                                    colors.HexColor(T["navy"])),
                                ("TOPPADDING", (0,1), (-1,-1), 4),
                                ("BOTTOMPADDING", (0,1), (-1,-1), 4),
                                ("LEFTPADDING", (0,1), (-1,-1), T["col_pad"]),
                                ("RIGHTPADDING", (0,1), (-1,-1), T["col_pad"]),
                            ]))
                            # Wrap in KeepTogether so combo never splits across pages
                            story.append(KeepTogether([_tt, Spacer(1, 2.5*mm)]))
                        story.append(Spacer(1, 1.5*mm))
                    story.append(Spacer(1, 4*mm))
        except Exception as _acc_e_top:
            story.append(Paragraph(
                f"<i>[accumulators section skipped: {type(_acc_e_top).__name__}: {_acc_e_top}]</i>",
                ParagraphStyle(name="acc_err_top", parent=styles["Normal"],
                               fontSize=7, textColor=colors.red)))

        # ── PER-RACE WRITTEN FORECASTS (every model speaks) ────────────────
        # Read today's race_forecasts/<date>.jsonl (built by forecast_builder.py
        # during the pipeline). One block per race we bet on; shows market view,
        # handicap-head view, place-head view, longshot view, our bet(s), and
        # expected race dynamics. This is the calibration corpus.
        try:
            from datetime import datetime as _dt
            _today = _dt.now().strftime("%Y-%m-%d")
            _fc_file = BASE / "predictions" / "race_forecasts" / f"{_today}.jsonl"
            if _fc_file.exists():
                _forecasts = []
                for line in _fc_file.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if not line: continue
                    try: _forecasts.append(json.loads(line))
                    except Exception: pass
                if _forecasts:
                    story.append(Paragraph("Per-Race Forecast (Every Model's Voice)", section_s))
                    story.append(Paragraph(
                        "For every race we're betting today, each specialist model "
                        "(handicap win, place, longshot) writes its view. This is "
                        "our calibration corpus: post-settlement we compare these "
                        "pre-race forecasts with actual outcomes to measure each "
                        "model's accuracy and edge decay over time. Times in UK local (BST/GMT).",
                        subhead_s))
                    for _fc in _forecasts:
                        rh = _fc.get("race_header", {}) or {}
                        story.append(Paragraph(
                            f"{rh.get('off','?')} &nbsp;·&nbsp; {rh.get('course','?')} "
                            f"&nbsp;·&nbsp; <font size=8 color='{T['text_muted']}'>"
                            f"{rh.get('n_runners','?')} runners · {rh.get('surface','?')}"
                            f"</font>",
                            ParagraphStyle(name="fc_h", parent=styles["Normal"],
                                           fontName=T["font_bold"],
                                           fontSize=T["sub_sz"],
                                           spaceBefore=6, spaceAfter=2,
                                           textColor=colors.HexColor(T["navy_dark"]))))
                        narrative = _fc.get("narrative") or ""
                        story.append(Paragraph(
                            narrative,
                            ParagraphStyle(name="fc_body", parent=styles["Normal"],
                                           fontName=T["font"],
                                           fontSize=T["body_sz"]+0.5,
                                           textColor=colors.HexColor(T["text_body"]),
                                           backColor=colors.HexColor(T["ivory"]),
                                           borderColor=colors.HexColor(T["amber"]),
                                           borderWidth=0.5,
                                           borderPadding=6,
                                           leftIndent=0, rightIndent=0,
                                           spaceAfter=5,
                                           leading=T["body_sz"]+2.5)))
        except Exception as _fc_e:
            story.append(Paragraph(
                f"<i>[per-race forecast section skipped: {type(_fc_e).__name__}: {_fc_e}]</i>",
                ParagraphStyle(name="fc_err", parent=styles["Normal"],
                               fontSize=7, textColor=colors.red)))

        # ── SELECTION RATIONALE ─────────────────────────────────────────────────
        # Structured bet cards: probability breakdown, ratings, narrative, meta.
        story.append(Paragraph("Selection Rationale", section_s))
        story.append(Paragraph(
            "Each card shows the model's probability vs. the bookmaker's implied "
            "probability, percentile-ranked star ratings, and the specialist head "
            "that selected the runner. Stars are globally calibrated: horse stars "
            "blend Elo + Official Rating percentiles over 592k UK flat runners; "
            "jockey/trainer stars are career strike-rate percentiles.",
            subhead_s))
        story.append(Spacer(1, 3*mm))

        # Pull star ratings + head_used / signals from predictions
        thr, jt = _load_star_thresholds()
        jockey_wr = (jt or {}).get("jockey_wr", {}) if jt else {}
        trainer_wr = (jt or {}).get("trainer_wr", {}) if jt else {}
        pj = {}
        try:
            p = BASE / "predictions" / "uk_h3_predictions.json"
            if p.exists(): pj = json.loads(p.read_text(encoding="utf-8"))
        except Exception: pass
        pred_lookup = {}
        for race in pj.get("races", []):
            rid = str(race.get("race_id",""))
            rname = str(race.get("race_name","")).strip()
            for r in race.get("runners", []):
                k = f"{rid}|{str(r.get('horse','')).strip().lower()}"
                pred_lookup[k] = {**r, "race_name": rname}

        # Build keyed lookup for PLACE-specific odds in the rationale cards
        raw_bets_by_key = {
            f"{str(b.get('race_id','')):s}|{str(b.get('horse','')).strip().lower()}": b
            for b in (raw_betslip.get("bets", []) or [])
        }
        star_str = lambda n: ("★" * n + "☆" * (5-n)) if n > 0 else "—"

        for b in bets:
            horse = str(b.get("horse",""))
            rid = str(b.get("race_id",""))
            k = f"{rid}|{horse.strip().lower()}"
            pred = pred_lookup.get(k, {})
            raw = raw_bets_by_key.get(k, {})
            bet_type = str(b.get('bet_type','')).upper()
            # Read the SAME numbers the betslip JSON stored
            if bet_type == "PLACE":
                market_odds = raw.get("place_odds") or b.get("odds") or 0
                model_prob = raw.get("prob_place") or b.get("prob") or 0
            elif bet_type == "LONGSHOT":
                market_odds = raw.get("odds") or b.get("odds") or 0
                model_prob = raw.get("prob") or b.get("prob") or 0
            else:  # BACK
                market_odds = raw.get("back_price") or b.get("odds") or 0
                model_prob = raw.get("prob_h3") or b.get("prob") or 0
            odds = float(market_odds or 0)
            stake = b.get('stake') or 0
            model_p = float(model_prob) * 100 if model_prob else 0
            stored_mkt = raw.get('market_prob')
            if stored_mkt is not None:
                book_p = float(stored_mkt) * 100
            elif odds > 1.01:
                book_p = (1.0 / odds) * 100
            else:
                book_p = 0
            stored_edge = raw.get('edge')
            if stored_edge is not None:
                edge = float(stored_edge) * 100 if abs(float(stored_edge)) <= 1 else float(stored_edge)
            else:
                edge = model_p - book_p
            race_name = pred.get('race_name','')
            is_handicap = "handicap" in race_name.lower()
            head_used = pred.get('head_used','')
            jockey_name = str(b.get('jockey') or pred.get('jockey','')).strip()
            trainer_name = str(b.get('trainer') or pred.get('trainer','')).strip()

            # Star computations — real percentiles
            horse_elo = pred.get('horse_elo')
            or_num = pred.get('or_num')
            horse_stars = 3
            if thr:
                elo_s = _stars_from_quintile(horse_elo, thr["horse_elo_q"]) if horse_elo else 3
                or_s = _stars_from_quintile(or_num, thr["or_num_q"]) if or_num else 3
                horse_stars = max(1, min(5, int(round(0.6*elo_s + 0.4*or_s))))
            j_wr = jockey_wr.get(jockey_name)
            j_stars = _stars_from_quintile(j_wr, thr["jockey_wr_q"]) if thr and j_wr else 0
            t_wr = trainer_wr.get(trainer_name)
            t_stars = _stars_from_quintile(t_wr, thr["trainer_wr_q"]) if thr and t_wr else 0
            n_tipsters = int(pred.get('n_tipsters_agree', 0) or 0)

            # ── Build the bet card ─────────────────────────────────────────────
            time_course = f"{str(b.get('race_time',''))} · {str(b.get('course',''))}".strip(" ·")
            edge_col = T["green"] if edge > 0 else T["red"]

            # Header row
            header_txt = (
                f"<b>{horse}</b> &nbsp;&nbsp; {time_course} &nbsp;&nbsp; "
                f"{bet_type} @ {odds:.2f} &nbsp;&nbsp; Stake £{stake:.2f} &nbsp;&nbsp; "
                f"<font color='{T['amber']}'>Edge {edge:+.1f}%</font>"
            )

            # Narrative
            narrative_parts = []
            if model_p > 0 and odds > 1.01:
                if bet_type == "PLACE":
                    narrative_parts.append(
                        f"We rate <b>{horse}</b> at <b>{model_p:.0f}%</b> to place. "
                        f"Place odds <b>{odds:.2f}</b> imply ~{book_p:.0f}% chance. "
                        f"Edge: <b>{edge:+.1f}%</b> on the place market."
                    )
                elif bet_type == "LONGSHOT":
                    narrative_parts.append(
                        f"Longshot head prices <b>{horse}</b> at <b>{model_p:.1f}%</b> "
                        f"against <b>{odds:.1f}</b>. EV per £1: <b>{edge/100*odds - 1:+.2f}</b>. "
                        f"Variance-eating sprinkle — one per day."
                    )
                else:
                    narrative_parts.append(
                        f"Model win probability <b>{model_p:.0f}%</b> vs market-implied "
                        f"<b>{book_p:.0f}%</b> at <b>{odds:.2f}</b>. "
                        f"Edge: <b>{edge:+.1f}%</b> on the win market."
                    )
            narrative_parts.append(
                f"<b>Ratings:</b> Horse {star_str(horse_stars)} &nbsp;|&nbsp; "
                f"Jockey {jockey_name} {star_str(j_stars) if j_stars else 'n/a'} &nbsp;|&nbsp; "
                f"Trainer {trainer_name} {star_str(t_stars) if t_stars else 'n/a'}"
            )
            if head_used == "handicap_v1":
                narrative_parts.append(
                    "<b>Head:</b> Handicap specialist (169% val ROI, £3.39/bet edge over 2025 hold-out)."
                )
            elif head_used == "slim_bf":
                narrative_parts.append(
                    "<b>Head:</b> All-races wide-net. Outside core handicap regime — edge-only inclusion."
                )
            if n_tipsters >= 2:
                narrative_parts.append(
                    f"<b>Consensus:</b> {n_tipsters} independent tipsters named this horse NAP."
                )
            field_type = "Handicap" if is_handicap else "Non-handicap"
            narrative_parts.append(f"<b>Race:</b> {field_type}. {race_name}")

            narrative_html = "<br/>".join(narrative_parts)

            # Meta strip
            meta_bits = []
            if head_used:
                meta_bits.append(f"Head: {head_used}")
            if n_tipsters >= 2:
                meta_bits.append(f"Tipsters: {n_tipsters} agree")
            meta_bits.append(field_type)
            meta_txt = " &nbsp;&nbsp;|&nbsp;&nbsp; ".join(meta_bits)

            # Build card table
            card_rows = [
                [Paragraph(header_txt, white_bold_s), "", "", "", "", ""],
                ["Model Prob", "Market Prob", "Edge", "Horse", "Jockey", "Trainer"],
                [
                    f"{model_p:.0f}%",
                    f"{book_p:.0f}%",
                    Paragraph(f"<font color='{edge_col}'>{edge:+.1f}%</font>", card_body_s),
                    star_str(horse_stars),
                    Paragraph(f"{jockey_name}<br/>{star_str(j_stars) if j_stars else 'n/a'}", card_body_s),
                    Paragraph(f"{trainer_name}<br/>{star_str(t_stars) if t_stars else 'n/a'}", card_body_s),
                ],
                [Paragraph(narrative_html, card_body_s), "", "", "", "", ""],
                [Paragraph(meta_txt, card_meta_s), "", "", "", "", ""],
            ]
            card = Table(card_rows, colWidths=[28*mm, 28*mm, 24*mm, 28*mm, 36*mm, 36*mm])
            card.setStyle(TableStyle([
                # Row 0 — navy header
                ("SPAN", (0,0), (-1,0)),
                ("BACKGROUND", (0,0), (-1,0), colors.HexColor(T["navy"])),
                ("TEXTCOLOR", (0,0), (-1,0), colors.white),
                ("FONTNAME", (0,0), (-1,0), T["font_bold"]),
                ("FONTSIZE", (0,0), (-1,0), T["sub_sz"]),
                ("ALIGN", (0,0), (-1,0), "LEFT"),
                ("VALIGN", (0,0), (-1,0), "MIDDLE"),
                ("LEFTPADDING", (0,0), (-1,0), 8),
                ("RIGHTPADDING", (0,0), (-1,0), 8),
                ("TOPPADDING", (0,0), (-1,0), 6),
                ("BOTTOMPADDING", (0,0), (-1,0), 6),
                ("LINEBELOW", (0,0), (-1,0), 0.8, colors.HexColor(T["amber"])),
                # Row 1 — amber-soft labels
                ("BACKGROUND", (0,1), (-1,1), colors.HexColor(T["amber_soft"])),
                ("TEXTCOLOR", (0,1), (-1,1), colors.HexColor(T["navy_dark"])),
                ("FONTNAME", (0,1), (-1,1), T["font_bold"]),
                ("FONTSIZE", (0,1), (-1,1), T["small_sz"]),
                ("ALIGN", (0,1), (-1,1), "CENTER"),
                ("VALIGN", (0,1), (-1,1), "MIDDLE"),
                ("TOPPADDING", (0,1), (-1,1), 4),
                ("BOTTOMPADDING", (0,1), (-1,1), 4),
                # Row 2 — values
                ("BACKGROUND", (0,2), (-1,2), colors.white),
                ("FONTNAME", (0,2), (-1,2), T["font"]),
                ("FONTSIZE", (0,2), (-1,2), T["body_sz"]+1),
                ("ALIGN", (0,2), (-1,2), "CENTER"),
                ("VALIGN", (0,2), (-1,2), "MIDDLE"),
                ("TOPPADDING", (0,2), (-1,2), 5),
                ("BOTTOMPADDING", (0,2), (-1,2), 5),
                # Row 3 — narrative
                ("SPAN", (0,3), (-1,3)),
                ("BACKGROUND", (0,3), (-1,3), colors.HexColor(T["ivory"])),
                ("ALIGN", (0,3), (-1,3), "LEFT"),
                ("VALIGN", (0,3), (-1,3), "MIDDLE"),
                ("LEFTPADDING", (0,3), (-1,3), 8),
                ("RIGHTPADDING", (0,3), (-1,3), 8),
                ("TOPPADDING", (0,3), (-1,3), 6),
                ("BOTTOMPADDING", (0,3), (-1,3), 6),
                # Row 4 — meta
                ("SPAN", (0,4), (-1,4)),
                ("BACKGROUND", (0,4), (-1,4), colors.HexColor(T["grey_soft"])),
                ("ALIGN", (0,4), (-1,4), "LEFT"),
                ("VALIGN", (0,4), (-1,4), "MIDDLE"),
                ("LEFTPADDING", (0,4), (-1,4), 8),
                ("RIGHTPADDING", (0,4), (-1,4), 8),
                ("TOPPADDING", (0,4), (-1,4), 4),
                ("BOTTOMPADDING", (0,4), (-1,4), 4),
                # Global grid
                ("GRID", (0,0), (-1,-1), T["line_w"], colors.HexColor(T["grey_line"])),
                ("BOX", (0,0), (-1,-1), T["box_w"], colors.HexColor(T["navy"])),
            ]))
            story.append(KeepTogether([card, Spacer(1, 4*mm)]))
    if preds:
        story.append(PageBreak())
        story.append(Paragraph(f"Race-by-Race Predictions ({len(preds)} races)", section_s))
        story.append(Paragraph(
            "Full runner-level predictions for every race we're scoring today. "
            "Stars are percentile-ranked across 592k UK flat runners. "
            "Edge = model win-probability minus overround-corrected market probability.",
            subhead_s))
        story.append(Spacer(1, 3*mm))
        # Pre-index our actual bets by race_id so we can tell each race's
        # forecast whether we're betting it (and in which market).
        _our_by_race = {}
        for _b in raw_betslip.get("bets", []) or []:
            _rid = str(_b.get("race_id",""))
            _our_by_race.setdefault(_rid, []).append(_b)

        for rid, race in sorted(preds.items(), key=lambda kv: (kv[1].get("race_time") or "")):
            runners = race.get("predictions", [])
            _rh_style = ParagraphStyle(
                name='race_header', parent=styles['Normal'],
                fontName=T["font_bold"], fontSize=T["sub_sz"]+0.5,
                textColor=colors.HexColor(T["navy_dark"]),
                spaceBefore=6, spaceAfter=2)
            story.append(Paragraph(
                f"{race.get('race_time','')} &nbsp;·&nbsp; {race.get('course','')} "
                f"&nbsp;·&nbsp; <font size=8 color='{T['text_muted']}'>"
                f"{len(runners)} runners · {'AW' if race.get('is_aw') else 'Turf'} "
                f"· all times UK</font>",
                _rh_style))
            # Forecast callout
            if runners:
                top = runners[0]
                sec = runners[1] if len(runners) > 1 else {}
                gap_pp = top.get('edge') or 0
                fc_txt = (
                    f"H3 FORECAST (win market): {top.get('horse','?')} top pick "
                    f"({(top.get('prob_win') or 0)*100:.1f}%)"
                )
                if sec.get('horse'):
                    fc_txt += f", 2nd: {sec.get('horse','?')} ({(sec.get('prob_win') or 0)*100:.1f}%)"
                if gap_pp >= 5:
                    fc_txt += f". Win edge {gap_pp:+.1f}pp vs market (BET SIGNAL)"
                elif gap_pp > 0:
                    fc_txt += f". Win edge {gap_pp:+.1f}pp vs market"
                else:
                    fc_txt += ". No meaningful win-market edge"

                # Add OUR-BET callout if this race is on the slip. Note the
                # bet market (back/place/longshot) + its edge in THAT market --
                # avoids the "no edge vs market" false-negative when the horse
                # has place/longshot edge but not win edge.
                our_bets = _our_by_race.get(str(rid), [])
                if our_bets:
                    bits = []
                    for ob in our_bets:
                        bt = str(ob.get("bet_type","back")).upper()
                        e = ob.get("edge")
                        e_pp = float(e)*100 if e is not None and abs(float(e))<=1 else float(e or 0)
                        if bt == "PLACE":
                            mkt = ob.get("place_odds") or ob.get("odds") or ob.get("back_price")
                            bits.append(f"{ob.get('horse','?')} PLACE @{mkt} (edge {e_pp:+.1f}pp vs place market)")
                        elif bt == "LONGSHOT":
                            mkt = ob.get("odds") or ob.get("back_price")
                            bits.append(f"{ob.get('horse','?')} LONGSHOT @{mkt} (1/day sprinkle)")
                        else:
                            mkt = ob.get("back_price") or ob.get("odds")
                            bits.append(f"{ob.get('horse','?')} BACK @{mkt} (edge {e_pp:+.1f}pp vs win market)")
                    fc_txt += "<br/><b>OUR BET:</b> " + "; ".join(bits)

                fc_style = ParagraphStyle(
                    'Forecast', parent=styles['Normal'],
                    fontName=T["font"], fontSize=T["body_sz"]+0.5,
                    textColor=colors.HexColor(T["text_body"]),
                    backColor=colors.HexColor(T["ivory"]),
                    borderColor=colors.HexColor(T["amber"]),
                    borderWidth=0.5,
                    borderPadding=6,
                    leftIndent=0, rightIndent=0,
                    spaceBefore=2, spaceAfter=6,
                    leading=T["body_sz"]+2,
                )
                story.append(Paragraph(fc_txt, fc_style))
            # Star ratings for this race — real globally-calibrated
            thr_r, jt_r = _load_star_thresholds()
            j_wrs = (jt_r or {}).get("jockey_wr", {}) if jt_r else {}
            def _hstar(r):
                if not thr_r: return "—"
                elo = r.get("horse_elo")
                or_v = r.get("or")
                elo_s = _stars_from_quintile(elo, thr_r["horse_elo_q"]) if elo else 3
                or_s = _stars_from_quintile(or_v, thr_r["or_num_q"]) if or_v else 3
                n = max(1, min(5, int(round(0.6*elo_s + 0.4*or_s))))
                return "★"*n + "☆"*(5-n)
            def _jstar(r):
                if not thr_r: return "—"
                jn = str(r.get("jockey","")).strip()
                wr = j_wrs.get(jn)
                if not isinstance(wr,(int,float)): return "—"
                n = _stars_from_quintile(wr, thr_r["jockey_wr_q"])
                return "★"*n + "☆"*(5-n)
            rows = [["Horse", "Rating", "Jockey", "Jky", "OR", "SP", "H3 Win %", "Edge", "Place %"]]
            for r in runners:
                edge_val = float(r.get('edge', 0) or 0)
                edge_col = T["green"] if edge_val > 0 else T["red"]
                rows.append([
                    Paragraph(str(r.get("horse", ""))[:22], cell_s),
                    _hstar(r),
                    Paragraph(str(r.get("jockey",""))[:16], cell_s),
                    _jstar(r),
                    f"{r.get('or', '')}",
                    f"{r.get('sp', '')}",
                    f"{(r.get('prob_win') or 0) * 100:.1f}%",
                    Paragraph(f"<font color='{edge_col}'>{edge_val:+.1f}%</font>", cell_s),
                    f"{(r.get('prob_b') or 0) * 100:.1f}%",
                ])
            tt = Table(rows, repeatRows=1,
                       colWidths=[30*mm, 16*mm, 24*mm, 14*mm, 10*mm, 12*mm, 18*mm, 14*mm, 14*mm])
            tt.setStyle(TableStyle(_themed_style(n_header_rows=1) + [
                ("ALIGN", (0,1), (0,-1), "LEFT"),
                ("ALIGN", (2,1), (2,-1), "LEFT"),
                ("ALIGN", (1,1), (1,-1), "CENTER"),
                ("ALIGN", (3,1), (-1,-1), "CENTER"),
            ]))
            story.append(tt)
            story.append(Spacer(1, 4*mm))

    # ── Footer on every page (page-number + generated timestamp) ─────────
    def _footer(canvas, doc_):
        canvas.saveState()
        canvas.setFont(T["font"], 7)
        canvas.setFillColor(colors.HexColor(T["text_muted"]))
        page_w = A4[0]
        fy = 8 * mm
        canvas.drawString(14*mm, fy,
            f"ABIS Quant Fund · CIJ Labs Ltd · Generated {today_s} {now_uk.strftime('%H:%M')} {tz_label}")
        canvas.drawRightString(page_w - 14*mm, fy,
            f"Page {doc_.page}")
        canvas.setStrokeColor(colors.HexColor(T["grey_line"]))
        canvas.setLineWidth(0.3)
        canvas.line(14*mm, fy+3*mm, page_w-14*mm, fy+3*mm)
        canvas.restoreState()

    doc.build(story, onFirstPage=_footer, onLaterPages=_footer)
    return buf.getvalue()


@app.route("/api/pdf")
def api_pdf():
    try:
        data = _build_pdf_bytes()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    fname = f"abis-quant-fund-{datetime.now().strftime('%Y-%m-%d')}.pdf"
    return Response(data, mimetype="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.route("/api/whatsapp", methods=["POST"])
def api_whatsapp():
    try:
        import requests as _requests
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "requests"], stdout=subprocess.DEVNULL)
        import requests as _requests
    token = os.environ.get("WHATSAPP_TOKEN")
    phone_id = os.environ.get("WHATSAPP_PHONE_ID")
    recipient = request.args.get("to") or os.environ.get("WHATSAPP_RECIPIENT")
    if not (token and phone_id and recipient):
        return jsonify({
            "ok": False,
            "error": "WhatsApp not configured. Set WHATSAPP_TOKEN, WHATSAPP_PHONE_ID, WHATSAPP_RECIPIENT env vars.",
        }), 400
    api_version = os.environ.get("WHATSAPP_API_VERSION", "v20.0")
    try:
        pdf_bytes = _build_pdf_bytes()
        fname = f"abis-quant-fund-{datetime.now().strftime('%Y-%m-%d')}.pdf"
        up_url = f"https://graph.facebook.com/{api_version}/{phone_id}/media"
        r = _requests.post(
            up_url, headers={"Authorization": f"Bearer {token}"},
            data={"messaging_product": "whatsapp", "type": "application/pdf"},
            files={"file": (fname, pdf_bytes, "application/pdf")}, timeout=30)
        r.raise_for_status()
        media_id = r.json().get("id")
        if not media_id:
            return jsonify({"ok": False, "error": "media upload returned no id"}), 502
        msg_url = f"https://graph.facebook.com/{api_version}/{phone_id}/messages"
        r2 = _requests.post(
            msg_url,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={
                "messaging_product": "whatsapp", "recipient_type": "individual",
                "to": recipient, "type": "document",
                "document": {"id": media_id, "filename": fname,
                             "caption": f"ABIS Quant Fund - {datetime.now().strftime('%Y-%m-%d')}"},
            }, timeout=30)
        r2.raise_for_status()
        msg_id = (r2.json().get("messages") or [{}])[0].get("id")
        return jsonify({"ok": True, "message_id": msg_id, "media_id": media_id})
    except _requests.HTTPError as e:
        return jsonify({"ok": False, "error": f"WhatsApp API {e.response.status_code}: {e.response.text[:300]}"}), 502
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/api/logs")
def api_logs():
    log_dir = BASE / "logs"
    today = date.today().strftime("%Y-%m-%d")
    log_file = log_dir / f"pipeline_{today}.log"
    if log_file.exists():
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            return jsonify({"lines": lines[-100:]})  # last 100 lines
        except Exception as e:
            return jsonify({"lines": [str(e)]})
    return jsonify({"lines": ["No log for today yet."]})

_pipeline_output = []
_pipeline_running = False

@app.route("/api/run/<cmd>", methods=["POST"])
def api_run(cmd):
    global _pipeline_running, _pipeline_output
    COMMANDS = {
        "scrape":    [sys.executable, str(BASE / "uk_scrape_today.py")],
        "scrape_ie": [sys.executable, "-m", "sports.horse_racing.ie_scrape_today"],
        "predict":   [sys.executable, str(BASE / "uk_h3_live_execution.py")],
        "odds":      [sys.executable, str(BASE / "uk_odds_bridge.py")],
        "betslip":   [sys.executable, str(BASE / "uk_h3_betslip.py"), "--phase", "0", "--ignore-edge", "--place"],
        "betslip_smart": [sys.executable, str(BASE / "run_betslip_smart.py")],
        "overnight": [sys.executable, str(BASE / "overnight_pipeline.py")],
        "fullrun": [sys.executable, str(BASE / "run_full_pipeline.py")],
        "dashboard": [sys.executable, str(BASE / "uk_matchday_dashboard.py")],
        "pipeline":  [sys.executable, str(BASE / "uk_auto_pipeline.py"), "--full"],
        "retrain":   [sys.executable, str(BASE / "uk_horse_model_h3.py")],
        "rebuild":   [sys.executable, str(BASE / "uk_build_state.py")],
    }
    if cmd not in COMMANDS:
        return jsonify({"ok": False, "msg": "Unknown command"})
    if _pipeline_running:
        return jsonify({"ok": False, "msg": "Another command is running"})

    _pipeline_running = True
    _pipeline_output = [f"[{datetime.now().strftime('%H:%M:%S')}] Starting: {cmd}"]

    def run_bg():
        global _pipeline_running, _pipeline_output
        try:
            cwd = str(BASE.parents[1]) if cmd == "scrape_ie" else str(BASE)
            proc = subprocess.Popen(
                COMMANDS[cmd],
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            for line in proc.stdout:
                _pipeline_output.append(line.rstrip())
                if len(_pipeline_output) > 500:
                    _pipeline_output = _pipeline_output[-500:]
            proc.wait()
            _pipeline_output.append(f"[{datetime.now().strftime('%H:%M:%S')}] Done (exit {proc.returncode})")
        except Exception as e:
            _pipeline_output.append(f"ERROR: {e}")
        finally:
            _pipeline_running = False

    threading.Thread(target=run_bg, daemon=True).start()
    return jsonify({"ok": True})

@app.route("/api/console")
def api_console():
    return jsonify({"running": _pipeline_running, "lines": _pipeline_output[-100:]})

# ── Scoreboard ────────────────────────────────────────────────────────────────
@app.route("/api/scoreboard")
def api_scoreboard():
    sb2 = load_json("models/uk_h3/scoreboard_v2.json")
    sb3 = load_json("models/uk_h3/scoreboard_v3_simulator.json")
    return jsonify({"v2": sb2, "v3": sb3})

# ── Morning briefing + model status (overnight pipeline output) ──────────────
@app.route("/api/morning-briefing")
def api_morning_briefing():
    """Read predictions/morning_briefing.json written by overnight_pipeline.py."""
    p = BASE / "predictions" / "morning_briefing.json"
    if not p.exists():
        return jsonify({"ok": False, "msg": "no briefing yet"})
    try:
        b = json.loads(p.read_text(encoding="utf-8"))
        return jsonify({"ok": True, "briefing": b})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})

@app.route("/api/drift-status")
def api_drift_status():
    """Target 4: model drift alarm state.

    Reads data/_cache/v3_model_drift_monitor.json (written by monitor_model_drift.py).
    Returns a compact summary for the dashboard traffic-light indicator.

    Shape:
      { ok, alarm, alarm_color, generated_utc, current: {...}, thresholds: {...},
        insufficient_data: [...], reasons: [...] }
    """
    p = BASE / "data" / "_cache" / "v3_model_drift_monitor.json"
    if not p.exists():
        return jsonify({"ok": False, "alarm": "NOT_RUN", "alarm_color": "grey",
                        "msg": "monitor_model_drift.py has not been run yet"})
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        alarm = d.get("alarm", "UNKNOWN")
        colors = {"OK": "green", "WARNING": "amber", "HALT": "red",
                  "NOT_RUN": "grey", "UNKNOWN": "grey"}
        return jsonify({
            "ok": True,
            "alarm": alarm,
            "alarm_color": colors.get(alarm, "grey"),
            "generated_utc": d.get("generated_utc"),
            "current": d.get("current", {}),
            "baselines": d.get("baselines", {}),
            "thresholds": d.get("thresholds", {}),
            "insufficient_data": d.get("insufficient_data", []),
            "reasons": d.get("alarm_reasons", []),
        })
    except Exception as e:
        return jsonify({"ok": False, "alarm": "ERROR", "alarm_color": "grey", "msg": str(e)})


@app.route("/api/model-status")
def api_model_status():
    """Which heads are in production + when they were last retrained."""
    hc = BASE / "models" / "uk_h3" / "brain_a_handicap_v1.txt"
    sb = BASE / "models" / "uk_h3" / "brain_a_v3_slim_bf.txt"
    rg = load_json("models/uk_h3/scoreboard_regime_gate_val.json")
    def _mtime_str(p):
        if not p.exists(): return None
        t = datetime.fromtimestamp(p.stat().st_mtime)
        return t.strftime("%d/%m/%Y")
    return jsonify({
        "ok": True,
        "active_heads": ["handicap_v1", "slim_bf"],
        "handicap_v1_retrained": _mtime_str(hc),
        "slim_bf_retrained":      _mtime_str(sb),
        "combined_val_roi":   (rg or {}).get("combined_roi"),
        "val_bets":           (rg or {}).get("combined_backtest_bets"),
        "handicap_roi":       (rg or {}).get("handicap_roi"),
        "nonhandicap_roi":    (rg or {}).get("nonhandicap_roi"),
    })

# ── Race intel: one-glance summary per race (going, distance, bias, consensus) ─
@app.route("/api/race-intel")
def api_race_intel():
    """Per-race intel for the predictions tab.

    Pulls from today_runners.csv (going/distance/class), the tipster consensus
    JSON, the weather JSON, and the predictions JSON. Returns:
      {race_id: {summary: str, tags: [{color,label}], notes: [str]}}
    """
    import csv, datetime as _dt
    today = _dt.date.today().isoformat()
    out = {}
    # today_runners → per-race meta + field size
    card = BASE / "today_runners.csv"
    race_meta = {}
    if card.exists():
        with open(card, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                rid = str(row.get("race_id","")).strip()
                if not rid: continue
                if rid not in race_meta:
                    race_meta[rid] = {
                        "course": str(row.get("course","")).strip(),
                        "off": str(row.get("race_time","")).strip(),
                        "race_name": str(row.get("race_name","")).strip(),
                        "distance_f": row.get("distance_f",""),
                        "going": str(row.get("going","")).strip(),
                        "race_class": row.get("race_class",""),
                        "n_runners": 0,
                    }
                race_meta[rid]["n_runners"] += 1
    # Tipster consensus
    tipster_path = BASE / "predictions" / f"tipster_consensus_{today}.json"
    if tipster_path.exists():
        try:
            tj = json.loads(tipster_path.read_text(encoding="utf-8"))
            from collections import Counter
            cnt = Counter()
            for src in tj.get("sources", {}).values():
                for t in src.get("tips", []) or []:
                    h = str(t.get("horse","")).strip().lower()
                    if h and h != "selection":
                        cnt[h] += 1
        except Exception:
            cnt = {}
    else:
        cnt = {}
    # Weather
    weather_path = BASE / "predictions" / f"weather_{today}.json"
    weather = {}
    if weather_path.exists():
        try: weather = json.loads(weather_path.read_text(encoding="utf-8"))
        except Exception: pass
    # Predictions (head_used + top pick)
    preds_path = BASE / "predictions" / "uk_h3_predictions.json"
    preds = {}
    if preds_path.exists():
        try:
            pj = json.loads(preds_path.read_text(encoding="utf-8"))
            for race in pj.get("races", []):
                rid = str(race.get("race_id",""))
                runners = sorted(race.get("runners", []), key=lambda x: -(x.get("prob_h3") or 0))
                if not runners: continue
                top = runners[0]
                max_t = 0; top_t_h = None
                for run in runners:
                    nt = int(run.get("n_tipsters_agree", 0) or 0)
                    if nt > max_t: max_t = nt; top_t_h = run.get("horse")
                preds[rid] = {
                    "top_horse": top.get("horse"),
                    "top_prob": top.get("prob_h3"),
                    "head_used": top.get("head_used") or "",
                    "top_tipster_horse": top_t_h,
                    "max_tipster_agree": max_t,
                }
        except Exception: pass
    # Synthesise
    for rid, meta in race_meta.items():
        tags = []; notes = []
        rname = meta["race_name"].lower()
        is_handicap = "handicap" in rname
        is_nh = any(x in rname for x in ["hurdle","chase"])
        tags.append({"color":"#f5c842","label":"HC"} if is_handicap else {"color":"#4f8ef7","label":"AR"})
        if is_nh: tags.append({"color":"#a06cd5","label":"NH"})
        try: d = float(meta["distance_f"] or 0)
        except Exception: d = 0
        if   d < 6.5:  dband = "Sprint 5-6f"
        elif d < 9.5:  dband = "Mile ~8f"
        elif d < 13.5: dband = "Middle 10-12f"
        else:          dband = f"Staying {int(d)}f" if d else "unknown"
        going = meta["going"]; gh = ""
        if going:
            gl = going.lower()
            if "heavy" in gl: gh = " (waterlogged — mud-lovers only)"
            elif "soft" in gl and "good" in gl: gh = " (softening — front-runners tire)"
            elif "soft" in gl: gh = " (yielding — favours hold-up)"
            elif "good" in gl: gh = " (fair — form lines reliable)"
            elif "firm" in gl: gh = " (fast — pace holds)"
            elif "aw" in gl or "polytrack" in gl or "tapeta" in gl:
                gh = " (all-weather — draw + pace matter)"
        wkey = meta["course"].lower().strip()
        wb = weather.get(wkey, {}); wx = ""
        if wb:
            bits = []
            if wb.get("air_temp_c") is not None: bits.append(f"{wb['air_temp_c']:.0f}C")
            if wb.get("precip_mm_24h", 0) > 0: bits.append(f"{wb['precip_mm_24h']:.1f}mm 24h")
            if wb.get("wind_mph", 0) > 15: bits.append(f"wind {wb['wind_mph']:.0f}mph")
            if bits: wx = " | " + " ".join(bits)
        p = preds.get(rid, {}); head = p.get("head_used","")
        max_t = p.get("max_tipster_agree", 0); top_t_h = p.get("top_tipster_horse")
        top_h = p.get("top_horse")
        if max_t >= 2 and top_t_h:
            if top_h and top_t_h.strip().lower() == top_h.strip().lower():
                notes.append(f"Tipsters + H3 both pick {top_h} ({max_t} tipsters)")
            else:
                notes.append(f"Tipsters: {top_t_h} ({max_t}) vs H3: {top_h}")
        if head == "handicap_v1":
            notes.append("handicap specialist head (169% val ROI)")
        elif head == "slim_bf":
            notes.append("non-handicap — not in trading universe")
        if is_handicap:
            notes.append("watch OR-drop cohort: first-run-off-lower-mark signal")
        summary = f"{dband} | {going}{gh} | {meta['n_runners']} runners{wx}"
        out[rid] = {"summary": summary, "tags": tags, "notes": notes}
    return jsonify({"ok": True, "intel": out})


# ── Horse & jockey star ratings — REAL globally-calibrated percentiles ────────
_STAR_CACHE = {"thresholds": None, "jt": None}

def _load_star_thresholds():
    if _STAR_CACHE["thresholds"] is not None:
        return _STAR_CACHE["thresholds"], _STAR_CACHE["jt"]
    import joblib
    thr_path = BASE / "models" / "uk_h3" / "star_thresholds.json"
    if not thr_path.exists():
        return None, None
    thr = json.loads(thr_path.read_text(encoding="utf-8"))
    jt_path = BASE / "models" / "uk_h3" / "jt_state.joblib"
    jt = joblib.load(jt_path) if jt_path.exists() else {}
    _STAR_CACHE["thresholds"] = thr
    _STAR_CACHE["jt"] = jt
    return thr, jt

def _stars_from_quintile(value, q_thresholds):
    """q_thresholds = [q20, q40, q60, q80]. Returns 1-5."""
    if value is None: return 0
    if value >= q_thresholds[3]: return 5
    if value >= q_thresholds[2]: return 4
    if value >= q_thresholds[1]: return 3
    if value >= q_thresholds[0]: return 2
    return 1

@app.route("/api/star-ratings")
def api_star_ratings():
    """Real globally-calibrated star ratings — percentiles over the full training set.

    Horse stars: composite of horse_elo quintile (global), or_num quintile,
                 + within-race prob rank. Weighted so a mid-grade horse running
                 against class gets a fair score.
    Jockey stars: pure career strike-rate quintile over 2,324 UK flat jockeys.
    Trainer stars: same for 1,945 trainers.
    """
    thr, jt = _load_star_thresholds()
    if not thr:
        return jsonify({"ok": False, "msg": "star_thresholds.json missing — run pre-compute"})
    jockey_wr = (jt or {}).get("jockey_wr", {}) if jt else {}
    trainer_wr = (jt or {}).get("trainer_wr", {}) if jt else {}

    out_horses = {}      # "race_id|horse_norm" -> stars
    out_jockeys = {}     # jockey_norm -> stars
    out_trainers = {}    # trainer_norm -> stars

    # Jockey/trainer stars — pure percentile
    for jname, wr in (jockey_wr or {}).items():
        if isinstance(wr, (int, float)):
            out_jockeys[str(jname).strip().lower()] = _stars_from_quintile(wr, thr["jockey_wr_q"])
    for tname, wr in (trainer_wr or {}).items():
        if isinstance(wr, (int, float)):
            out_trainers[str(tname).strip().lower()] = _stars_from_quintile(wr, thr["trainer_wr_q"])

    # Horse stars — composite of (Elo percentile, OR percentile, within-race prob rank)
    preds_path = BASE / "predictions" / "uk_h3_predictions.json"
    if preds_path.exists():
        try:
            pj = json.loads(preds_path.read_text(encoding="utf-8"))
            elo_q = thr["horse_elo_q"]; or_q = thr["or_num_q"]
            for race in pj.get("races", []):
                rid = str(race.get("race_id",""))
                runners = race.get("runners", [])
                if not runners: continue
                # within-race rank on prob_h3 (0 = best)
                sorted_idx = sorted(range(len(runners)),
                                    key=lambda i: -(runners[i].get("prob_h3") or 0))
                rank_pos = {id(runners[idx]): pos for pos, idx in enumerate(sorted_idx)}
                n = len(runners)
                for r in runners:
                    elo = r.get("horse_elo")
                    or_num = r.get("or_num")
                    # 1-5 per source
                    elo_s = _stars_from_quintile(elo, elo_q) if elo else 3
                    or_s = _stars_from_quintile(or_num, or_q) if or_num else 3
                    # within-race rank -> 1-5 (top = 5)
                    pos = rank_pos[id(r)]
                    pct = pos / max(n-1, 1)
                    rank_s = max(1, 5 - int(pct * 5))
                    # Weighted: Elo 40%, OR 20%, within-race 40%
                    composite = (0.40 * elo_s + 0.20 * or_s + 0.40 * rank_s)
                    stars = max(1, min(5, int(round(composite))))
                    h = str(r.get("horse","")).strip().lower()
                    out_horses[f"{rid}|{h}"] = stars
        except Exception as e:
            return jsonify({"ok": False, "msg": f"predictions parse failed: {e}"})

    return jsonify({"ok": True,
                    "horses": out_horses, "jockeys": out_jockeys, "trainers": out_trainers,
                    "thresholds": thr,
                    "method": "real globally-calibrated quintiles (n_horse_elo=592,235 samples, n_jockeys=2,324, n_trainers=1,945)"})


# ── Regime gate head annotation for today's predictions ──────────────────────
@app.route("/api/head-badges")
def api_head_badges():
    """For every runner in today's predictions, return {race_id, horse_norm: head}.

    Derives from race_name containing 'Handicap' so this endpoint works even
    before inference_regime_gate.py has been run."""
    p = BASE / "predictions" / "uk_h3_predictions.json"
    if not p.exists():
        return jsonify({"ok": False, "msg": "no predictions"})
    try:
        j = json.loads(p.read_text(encoding="utf-8"))
        out = {}
        for race in j.get("races", []):
            name = (str(race.get("race_name","")) + " " + str(race.get("off",""))).lower()
            head = "handicap_v1" if "handicap" in name else "slim_bf"
            for r in race.get("runners", []):
                # prefer explicit head_used if present (set by run_betslip_smart)
                h = r.get("head_used") or head
                key = f"{race.get('race_id','?')}|{r.get('horse','').strip().lower()}"
                out[key] = h
        return jsonify({"ok": True, "badges": out, "n": len(out)})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})

# ── Builder save slip ─────────────────────────────────────────────────────────
@app.route("/api/builder/save", methods=["POST"])
def api_builder_save():
    body = request.get_json()
    if not body or not isinstance(body.get("bets"), list):
        return jsonify({"ok": False, "msg": "Invalid body"}), 400
    existing = load_first_json(BETSLIP_CANDIDATES, {}) or {}
    # Keep auto-generated bets, replace builder bets
    auto_bets = [b for b in (existing.get("bets") or []) if b.get("source") != "portal_builder"]
    manual_bets = []
    for b in body["bets"]:
        b["source"] = "portal_builder"
        b["added_at"] = datetime.now().isoformat()
        manual_bets.append(b)
    existing["bets"] = auto_bets + manual_bets
    existing["generated"] = datetime.now().isoformat()
    existing["builder_stake"] = round(sum(b.get("stake", 0) for b in manual_bets), 2)
    for rel in BETSLIP_CANDIDATES:
        p = BASE / rel
        if p.exists():
            save_json(rel, existing)
            return jsonify({"ok": True, "saved": len(manual_bets)})
    save_json(BETSLIP_CANDIDATES[0], existing)
    return jsonify({"ok": True, "saved": len(manual_bets)})

# ── V1 REST API (X-API-Key protected) ─────────────────────────────────────────
def _check_api_key():
    key = request.headers.get("X-API-Key", "")
    expected = os.environ.get("ABIS_ADMIN_KEY", "")
    if not expected or key != expected:
        return False
    return True

@app.route("/api/v1/runners/today")
def api_v1_runners():
    if not _check_api_key():
        return jsonify({"error": "Unauthorized"}), 401
    raw = load_first_json(PREDS_CANDIDATES, {}) or {}
    return jsonify(_normalise_predictions(raw))

@app.route("/api/v1/settled")
def api_v1_settled():
    if not _check_api_key():
        return jsonify({"error": "Unauthorized"}), 401
    ledger = load_json("bet_ledger.json", {"bets": []})
    settled = [b for b in ledger.get("bets", []) if b.get("result") in ("W", "L")]
    total_stake = sum(b.get("stake", 0) for b in settled)
    total_pnl = sum(b.get("pnl", 0) for b in settled)
    return jsonify({
        "bets": settled,
        "summary": {
            "n_bets": len(settled),
            "total_stake": round(total_stake, 2),
            "total_pnl": round(total_pnl, 2),
            "roi_pct": round(total_pnl / total_stake * 100, 2) if total_stake else 0,
        },
    })

@app.route("/api/v1/bets", methods=["POST"])
def api_v1_post_bet():
    if not _check_api_key():
        return jsonify({"error": "Unauthorized"}), 401
    body = request.get_json()
    if not body:
        return jsonify({"error": "No body"}), 400
    required = ["race_id", "horse", "bet_type", "stake"]
    missing = [f for f in required if not body.get(f)]
    if missing:
        return jsonify({"error": f"Missing fields: {missing}"}), 400
    betslip = load_first_json(BETSLIP_CANDIDATES, {}) or {}
    if not betslip.get("bets"):
        betslip["bets"] = []
    for b in betslip["bets"]:
        if (b.get("race_id") == str(body["race_id"])
                and b.get("horse") == body["horse"]
                and b.get("bet_type") == body["bet_type"]):
            return jsonify({"ok": False, "msg": "duplicate"}), 409
    new_bet = {
        "race_id": str(body["race_id"]),
        "horse": body["horse"],
        "bet_type": body["bet_type"],
        "stake": round(float(body["stake"]), 2),
        "source": body.get("source", "api"),
        "added_at": datetime.now().isoformat(),
    }
    for f in ["back_price", "prob_h3", "edge", "course", "off"]:
        if body.get(f) is not None:
            new_bet[f] = body[f]
    betslip["bets"].append(new_bet)
    betslip["generated"] = datetime.now().isoformat()
    for rel in BETSLIP_CANDIDATES:
        p = BASE / rel
        if p.exists():
            save_json(rel, betslip)
            break
    else:
        save_json(BETSLIP_CANDIDATES[0], betslip)
    return jsonify({"ok": True, "bet": new_bet})

@app.route("/api/accumulators/today")
def api_accumulators_today():
    """Today's live, unsettled accumulator combinations built from the
    active betslip. Paper-only display -- does not place anything."""
    if _acc_live is None:
        return jsonify({"error": "accumulator_engine unavailable"}), 500
    try:
        stake = float(request.args.get("stake", "1.0"))
        max_legs = int(request.args.get("max_legs", "6"))
    except ValueError:
        stake, max_legs = 1.0, 6
    try:
        result = _acc_live(stake=stake, max_legs=max_legs)
    except Exception as e:
        return jsonify({"error": f"engine error: {e}"}), 500
    result.pop("all_accs", None)
    return jsonify(_sanitize_json(result))


@app.route("/api/accumulators/baseline")
def api_accumulators_baseline():
    """Paper-trade accumulator baseline over the last N days of settled bets.

    Auto-generates every 2-to-6 leg combination from bet_ledger.json,
    settles against the recorded leg outcomes, returns display-ready
    payload. Paper-only -- not a trading signal.
    """
    if _acc_baseline is None:
        return jsonify({"error": "accumulator_engine unavailable"}), 500
    try:
        stake = float(request.args.get("stake", "1.0"))
        max_legs = int(request.args.get("max_legs", "6"))
    except ValueError:
        stake, max_legs = 1.0, 6
    try:
        result = _acc_baseline(stake=stake, max_legs=max_legs)
    except Exception as e:
        return jsonify({"error": f"engine error: {e}"}), 500
    # Prune all_accs (too heavy for network). Frontend gets summary + display only.
    result.pop("all_accs", None)
    return jsonify(result)


@app.route("/api/v1/accumulators", methods=["POST"])
def api_v1_post_accumulator():
    if not _check_api_key():
        return jsonify({"error": "Unauthorized"}), 401
    body = request.get_json()
    if not body:
        return jsonify({"error": "No body"}), 400
    legs = body.get("legs", [])
    if not (2 <= len(legs) <= 5):
        return jsonify({"error": "Accumulator must have 2-5 legs"}), 400
    stake = round(float(body.get("stake", 2.0)), 2)
    betslip = load_first_json(BETSLIP_CANDIDATES, {}) or {}
    if not betslip.get("bets"):
        betslip["bets"] = []
    new_bet = {
        "bet_type": "accumulator",
        "legs": legs,
        "stake": stake,
        "source": body.get("source", "api"),
        "added_at": datetime.now().isoformat(),
    }
    betslip["bets"].append(new_bet)
    betslip["generated"] = datetime.now().isoformat()
    for rel in BETSLIP_CANDIDATES:
        p = BASE / rel
        if p.exists():
            save_json(rel, betslip)
            break
    else:
        save_json(BETSLIP_CANDIDATES[0], betslip)
    return jsonify({"ok": True, "bet": new_bet})

# ── Main HTML ─────────────────────────────────────────────────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ABIS H2 Portal</title>
<style>
  :root {
    --bg: #0d0f14;
    --surface: #161a24;
    --card: #1e2332;
    --border: #2a3045;
    --text: #e8ecf4;
    --muted: #7a8299;
    --accent: #4f8ef7;
    --green: #34c97b;
    --red: #f05b5b;
    --yellow: #f5c842;
    --purple: #a78bfa;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text); font-family: 'Segoe UI', system-ui, sans-serif; font-size: 14px; }

  /* Layout */
  .layout { display: grid; grid-template-columns: 220px 1fr; min-height: 100vh; }
  .sidebar { background: var(--surface); border-right: 1px solid var(--border); padding: 20px 0; position: sticky; top: 0; height: 100vh; overflow-y: auto; }
  .main { padding: 24px; overflow-x: hidden; }

  /* Sidebar */
  .logo { padding: 0 20px 20px; border-bottom: 1px solid var(--border); margin-bottom: 16px; }
  .logo h1 { font-size: 18px; font-weight: 700; color: var(--accent); }
  .logo small { color: var(--muted); font-size: 11px; }
  .nav-item { display: flex; align-items: center; gap: 10px; padding: 10px 20px; cursor: pointer; color: var(--muted); border-left: 3px solid transparent; transition: all .15s; }
  .nav-item:hover { color: var(--text); background: rgba(255,255,255,.04); }
  .nav-item.active { color: var(--accent); border-left-color: var(--accent); background: rgba(79,142,247,.08); }
  .nav-icon { width: 18px; text-align: center; }
  .nav-section { padding: 8px 20px 4px; font-size: 10px; text-transform: uppercase; color: var(--muted); letter-spacing: .08em; margin-top: 8px; }

  /* Tabs */
  .tab { display: none; }
  .tab.active { display: block; }

  /* Cards */
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 18px; margin-bottom: 18px; }
  .card-title { font-size: 12px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); margin-bottom: 12px; }
  .card-big { font-size: 28px; font-weight: 700; }

  /* Stats row */
  .stats-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 14px; margin-bottom: 18px; }
  .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
  .stat-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; margin-bottom: 6px; }
  .stat-value { font-size: 22px; font-weight: 700; }

  /* Tables */
  .tbl-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; }
  th { background: var(--surface); color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: .06em; padding: 8px 10px; text-align: left; border-bottom: 1px solid var(--border); }
  td { padding: 9px 10px; border-bottom: 1px solid rgba(255,255,255,.04); vertical-align: middle; }
  tr:hover td { background: rgba(255,255,255,.02); }

  /* Badges */
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 600; }
  .badge-green { background: rgba(52,201,123,.15); color: var(--green); }
  .badge-red   { background: rgba(240,91,91,.15);  color: var(--red); }
  .badge-yellow{ background: rgba(245,200,66,.15); color: var(--yellow); }
  .badge-blue  { background: rgba(79,142,247,.15); color: var(--accent); }
  .badge-muted { background: rgba(122,130,153,.15); color: var(--muted); }

  /* Buttons */
  .btn { display: inline-flex; align-items: center; gap: 6px; padding: 8px 14px; border-radius: 7px; border: none; cursor: pointer; font-size: 13px; font-weight: 500; transition: all .15s; }
  .btn-primary { background: var(--accent); color: #fff; }
  .btn-primary:hover { background: #3d7de0; }
  .btn-secondary { background: var(--surface); color: var(--text); border: 1px solid var(--border); }
  .btn-secondary:hover { border-color: var(--accent); color: var(--accent); }
  .btn-green { background: rgba(52,201,123,.15); color: var(--green); border: 1px solid rgba(52,201,123,.3); }
  .btn-green:hover { background: rgba(52,201,123,.25); }
  .btn-red { background: rgba(240,91,91,.15); color: var(--red); border: 1px solid rgba(240,91,91,.3); }
  .btn-sm { padding: 4px 10px; font-size: 12px; }
  .btn:disabled { opacity: .45; cursor: not-allowed; }

  /* Pipeline buttons */
  .pipeline-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr)); gap: 10px; margin-bottom: 18px; }
  .pipe-btn { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; cursor: pointer; text-align: center; transition: all .15s; }
  .pipe-btn:hover { border-color: var(--accent); }
  .pipe-btn.running { border-color: var(--yellow); animation: pulse 1.2s infinite; }
  .pipe-btn .pipe-icon { font-size: 22px; margin-bottom: 6px; }
  .pipe-btn .pipe-label { font-size: 12px; color: var(--muted); }
  @keyframes pulse { 0%,100% { opacity:1 } 50% { opacity:.6 } }

  /* Console */
  .console { background: #080a0f; border: 1px solid var(--border); border-radius: 8px; padding: 12px; height: 320px; overflow-y: auto; font-family: 'Consolas', monospace; font-size: 12px; color: #a0f0a0; }
  .console .err { color: #f07070; }
  .console .info { color: #70c0f0; }

  /* Edge bar */
  .edge-bar { height: 6px; border-radius: 3px; background: var(--border); overflow: hidden; }
  .edge-fill { height: 100%; border-radius: 3px; background: var(--green); }

  /* Model status */
  .model-row { display: flex; justify-content: space-between; align-items: center; padding: 8px 0; border-bottom: 1px solid var(--border); }
  .model-row:last-child { border-bottom: none; }
  .dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; margin-right: 6px; }
  .dot-green { background: var(--green); }
  .dot-red { background: var(--red); }

  /* Settle modal */
  .overlay { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.65); z-index: 100; align-items: center; justify-content: center; }
  .overlay.show { display: flex; }
  .modal { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 24px; width: 360px; }
  .modal h3 { margin-bottom: 16px; }
  .modal select, .modal input { width: 100%; background: var(--surface); border: 1px solid var(--border); color: var(--text); padding: 8px 10px; border-radius: 7px; margin-bottom: 12px; font-size: 13px; }
  .modal-btns { display: flex; gap: 10px; justify-content: flex-end; margin-top: 4px; }

  /* Refresh indicator */
  .refresh-dot { width: 7px; height: 7px; border-radius: 50%; background: var(--green); display: inline-block; margin-right: 5px; }
  .header-bar { display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px; }
  .header-bar h2 { font-size: 20px; font-weight: 700; }

  /* Responsive */
  @media(max-width:700px) { .layout { grid-template-columns: 1fr; } .sidebar { position: relative; height: auto; } }

  /* ── Bet Builder ── */
  .builder-layout { display: grid; grid-template-columns: 1fr 360px; gap: 16px; }
  .chip-row { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
  .chip { padding: 4px 12px; border-radius: 999px; font-size: 12px; cursor: pointer; border: 1px solid var(--border); color: var(--muted); background: transparent; transition: all .15s; user-select: none; }
  .chip.active { background: var(--accent); color: #fff; border-color: var(--accent); }
  .runner-row { display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-radius: 8px; border: 1px solid var(--border); margin-bottom: 6px; background: var(--card); cursor: pointer; transition: all .15s; }
  .runner-row:hover { border-color: var(--accent); }
  .runner-row.in-slip { border-color: var(--green); background: rgba(52,201,123,.06); }
  .runner-name { font-weight: 600; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .runner-meta { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .slip-item { background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; margin-bottom: 8px; }
  .slip-item-header { display: flex; justify-content: space-between; align-items: flex-start; }
  .slip-item-horse { font-weight: 600; font-size: 13px; }
  .slip-item-detail { font-size: 11px; color: var(--muted); margin-top: 3px; }
  .slip-total { border-top: 1px solid var(--border); padding-top: 12px; margin-top: 8px; }
  .bet-type-tabs { display: flex; gap: 4px; margin-bottom: 12px; flex-wrap: wrap; }
  .bet-type-tab { padding: 5px 12px; border-radius: 6px; cursor: pointer; font-size: 12px; font-weight: 500; border: 1px solid var(--border); color: var(--muted); user-select: none; }
  .bet-type-tab.active { background: var(--accent); color: #fff; border-color: var(--accent); }
  .bet-type-tab.disabled { opacity: .35; pointer-events: none; }
  .input-row { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
  .input-row label { font-size: 12px; color: var(--muted); width: 70px; flex-shrink: 0; }
  .input-row input { background: var(--surface); border: 1px solid var(--border); color: var(--text); padding: 6px 10px; border-radius: 6px; font-size: 13px; flex: 1; min-width: 0; }
  @media(max-width:900px) { .builder-layout { grid-template-columns: 1fr; } }

  /* ── Accumulators ── */
  .accu-leg { display: flex; align-items: center; gap: 8px; padding: 8px 12px; background: var(--surface); border: 1px solid var(--border); border-radius: 8px; margin-bottom: 6px; }
  .accu-joint { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px; margin-top: 12px; }

  /* ── Exotic Markets ── */
  .exacta-item { display: flex; align-items: center; gap: 10px; padding: 8px 12px; border-bottom: 1px solid rgba(255,255,255,.04); }
  .exacta-item:last-child { border-bottom: none; }
  .exacta-rank { font-size: 11px; color: var(--muted); width: 22px; flex-shrink: 0; }

  /* ── Dashboard ── */
  .cal-row { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; }
  .cal-label { width: 60px; font-size: 12px; color: var(--muted); flex-shrink: 0; }
  .cal-bar-wrap { flex: 1; height: 18px; background: var(--border); border-radius: 4px; position: relative; overflow: hidden; }
  .cal-bar-pred { position: absolute; top: 0; height: 100%; background: var(--accent); opacity: .4; border-radius: 4px; }
  .cal-bar-actual { position: absolute; top: 0; height: 100%; background: var(--green); border-radius: 4px; }
  .cal-vals { font-size: 11px; color: var(--muted); white-space: nowrap; min-width: 150px; text-align: right; }
</style>
</head>
<body>
<div class="layout">

<!-- SIDEBAR -->
<nav class="sidebar">
  <div class="logo">
    <h1>ABIS H2</h1>
    <small>Horse Racing Portal</small>
  </div>
  <div class="nav-section">Today</div>
  <div class="nav-item active" onclick="showTab('betslip')"><span class="nav-icon">🎯</span> Bet Slip</div>
  <div class="nav-item" onclick="showTab('predictions')"><span class="nav-icon">📊</span> All Predictions</div>
  <div class="nav-section">History</div>
  <div class="nav-item" onclick="showTab('ledger')"><span class="nav-icon">📒</span> Bet Ledger</div>
  <div class="nav-item" onclick="showTab('performance')"><span class="nav-icon">📈</span> Performance</div>
  <div class="nav-section">System</div>
  <div class="nav-item" onclick="showTab('pipeline')"><span class="nav-icon">⚙️</span> Pipeline</div>
  <div class="nav-item" onclick="showTab('models')"><span class="nav-icon">🧠</span> Models</div>
  <div class="nav-section">Trading</div>
  <div class="nav-item" onclick="showTab('builder')"><span class="nav-icon">🏗️</span> Bet Builder</div>
  <div class="nav-item" onclick="showTab('accumulators')"><span class="nav-icon">🔗</span> Accumulators</div>
  <div class="nav-item" onclick="showTab('exotics')"><span class="nav-icon">🎰</span> Exotic Markets</div>
  <div class="nav-item" onclick="showTab('dashboard')"><span class="nav-icon">📉</span> Dashboard</div>
  <div style="padding: 20px 20px 0; border-top: 1px solid var(--border); margin-top: 16px;">
    <div style="font-size:11px; color:var(--muted);">Auto-refresh: 30s</div>
    <div id="lastRefresh" style="font-size:11px; color:var(--muted);"></div>
  </div>
</nav>

<!-- MAIN -->
<main class="main">

<!-- MORNING BRIEFING BANNER (dismissable, populated by /api/morning-briefing) -->
<div id="briefing-banner" style="display:none;background:rgba(52,201,123,.12);border:1px solid rgba(52,201,123,.4);border-radius:10px;padding:10px 14px;margin-bottom:14px;font-size:13px;color:var(--text);display:flex;align-items:center;gap:10px;">
  <span style="font-size:16px;">🌅</span>
  <span id="briefing-text" style="flex:1;"></span>
  <span id="briefing-time" style="font-size:11px;color:var(--muted);"></span>
  <button onclick="document.getElementById('briefing-banner').style.display='none'" style="background:transparent;border:none;color:var(--muted);cursor:pointer;font-size:16px;padding:0 4px;">×</button>
</div>

<!-- BET SLIP TAB -->
<div class="tab active" id="tab-betslip">
  <div class="header-bar">
    <h2>🎯 Today's Bet Slip</h2>
    <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
      <span class="refresh-dot"></span>
      <span id="betslip-date" style="color:var(--muted);font-size:13px;"></span>
      <a href="/api/pdf" class="btn btn-secondary btn-sm">📄 PDF</a>
      <button id="wa-btn" class="btn btn-primary btn-sm" onclick="sendWhatsApp()">📱 Send WhatsApp</button>
      <button class="btn btn-secondary btn-sm" onclick="refresh()">Refresh</button>
    </div>
  </div>
  <div id="wa-msg" class="msg" style="display:none;padding:10px 14px;border-radius:6px;margin-bottom:10px;font-size:13px;"></div>
  <div class="stats-row" id="betslip-stats"></div>

  <!-- Live Exposure -->
  <div class="card" id="exposure-card" style="display:none;">
    <div class="card-title" style="display:flex;justify-content:space-between;align-items:center;">
      <span>⚡ Live Exposure</span>
      <span id="exposure-next-race" style="font-size:12px;color:var(--muted);font-weight:400;"></span>
    </div>
    <div class="stats-row" id="exposure-stats"></div>
    <div class="tbl-wrap" style="padding:0 18px 16px;">
      <table id="exposure-table">
        <thead><tr>
          <th>Horse</th><th>Course</th><th>Time</th><th>Type</th><th>Odds</th><th>Stake</th><th>Exp P&L</th>
        </tr></thead>
        <tbody></tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div class="card-title">Selected Bets — Edge ≥ 5%</div>
    <div class="tbl-wrap">
      <table id="betslip-table">
        <thead><tr>
          <th>Time</th><th>Course</th><th>Horse</th><th>SP</th>
          <th>Model Prob</th><th>Edge</th><th>Kelly %</th><th>Stake</th><th>Type</th>
        </tr></thead>
        <tbody></tbody>
      </table>
    </div>
  </div>
</div>

<!-- PREDICTIONS TAB -->
<div class="tab" id="tab-predictions">
  <div class="header-bar">
    <h2>📊 All Predictions</h2>
    <button class="btn btn-secondary btn-sm" onclick="refresh()">Refresh</button>
  </div>
  <div id="predictions-content"></div>
</div>

<!-- LEDGER TAB -->
<div class="tab" id="tab-ledger">
  <div class="header-bar">
    <h2>📒 Bet Ledger</h2>
    <button class="btn btn-secondary btn-sm" onclick="refresh()">Refresh</button>
  </div>
  <div class="stats-row" id="ledger-stats"></div>
  <div class="card">
    <div class="card-title">Full History</div>
    <div class="tbl-wrap">
      <table id="ledger-table">
        <thead><tr>
          <th>Date</th><th>Time</th><th>Course</th><th>Horse</th>
          <th>SP</th><th>Edge</th><th>Stake</th><th>Result</th><th>P&amp;L</th><th>Action</th>
        </tr></thead>
        <tbody></tbody>
      </table>
    </div>
  </div>
</div>

<!-- PERFORMANCE TAB -->
<div class="tab" id="tab-performance">
  <div class="header-bar">
    <h2>📈 Performance</h2>
    <button class="btn btn-secondary btn-sm" onclick="refresh()">Refresh</button>
  </div>

  <!-- Bankroll Over Time (K18) -->
  <div class="card">
    <div class="card-title" style="display:flex;justify-content:space-between;align-items:center;">
      <span>💰 Bankroll Over Time</span>
      <div style="display:flex;gap:6px;">
        <button class="btn btn-sm btn-secondary" onclick="setBankrollRange(7)">7D</button>
        <button class="btn btn-sm btn-secondary" onclick="setBankrollRange(30)">30D</button>
        <button class="btn btn-sm btn-secondary" onclick="setBankrollRange(90)">90D</button>
        <button class="btn btn-sm btn-secondary" onclick="setBankrollRange(0)">ALL</button>
      </div>
    </div>
    <div id="bankroll-chart-wrap" style="position:relative;height:260px;">
      <svg id="bankroll-svg" width="100%" height="260" style="overflow:visible;"></svg>
      <div id="bankroll-tooltip" style="display:none;position:absolute;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:12px;pointer-events:none;z-index:10;box-shadow:0 4px 12px rgba(0,0,0,.4);"></div>
    </div>
    <div style="display:flex;gap:16px;justify-content:center;margin-top:8px;font-size:11px;color:var(--muted);">
      <span><span style="display:inline-block;width:12px;height:3px;background:var(--green);border-radius:2px;vertical-align:middle;margin-right:4px;"></span>Cumulative P&L</span>
      <span><span style="display:inline-block;width:12px;height:3px;background:var(--muted);border-radius:2px;vertical-align:middle;margin-right:4px;border-top:2px dashed var(--muted);height:0;"></span>7-day avg</span>
    </div>
  </div>

  <!-- Plain-English intro -->
  <div class="card" style="background:linear-gradient(135deg,rgba(79,142,247,.05),rgba(52,201,123,.04));border-color:rgba(79,142,247,.25);margin-bottom:14px;">
    <div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap;">
      <div style="font-size:28px;flex-shrink:0;">📊</div>
      <div style="flex:1;min-width:240px;">
        <div style="font-weight:600;font-size:15px;margin-bottom:4px;">Your ledger at a glance</div>
        <div id="perf-oneliner" style="font-size:13px;color:var(--muted);line-height:1.45;">Loading…</div>
      </div>
    </div>
  </div>

  <div class="stats-row" id="perf-stats"></div>

  <div class="card">
    <div class="card-title">💵 P&amp;L by Day <span style="font-size:11px;color:var(--muted);font-weight:normal;">(bars = profit per racing day)</span></div>
    <div id="pnl-chart" style="height:200px; display:flex; align-items:flex-end; gap:8px; padding:10px 0;"></div>
  </div>

  <div class="card">
    <div class="card-title">🎯 Results by Edge Band <span style="font-size:11px;color:var(--muted);font-weight:normal;">(higher edge = model thinks horse is a bigger bargain vs market)</span></div>
    <div class="tbl-wrap">
      <table id="edge-band-table">
        <thead><tr><th>Edge Band</th><th>Bets</th><th>W</th><th>L</th><th>Strike %</th><th>P&amp;L</th><th>ROI</th></tr></thead>
        <tbody></tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div class="card-title">🏇 Best Courses <span style="font-size:11px;color:var(--muted);font-weight:normal;">(where we've been most profitable)</span></div>
    <div class="tbl-wrap">
      <table id="course-table">
        <thead><tr><th>Course</th><th>Bets</th><th>W</th><th>Strike %</th><th>P&amp;L</th></tr></thead>
        <tbody></tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div class="card-title">📊 Per-Strategy 7-Day ROI <span style="font-size:11px;color:var(--muted);font-weight:normal;">(last 7 days including today)</span></div>
    <div id="strategy-roi-bars" style="margin-bottom:12px;"></div>
    <div class="tbl-wrap">
      <table id="strategy-roi-table">
        <thead><tr><th>Strategy</th><th>Bets</th><th>Wins</th><th>Strike %</th><th>Stake</th><th>P&amp;L</th><th>ROI</th></tr></thead>
        <tbody id="strategy-roi-body"></tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div class="card-title">🏇 Per-Course Performance Breakdown</div>
    <div style="display:flex;gap:10px;margin-bottom:10px;flex-wrap:wrap;">
      <input type="text" id="course-filter" placeholder="Filter courses..." style="flex:1;min-width:140px;background:var(--surface);border:1px solid var(--border);color:var(--text);padding:6px 10px;border-radius:6px;font-size:12px;">
      <select id="course-min-bets" style="background:var(--surface);border:1px solid var(--border);color:var(--text);padding:6px 10px;border-radius:6px;font-size:12px;">
        <option value="0">All</option>
        <option value="5">≥5 bets</option>
        <option value="10">≥10 bets</option>
      </select>
    </div>
    <div class="tbl-wrap">
      <table id="course-breakdown-table">
        <thead><tr>
          <th style="cursor:pointer" onclick="_sortCoursePerf('course')">Course</th>
          <th style="cursor:pointer" onclick="_sortCoursePerf('bets')">Bets</th>
          <th style="cursor:pointer" onclick="_sortCoursePerf('wins')">Wins</th>
          <th style="cursor:pointer" onclick="_sortCoursePerf('strike_pct')">Strike %</th>
          <th style="cursor:pointer" onclick="_sortCoursePerf('avg_edge')">Avg Edge</th>
          <th style="cursor:pointer" onclick="_sortCoursePerf('total_stake')">Stake</th>
          <th style="cursor:pointer" onclick="_sortCoursePerf('total_pnl')">P&amp;L</th>
          <th style="cursor:pointer" onclick="_sortCoursePerf('roi_pct')">ROI</th>
          <th style="cursor:pointer" onclick="_sortCoursePerf('recent_form')">Last 5</th>
        </tr></thead>
        <tbody></tbody>
      </table>
    </div>
  </div>

  <div class="card">
    <div class="card-title">🎯 Course Bias Visualisation</div>
    <div id="course-bias-chart-wrap" style="position:relative;height:220px;">
      <svg id="course-bias-svg" width="100%" height="220" style="overflow:visible;"></svg>
      <div id="course-bias-tooltip" style="display:none;position:absolute;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-size:12px;pointer-events:none;z-index:10;box-shadow:0 4px 12px rgba(0,0,0,.4);"></div>
    </div>
    <div style="margin-top:10px;">
      <div style="font-size:12px;font-weight:600;color:var(--text);margin-bottom:6px;">Top 5 Most Biased Courses</div>
      <div id="course-bias-top5"></div>
    </div>
  </div>

  <div class="card" style="background:rgba(245,200,66,.04);border-color:rgba(245,200,66,.25);">
    <div class="card-title" style="color:var(--yellow);">ℹ️ How to read this page</div>
    <ul style="font-size:12.5px;color:var(--muted);line-height:1.6;margin:6px 0 0 20px;padding:0;">
      <li><b style="color:var(--text);">Bets Settled</b>: number of completed (non-void) bets in the ledger.</li>
      <li><b style="color:var(--text);">Win Rate</b>: winners divided by settled bets. High SP winners count the same as short.</li>
      <li><b style="color:var(--text);">Total P&amp;L</b>: running profit (or loss) in pounds. Green = ahead.</li>
      <li><b style="color:var(--text);">ROI</b>: total P&amp;L divided by total stake. +50% means £1.50 back per £1 staked.</li>
      <li><b style="color:var(--text);">Edge Band</b>: model prob minus market prob. Higher edge = bigger implied bargain. Best-edge bands should have higher ROI.</li>
    </ul>
  </div>
</div>

<!-- PIPELINE TAB -->
<div class="tab" id="tab-pipeline">
  <div class="header-bar">
    <h2>⚙️ Pipeline Controls</h2>
    <div id="pipe-status" style="font-size:13px; color:var(--muted);"></div>
  </div>
  <div class="pipeline-grid">
    <div class="pipe-btn" id="pipe-scrape" onclick="runPipe('scrape')">
      <div class="pipe-icon">🇬🇧</div><div style="font-weight:600; margin-bottom:3px;">Scrape UK</div>
      <div class="pipe-label">Today's UK card</div>
    </div>
    <div class="pipe-btn" id="pipe-scrape_ie" onclick="runPipe('scrape_ie')">
      <div class="pipe-icon">🇮🇪</div><div style="font-weight:600; margin-bottom:3px;">Scrape IE</div>
      <div class="pipe-label">Today's Irish card</div>
    </div>
    <div class="pipe-btn" id="pipe-predict" onclick="runPipe('predict')">
      <div class="pipe-icon">🤖</div><div style="font-weight:600; margin-bottom:3px;">Predict</div>
      <div class="pipe-label">H3 live execution</div>
    </div>
    <div class="pipe-btn" id="pipe-fullrun" onclick="runPipe('fullrun')" style="background:linear-gradient(135deg,rgba(52,201,123,.18),rgba(79,142,247,.12));border-color:rgba(52,201,123,.6);grid-column:span 2;">
      <div class="pipe-icon" style="font-size:28px;">🚀</div>
      <div style="font-weight:700;margin-bottom:3px;font-size:15px;color:var(--green)">Run Everything</div>
      <div class="pipe-label">Scrape + Predict + Regime Gate + Betslip (~60s)</div>
    </div>
    <div class="pipe-btn" id="pipe-betslip_smart" onclick="runPipe('betslip_smart')">
      <div class="pipe-icon">🎯</div><div style="font-weight:600; margin-bottom:3px;">Build Betslip Only</div>
      <div class="pipe-label">Regime gate + handicap head (skip scrape)</div>
    </div>
    <div class="pipe-btn" id="pipe-betslip" onclick="runPipe('betslip')" style="opacity:.6;">
      <div class="pipe-icon">🎯</div><div style="font-weight:600; margin-bottom:3px;">Build Betslip (legacy)</div>
      <div class="pipe-label">Direct uk_h3_betslip.py</div>
    </div>
    <div class="pipe-btn" id="pipe-odds" onclick="runPipe('odds')">
      <div class="pipe-icon">💹</div><div style="font-weight:600; margin-bottom:3px;">Odds Bridge</div>
      <div class="pipe-label">Fetch live odds</div>
    </div>
    <div class="pipe-btn" id="pipe-dashboard" onclick="runPipe('dashboard')">
      <div class="pipe-icon">📋</div><div style="font-weight:600; margin-bottom:3px;">Dashboard</div>
      <div class="pipe-label">Build bet slip</div>
    </div>
    <div class="pipe-btn" id="pipe-pipeline" onclick="runPipe('pipeline')">
      <div class="pipe-icon">🚀</div><div style="font-weight:600; margin-bottom:3px;">Full Pipeline</div>
      <div class="pipe-label">All stages</div>
    </div>
    <div class="pipe-btn" id="pipe-rebuild" onclick="runPipe('rebuild')">
      <div class="pipe-icon">🔧</div><div style="font-weight:600; margin-bottom:3px;">Build State</div>
      <div class="pipe-label">Elo + form</div>
    </div>
    <div class="pipe-btn" id="pipe-retrain" onclick="confirmRetrain()">
      <div class="pipe-icon">🧠</div><div style="font-weight:600; margin-bottom:3px;">Retrain H3</div>
      <div class="pipe-label">Full model retrain</div>
    </div>
  </div>
  <div class="card">
    <div class="card-title" style="display:flex;justify-content:space-between;">
      <span>Console Output</span>
      <button class="btn btn-secondary btn-sm" onclick="clearConsole()">Clear</button>
    </div>
    <div class="console" id="console"></div>
  </div>
</div>

<!-- MODELS TAB -->
<div class="tab" id="tab-models">
  <div class="header-bar">
    <h2>🧠 Model Status</h2>
    <button class="btn btn-secondary btn-sm" onclick="refresh()">Refresh</button>
  </div>
  <div class="card" style="max-width:500px;">
    <div class="card-title">Model Files — uk_h2</div>
    <div id="model-list"></div>
  </div>
  <div class="card" style="max-width:500px;">
    <div class="card-title">AUC Scoreboard (Last Retrain)</div>
    <table><tbody id="auc-table"></tbody></table>
  </div>
</div>


<!-- BET BUILDER TAB -->
<div class="tab" id="tab-builder">
  <div class="header-bar">
    <h2>🏗️ Bet Builder</h2>
    <div style="display:flex;gap:8px;align-items:center;">
      <button class="btn btn-secondary btn-sm" onclick="loadBuilder()">Refresh</button>
      <button class="btn btn-primary btn-sm" onclick="saveBuilderSlip()">💾 Save Slip</button>
    </div>
  </div>
  <div id="builder-save-msg" style="display:none;margin-bottom:10px;padding:10px 14px;border-radius:6px;font-size:13px;"></div>
  <div class="builder-layout">
    <!-- Runner grid -->
    <div class="builder-runners">
      <div class="chip-row" id="builder-course-chips"><span class="chip active" data-course="all" onclick="bldCourse(this)">All Courses</span></div>
      <div class="chip-row">
        <span class="chip active" data-sp="all"   onclick="bldSp(this)">All SP</span>
        <span class="chip" data-sp="fav"  onclick="bldSp(this)">Fav (&lt;5)</span>
        <span class="chip" data-sp="mid"  onclick="bldSp(this)">5–10</span>
        <span class="chip" data-sp="out"  onclick="bldSp(this)">10–20</span>
        <span class="chip" data-sp="long" onclick="bldSp(this)">Longshot 20+</span>
      </div>
      <div id="builder-runner-list" style="margin-top:4px;"></div>
    </div>
    <!-- Slip panel -->
    <div style="position:sticky;top:24px;">
      <div class="card" style="display:flex;flex-direction:column;max-height:calc(100vh - 80px);">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px;">
          <div class="card-title" style="margin:0;">My Slip</div>
          <span id="slip-count" class="badge badge-blue">0</span>
        </div>
        <!-- Configure panel (shown when a runner is selected) -->
        <div id="slip-configure" style="display:none;border-bottom:1px solid var(--border);padding-bottom:14px;margin-bottom:12px;">
          <div id="slip-configure-horse" style="font-weight:700;font-size:14px;margin-bottom:4px;"></div>
          <div id="slip-configure-meta" style="font-size:11px;color:var(--muted);margin-bottom:10px;"></div>
          <div class="bet-type-tabs">
            <span class="bet-type-tab active" data-btype="win"      onclick="bldBetType(this)">WIN</span>
            <span class="bet-type-tab"        data-btype="place"    onclick="bldBetType(this)">PLACE</span>
            <span class="bet-type-tab"        data-btype="each_way" onclick="bldBetType(this)">EACH-WAY</span>
            <span class="bet-type-tab"        data-btype="longshot" onclick="bldBetType(this)">LONGSHOT</span>
          </div>
          <div id="slip-stats" style="font-size:12px;background:var(--surface);border:1px solid var(--border);border-radius:6px;padding:8px 10px;margin-bottom:10px;line-height:1.6;"></div>
          <div class="input-row">
            <label>Stake £</label>
            <input type="number" id="slip-stake" value="2.00" min="0.10" step="0.50" oninput="bldUpdateStats()">
          </div>
          <button class="btn btn-green" style="width:100%;margin-top:2px;" onclick="addToSlip()">+ Add to Slip</button>
        </div>
        <div id="slip-empty" style="flex:1;display:flex;align-items:center;justify-content:center;color:var(--muted);font-size:13px;padding:20px;">Click a runner to start building</div>
        <div id="slip-items" style="flex:1;overflow-y:auto;"></div>
        <div id="slip-footer" style="display:none;" class="slip-total">
          <div style="display:flex;justify-content:space-between;margin-bottom:4px;">
            <span style="color:var(--muted);font-size:12px;">Total Stake</span>
            <span id="slip-total-stake" style="font-weight:600;"></span>
          </div>
          <div style="display:flex;justify-content:space-between;margin-bottom:6px;">
            <span style="color:var(--muted);font-size:12px;">Exp. P&amp;L</span>
            <span id="slip-total-pnl" style="font-weight:600;"></span>
          </div>
          <div id="slip-correlation-warn" style="display:none;font-size:11px;color:var(--yellow);margin-bottom:8px;">⚠️ Same-race correlation detected</div>
          <div style="display:flex;gap:8px;">
            <button class="btn btn-secondary btn-sm" style="flex:1" onclick="clearSlip()">Clear</button>
            <button class="btn btn-primary btn-sm" style="flex:2" onclick="saveBuilderSlip()">💾 Save Slip</button>
          </div>
        </div>
      </div>
    </div>
  </div>
</div>

<!-- ACCUMULATORS TAB -->
<div class="tab" id="tab-accumulators">
  <div class="header-bar">
    <h2>🔗 Accumulators</h2>
    <button class="btn btn-secondary btn-sm" onclick="loadAccumulators()">Refresh</button>
  </div>

  <!-- TODAY'S LIVE ACCUMULATORS: auto-generated from today's betslip -->
  <div class="card" style="margin-bottom:14px;background:linear-gradient(135deg,rgba(52,201,123,.05),rgba(79,142,247,.04));border-color:rgba(52,201,123,.3);">
    <div class="card-title">🟢 Today's Live Accumulators <span style="font-size:11px;color:var(--muted);font-weight:normal;">(auto-built from current betslip — paper only)</span></div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:10px;">
      All 2-to-6 leg combinations of today's slip bets. Shows what the acca would return IF all legs win.
      Paper-only — not placed. Restated when the live betslip changes.
    </div>
    <div id="accu-live-stats" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:12px;"></div>
    <div id="accu-live-combos" style="font-size:12px;color:var(--muted);">Loading…</div>
  </div>

  <!-- PAPER-TRADE BASELINE: auto-generated from last N days of placed bets -->
  <div class="card" style="margin-bottom:14px;">
    <div class="card-title">🧪 Paper-Baseline — what accumulators from your placed bets would have paid</div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:12px;">
      Auto-built from every 2-to-6 leg combination of bets already in the ledger.
      Same-day, same bet-type only. Paper stake £1 per accumulator. Not traded —
      this is a reference for what compound bets WOULD have returned on top of
      the main slip.
    </div>
    <div id="accu-baseline-stats" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-bottom:14px;"></div>
    <div style="overflow-x:auto;">
      <table id="accu-baseline-by-legs" style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead><tr style="text-align:left;color:var(--muted);border-bottom:1px solid var(--border);">
          <th style="padding:8px 6px;">Leg count</th>
          <th style="padding:8px 6px;">Combos</th>
          <th style="padding:8px 6px;">Winners</th>
          <th style="padding:8px 6px;">Hit %</th>
          <th style="padding:8px 6px;">Total stake</th>
          <th style="padding:8px 6px;">Paper P&amp;L</th>
          <th style="padding:8px 6px;">ROI</th>
        </tr></thead>
        <tbody></tbody>
      </table>
    </div>
    <div style="margin-top:14px;">
      <div style="font-weight:600;font-size:13px;margin-bottom:8px;">🏆 Winning accumulators</div>
      <div id="accu-baseline-winners" style="font-size:12px;color:var(--muted);">Loading…</div>
    </div>
    <div style="margin-top:14px;">
      <div style="font-weight:600;font-size:13px;margin-bottom:8px;">🔝 Top-5 by landing probability (per leg count)</div>
      <div id="accu-baseline-topodds" style="font-size:12px;color:var(--muted);"></div>
    </div>
  </div>

  <div style="display:grid;grid-template-columns:1fr 340px;gap:16px;">
    <div>
      <div class="card">
        <div class="card-title">Select 2–5 Legs from Today’s Runners</div>
        <div class="chip-row" id="accu-course-chips"><span class="chip active" data-course="all" onclick="accuCourse(this)">All Courses</span></div>
        <div id="accu-runner-list"><div style="color:var(--muted);text-align:center;padding:30px;">Loading&hellip;</div></div>
      </div>
    </div>
    <div>
      <div class="card" style="position:sticky;top:24px;">
        <div class="card-title">Accumulator Slip</div>
        <div id="accu-legs-list" style="min-height:50px;"><div style="color:var(--muted);font-size:13px;text-align:center;padding:16px 0;">Tick runners on the left</div></div>
        <div class="accu-joint" id="accu-stats" style="display:none;">
          <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:12px;">
            <div><div style="font-size:11px;color:var(--muted)">Joint Prob</div><div id="accu-joint-prob" style="font-size:20px;font-weight:700;"></div></div>
            <div><div style="font-size:11px;color:var(--muted)">Combined Odds</div><div id="accu-combined-odds" style="font-size:20px;font-weight:700;"></div></div>
            <div><div style="font-size:11px;color:var(--muted)">Edge</div><div id="accu-edge" style="font-size:20px;font-weight:700;"></div></div>
            <div><div style="font-size:11px;color:var(--muted)">Suggested Stake</div><div id="accu-kelly-stake" style="font-size:20px;font-weight:700;"></div></div>
          </div>
          <div id="accu-edge-warn" style="display:none;font-size:12px;color:var(--red);margin-bottom:8px;">⚠️ Edge below 10% — accumulator not recommended</div>
          <div class="input-row">
            <label>Stake £</label>
            <input type="number" id="accu-stake" value="2.00" min="0.10" step="0.50">
          </div>
          <button class="btn btn-primary" style="width:100%;" onclick="saveAccumulator()">🔗 Add to Bet Slip</button>
        </div>
        <div id="accu-save-msg" style="display:none;margin-top:8px;padding:8px 12px;border-radius:6px;font-size:12px;"></div>
      </div>
    </div>
  </div>
</div>

<!-- EXOTIC MARKETS TAB -->
<div class="tab" id="tab-exotics">
  <div class="header-bar">
    <h2>🎰 Exotic Markets</h2>
    <div style="display:flex;gap:8px;align-items:center;">
      <select id="exotic-type" onchange="renderExotics()" style="background:var(--surface);border:1px solid var(--border);color:var(--text);padding:6px 10px;border-radius:6px;font-size:13px;">
        <option value="exacta">Exacta (1st → 2nd)</option>
        <option value="tricast">Tricast (1st → 2nd → 3rd)</option>
      </select>
      <button class="btn btn-secondary btn-sm" onclick="loadExotics()">Refresh</button>
    </div>
  </div>
  <div class="card" style="margin-bottom:14px;padding:10px 16px;background:rgba(245,200,66,.06);border-color:rgba(245,200,66,.3);">
    <span style="font-size:12px;color:var(--yellow);">⚠️ Betfair exotic prices not available in predictions JSON. Odds are sim-implied fair values (Harville model). All combos flagged <b>No mkt price</b> — use as reference only.</span>
  </div>
  <div id="exotic-content"></div>
</div>

<!-- DASHBOARD TAB -->
<div class="tab" id="tab-dashboard">
  <div class="header-bar">
    <h2>📉 Dashboard</h2>
    <button class="btn btn-secondary btn-sm" onclick="loadDashboard()">Refresh</button>
  </div>
  <div class="stats-row" id="dash-stats"></div>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:16px;margin-bottom:18px;">
    <div class="card">
      <div class="card-title">Running P&amp;L 2026 (cumulative)</div>
      <div id="dash-roi-chart" style="height:140px;display:flex;align-items:flex-end;gap:3px;padding:4px 0;overflow:hidden;"></div>
    </div>
    <div class="card">
      <div class="card-title">Weekly P&amp;L This Month</div>
      <div id="dash-weekly-chart" style="height:140px;display:flex;align-items:flex-end;gap:6px;padding:4px 0;overflow:hidden;"></div>
    </div>
  </div>
  <div class="card">
    <div class="card-title">Model Drift Alarm <span style="font-size:11px;color:var(--muted);font-weight:normal;">(defensive kill-switch)</span></div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:12px;">Traffic-light on live model health: calibration drift, strike-rate drift, and per-bet edge drift vs backtest baseline. HALT state pauses live betting.</div>
    <div id="drift-status-panel" style="min-height:80px;"><div style="color:var(--muted);font-size:13px;">Loading...</div></div>
  </div>
  <div class="card">
    <div class="card-title">Calibration Check — Model Honesty</div>
    <div style="font-size:12px;color:var(--muted);margin-bottom:12px;">Predicted prob (back-calculated from edge &amp; SP) vs actual strike rate. Blue = model, green = reality. They should overlap for a well-calibrated model.</div>
    <div id="calibration-chart"></div>
  </div>
  <div class="card">
    <div class="card-title">Model Scoreboard</div>
    <div id="dash-scoreboard"></div>
  </div>
</div>

</main>
</div>

<!-- SETTLE MODAL -->
<div class="overlay" id="settle-overlay">
  <div class="modal">
    <h3>Settle Bet</h3>
    <div id="settle-info" style="color:var(--muted);font-size:13px;margin-bottom:14px;"></div>
    <select id="settle-result">
      <option value="">Select result...</option>
      <option value="W">WIN</option>
      <option value="L">LOSE</option>
    </select>
    <div class="modal-btns">
      <button class="btn btn-secondary" onclick="closeSettle()">Cancel</button>
      <button class="btn btn-primary" onclick="confirmSettle()">Save</button>
    </div>
  </div>
</div>

<script>
let settleTarget = null;
// H3 baseline (horse racing) — fetched live from /api/baseline in loadModels()
let BASELINE = null;

// ── Tab routing ───────────────────────────────────────────────────────────────
function showTab(name) {
  document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.nav-item').forEach(n => n.classList.remove('active'));
  document.getElementById('tab-' + name).classList.add('active');
  event.currentTarget.classList.add('active');
  if(name === 'betslip') loadBetslip();
  if(name === 'predictions') loadPredictions();
  if(name === 'ledger') loadLedger();
  if(name === 'performance') loadPerformance();
  if(name === 'pipeline') pollConsole();
  if(name === 'models') loadModels();
  if(name === 'builder') loadBuilder();
  if(name === 'accumulators') loadAccumulators();
  if(name === 'exotics') loadExotics();
  if(name === 'dashboard') loadDashboard();
}

// ── Helpers ───────────────────────────────────────────────────────────────────
const fmt = (n, dp=2) => n == null ? '-' : parseFloat(n).toFixed(dp);
const pct = n => n == null ? '-' : (n >= 0 ? '+' : '') + fmt(n,1) + '%';
const gbp = n => n == null ? '-' : (n >= 0 ? '+' : '') + '£' + fmt(Math.abs(n));
const fmtBST = iso => !iso ? 'n/a' : new Date(iso).toLocaleString('en-GB', {timeZone:'Europe/London',day:'2-digit',month:'2-digit',year:'numeric',hour:'2-digit',minute:'2-digit'});

function statCard(label, value, color='') {
  return `<div class="stat-card"><div class="stat-label">${label}</div><div class="stat-value" style="color:${color||'var(--text)'}">${value}</div></div>`;
}

// ── Bet Slip ─────────────────────────────────────────────────────────────────
function betRowHtml(b) {
  const edgeCls = (b.edge||0) >= 10 ? 'badge-green' : (b.edge||0) < 0 ? 'badge-red' : 'badge-blue';
  // ── Key signal: why we bet this ───────────────────────────────────────────
  const modelPct = ((b.prob||0)*100).toFixed(1);
  const mktPct   = b.market_prob ? (b.market_prob*100).toFixed(1) : null;
  const gapPp    = mktPct ? ((b.prob||0)*100 - b.market_prob*100).toFixed(1) : null;
  let signalHtml = '';
  if (mktPct) {
    const gapCol = parseFloat(gapPp) > 0 ? 'var(--green)' : 'var(--red)';
    const arr = parseFloat(gapPp) > 0 ? '▲' : '▼';
    signalHtml += `<div style="font-size:10px;color:var(--muted);margin-top:2px;">H3 <b>${modelPct}%</b> vs Mkt <b>${mktPct}%</b> · <span style="color:${gapCol};font-weight:600">${arr} ${Math.abs(gapPp)}pp</span></div>`;
  }
  if (b.market_pick && b.market_pick !== b.horse) {
    signalHtml += `<div style="font-size:10px;color:var(--muted);margin-top:1px;">Mkt fav: <span style="color:#f5c842;font-weight:600">${b.market_pick}</span> — disagreement bet</div>`;
  }
  return `<tr>
    <td style="font-weight:600">${b.race_time||'-'}</td>
    <td>${b.course||'-'}</td>
    <td style="font-weight:600;color:var(--accent)">${b.horse||''}${signalHtml}</td>
    <td>${fmt(b.odds)}</td>
    <td>
      <div style="display:flex;align-items:center;gap:8px;">
        <div class="edge-bar" style="width:60px"><div class="edge-fill" style="width:${Math.min((b.prob||0)*100,100)}%"></div></div>
        <span>${pct((b.prob||0)*100)}</span>
      </div>
    </td>
    <td><span class="badge ${edgeCls}">${pct(b.edge)}</span></td>
    <td>${pct((b.kelly_frac||0)*100)}</td>
    <td style="font-weight:600">£${fmt(b.stake)}</td>
    <td><span class="badge ${b.is_aw?'badge-purple':'badge-muted'}">${b.is_aw?'AW':'Turf'}</span></td>
  </tr>`;
}

function betSectionHtml(title, badgeCls, bets) {
  const totalStake = bets.reduce((s,b)=>s+(b.stake||0),0);
  const expPnl = bets.reduce((s,b)=>s+(b.exp_pnl||0),0);
  const expCol = expPnl >= 0 ? 'var(--green)' : 'var(--red)';
  const body = bets.length
    ? `<div class="tbl-wrap" style="padding:0 18px 16px;"><table>
         <thead><tr><th>Time</th><th>Course</th><th>Horse &middot; Signal</th><th>Odds</th>
           <th>Model Prob</th><th>Edge</th><th>Kelly %</th><th>Stake</th><th>Type</th></tr></thead>
         <tbody>${bets.map(betRowHtml).join('')}</tbody>
       </table></div>`
    : '<div style="padding:0 18px 16px;color:var(--muted);">No bets in this category.</div>';
  const openAttr = bets.length ? ' open' : '';
  return `<details class="card" style="padding:0;"${openAttr}>
    <summary style="list-style:none;padding:14px 18px;cursor:pointer;display:flex;justify-content:space-between;align-items:center;">
      <span style="font-weight:700;font-size:15px;">${title} <span class="badge ${badgeCls}" style="margin-left:8px;">${bets.length}</span></span>
      <span style="color:var(--muted);font-size:12px">stake £${fmt(totalStake)} · exp <span style="color:${expCol}">${gbp(expPnl)}</span> ▸</span>
    </summary>
    ${body}
  </details>`;
}

async function loadBetslip() {
  const d = await fetch('/api/betslip').then(r=>r.json()).catch(()=>({}));
  const bets = d.bets || [];
  const gen = d.generated ? fmtBST(d.generated) : 'n/a';
  document.getElementById('betslip-date').textContent = 'Generated: ' + gen;

  // ── Stale data warning ────────────────────────────────────────────────────
  const genDate  = d.generated ? new Date(d.generated) : null;
  const todayUK  = new Date().toLocaleDateString('en-GB', {timeZone:'Europe/London'});
  const genUK    = genDate ? genDate.toLocaleDateString('en-GB', {timeZone:'Europe/London'}) : null;
  let warnEl = document.getElementById('betslip-stale-warn');
  if (!warnEl) {
    warnEl = document.createElement('div');
    warnEl.id = 'betslip-stale-warn';
    warnEl.style.cssText = 'background:rgba(245,200,66,.12);border:1px solid rgba(245,200,66,.5);color:#f5c842;padding:12px 18px;border-radius:8px;margin-bottom:16px;font-size:13px;font-weight:500;display:none;';
    const statsRow = document.getElementById('betslip-stats');
    statsRow.parentNode.insertBefore(warnEl, statsRow);
  }
  if (!genDate || genUK !== todayUK) {
    warnEl.innerHTML = '⚠️  <b>Stale bet slip.</b> Last generated: ' + gen + ' — Go to <b>Pipeline → Build Betslip</b> to generate today\'s bets before placing anything.';
    warnEl.style.display = 'block';
  } else {
    warnEl.style.display = 'none';
  }

  const totalStake = d.total_stake || bets.reduce((s,b)=>s+(b.stake||0),0);
  const expPnl = d.expected_pnl || bets.reduce((s,b)=>s+(b.exp_pnl||0),0);
  const avgEdge = bets.length ? bets.reduce((s,b)=>s+(b.edge||0),0)/bets.length : 0;
  document.getElementById('betslip-stats').innerHTML =
    statCard('Bets', bets.length) +
    statCard('Total Staked', '£' + fmt(totalStake), 'var(--accent)') +
    statCard('Avg Edge', pct(avgEdge), 'var(--green)') +
    statCard('Expected P&L', gbp(expPnl), expPnl>=0?'var(--green)':'var(--red)') +
    statCard('Bankroll', '£' + fmt(d.bankroll||0)) +
    statCard('Phase', d.phase!=null ? d.phase : '-');

  // Group by bet type and render collapsible sections
  const g = {back: [], place: [], lay: [], each_way: [], longshot: []};
  bets.forEach(b => { const t = b.bet_type || 'back'; (g[t] || (g[t] = [])).push(b); });

  const tbody = document.querySelector('#betslip-table tbody');
  const tableWrapper = document.querySelector('#betslip-table').closest('.card');
  // Replace the old single-table card with grouped sections
  if (tableWrapper) tableWrapper.style.display = 'none';

  let sectionsEl = document.getElementById('betslip-sections');
  if (!sectionsEl) {
    sectionsEl = document.createElement('div');
    sectionsEl.id = 'betslip-sections';
    tableWrapper.parentNode.insertBefore(sectionsEl, tableWrapper.nextSibling);
  }
  if (!bets.length) {
    sectionsEl.innerHTML = '<div class="card" style="color:var(--muted);text-align:center;padding:40px">No bets generated yet. Run the pipeline first.</div>';
  } else {
    const parts = [
      betSectionHtml('WIN / BACK bets', 'badge-blue', g.back),
      betSectionHtml('PLACE bets', 'badge-green', g.place),
    ];
    if (g.longshot && g.longshot.length) parts.push(betSectionHtml('LONGSHOT bets', 'badge-yellow', g.longshot));
    if (g.lay && g.lay.length) parts.push(betSectionHtml('LAY bets', 'badge-red', g.lay));
    if (g.each_way && g.each_way.length) parts.push(betSectionHtml('EACH-WAY bets', 'badge-yellow', g.each_way));
    sectionsEl.innerHTML = parts.join('');
  }
  // Also keep tbody populated as a hidden fallback for any scripts grabbing it
  tbody.innerHTML = bets.map(betRowHtml).join('');
  fetchExposure();
}

// ── Live Exposure ─────────────────────────────────────────────────────────────
async function fetchExposure() {
  try {
    const r = await fetch('/api/exposure');
    const j = await r.json();
    if (!j.ok || !j.exposure) return;
    const e = j.exposure;
    const card = document.getElementById('exposure-card');
    if (!card) return;
    if (e.n_open_bets === 0) { card.style.display = 'none'; return; }
    card.style.display = '';

    const expCol = e.expected_pnl >= 0 ? 'var(--green)' : 'var(--red)';
    document.getElementById('exposure-stats').innerHTML =
      statCard('Open Bets', e.n_open_bets) +
      statCard('Total Stake at Risk', '£' + fmt(e.total_stake_at_risk), 'var(--accent)') +
      statCard('Expected P&L', gbp(e.expected_pnl), expCol) +
      statCard('Max Win', '£' + fmt(e.max_win), 'var(--green)') +
      statCard('Max Loss', '£' + fmt(e.max_loss), 'var(--red)');

    const nextRaceEl = document.getElementById('exposure-next-race');
    if (e.next_race && nextRaceEl) {
      const next = new Date(e.next_race);
      const now = new Date();
      const diff = next - now;
      if (diff > 0) {
        const mins = Math.floor(diff / 60000);
        const hrs = Math.floor(mins / 60);
        const rem = mins % 60;
        nextRaceEl.textContent = 'Next race: ' + (hrs > 0 ? hrs + 'h ' : '') + rem + 'm';
        nextRaceEl.style.color = 'var(--accent)';
      } else {
        nextRaceEl.textContent = 'Next race: starting now';
        nextRaceEl.style.color = 'var(--red)';
      }
    } else if (nextRaceEl) {
      nextRaceEl.textContent = '';
    }

    const tbody = document.querySelector('#exposure-table tbody');
    if (tbody) {
      tbody.innerHTML = e.bets.map(b => {
        const pnlCol = (b.exp_pnl || 0) >= 0 ? 'var(--green)' : 'var(--red)';
        return '<tr>' +
          '<td style="font-weight:600">' + (b.horse || '-') + '</td>' +
          '<td>' + (b.course || '-') + '</td>' +
          '<td>' + (b.race_time || '-') + '</td>' +
          '<td><span class="badge badge-blue">' + (b.bet_type || 'back').toUpperCase() + '</span></td>' +
          '<td>' + fmt(b.odds) + '</td>' +
          '<td style="font-weight:600">£' + fmt(b.stake) + '</td>' +
          '<td style="color:' + pnlCol + ';font-weight:600">' + gbp(b.exp_pnl || 0) + '</td>' +
        '</tr>';
      }).join('');
    }
  } catch (err) { /* silent */ }
}

// ── All Predictions ───────────────────────────────────────────────────────────
async function loadPredictions() {
  const d = await fetch('/api/predictions').then(r=>r.json()).catch(()=>({}));
  const races = Object.entries(d);
  const el = document.getElementById('predictions-content');
  if(!races.length) { el.innerHTML='<div class="card" style="color:var(--muted);text-align:center;padding:40px">No predictions yet. Run: Predict</div>'; return; }
  races.sort((a,b)=>(a[1].race_time||'').localeCompare(b[1].race_time||''));
  // Group by course so the user doesn't scroll 22 separate race cards
  const byCourse = {};
  races.forEach(([id, race]) => {
    const c = race.course || '?';
    (byCourse[c] || (byCourse[c] = [])).push([id, race]);
  });
  el.innerHTML = Object.entries(byCourse).map(([course, courseRaces]) => {
    const body = courseRaces.map(([id, race]) => {
      const runners = (race.predictions||[]).slice(0, 20);
      const top = runners[0] || {};
      const runnerRows = runners.map(r => {
        const edgeBadge = (r.edge||0) >= 5 ? 'badge-green' : (r.edge||0) < 0 ? 'badge-red' : 'badge-muted';
        const rowStyle = (r.edge||0) >= 5 ? 'background:rgba(52,201,123,.04)' : '';
        const horseStyle = 'font-weight:600;' + ((r.edge||0) >= 5 ? 'color:var(--green)' : '');
        return `<tr style="${rowStyle}">
          <td style="${horseStyle}">${r.horse||''}</td>
          <td style="color:var(--muted);font-size:12px">${r.jockey||'-'}</td>
          <td>${r.or||'-'}</td>
          <td>${fmt(r.sp)}</td>
          <td>${pct((r.prob_b||0)*100)}</td>
          <td style="font-weight:600">${pct((r.prob_win||0)*100)}</td>
          <td><span class="badge ${edgeBadge}">${pct(r.edge)}</span></td>
        </tr>`;
      }).join('');
      // ── Race forecast callout ─────────────────────────────────────────────
      const sec = runners[1] || {};
      const topEdge = top.edge || 0;
      let fcText = '';
      if (top.horse) {
        fcText = `<b>Expected:</b> ${top.horse} (H3 ${pct((top.prob_win||0)*100)})`;
        if (sec.horse) fcText += ` &middot; 2nd: ${sec.horse} (${pct((sec.prob_win||0)*100)})`;
        if (topEdge >= 5) fcText += ` &middot; <span style="color:var(--green);font-weight:600">+${fmt(topEdge,1)}% edge &mdash; BET SIGNAL &#10003;</span>`;
        else if (topEdge > 0) fcText += ` &middot; <span style="color:var(--accent)">${pct(topEdge)} edge</span>`;
        else fcText += ` &middot; <span style="color:var(--muted)">No edge vs market</span>`;
      }
      return `<details class="race" style="background:rgba(255,255,255,.02);border:1px solid var(--border);border-radius:8px;margin-bottom:6px;">
        <summary style="list-style:none;padding:10px 14px;cursor:pointer;display:flex;justify-content:space-between;align-items:center;">
          <span><b>${race.race_time||''}</b> <span style="color:var(--muted);font-weight:400">— ${race.race_name||''}</span></span>
          <span style="color:var(--muted);font-size:12px">${race.runners||runners.length} runners &middot; top: ${top.horse||'-'} ${pct((top.prob_win||0)*100)} &#9658;</span>
        </summary>
        <div style="padding:0 14px 12px;">
          ${fcText ? `<div style="margin:8px 0;padding:8px 12px;background:rgba(79,142,247,.06);border-left:3px solid var(--accent);border-radius:0 6px 6px 0;font-size:12px;">${fcText}</div>` : ''}
          <div class="tbl-wrap"><table>
            <thead><tr><th>Horse</th><th>Jockey</th><th>OR</th><th>SP</th><th>Place Prob</th><th>Model Prob</th><th>Edge</th></tr></thead>
            <tbody>${runnerRows}</tbody>
          </table></div>
        </div>
      </details>`;
    }).join('');
    return `<details class="card" style="padding:0;">
      <summary style="list-style:none;padding:14px 18px;cursor:pointer;display:flex;justify-content:space-between;align-items:center;">
        <span style="font-size:16px;font-weight:700">${course}</span>
        <span style="color:var(--muted);font-size:12px">${courseRaces.length} race${courseRaces.length!==1?'s':''} ▸</span>
      </summary>
      <div style="padding:0 18px 16px;">${body}</div>
    </details>`;
  }).join('');
}

// ── Ledger ────────────────────────────────────────────────────────────────────
async function loadLedger() {
  const d = await fetch('/api/ledger').then(r=>r.json()).catch(()=>({bets:[]}));
  const bets = d.bets || [];
  const settled = bets.filter(b=>b.result==='W'||b.result==='L');
  const wins    = settled.filter(b=>b.result==='W').length;
  const losses  = settled.filter(b=>b.result==='L').length;
  const staked  = settled.reduce((s,b)=>s+(b.stake||0),0);
  const pnl     = settled.reduce((s,b)=>s+(b.pnl||0),0);
  const roi     = staked ? pnl/staked*100 : 0;

  document.getElementById('ledger-stats').innerHTML =
    statCard('Total Bets', settled.length) +
    statCard('Record', `${wins}W / ${losses}L`) +
    statCard('Strike Rate', pct(settled.length ? wins/settled.length*100 : 0), 'var(--accent)') +
    statCard('Total Staked', '£'+fmt(staked)) +
    statCard('Total P&L', (pnl>=0?'+':'')+' £'+fmt(Math.abs(pnl)), pnl>=0?'var(--green)':'var(--red)') +
    statCard('ROI', pct(roi), roi>=0?'var(--green)':'var(--red)');

  // Group by date descending
  const byDate = {};
  bets.forEach(b => { (byDate[b.date]||(byDate[b.date]=[])).push(b); });
  const tbody = document.querySelector('#ledger-table tbody');
  const rows = [];
  Object.keys(byDate).sort().reverse().forEach(dt => {
    byDate[dt].sort((a,b)=>(a.time||'').localeCompare(b.time||'')).forEach(b => {
      const isPending = b.result === '?' || !b.result;
      const resBadge = b.result==='W' ? '<span class="badge badge-green">WIN</span>'
                     : b.result==='L' ? '<span class="badge badge-red">LOSE</span>'
                     : '<span class="badge badge-muted">TBC</span>';
      const pnlStr = b.pnl!=null ? `<span style="color:${b.pnl>=0?'var(--green)':'var(--red)'};font-weight:600">${gbp(b.pnl)}</span>` : '-';
      const action = isPending
        ? `<button class="btn btn-secondary btn-sm" onclick="openSettle('${b.date}','${b.horse.replace(/'/g,"\\'")}','${b.sp}','${b.stake}')">Settle</button>`
        : '';
      rows.push(`<tr>
        <td>${b.date}</td><td>${b.time||'-'}</td><td>${b.course||'-'}</td>
        <td style="font-weight:600;color:var(--accent)">${b.horse}</td>
        <td>${fmt(b.sp)}</td>
        <td><span class="badge badge-blue">+${fmt(b.edge,1)}%</span></td>
        <td>£${fmt(b.stake)}</td>
        <td>${resBadge}</td>
        <td>${pnlStr}</td>
        <td>${action}</td>
      </tr>`);
    });
  });
  tbody.innerHTML = rows.join('') || '<tr><td colspan="10" style="text-align:center;color:var(--muted);padding:30px">No bets recorded yet.</td></tr>';
}

// ── Performance ───────────────────────────────────────────────────────────────
async function loadPerformance() {
  const d = await fetch('/api/ledger').then(r=>r.json()).catch(()=>({bets:[]}));
  const bets = d.bets.filter(b=>b.result==='W'||b.result==='L');

  const wins  = bets.filter(b=>b.result==='W').length;
  const staked= bets.reduce((s,b)=>s+(b.stake||0),0);
  const pnl   = bets.reduce((s,b)=>s+(b.pnl||0),0);
  const roi   = staked ? pnl/staked*100 : 0;
  const bestDay = (() => {
    const byD={};
    bets.forEach(b=>{(byD[b.date]||(byD[b.date]=0)); byD[b.date]+=(b.pnl||0);});
    return Object.entries(byD).sort((a,b)=>b[1]-a[1])[0];
  })();

  document.getElementById('perf-stats').innerHTML =
    statCard('Bets Settled', bets.length) +
    statCard('Win Rate', pct(bets.length?wins/bets.length*100:0), 'var(--accent)') +
    statCard('Total P&L', gbp(pnl), pnl>=0?'var(--green)':'var(--red)') +
    statCard('ROI', pct(roi), roi>=0?'var(--green)':'var(--red)') +
    (bestDay ? statCard('Best Day', bestDay[0] + ' ' + gbp(bestDay[1]), 'var(--yellow)') : '');

  // Bar chart by day
  const byDate={};
  bets.forEach(b=>{(byDate[b.date]||(byDate[b.date]={pnl:0,bets:0})); byDate[b.date].pnl+=(b.pnl||0); byDate[b.date].bets++;});
  const days = Object.keys(byDate).sort();
  const maxAbs = Math.max(...days.map(d=>Math.abs(byDate[d].pnl)), 1);

  // Plain-English headline summary (needs byDate + bestDay)
  const oneLiner = document.getElementById('perf-oneliner');
  if (oneLiner) {
    const uniqDays = days.length;
    const losses  = bets.length - wins;
    const verb    = pnl>=0 ? 'up' : 'down';
    const col     = pnl>=0 ? 'var(--green)' : 'var(--red)';
    const bestStr = bestDay ? `Best day was <b>${bestDay[0]}</b> (${gbp(bestDay[1])}).` : '';
    const pnlAbs  = gbp(Math.abs(pnl)).replace(/^\+/,'');
    oneLiner.innerHTML =
      'Over <b>' + uniqDays + '</b> racing day' + (uniqDays===1?'':'s') +
      " you've placed <b>" + bets.length + '</b> settled bets (<b>' + wins +
      '</b> winners, <b>' + losses + '</b> losers). You are ' +
      '<b style="color:' + col + '">' + verb + ' ' + pnlAbs + '</b>' +
      ' with a return of <b style="color:' + col + '">' + pct(roi) + '</b> on £' +
      fmt(staked) + ' staked. ' + bestStr;
  }
  const chart = document.getElementById('pnl-chart');
  chart.innerHTML = days.map(d => {
    const v = byDate[d].pnl;
    const h = Math.max(Math.abs(v)/maxAbs*160, 4);
    const col = v>=0 ? 'var(--green)' : 'var(--red)';
    return `<div style="display:flex;flex-direction:column;align-items:center;flex:1;min-width:40px;">
      ${v>=0?`<div style="font-size:10px;color:var(--green);margin-bottom:3px">+${fmt(v,1)}</div><div style="height:${h}px;background:${col};border-radius:4px 4px 0 0;width:100%;"></div><div style="height:4px;background:var(--border);"></div>`
            :`<div style="height:4px;background:var(--border);"></div><div style="height:${h}px;background:${col};border-radius:0 0 4px 4px;width:100%;"></div><div style="font-size:10px;color:var(--red);margin-top:3px">${fmt(v,1)}</div>`}
      <div style="font-size:10px;color:var(--muted);margin-top:4px;writing-mode:vertical-rl;transform:rotate(180deg)">${d.slice(5)}</div>
    </div>`;
  }).join('');

  // Edge bands
  const bands = {'5-7%':[5,7],'7-10%':[7,10],'10-15%':[10,15],'15%+':[15,999]};
  const bandTbody = document.querySelector('#edge-band-table tbody');
  bandTbody.innerHTML = Object.entries(bands).map(([label,[lo,hi]])=>{
    const bb = bets.filter(b=>(b.edge||0)>=lo&&(b.edge||0)<hi);
    const bw = bb.filter(b=>b.result==='W').length;
    const bs = bb.reduce((s,b)=>s+(b.stake||0),0);
    const bp = bb.reduce((s,b)=>s+(b.pnl||0),0);
    const bROI = bs ? bp/bs*100 : 0;
    return `<tr><td>${label}</td><td>${bb.length}</td><td>${bw}</td><td>${bb.length-bw}</td>
      <td>${pct(bb.length?bw/bb.length*100:0)}</td>
      <td style="color:${bp>=0?'var(--green)':'var(--red)'}">${gbp(bp)}</td>
      <td style="color:${bROI>=0?'var(--green)':'var(--red)'}">${pct(bROI)}</td></tr>`;
  }).join('');

  // Courses
  const courses={};
  bets.forEach(b=>{(courses[b.course]||(courses[b.course]={w:0,l:0,pnl:0,stake:0}));
    if(b.result==='W')courses[b.course].w++;else courses[b.course].l++;
    courses[b.course].pnl+=(b.pnl||0); courses[b.course].stake+=(b.stake||0);});
  const courseTbody = document.querySelector('#course-table tbody');
  courseTbody.innerHTML = Object.entries(courses).sort((a,b)=>b[1].pnl-a[1].pnl).map(([c,s])=>`<tr>
    <td>${c}</td><td>${s.w+s.l}</td><td>${s.w}</td>
    <td>${pct(s.w+s.l?s.w/(s.w+s.l)*100:0)}</td>
    <td style="color:${s.pnl>=0?'var(--green)':'var(--red)'}">${gbp(s.pnl)}</td>
  </tr>`).join('') || '<tr><td colspan="5" style="color:var(--muted);text-align:center">No data</td></tr>';

  fetchStrategyRoi();
  await fetchCoursePerformance();
  await fetchBankrollHistory();
  await fetchCourseBias();
}

// ── Per-Course Performance Breakdown ───────────────────────────────────────────
async function fetchCoursePerformance() {
  const d = await fetch('/api/course-performance').then(r=>r.json()).catch(()=>({ok:false, courses:[]}));
  let courses = d.courses || [];
  const tbody = document.querySelector('#course-breakdown-table tbody');
  const filterEl = document.getElementById('course-filter');
  const minBetsEl = document.getElementById('course-min-bets');
  if (!tbody) return;
  const maxROI = Math.max(...courses.map(c => Math.abs(c.roi_pct || 0)), 0.01);

  if (!window._coursePerfSort) window._coursePerfSort = {key:'total_pnl', dir:-1};

  function applySort() {
    const {key, dir} = window._coursePerfSort;
    courses.sort((a, b) => {
      const av = a[key] != null ? a[key] : 0;
      const bv = b[key] != null ? b[key] : 0;
      if (typeof av === 'string') return dir * av.localeCompare(bv);
      return dir * (av - bv);
    });
  }

  window._sortCoursePerf = function(key) {
    if (window._coursePerfSort.key === key) window._coursePerfSort.dir *= -1;
    else { window._coursePerfSort.key = key; window._coursePerfSort.dir = -1; }
    applySort();
    renderRows();
  };

  function renderRows() {
    const text = (filterEl ? filterEl.value : '').toLowerCase().trim();
    const minBets = parseInt(minBetsEl ? minBetsEl.value : '0', 10) || 0;
    const filtered = courses.filter(c => {
      if (minBets && (c.bets || 0) < minBets) return false;
      if (text && !(c.course || '').toLowerCase().includes(text)) return false;
      return true;
    });
    tbody.innerHTML = filtered.map(c => {
      const roi = c.roi_pct || 0;
      const barWidth = Math.min(Math.abs(roi) / maxROI * 100, 100);
      const barColor = roi >= 0 ? 'var(--green)' : 'var(--red)';
      const pnlColor = (c.total_pnl || 0) >= 0 ? 'var(--green)' : 'var(--red)';
      const roiColor = roi >= 0 ? 'var(--green)' : 'var(--red)';
      return `<tr>
        <td>${c.course}</td>
        <td>${c.bets}</td>
        <td>${c.wins}</td>
        <td>${pct(c.strike_pct)}</td>
        <td>${pct(c.avg_edge)}</td>
        <td>£${fmt(c.total_stake)}</td>
        <td style="color:${pnlColor}">${gbp(c.total_pnl)}</td>
        <td>
          <div style="display:flex;align-items:center;gap:6px;">
            <span style="color:${roiColor};white-space:nowrap;">${pct(roi)}</span>
            <div style="flex:1;min-width:40px;height:6px;background:var(--surface);border-radius:3px;overflow:hidden;">
              <div style="width:${barWidth}%;height:100%;background:${barColor};"></div>
            </div>
          </div>
        </td>
        <td style="font-family:monospace;font-size:11px;letter-spacing:1px;">${c.recent_form || '-'}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="9" style="color:var(--muted);text-align:center;padding:20px;">No courses match filters.</td></tr>';
  }

  applySort();
  renderRows();
  if (!window._coursePerfInit) {
    if (filterEl) filterEl.addEventListener('input', renderRows);
    if (minBetsEl) minBetsEl.addEventListener('change', renderRows);
    window._coursePerfInit = true;
  }
}

// ── Course Bias Visualisation ─────────────────────────────────────────────────
async function fetchCourseBias() {
  const svg = document.getElementById('course-bias-svg');
  const top5 = document.getElementById('course-bias-top5');
  if (!svg) return;
  try {
    const d = await fetch('/api/course-bias').then(r=>r.json()).catch(()=>({ok:false, biases:[]}));
    const biases = d.biases || [];
    if (!biases.length) {
      svg.innerHTML = '<text x="50%" y="50%" text-anchor="middle" fill="var(--muted)" font-size="13">No course data (min 3 bets)</text>';
      if (top5) top5.innerHTML = '';
      return;
    }
    renderCourseBiasSvg(biases);
    renderCourseBiasTop5(biases);
  } catch (e) {
    if (svg) svg.innerHTML = '<text x="50%" y="50%" text-anchor="middle" fill="var(--muted)" font-size="13">Error loading bias data</text>';
  }
}

function renderCourseBiasSvg(data) {
  const svg = document.getElementById('course-bias-svg');
  if (!svg) return;
  const width = svg.clientWidth || 800;
  const height = 220;
  const pad = {top: 10, right: 14, bottom: 34, left: 44};
  const W = width - pad.left - pad.right;
  const H = height - pad.top - pad.bottom;

  const xs = data.map(d => d.expected_roi);
  const ys = data.map(d => d.actual_roi);
  const allVals = [...xs, ...ys];
  let minVal = Math.min(...allVals, 0);
  let maxVal = Math.max(...allVals, 0);
  const range = maxVal - minVal || 1;
  const padAmt = range * 0.12;
  let minAxis = minVal - padAmt;
  let maxAxis = maxVal + padAmt;
  const axisRange = maxAxis - minAxis || 1;

  const xScale = v => pad.left + ((v - minAxis) / axisRange) * W;
  const yScale = v => pad.top + H - ((v - minAxis) / axisRange) * H;

  // Grid lines
  let gridLines = '';
  const xLabels = [];
  const yLabels = [];
  const nGrid = 5;
  for (let g = 0; g <= nGrid; g++) {
    const v = minAxis + (axisRange * (g / nGrid));
    const y = yScale(v);
    const x = xScale(v);
    gridLines += `<line x1="${pad.left}" y1="${y}" x2="${pad.left + W}" y2="${y}" stroke="var(--border)" stroke-width="1" opacity="0.4"/>`;
    gridLines += `<line x1="${x}" y1="${pad.top}" x2="${x}" y2="${pad.top + H}" stroke="var(--border)" stroke-width="1" opacity="0.4"/>`;
    yLabels.push(`<text x="${pad.left - 6}" y="${y + 4}" text-anchor="end" fill="var(--muted)" font-size="10">${fmt(v,1)}%</text>`);
    xLabels.push(`<text x="${x}" y="${height - 6}" text-anchor="middle" fill="var(--muted)" font-size="10">${fmt(v,1)}%</text>`);
  }

  // Diagonal y=x
  const diag = `<line x1="${xScale(minAxis)}" y1="${yScale(minAxis)}" x2="${xScale(maxAxis)}" y2="${yScale(maxAxis)}" stroke="var(--muted)" stroke-width="1" stroke-dasharray="4,4" opacity="0.5"/>`;

  // Dots
  const maxBets = Math.max(...data.map(d => d.bets), 1);
  const minBets = Math.min(...data.map(d => d.bets), maxBets);
  const radius = bets => {
    if (maxBets === minBets) return 9;
    return 4 + (bets - minBets) / (maxBets - minBets) * 10;
  };

  const dots = data.map((d, i) => {
    const cx = xScale(d.expected_roi);
    const cy = yScale(d.actual_roi);
    const r = radius(d.bets);
    const color = d.bias > 0 ? 'var(--green)' : (d.bias < 0 ? 'var(--red)' : 'var(--muted)');
    return `<circle cx="${cx}" cy="${cy}" r="${r}" fill="${color}" opacity="0.85"
      onmouseenter="showCourseBiasTooltip(event,${i})" onmouseleave="hideCourseBiasTooltip()"/>`;
  }).join('');

  // Axis labels
  const xAxisLabel = `<text x="${pad.left + W/2}" y="${height - 20}" text-anchor="middle" fill="var(--muted)" font-size="11" font-weight="600">Expected ROI (%)</text>`;
  const yAxisLabel = `<text x="12" y="${pad.top + H/2}" text-anchor="middle" fill="var(--muted)" font-size="11" font-weight="600" transform="rotate(-90,12,${pad.top + H/2})">Actual ROI (%)</text>`;

  svg.innerHTML = `
    ${gridLines}
    ${diag}
    ${yLabels.join('')}
    ${xLabels.join('')}
    ${dots}
    ${xAxisLabel}
    ${yAxisLabel}
  `;

  window._courseBiasData = data;
}

function renderCourseBiasTop5(data) {
  const container = document.getElementById('course-bias-top5');
  if (!container) return;
  const top5 = data.slice(0, 5);
  const maxAbsBias = Math.max(...top5.map(d => Math.abs(d.bias)), 0.01);
  container.innerHTML = top5.map(d => {
    const barWidth = Math.min(Math.abs(d.bias) / maxAbsBias * 100, 100);
    const barColor = d.bias >= 0 ? 'var(--green)' : 'var(--red)';
    const sign = d.bias > 0 ? '+' : '';
    return `<div style="display:flex;align-items:center;gap:8px;font-size:12px;">
      <div style="width:90px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:600;">${d.course}</div>
      <div style="flex:1;min-width:60px;height:8px;background:var(--surface);border-radius:4px;overflow:hidden;">
        <div style="width:${barWidth}%;height:100%;background:${barColor};"></div>
      </div>
      <div style="width:60px;text-align:right;color:${barColor};font-weight:600;">${sign}${fmt(d.bias,1)}%</div>
    </div>`;
  }).join('');
}

function showCourseBiasTooltip(evt, idx) {
  const tooltip = document.getElementById('course-bias-tooltip');
  const data = window._courseBiasData;
  if (!tooltip || !data || !data[idx]) return;
  const d = data[idx];
  const wrap = document.getElementById('course-bias-chart-wrap');
  const rect = wrap.getBoundingClientRect();
  tooltip.style.display = 'block';
  const biasColor = d.bias > 0 ? 'var(--green)' : (d.bias < 0 ? 'var(--red)' : 'var(--muted)');
  tooltip.innerHTML = `
    <div style="font-weight:700;margin-bottom:4px;">${d.course}</div>
    <div>Bets: ${d.bets} &nbsp;|&nbsp; Wins: ${d.wins} (${pct(d.strike_pct)})</div>
    <div>Avg Edge: ${pct(d.avg_edge)}</div>
    <div>Actual ROI: <span style="color:${d.actual_roi>=0?'var(--green)':'var(--red)'}">${pct(d.actual_roi)}</span></div>
    <div>Expected ROI: ${pct(d.expected_roi)}</div>
    <div>Bias: <span style="color:${biasColor}">${d.bias>0?'+':''}${fmt(d.bias,1)}%</span></div>
  `;
  let left = evt.clientX - rect.left + 12;
  let top = evt.clientY - rect.top - 10;
  if (left + tooltip.offsetWidth > rect.width) left = evt.clientX - rect.left - tooltip.offsetWidth - 8;
  if (top + tooltip.offsetHeight > rect.height) top = rect.height - tooltip.offsetHeight - 4;
  tooltip.style.left = left + 'px';
  tooltip.style.top = top + 'px';
}

function hideCourseBiasTooltip() {
  const tooltip = document.getElementById('course-bias-tooltip');
  if (tooltip) tooltip.style.display = 'none';
}

// ── Bankroll Over Time (K18) ─────────────────────────────────────────────────
let _bankrollSeries = [];
let _bankrollRange = 0;

async function fetchBankrollHistory() {
  const svg = document.getElementById('bankroll-svg');
  if (!svg) return;
  try {
    const d = await fetch('/api/bankroll-history').then(r=>r.json()).catch(()=>({ok:false, series:[]}));
    _bankrollSeries = d.series || [];
    renderBankrollSvg();
  } catch (e) {
    if (svg) svg.innerHTML = '<text x="50%" y="50%" text-anchor="middle" fill="var(--muted)" font-size="13">Error loading bankroll data</text>';
  }
}

function setBankrollRange(days) {
  _bankrollRange = days;
  renderBankrollSvg();
}

function renderBankrollSvg() {
  const svg = document.getElementById('bankroll-svg');
  const tooltip = document.getElementById('bankroll-tooltip');
  if (!svg || !_bankrollSeries.length) {
    if (svg) svg.innerHTML = '<text x="50%" y="50%" text-anchor="middle" fill="var(--muted)" font-size="13">No settled bets yet</text>';
    return;
  }
  let data = _bankrollSeries.slice();
  if (_bankrollRange > 0 && data.length > _bankrollRange) {
    data = data.slice(-_bankrollRange);
  }
  const width = svg.clientWidth || 800;
  const height = 260;
  const pad = {top: 10, right: 10, bottom: 28, left: 44};
  const W = width - pad.left - pad.right;
  const H = height - pad.top - pad.bottom;

  const pnls = data.map(d => d.cumulative_pnl);
  const minY = Math.min(...pnls, 0);
  const maxY = Math.max(...pnls, 0);
  const rangeY = maxY - minY || 1;

  const xScale = i => pad.left + (i / Math.max(data.length - 1, 1)) * W;
  const yScale = v => pad.top + H - ((v - minY) / rangeY) * H;

  // Grid lines
  const nGrid = 5;
  let gridLines = '';
  const yLabels = [];
  for (let g = 0; g <= nGrid; g++) {
    const v = minY + (rangeY * (g / nGrid));
    const y = yScale(v);
    gridLines += `<line x1="${pad.left}" y1="${y}" x2="${pad.left + W}" y2="${y}" stroke="var(--border)" stroke-width="1" opacity="0.5"/>`;
    yLabels.push(`<text x="${pad.left - 6}" y="${y + 4}" text-anchor="end" fill="var(--muted)" font-size="10">${gbp(v).replace('+','')}</text>`);
  }

  // Zero line
  const zeroY = yScale(0);
  const zeroLine = `<line x1="${pad.left}" y1="${zeroY}" x2="${pad.left + W}" y2="${zeroY}" stroke="var(--muted)" stroke-width="1" stroke-dasharray="4,4" opacity="0.6"/>`;

  // Cumulative P&L path
  let pathD = `M ${xScale(0)} ${yScale(data[0].cumulative_pnl)}`;
  for (let i = 1; i < data.length; i++) {
    pathD += ` L ${xScale(i)} ${yScale(data[i].cumulative_pnl)}`;
  }

  // 7-day rolling avg path
  let rollingD = '';
  const rollingData = data.filter(d => d.rolling_7d != null);
  if (rollingData.length) {
    const firstIdx = data.indexOf(rollingData[0]);
    rollingD = `M ${xScale(firstIdx)} ${yScale(rollingData[0].rolling_7d)}`;
    for (let i = 1; i < rollingData.length; i++) {
      const idx = data.indexOf(rollingData[i]);
      rollingD += ` L ${xScale(idx)} ${yScale(rollingData[i].rolling_7d)}`;
    }
  }

  // Area fill under cumulative line
  const areaD = pathD + ` L ${xScale(data.length - 1)} ${zeroY} L ${xScale(0)} ${zeroY} Z`;

  // X-axis labels (sparse)
  const xLabels = [];
  const step = Math.max(1, Math.floor(data.length / 6));
  for (let i = 0; i < data.length; i += step) {
    xLabels.push(`<text x="${xScale(i)}" y="${height - 6}" text-anchor="middle" fill="var(--muted)" font-size="10">${data[i].date.slice(5)}</text>`);
  }

  // Hover overlay columns
  let cols = '';
  const colW = W / Math.max(data.length, 1);
  for (let i = 0; i < data.length; i++) {
    const cx = xScale(i);
    const cy = yScale(data[i].cumulative_pnl);
    cols += `<rect x="${cx - colW/2}" y="${pad.top}" width="${colW}" height="${H}" fill="transparent"
      onmouseenter="showBankrollTooltip(event,${i})" onmouseleave="hideBankrollTooltip()"/>`;
    cols += `<circle cx="${cx}" cy="${cy}" r="3" fill="var(--green)" opacity="0" class="br-point-${i}"/>`;
  }

  svg.innerHTML = `
    <defs>
      <linearGradient id="brGrad" x1="0" y1="0" x2="0" y2="1">
        <stop offset="0%" stop-color="var(--green)" stop-opacity="0.25"/>
        <stop offset="100%" stop-color="var(--green)" stop-opacity="0.02"/>
      </linearGradient>
    </defs>
    ${gridLines}
    ${zeroLine}
    <path d="${areaD}" fill="url(#brGrad)" stroke="none"/>
    <path d="${pathD}" fill="none" stroke="var(--green)" stroke-width="2" stroke-linejoin="round"/>
    ${rollingD ? `<path d="${rollingD}" fill="none" stroke="var(--muted)" stroke-width="1.5" stroke-dasharray="5,5" opacity="0.7"/>` : ''}
    ${yLabels.join('')}
    ${xLabels.join('')}
    ${cols}
  `;

  // Tooltip handlers attached to window for cleanup
  window._brData = data;
  window._brYScale = yScale;
  window._brXScale = xScale;
}

function showBankrollTooltip(evt, idx) {
  const tooltip = document.getElementById('bankroll-tooltip');
  const data = window._brData;
  if (!tooltip || !data || !data[idx]) return;
  const d = data[idx];
  const wrap = document.getElementById('bankroll-chart-wrap');
  const rect = wrap.getBoundingClientRect();
  tooltip.style.display = 'block';
  tooltip.innerHTML = `
    <div style="font-weight:700;margin-bottom:4px;">${d.date}</div>
    <div style="color:${d.daily_pnl>=0?'var(--green)':'var(--red)'}">Daily P&L: ${gbp(d.daily_pnl)}</div>
    <div>Cumulative: ${gbp(d.cumulative_pnl)}</div>
    <div style="color:var(--muted);margin-top:2px;">7-day avg: ${gbp(d.rolling_7d)}</div>
  `;
  // Position tooltip near mouse but keep inside wrap
  let left = evt.clientX - rect.left + 12;
  let top = evt.clientY - rect.top - 10;
  if (left + tooltip.offsetWidth > rect.width) left = evt.clientX - rect.left - tooltip.offsetWidth - 8;
  if (top + tooltip.offsetHeight > rect.height) top = rect.height - tooltip.offsetHeight - 4;
  tooltip.style.left = left + 'px';
  tooltip.style.top = top + 'px';
  // Highlight point
  const pt = document.querySelector('.br-point-' + idx);
  if (pt) pt.setAttribute('opacity', '1');
}

function hideBankrollTooltip() {
  const tooltip = document.getElementById('bankroll-tooltip');
  if (tooltip) tooltip.style.display = 'none';
  document.querySelectorAll('[class^="br-point-"]').forEach(p => p.setAttribute('opacity', '0'));
}

async function fetchStrategyRoi() {
  const tbody = document.getElementById('strategy-roi-body');
  const barsContainer = document.getElementById('strategy-roi-bars');
  if (!tbody) return;
  try {
    const res = await fetch('/api/strategy-roi');
    const data = await res.json();
    if (!data.ok || !data.strategies) {
      tbody.innerHTML = '<tr><td colspan="7" style="color:var(--muted);text-align:center">No data</td></tr>';
      if (barsContainer) barsContainer.innerHTML = '';
      return;
    }
    const strats = data.strategies;
    const order = ['back', 'place', 'longshot'];
    const rows = [];
    const bars = [];
    let maxRoi = 50;
    Object.entries(strats).forEach(([k, s]) => {
      if (k !== 'all' && s.roi_pct != null) {
        maxRoi = Math.max(maxRoi, Math.abs(s.roi_pct));
      }
    });
    maxRoi = Math.ceil(maxRoi / 10) * 10;
    order.forEach(key => {
      if (!strats[key]) return;
      const s = strats[key];
      const roiCls = s.roi_pct >= 0 ? 'badge-green' : 'badge-red';
      const pnlCol = s.total_pnl >= 0 ? 'var(--green)' : 'var(--red)';
      const label = key.charAt(0).toUpperCase() + key.slice(1);
      rows.push(`<tr>
        <td>${label}</td>
        <td>${s.bets}</td>
        <td>${s.wins}</td>
        <td>${pct(s.strike_pct)}</td>
        <td>£${fmt(s.total_stake)}</td>
        <td style="color:${pnlCol}">${gbp(s.total_pnl)}</td>
        <td><span class="badge ${roiCls}">${pct(s.roi_pct)}</span></td>
      </tr>`);
      const barWidth = Math.min(Math.abs(s.roi_pct) / maxRoi * 100, 100);
      const barColor = s.roi_pct >= 0 ? 'var(--green)' : 'var(--red)';
      const barAlign = s.roi_pct >= 0 ? 'margin-left:0;' : 'margin-left:auto;margin-right:0;';
      bars.push(`<div style="display:flex;align-items:center;gap:10px;margin-bottom:6px;">
        <div style="width:70px;font-size:12px;font-weight:600;color:var(--muted);text-transform:capitalize;">${label}</div>
        <div style="flex:1;background:var(--surface);border-radius:4px;height:18px;position:relative;overflow:hidden;">
          <div style="width:${barWidth}%;height:100%;background:${barColor};border-radius:4px;${barAlign}"></div>
        </div>
        <div style="width:60px;text-align:right;font-size:12px;font-weight:600;color:${barColor};">${pct(s.roi_pct)}</div>
      </div>`);
    });
    if (strats.all) {
      const s = strats.all;
      const roiCls = s.roi_pct >= 0 ? 'badge-green' : 'badge-red';
      const pnlCol = s.total_pnl >= 0 ? 'var(--green)' : 'var(--red)';
      rows.push(`<tr style="font-weight:700;background:rgba(255,255,255,.03);">
        <td>All</td>
        <td>${s.bets}</td>
        <td>${s.wins}</td>
        <td>${pct(s.strike_pct)}</td>
        <td>£${fmt(s.total_stake)}</td>
        <td style="color:${pnlCol}">${gbp(s.total_pnl)}</td>
        <td><span class="badge ${roiCls}">${pct(s.roi_pct)}</span></td>
      </tr>`);
    }
    tbody.innerHTML = rows.join('') || '<tr><td colspan="7" style="color:var(--muted);text-align:center">No data</td></tr>';
    if (barsContainer) barsContainer.innerHTML = bars.join('');
  } catch (e) {
    tbody.innerHTML = '<tr><td colspan="7" style="color:var(--muted);text-align:center">Error loading data</td></tr>';
    if (barsContainer) barsContainer.innerHTML = '';
  }
}

// ── Models ────────────────────────────────────────────────────────────────────
async function loadModels() {
  const d = await fetch('/api/models').then(r=>r.json()).catch(()=>({}));
  const labels = {
    'brain_a.txt': 'Brain A — Win Head',
    'brain_a_place.txt': 'Brain A — Place Head',
    'brain_a_longshot.txt': 'Brain A — Longshot Head',
    'platt.pkl': 'Platt Calibrator',
    'elo_state.pkl': 'Elo State',
    'aptitude_state.joblib': 'Aptitude State',
    'jt_state.pkl': 'Jockey/Trainer State',
  };
  const listHtml = Object.entries(labels).map(([f,label])=>{
    const m = d[f] || {};
    return '<div class="model-row">'
      + '<div><span class="dot ' + (m.exists?'dot-green':'dot-red') + '"></span>' + label + '</div>'
      + '<div style="text-align:right">'
      + (m.exists
          ? '<div style="font-size:12px;color:var(--text)">' + m.size_kb + ' KB</div>'
            + '<div style="font-size:11px;color:var(--muted)">' + m.modified + '</div>'
          : '<span style="color:var(--red);font-size:12px">MISSING</span>')
      + '</div></div>';
  }).join('');
  document.getElementById('model-list').innerHTML = listHtml;

  const bl = BASELINE || await fetch('/api/baseline').then(r=>r.json()).catch(()=>({}));
  BASELINE = bl;
  const rows = [];
  if (bl.win) {
    rows.push('<tr><td><b>Win head</b></td>'
      + '<td>AUC <span style="color:' + (bl.win.auc>=0.78?'var(--green)':'var(--accent)') + ';font-weight:700">' + bl.win.auc.toFixed(4) + '</span></td>'
      + '<td>ECE <span style="color:var(--green);font-weight:700">' + bl.win.ece.toFixed(4) + '</span></td>'
      + '<td>Top-1 ' + bl.win.top1_pct.toFixed(2) + '%</td>'
      + '<td><span class="badge badge-blue">Platt</span></td></tr>');
  }
  if (bl.place) {
    rows.push('<tr><td><b>Place head</b></td>'
      + '<td>AUC <span style="color:' + (bl.place.auc>=0.77?'var(--green)':'var(--accent)') + ';font-weight:700">' + bl.place.auc.toFixed(4) + '</span></td>'
      + '<td>ECE ' + bl.place.ece.toFixed(4) + '</td>'
      + '<td>Top-3 MRR ' + bl.place.top3_mrr.toFixed(3) + '</td>'
      + '<td><span class="badge badge-blue">Platt</span></td></tr>');
  }
  if (bl.market_win) {
    rows.push('<tr><td>Market (win)</td><td style="color:var(--muted)">—</td>'
      + '<td>ECE ' + bl.market_win.ece.toFixed(4) + '</td>'
      + '<td>Top-1 ' + bl.market_win.top1_pct.toFixed(2) + '%</td>'
      + '<td><span class="badge badge-muted">Baseline</span></td></tr>');
  }
  if (bl.disagreement_edge_pp != null) {
    rows.push('<tr><td><b>Disagreement edge</b></td>'
      + '<td colspan="4"><span class="badge badge-green">+' + bl.disagreement_edge_pp.toFixed(2) + ' pp</span>'
      + '<span style="color:var(--muted);margin-left:10px">H3 29.75% vs market 21.51% on 22% disagreement races</span></td></tr>');
  }
  rows.push('<tr><td colspan="5" style="color:var(--muted);font-size:12px;padding-top:10px">'
    + 'Validation: ' + ((bl.val_runners||71811).toLocaleString()) + ' runners / ' + ((bl.val_races||8103).toLocaleString()) + ' races</td></tr>');
  document.getElementById('auc-table').innerHTML = rows.join('');
}

// ── Pipeline ──────────────────────────────────────────────────────────────────
let consoleInterval = null;
async function runPipe(cmd) {
  if(document.getElementById('pipe-'+cmd).classList.contains('running')) return;
  const res = await fetch('/api/run/'+cmd, {method:'POST'}).then(r=>r.json()).catch(()=>({ok:false,msg:'Network error'}));
  if(!res.ok){ alert(res.msg); return; }
  document.querySelectorAll('.pipe-btn').forEach(b=>b.style.pointerEvents='none');
  document.getElementById('pipe-'+cmd).classList.add('running');
  document.getElementById('pipe-status').textContent = 'Running: ' + cmd;
  pollConsole();
}

function confirmRetrain() {
  if(confirm('Retrain takes ~15 minutes and overwrites all H3 model files. Continue?')) runPipe('retrain');
}

async function pollConsole() {
  const d = await fetch('/api/console').then(r=>r.json()).catch(()=>({lines:[],running:false}));
  const el = document.getElementById('console');
  el.innerHTML = d.lines.map(l=>`<div class="${l.includes('ERROR')||l.includes('Error')?'err':l.includes('Step')||l.includes('OK')||l.includes('Done')?'info':''}">${l}</div>`).join('');
  el.scrollTop = el.scrollHeight;
  if(d.running) {
    document.getElementById('pipe-status').textContent = 'Running...';
    setTimeout(pollConsole, 1500);
  } else {
    document.getElementById('pipe-status').textContent = 'Idle';
    document.querySelectorAll('.pipe-btn').forEach(b=>{b.style.pointerEvents='';b.classList.remove('running');});
  }
}

function clearConsole() { document.getElementById('console').innerHTML = ''; }

async function sendWhatsApp() {
  const btn = document.getElementById('wa-btn');
  const msg = document.getElementById('wa-msg');
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'Sending...';
  msg.style.display = 'none';
  try {
    const r = await fetch('/api/whatsapp', {method:'POST'});
    const data = await r.json();
    if (r.ok && data.ok) {
      msg.style.cssText = 'padding:10px 14px;border-radius:6px;margin-bottom:10px;font-size:13px;background:rgba(52,201,123,.15);color:var(--green);border:1px solid rgba(52,201,123,.4);';
      msg.textContent = 'Sent to WhatsApp: ' + (data.message_id || 'OK');
    } else {
      msg.style.cssText = 'padding:10px 14px;border-radius:6px;margin-bottom:10px;font-size:13px;background:rgba(240,91,91,.15);color:var(--red);border:1px solid rgba(240,91,91,.4);';
      msg.textContent = (data.error || 'Failed');
    }
    msg.style.display = 'block';
  } catch (e) {
    msg.style.cssText = 'padding:10px 14px;border-radius:6px;margin-bottom:10px;font-size:13px;background:rgba(240,91,91,.15);color:var(--red);border:1px solid rgba(240,91,91,.4);';
    msg.textContent = String(e);
    msg.style.display = 'block';
  }
  btn.disabled = false;
  btn.textContent = old;
}

// Hide WhatsApp button if env vars not set
fetch('/api/whatsapp/status').then(r=>r.json()).then(d => {
  if (!d.configured) {
    const b = document.getElementById('wa-btn');
    if (b) {
      b.classList.remove('btn-primary');
      b.classList.add('btn-secondary');
      b.title = 'WhatsApp not configured - set WHATSAPP_TOKEN, WHATSAPP_PHONE_ID, WHATSAPP_RECIPIENT';
      b.textContent = '📱 WhatsApp (not set)';
    }
  }
}).catch(()=>{});

// ── Settle modal ──────────────────────────────────────────────────────────────
function openSettle(date, horse, sp, stake) {
  settleTarget = {date, horse, sp:parseFloat(sp), stake:parseFloat(stake)};
  document.getElementById('settle-info').textContent = `${date} — ${horse} (SP: ${sp}, Stake: £${parseFloat(stake).toFixed(2)})`;
  document.getElementById('settle-result').value = '';
  document.getElementById('settle-overlay').classList.add('show');
}
function closeSettle() { document.getElementById('settle-overlay').classList.remove('show'); settleTarget=null; }
async function confirmSettle() {
  const res = document.getElementById('settle-result').value;
  if(!res) { alert('Pick a result'); return; }
  await fetch('/api/ledger/settle', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({...settleTarget, result:res})});
  closeSettle();
  loadLedger();
}

// ── Auto refresh ──────────────────────────────────────────────────────────────
function refresh() {
  const active = document.querySelector('.tab.active');
  if(active.id==='tab-betslip') { loadBetslip(); fetchExposure(); }
  if(active.id==='tab-predictions') loadPredictions();
  if(active.id==='tab-ledger') loadLedger();
  if(active.id==='tab-performance') loadPerformance();
  if(active.id==='tab-models') loadModels();
  if(active.id==='tab-builder') loadBuilder();
  if(active.id==='tab-accumulators') loadAccumulators();
  if(active.id==='tab-exotics') loadExotics();
  if(active.id==='tab-dashboard') loadDashboard();
  document.getElementById('lastRefresh').textContent = 'Updated: ' + new Date().toLocaleTimeString('en-GB', {timeZone:'Europe/London'});
}

// ── Bet Builder ──────────────────────────────────────────────────────────────
let _bldRunners = [];       // all runners flat
let _bldRunnerMap = {};     // key -> runner obj
let _bldCourse = 'all';
let _bldSp = 'all';
let _bldSelected = null;    // currently configured runner
let _bldBetType = 'win';
let _userSlip = [];

function loadBuilder() {
  fetch('/api/predictions').then(r=>r.json()).then(preds => {
    _bldRunners = [];
    _bldRunnerMap = {};
    Object.entries(preds).forEach(([raceId, race]) => {
      (race.predictions||[]).forEach(runner => {
        const key = raceId + '|' + (runner.horse||'');
        const r = {
          key, race_id: raceId,
          race_time: race.race_time, course: race.course,
          n_runners: race.runners || 8,
          horse: runner.horse, jockey: runner.jockey,
          sp: runner.sp, prob_win: runner.prob_win,
          prob_place: runner.prob_b, edge: runner.edge, or_num: runner.or,
        };
        _bldRunners.push(r);
        _bldRunnerMap[key] = r;
      });
    });
    // Course chips
    const courses = [...new Set(_bldRunners.map(r=>r.course).filter(Boolean))].sort();
    document.getElementById('builder-course-chips').innerHTML =
      '<span class="chip active" data-course="all" onclick="bldCourse(this)">All Courses</span>' +
      courses.map(c => `<span class="chip" data-course="${c}" onclick="bldCourse(this)">${c}</span>`).join('');
    _bldRender();
  }).catch(()=>{
    document.getElementById('builder-runner-list').innerHTML = '<div style="color:var(--muted);text-align:center;padding:30px">No predictions loaded — run the pipeline first.</div>';
  });
}

function bldCourse(el) {
  document.querySelectorAll('#builder-course-chips .chip').forEach(c=>c.classList.remove('active'));
  el.classList.add('active'); _bldCourse = el.dataset.course; _bldRender();
}
function bldSp(el) {
  document.querySelectorAll('.chip[data-sp]').forEach(c=>c.classList.remove('active'));
  el.classList.add('active'); _bldSp = el.dataset.sp; _bldRender();
}
function bldBetType(el) {
  document.querySelectorAll('.bet-type-tab').forEach(t=>t.classList.remove('active'));
  el.classList.add('active'); _bldBetType = el.dataset.btype; bldUpdateStats();
}

function _bldRender() {
  let runners = _bldRunners;
  if (_bldCourse !== 'all') runners = runners.filter(r=>r.course===_bldCourse);
  if (_bldSp === 'fav')  runners = runners.filter(r=>(r.sp||0)<5);
  if (_bldSp === 'mid')  runners = runners.filter(r=>(r.sp||0)>=5&&(r.sp||0)<10);
  if (_bldSp === 'out')  runners = runners.filter(r=>(r.sp||0)>=10&&(r.sp||0)<20);
  if (_bldSp === 'long') runners = runners.filter(r=>(r.sp||0)>=20);
  runners = [...runners].sort((a,b)=>(b.edge||0)-(a.edge||0));
  const el = document.getElementById('builder-runner-list');
  if (!runners.length) {
    el.innerHTML = '<div style="color:var(--muted);text-align:center;padding:30px">No runners match the current filter.</div>';
    return;
  }
  el.innerHTML = runners.map(r => {
    const inSlip = _userSlip.some(s=>s.race_id===r.race_id && s.horse===r.horse);
    const edge = r.edge||0;
    const eCls = edge>=10?'badge-green':edge>=5?'badge-blue':edge<0?'badge-red':'badge-muted';
    return `<div class="runner-row ${inSlip?'in-slip':''}" data-key="${r.key}" onclick="bldPick(this)">
      <div style="flex:1;min-width:0;">
        <div class="runner-name">${r.horse||'—'}</div>
        <div class="runner-meta">${r.race_time||''} · ${r.course||''} · OR ${r.or_num||'-'}</div>
      </div>
      <div style="text-align:right;white-space:nowrap;">
        <div style="font-weight:700;">SP ${fmt(r.sp)}</div>
        <div style="font-size:11px;color:var(--muted);">Prob ${pct((r.prob_win||0)*100)}</div>
        <span class="badge ${eCls}" style="font-size:10px;">${pct(edge)}</span>
      </div>
    </div>`;
  }).join('');
}

function bldPick(el) {
  const r = _bldRunnerMap[el.dataset.key];
  if (!r) return;
  _bldSelected = r;
  document.getElementById('slip-empty').style.display = 'none';
  document.getElementById('slip-configure').style.display = 'block';
  document.getElementById('slip-configure-horse').textContent = r.horse;
  document.getElementById('slip-configure-meta').textContent = r.race_time + ' ' + r.course + ' · SP ' + fmt(r.sp);
  // Longshot tab: only available if SP >= 20
  document.querySelectorAll('.bet-type-tab').forEach(t => {
    t.classList.remove('active', 'disabled');
    if (t.dataset.btype === 'longshot' && (r.sp||0) < 20) t.classList.add('disabled');
  });
  // Default to win
  document.querySelector('.bet-type-tab[data-btype="win"]').classList.add('active');
  _bldBetType = 'win';
  bldUpdateStats();
}

function _calcPlaceOdds(sp, n) {
  if (n <= 4) return null;
  return (sp-1) / (n >= 8 ? 5 : 4) + 1;
}

function bldUpdateStats() {
  const r = _bldSelected;
  if (!r) return;
  const sp = r.sp || 2, pW = r.prob_win||0, pP = r.prob_place||0, n = r.n_runners||8;
  const stake = parseFloat(document.getElementById('slip-stake').value) || 2;
  let html = '';
  if (_bldBetType === 'win') {
    const edge = pW*sp-1, kf = Math.max(0,(pW*sp-1)/(sp-1)), qk = kf*0.25;
    html = `<b>Edge:</b> <span style="color:${edge>=0.05?'var(--green)':edge<0?'var(--red)':'var(--yellow)'};">${pct(edge*100)}</span>&ensp;` +
           `<b>Kelly:</b> ${pct(qk*100)}&ensp;<b>Exp P&amp;L:</b> £${fmt(edge*stake)}`;
  } else if (_bldBetType === 'place') {
    const po = _calcPlaceOdds(sp, n);
    if (!po) { html = '<span style="color:var(--red)">No place market (≤4 runners)</span>'; }
    else {
      const frac = n>=8?'1/5':'1/4', edge = pP*po-1, kf = Math.max(0,(pP*po-1)/(po-1));
      html = `Place odds (${frac} SP): <b>${fmt(po)}</b> · Prob: <b>${pct(pP*100)}</b><br>` +
             `<b>Edge:</b> <span style="color:${edge>=0.05?'var(--green)':edge<0?'var(--red)':'var(--yellow)'}">${pct(edge*100)}</span>&ensp;Exp P&amp;L: £${fmt(edge*stake)}`;
    }
  } else if (_bldBetType === 'each_way') {
    const po = _calcPlaceOdds(sp, n);
    if (!po) { html = '<span style="color:var(--red)">No EW market (≤4 runners)</span>'; }
    else {
      const frac = n>=8?'1/5':'1/4';
      const winPnl = (pW*sp-1)*stake, placePnl = (pP*po-1)*stake, total = winPnl+placePnl;
      html = `EW: Win @${fmt(sp)} + Place @${fmt(po)} (${frac})<br>` +
             `Win exp: <b>£${fmt(winPnl)}</b> · Place exp: <b>£${fmt(placePnl)}</b><br>` +
             `Total exp: <b style="color:${total>=0?'var(--green)':'var(--red)'};">£${fmt(total)}</b> on <b>£${fmt(stake*2)}</b> total stake`;
    }
  } else if (_bldBetType === 'longshot') {
    const edge = pW*sp-1;
    html = `<b>Longshot SP ${fmt(sp)}</b> · Prob: ${pct(pW*100)}<br>` +
           `<b>Edge:</b> <span style="color:${edge>=0.05?'var(--green)':edge<0?'var(--red)':'var(--yellow)'}">${pct(edge*100)}</span>&ensp;Exp P&amp;L: £${fmt(edge*stake)}`;
  }
  document.getElementById('slip-stats').innerHTML = html;
}

function addToSlip() {
  const r = _bldSelected;
  if (!r) return;
  const bt = _bldBetType, sp = r.sp||2, pW = r.prob_win||0, pP = r.prob_place||0, n = r.n_runners||8;
  const rawStake = parseFloat(document.getElementById('slip-stake').value) || 2;
  let edge = 0, expPnl = 0, stake = rawStake;
  if (bt === 'place') {
    const po = _calcPlaceOdds(sp, n);
    if (!po) { alert('No place market for this race (≤4 runners)'); return; }
    edge = pP*po-1; expPnl = edge*stake;
  } else if (bt === 'each_way') {
    const po = _calcPlaceOdds(sp, n);
    if (!po) { alert('No EW market for this race (≤4 runners)'); return; }
    stake = rawStake*2; // EW doubles the stake
    expPnl = (pW*sp-1)*rawStake + (pP*po-1)*rawStake; edge = expPnl/stake;
  } else {
    edge = pW*sp-1; expPnl = edge*stake;
  }
  const bet = {
    race_id: r.race_id, race_time: r.race_time, course: r.course,
    horse: r.horse, bet_type: bt, back_price: sp,
    prob_h3: pW, prob_place: pP, edge: edge*100, stake, exp_pnl: expPnl,
    source: 'portal_builder',
  };
  const idx = _userSlip.findIndex(s=>s.race_id===bet.race_id&&s.horse===bet.horse&&s.bet_type===bet.bet_type);
  if (idx >= 0) _userSlip[idx] = bet; else _userSlip.push(bet);
  _renderSlip(); _bldRender();
}

function removeFromSlip(i) { _userSlip.splice(i,1); _renderSlip(); _bldRender(); }
function clearSlip() { _userSlip=[]; _renderSlip(); _bldRender(); }

function _renderSlip() {
  document.getElementById('slip-count').textContent = _userSlip.length;
  const el = document.getElementById('slip-items');
  const footer = document.getElementById('slip-footer');
  if (!_userSlip.length) {
    el.innerHTML = '';
    footer.style.display = 'none';
    if (!_bldSelected) document.getElementById('slip-empty').style.display = 'flex';
    return;
  }
  document.getElementById('slip-empty').style.display = 'none';
  el.innerHTML = _userSlip.map((b,i) => {
    const ec = (b.edge||0)>=5?'var(--green)':(b.edge||0)<0?'var(--red)':'var(--muted)';
    return `<div class="slip-item">
      <div class="slip-item-header">
        <div><div class="slip-item-horse">${b.horse}</div>
        <div class="slip-item-detail">${b.race_time||''} ${b.course||''} · ${b.bet_type.toUpperCase().replace('_',' ')}</div></div>
        <button onclick="removeFromSlip(${i})" style="background:none;border:none;color:var(--muted);cursor:pointer;font-size:18px;line-height:1;">×</button>
      </div>
      <div style="display:flex;gap:10px;margin-top:6px;font-size:12px;flex-wrap:wrap;">
        <span>SP <b>${fmt(b.back_price)}</b></span>
        <span>Edge <b style="color:${ec}">${pct(b.edge)}</b></span>
        <span>Stake <b>£${fmt(b.stake)}</b></span>
        <span>Exp <b style="color:${(b.exp_pnl||0)>=0?'var(--green)':'var(--red)'};">£${fmt(b.exp_pnl)}</b></span>
      </div>
    </div>`;
  }).join('');
  const ts = _userSlip.reduce((s,b)=>s+b.stake,0);
  const tp = _userSlip.reduce((s,b)=>s+(b.exp_pnl||0),0);
  document.getElementById('slip-total-stake').textContent = '£'+fmt(ts);
  document.getElementById('slip-total-pnl').textContent = (tp>=0?'+':'')+' £'+fmt(Math.abs(tp));
  document.getElementById('slip-total-pnl').style.color = tp>=0?'var(--green)':'var(--red)';
  const rids = _userSlip.map(b=>b.race_id);
  document.getElementById('slip-correlation-warn').style.display = rids.length!==new Set(rids).size?'block':'none';
  footer.style.display = 'block';
}

async function saveBuilderSlip() {
  if (!_userSlip.length) { alert('Slip is empty'); return; }
  const msg = document.getElementById('builder-save-msg');
  const res = await fetch('/api/builder/save',{
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({bets: _userSlip}),
  }).then(r=>r.json()).catch(e=>({ok:false,msg:String(e)}));
  msg.style.display='block';
  if (res.ok) {
    msg.style.cssText='display:block;margin-bottom:10px;padding:10px 14px;border-radius:6px;font-size:13px;background:rgba(52,201,123,.15);color:var(--green);border:1px solid rgba(52,201,123,.4);';
    msg.textContent='✓ Saved '+res.saved+' bets to uk_h3_betslip.json — system will pick them up automatically';
    setTimeout(()=>msg.style.display='none',5000);
  } else {
    msg.style.cssText='display:block;margin-bottom:10px;padding:10px 14px;border-radius:6px;font-size:13px;background:rgba(240,91,91,.15);color:var(--red);border:1px solid rgba(240,91,91,.4);';
    msg.textContent=res.msg||'Save failed';
  }
}

// ── Accumulators ────────────────────────────────────────────────────────────
let _accuRunners = [];
let _accuRunnerMap = {};
let _accuLegs = [];       // selected legs
let _accuCourse = 'all';

function loadAccumulators() {
  loadAccumulatorLiveToday();
  loadAccumulatorBaseline();
  fetch('/api/predictions').then(r=>r.json()).then(preds => {
    _accuRunners = []; _accuRunnerMap = {};
    Object.entries(preds).forEach(([raceId, race]) => {
      (race.predictions||[]).forEach(runner => {
        const key = raceId + '|' + (runner.horse||'');
        const r = { key, race_id:raceId, race_time:race.race_time, course:race.course,
                    horse:runner.horse, sp:runner.sp, prob_win:runner.prob_win, edge:runner.edge };
        _accuRunners.push(r); _accuRunnerMap[key] = r;
      });
    });
    _accuLegs = [];
    const courses = [...new Set(_accuRunners.map(r=>r.course).filter(Boolean))].sort();
    document.getElementById('accu-course-chips').innerHTML =
      '<span class="chip active" data-course="all" onclick="accuCourse(this)">All Courses</span>' +
      courses.map(c=>`<span class="chip" data-course="${c}" onclick="accuCourse(this)">${c}</span>`).join('');
    _accuRender();
    _accuUpdateStats();
  });
}

// ── Paper-trade accumulator baseline (auto from the bet ledger) ─────────────
// Build DOM via text-safe helpers; no string-templated innerHTML to keep XSS
// hook quiet.
function _mk(tag, attrs, text) {
  const el = document.createElement(tag);
  if (attrs) for (const k in attrs) {
    if (k === 'style') { for (const s in attrs.style) el.style[s] = attrs.style[s]; }
    else if (k === 'class') el.className = attrs[k];
    else el.setAttribute(k, attrs[k]);
  }
  if (text != null) el.textContent = String(text);
  return el;
}
async function loadAccumulatorLiveToday() {
  const statsEl = document.getElementById('accu-live-stats');
  const combosEl = document.getElementById('accu-live-combos');
  if (!statsEl || !combosEl) return;
  statsEl.replaceChildren();
  combosEl.replaceChildren(_mk('div', null, 'Loading…'));
  try {
    const r = await fetch('/api/accumulators/today?stake=1.0&max_legs=6');
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    function scard(label, val, color) {
      const c = _mk('div', {class:'stat-card'});
      c.appendChild(_mk('div', {class:'stat-label'}, label));
      const v = _mk('div', {class:'stat-value'}, val);
      if (color) v.style.color = color;
      c.appendChild(v);
      return c;
    }
    statsEl.appendChild(scard('Live bets on slip', d.n_bets || 0));
    statsEl.appendChild(scard('Combinations', d.n_accs || 0));
    statsEl.appendChild(scard('Stake / acc', '£' + fmt(d.stake_per_acc || 1)));
    if ((d.note) || (!d.n_accs)) {
      combosEl.replaceChildren(_mk('div', {style:{color:'var(--muted)'}}, d.note || 'Run the pipeline to generate today\'s slip.'));
      return;
    }
    combosEl.replaceChildren();
    // Default: rank by joint probability descending (most-likely-to-land first)
    const byLegs = (d.display||{}).by_prob || (d.display||{}).by_odds || {};
    Object.keys(byLegs).sort((a,b)=>parseInt(a)-parseInt(b)).forEach(k => {
      combosEl.appendChild(_mk('div', {style:{fontWeight:'600', color:'var(--text)', margin:'10px 0 4px 0'}}, `${k}-leg (top by probability)`));
      (byLegs[k] || []).slice(0,5).forEach(a => {
        const row = _mk('div', {style:{display:'flex', justifyContent:'space-between', gap:'8px', padding:'4px 0', borderBottom:'1px solid var(--border)'}});
        const legs = (a.legs || []).map(l => `${l.horse} @${fmt(l.sp)}`).join(' + ');
        const left = _mk('div', {style:{flex:'1', minWidth:'0'}});
        left.appendChild(_mk('div', {style:{color:'var(--text)'}}, legs));
        left.appendChild(_mk('div', {style:{color:'var(--muted)', fontSize:'11px'}},
          `model joint prob ${pct((a.joint_prob_model || 0) * 100)}`));
        const right = _mk('div', {style:{textAlign:'right', flexShrink:'0'}});
        right.appendChild(_mk('div', {style:{fontWeight:'700', color:'var(--green)'}},
          '+£' + fmt(a.potential_profit_gbp) + ' if all win'));
        right.appendChild(_mk('div', {style:{color:'var(--muted)', fontSize:'11px'}},
          'combined ' + fmt(a.combined_odds) + 'x · £' + fmt(a.stake) + ' stake'));
        row.appendChild(left); row.appendChild(right);
        combosEl.appendChild(row);
      });
    });
  } catch (e) {
    combosEl.replaceChildren(_mk('div', {style:{color:'var(--red)'}}, 'Live accumulators load failed: ' + (e.message || e)));
  }
}

async function loadAccumulatorBaseline() {
  const statsEl = document.getElementById('accu-baseline-stats');
  const tbody   = document.querySelector('#accu-baseline-by-legs tbody');
  const winEl   = document.getElementById('accu-baseline-winners');
  const topEl   = document.getElementById('accu-baseline-topodds');
  statsEl.replaceChildren();
  tbody.replaceChildren();
  winEl.replaceChildren(_mk('div', null, 'Loading…'));
  topEl.replaceChildren();
  try {
    const r = await fetch('/api/accumulators/baseline?stake=1.0&max_legs=6');
    const d = await r.json();
    if (d.error) throw new Error(d.error);
    const s = (d.summary||{}).overall || {};
    function scard(label, val, color) {
      const c = _mk('div', {class:'stat-card'});
      c.appendChild(_mk('div', {class:'stat-label'}, label));
      const v = _mk('div', {class:'stat-value'}, val);
      if (color) v.style.color = color;
      c.appendChild(v);
      return c;
    }
    const pnl = s.pnl_total||0;
    const pnlCol = pnl >= 0 ? 'var(--green)' : 'var(--red)';
    statsEl.appendChild(scard('Ledger bets scanned', d.n_ledger_bets||0));
    statsEl.appendChild(scard('Accumulators generated', d.n_accs||0));
    statsEl.appendChild(scard('Paper hit rate', pct(s.win_rate_pct||0)));
    statsEl.appendChild(scard('Paper P&L (£1 stake)', gbp(pnl), pnlCol));
    statsEl.appendChild(scard('Paper ROI', pct(s.roi_pct||0), pnlCol));
    const byLegs = (d.summary||{}).by_n_legs || {};
    Object.keys(byLegs).sort((a,b)=>parseInt(a)-parseInt(b)).forEach(k => {
      if (k === 'overall') return;
      const v = byLegs[k];
      const roiCol = (v.pnl_total||0) >= 0 ? 'var(--green)' : 'var(--red)';
      const tr = _mk('tr');
      [
        [k+'-leg', null], [v.n_accs, null], [v.wins, null],
        [pct(v.win_rate_pct||0), null], ['£'+fmt(v.stake_total), null],
        [gbp(v.pnl_total), roiCol], [pct(v.roi_pct||0), roiCol],
      ].forEach(([val, col]) => {
        const td = _mk('td', {style: {padding:'8px 6px', color: col||'', fontWeight: col?'600':'normal'}}, val);
        tr.appendChild(td);
      });
      tbody.appendChild(tr);
    });
    const winners = (d.display||{}).winners || [];
    winEl.replaceChildren();
    if (!winners.length) {
      winEl.appendChild(_mk('div', null, 'No all-legs-won accumulators in current ledger.'));
    } else {
      winners.forEach(w => {
        const row = _mk('div', {style:{padding:'6px 0', borderBottom:'1px solid var(--border)', display:'flex', justifyContent:'space-between', gap:'8px'}});
        const left = _mk('div', {style:{flex:'1', minWidth:'0'}});
        left.appendChild(_mk('div', {style:{color:'var(--text)', fontWeight:'600'}}, `${w.n_legs}-leg · ${w.date}`));
        const legs = (w.legs||[]).map(l => `${l.horse} @ ${fmt(l.sp)}`).join(' + ');
        left.appendChild(_mk('div', {style:{color:'var(--muted)', fontSize:'11px', wordWrap:'break-word'}}, legs));
        const right = _mk('div', {style:{textAlign:'right', flexShrink:'0'}});
        right.appendChild(_mk('div', {style:{color:'var(--green)', fontWeight:'700'}}, `+£${fmt(w.realised_pnl_gbp)}`));
        right.appendChild(_mk('div', {style:{color:'var(--muted)', fontSize:'11px'}}, `odds ${fmt(w.combined_odds)}×`));
        row.appendChild(left); row.appendChild(right);
        winEl.appendChild(row);
      });
    }
    // Rank by joint probability descending (most-likely-to-land first)
    const topodds = (d.display||{}).by_prob || (d.display||{}).by_odds || {};
    Object.keys(topodds).sort((a,b)=>parseInt(a)-parseInt(b)).forEach(k => {
      topEl.appendChild(_mk('div', {style:{fontWeight:'600', color:'var(--text)', margin:'10px 0 4px 0'}}, `${k}-leg`));
      (topodds[k]||[]).slice(0,5).forEach(a => {
        const row = _mk('div', {style:{display:'flex', justifyContent:'space-between', gap:'8px', padding:'3px 0'}});
        const legs = (a.legs||[]).map(l=>l.horse).join(' + ');
        const mark = a.all_legs_won ? '✓ ' : '× ';
        const prefix = _mk('span', {style:{color: a.all_legs_won?'var(--green)':'var(--red)', fontWeight:'600'}}, mark);
        const leftWrap = _mk('div', {style:{flex:'1', minWidth:'0', overflow:'hidden', textOverflow:'ellipsis'}});
        leftWrap.appendChild(prefix);
        leftWrap.appendChild(document.createTextNode(`${a.date} · ${legs}`));
        const right = _mk('div', {style:{flexShrink:'0'}});
        right.appendChild(_mk('b', null, `${fmt(a.combined_odds)}×`));
        right.appendChild(_mk('span', {style:{color:'var(--muted)', marginLeft:'6px'}}, `(${pct((a.joint_prob_model||0)*100)})`));
        row.appendChild(leftWrap); row.appendChild(right);
        topEl.appendChild(row);
      });
    });
  } catch (e) {
    statsEl.replaceChildren(_mk('div', {class:'stat-card', style:{color:'var(--red)'}}, 'Baseline load failed: ' + (e.message||e)));
  }
}

function accuCourse(el) {
  document.querySelectorAll('#accu-course-chips .chip').forEach(c=>c.classList.remove('active'));
  el.classList.add('active'); _accuCourse = el.dataset.course; _accuRender();
}

function _accuRender() {
  let runners = _accuCourse === 'all' ? _accuRunners : _accuRunners.filter(r=>r.course===_accuCourse);
  runners = [...runners].sort((a,b)=>(b.edge||0)-(a.edge||0)).slice(0, 80);
  document.getElementById('accu-runner-list').innerHTML = runners.map(r => {
    const isLeg = _accuLegs.some(l=>l.key===r.key);
    const ec = (r.edge||0)>=5?'badge-green':(r.edge||0)<0?'badge-red':'badge-muted';
    return `<div class="runner-row ${isLeg?'in-slip':''}" data-key="${r.key}" onclick="accuToggle(this)">
      <div style="flex:1;min-width:0;">
        <div class="runner-name">${r.horse}</div>
        <div class="runner-meta">${r.race_time||''} · ${r.course||''}</div>
      </div>
      <div style="text-align:right;">
        <div style="font-weight:700;">SP ${fmt(r.sp)}</div>
        <span class="badge ${ec}" style="font-size:10px;">${pct(r.edge)}</span>
      </div>
    </div>`;
  }).join('');
}

function accuToggle(el) {
  const r = _accuRunnerMap[el.dataset.key];
  const idx = _accuLegs.findIndex(l=>l.key===r.key);
  if (idx >= 0) {
    _accuLegs.splice(idx, 1);
  } else {
    if (_accuLegs.length >= 5) { alert('Maximum 5 legs'); return; }
    if (_accuLegs.some(l=>l.race_id===r.race_id)) { alert('Cannot select two horses from the same race'); return; }
    _accuLegs.push(r);
  }
  _accuRender(); _accuUpdateStats();
}

function _accuUpdateStats() {
  const legsEl = document.getElementById('accu-legs-list');
  const statsEl = document.getElementById('accu-stats');
  if (!_accuLegs.length) {
    legsEl.innerHTML = '<div style="color:var(--muted);font-size:13px;text-align:center;padding:16px 0;">Tick runners on the left</div>';
    statsEl.style.display = 'none'; return;
  }
  legsEl.innerHTML = _accuLegs.map((l,i) =>
    `<div class="accu-leg">
      <span style="background:var(--accent);color:#fff;width:22px;height:22px;border-radius:50%;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;flex-shrink:0;">${i+1}</span>
      <div style="flex:1;">
        <div style="font-weight:600;">${l.horse}</div>
        <div style="font-size:11px;color:var(--muted);">${l.race_time||''} · ${l.course||''} · SP ${fmt(l.sp)}</div>
      </div>
      <button data-key="${l.key}" onclick="accuToggle(this.closest('.accu-leg'))" data-key="${l.key}"
        style="background:none;border:none;color:var(--muted);cursor:pointer;font-size:18px;line-height:1;">×</button>
    </div>`
  ).join('');
  // Override closest() lookup — use a key attribute on the wrapper for accuToggle
  if (_accuLegs.length >= 2) {
    statsEl.style.display = 'block';
    const jointProb = _accuLegs.reduce((p,l)=>p*(l.prob_win||0.05),1);
    const combOdds  = _accuLegs.reduce((p,l)=>p*(l.sp||2),1);
    const edge = jointProb * combOdds - 1;
    const kellyFrac = Math.max(0, edge/(combOdds-1));
    const bankroll = 100; // default — no bankroll endpoint yet
    const kStake = Math.min(kellyFrac*0.25*bankroll, bankroll*0.02);
    const stake = parseFloat(document.getElementById('accu-stake')?.value||2);
    document.getElementById('accu-joint-prob').textContent   = pct(jointProb*100);
    document.getElementById('accu-combined-odds').textContent = fmt(combOdds);
    document.getElementById('accu-edge').innerHTML =
      `<span style="color:${edge>=0.1?'var(--green)':edge<0?'var(--red)':'var(--yellow)'}">${pct(edge*100)}</span>`;
    document.getElementById('accu-kelly-stake').textContent = '£' + fmt(Math.max(stake, kStake));
    document.getElementById('accu-edge-warn').style.display = edge < 0.10 ? 'block' : 'none';
  } else {
    statsEl.style.display = 'none';
  }
}

async function saveAccumulator() {
  if (_accuLegs.length < 2) { alert('Select at least 2 legs'); return; }
  const stake = parseFloat(document.getElementById('accu-stake').value)||2;
  const jointProb = _accuLegs.reduce((p,l)=>p*(l.prob_win||0.05),1);
  const combOdds  = _accuLegs.reduce((p,l)=>p*(l.sp||2),1);
  const edge = jointProb * combOdds - 1;
  const bet = {
    bet_type: 'accumulator',
    legs: _accuLegs.map(l=>({race_id:l.race_id, horse:l.horse, sp:l.sp, prob_h3:l.prob_win})),
    joint_prob: jointProb, combined_odds: combOdds, edge: edge*100,
    stake, exp_pnl: edge*stake, source:'portal_builder',
  };
  const res = await fetch('/api/builder/save',{
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({bets:[bet]}),
  }).then(r=>r.json()).catch(()=>({ok:false,msg:'Network error'}));
  const msgEl = document.getElementById('accu-save-msg');
  msgEl.style.display='block';
  if (res.ok) {
    msgEl.style.cssText='display:block;margin-top:8px;padding:8px 12px;border-radius:6px;font-size:12px;background:rgba(52,201,123,.15);color:var(--green);';
    msgEl.textContent=`✓ ${_accuLegs.length}-leg accumulator saved · Combined odds ${fmt(combOdds)} · Edge ${pct(edge*100)}`;
    _accuLegs=[]; _accuRender(); _accuUpdateStats();
    setTimeout(()=>msgEl.style.display='none',5000);
  } else {
    msgEl.style.cssText='display:block;margin-top:8px;padding:8px 12px;border-radius:6px;font-size:12px;background:rgba(240,91,91,.15);color:var(--red);';
    msgEl.textContent=res.msg||'Save failed';
  }
}

// ── Exotic Markets ─────────────────────────────────────────────────────────
let _exoticPreds = {};

function loadExotics() {
  fetch('/api/predictions').then(r=>r.json()).then(preds => {
    _exoticPreds = preds; renderExotics();
  });
}

function renderExotics() {
  const type = document.getElementById('exotic-type').value;
  const el = document.getElementById('exotic-content');
  const races = Object.entries(_exoticPreds);
  if (!races.length) {
    el.innerHTML = '<div class="card" style="color:var(--muted);text-align:center;padding:40px;">No predictions — run pipeline first.</div>';
    return;
  }
  const cards = races
    .sort((a,b)=>(a[1].race_time||'').localeCompare(b[1].race_time||''))
    .map(([,race]) => {
      const runners = (race.predictions||[]).filter(r=>(r.prob_win||0)>0);
      if (runners.length < (type==='tricast'?3:2)) return '';
      const pairs = [];
      if (type === 'exacta') {
        for (let i=0;i<Math.min(runners.length,8);i++)
          for (let j=0;j<Math.min(runners.length,8);j++) {
            if (i===j) continue;
            const pA = runners[i].prob_win||0.01, pB = runners[j].prob_win||0.01;
            pairs.push({ a:runners[i].horse, b:runners[j].horse,
                         prob: pA*(pB/(1-pA)), fairOdds:1/(pA*(pB/(1-pA))) });
          }
        pairs.sort((x,y)=>y.prob-x.prob);
        const rows = pairs.slice(0,5).map((p,i) =>
          `<div class="exacta-item">
            <span class="exacta-rank">${i+1}.</span>
            <span style="flex:1;font-weight:600;">${p.a} → ${p.b}</span>
            <span style="color:var(--muted);font-size:12px;margin-right:10px;">${pct(p.prob*100)} prob</span>
            <span style="font-weight:700;">${fmt(p.fairOdds)}x</span>
            <span class="badge badge-yellow" style="margin-left:8px;font-size:10px;">No mkt</span>
          </div>`
        ).join('');
        return `<div class="card" style="padding:0;margin-bottom:12px;">
          <div style="display:flex;justify-content:space-between;align-items:center;padding:14px 16px;">
            <div><span style="font-weight:700;">${race.race_time||''} — ${race.course||''}</span>
              <span style="color:var(--muted);font-size:12px;margin-left:8px;">${runners.length} runners</span></div>
            <span class="badge badge-blue">Exacta</span>
          </div>
          <div style="padding:0 0 8px;">${rows}</div>
        </div>`;
      } else {
        for (let i=0;i<Math.min(runners.length,5);i++)
          for (let j=0;j<Math.min(runners.length,5);j++)
            for (let k=0;k<Math.min(runners.length,5);k++) {
              if (i===j||i===k||j===k) continue;
              const pA=runners[i].prob_win||0.01, pB=runners[j].prob_win||0.01, pC=runners[k].prob_win||0.01;
              const triProb = pA*(pB/(1-pA))*(pC/(1-pA-pB));
              if (triProb > 0) pairs.push({ a:runners[i].horse, b:runners[j].horse, c:runners[k].horse,
                                            prob:triProb, fairOdds:1/triProb });
            }
        pairs.sort((x,y)=>y.prob-x.prob);
        const rows = pairs.slice(0,3).map((p,i) =>
          `<div class="exacta-item">
            <span class="exacta-rank">${i+1}.</span>
            <span style="flex:1;font-weight:600;">${p.a} → ${p.b} → ${p.c}</span>
            <span style="color:var(--muted);font-size:12px;margin-right:10px;">${pct(p.prob*100)}</span>
            <span style="font-weight:700;">${fmt(p.fairOdds)}x</span>
            <span class="badge badge-yellow" style="margin-left:8px;font-size:10px;">No mkt</span>
          </div>`
        ).join('');
        return `<div class="card" style="padding:0;margin-bottom:12px;">
          <div style="display:flex;justify-content:space-between;align-items:center;padding:14px 16px;">
            <div><span style="font-weight:700;">${race.race_time||''} — ${race.course||''}</span></div>
            <span class="badge badge-purple">Tricast</span>
          </div>
          <div style="padding:0 0 8px;">${rows}</div>
        </div>`;
      }
    }).filter(Boolean).join('');
  el.innerHTML = cards || '<div class="card" style="color:var(--muted);text-align:center;padding:30px;">No races with enough runners.</div>';
}

// ── Dashboard ───────────────────────────────────────────────────────────
async function loadDashboard() {
  const [ledgerData, sbData, blData] = await Promise.all([
    fetch('/api/ledger').then(r=>r.json()).catch(()=>({bets:[]})),
    fetch('/api/scoreboard').then(r=>r.json()).catch(()=>({})),
    fetch('/api/baseline').then(r=>r.json()).catch(()=>({})),
  ]);
  // Fire-and-forget: drift-status panel loads in parallel with the rest
  loadDriftStatus().catch(()=>{});
  const bets = ledgerData.bets||[];
  const settled = bets.filter(b=>b.result==='W'||b.result==='L');
  const wins = settled.filter(b=>b.result==='W').length;
  const staked = settled.reduce((s,b)=>s+(b.stake||0),0);
  const pnl = settled.reduce((s,b)=>s+(b.pnl||0),0);
  const roi = staked ? pnl/staked*100 : 0;

  document.getElementById('dash-stats').innerHTML =
    statCard('Total Bets', settled.length) +
    statCard('Strike Rate', pct(settled.length?wins/settled.length*100:0), 'var(--accent)') +
    statCard('Total P&L', gbp(pnl), pnl>=0?'var(--green)':'var(--red)') +
    statCard('ROI', pct(roi), roi>=0?'var(--green)':'var(--red)') +
    (blData.win ? statCard('H3 Win AUC', (blData.win.auc||0).toFixed(4), 'var(--accent)') : '') +
    (blData.disagreement_edge_pp != null ? statCard('Disagree Edge', '+' + (blData.disagreement_edge_pp||0).toFixed(2) + 'pp', 'var(--yellow)') : '');

  // Cumulative P&L chart
  const byDate = {};
  settled.forEach(b=>{ (byDate[b.date]||(byDate[b.date]=0)); byDate[b.date]+=(b.pnl||0); });
  const days = Object.keys(byDate).sort();
  let cum = 0;
  const cumData = days.map(d=>{ cum+=byDate[d]; return {d, v:cum}; });
  const maxAbs = Math.max(Math.abs(Math.min(...cumData.map(x=>x.v),0)), Math.abs(Math.max(...cumData.map(x=>x.v),0.01)), 0.01);
  const roiChart = document.getElementById('dash-roi-chart');
  if (cumData.length) {
    roiChart.innerHTML = cumData.map(({d,v}) => {
      const h = Math.max(Math.abs(v)/maxAbs*120,3), col = v>=0?'var(--green)':'var(--red)';
      return `<div style="flex:1;min-width:4px;display:flex;flex-direction:column;align-items:center;">
        ${v>=0?`<div style="height:${h}px;background:${col};border-radius:3px 3px 0 0;width:100%;"></div><div style="height:2px;background:var(--border);width:100%;"></div>`
               :`<div style="height:2px;background:var(--border);width:100%;"></div><div style="height:${h}px;background:${col};border-radius:0 0 3px 3px;width:100%;"></div>`}
        <div style="font-size:9px;color:var(--muted);margin-top:2px;writing-mode:vertical-rl;transform:rotate(180deg);overflow:hidden;max-height:28px;">${d.slice(5)}</div>
      </div>`;
    }).join('');
  } else {
    roiChart.innerHTML = '<div style="color:var(--muted);flex:1;display:flex;align-items:center;justify-content:center;font-size:13px;">No settled bets yet</div>';
  }

  // Weekly P&L chart (last 8 weeks)
  const weekly = {};
  settled.forEach(b=>{
    const dd = new Date(b.date), ws = new Date(dd);
    ws.setDate(dd.getDate() - (dd.getDay()||7) + 1);
    const wk = ws.toISOString().slice(0,10);
    (weekly[wk]||(weekly[wk]=0)); weekly[wk]+=(b.pnl||0);
  });
  const weeks = Object.keys(weekly).sort().slice(-8);
  const maxW = Math.max(...weeks.map(w=>Math.abs(weekly[w])), 0.01);
  document.getElementById('dash-weekly-chart').innerHTML = weeks.length ?
    weeks.map(w=>{
      const v=weekly[w], h=Math.max(Math.abs(v)/maxW*120,3), col=v>=0?'var(--green)':'var(--red)';
      return `<div style="flex:1;min-width:8px;display:flex;flex-direction:column;align-items:center;">
        ${v>=0?`<div style="font-size:9px;color:${col};margin-bottom:2px;">${gbp(v)}</div><div style="height:${h}px;background:${col};border-radius:3px 3px 0 0;width:100%;"></div>`
               :`<div style="height:${h}px;background:${col};border-radius:0 0 3px 3px;width:100%;"></div><div style="font-size:9px;color:${col};margin-top:2px;">${gbp(v)}</div>`}
        <div style="font-size:9px;color:var(--muted);margin-top:4px;text-align:center;overflow:hidden;">${w.slice(5)}</div>
      </div>`;
    }).join('') :
    '<div style="color:var(--muted);flex:1;display:flex;align-items:center;justify-content:center;font-size:13px;">No weekly data yet</div>';

  // Calibration chart
  // Back-calculate predicted prob: prob = (1 + edge%/100) / sp
  const buckets = [['0–10%',0,0.10],['10–20%',0.10,0.20],['20–40%',0.20,0.40],['40–60%',0.40,0.60],['60%+',0.60,1.0]];
  const calHtml = buckets.map(([label,lo,hi]) => {
    const bb = settled.filter(b => {
      const sp = b.sp||2, edge = b.edge||0;
      const pred = (1 + edge/100) / sp;
      return pred >= lo && pred < hi;
    });
    if (!bb.length) return '';
    const nW = bb.filter(b=>b.result==='W').length;
    const actualRate = nW / bb.length;
    const predRate = bb.reduce((s,b)=>{ const sp=b.sp||2,edge=b.edge||0; return s+(1+edge/100)/sp; },0) / bb.length;
    return `<div class="cal-row">
      <div class="cal-label">${label}</div>
      <div class="cal-bar-wrap">
        <div class="cal-bar-pred" style="width:${Math.min(predRate,1)*100}%;"></div>
        <div class="cal-bar-actual" style="width:${Math.min(actualRate,1)*100}%;"></div>
      </div>
      <div class="cal-vals">n=${bb.length} &middot; pred ${pct(predRate*100)} &middot; actual <b>${pct(actualRate*100)}</b></div>
    </div>`;
  }).filter(Boolean).join('');
  document.getElementById('calibration-chart').innerHTML = calHtml ||
    '<div style="color:var(--muted);text-align:center;padding:20px;">Not enough settled bets for calibration yet.</div>';

  // Model scoreboard
  const sb = sbData.v2||{}, sb3 = sbData.v3||{};
  const rows = [];
  if (sb.val_auc_softmax != null)
    rows.push(`<tr><td><b>V2 Win AUC</b></td><td><b style="color:${sb.val_auc_softmax>=0.79?'var(--green)':'var(--accent)'}">${(sb.val_auc_softmax||0).toFixed(4)}</b></td><td style="color:var(--muted);">raw softmax</td></tr>`);
  if (sb.val_auc_softmax != null && sb.ece_calibrated != null)
    rows.push(`<tr><td>V2 ECE (calibrated)</td><td><b style="color:var(--green);">${(sb.ece_calibrated||0).toFixed(4)}</b></td><td style="color:var(--muted);">Platt</td></tr>`);
  if (sb.top_1_hit_rate != null)
    rows.push(`<tr><td>V2 Top-1 Hit Rate</td><td><b>${(sb.top_1_hit_rate||0).toFixed(2)}%</b></td><td style="color:var(--muted);">val set</td></tr>`);
  if (sb3.sim_vs_v2?.auc_sim_win != null) {
    const d = sb3.sim_vs_v2;
    rows.push(`<tr><td><b>V3 Sim AUC</b></td><td><b style="color:${d.auc_sim_win>=0.74?'var(--green)':'var(--accent)'}">${d.auc_sim_win.toFixed(4)}</b></td><td style="color:var(--green);">+${d.auc_delta.toFixed(4)} vs V2</td></tr>`);
  }
  if (sb3.backtest_sim?.roi_pct != null) {
    const bs = sb3.backtest_sim;
    rows.push(`<tr><td>V3 Backtest ROI</td><td><b style="color:${bs.roi_pct>=0?'var(--green)':'var(--red)'}">${bs.roi_pct.toFixed(2)}%</b></td><td style="color:var(--muted);">${bs.n_bets} bets &middot; ${bs.strike_rate_pct.toFixed(1)}% strike</td></tr>`);
  }
  if (blData.disagreement_edge_pp != null)
    rows.push(`<tr><td><b>Disagreement edge</b></td><td><b style="color:var(--green);">+${(blData.disagreement_edge_pp||0).toFixed(2)} pp</b></td><td style="color:var(--muted);">H3 vs market on 22% disagreement races</td></tr>`);
  document.getElementById('dash-scoreboard').innerHTML = rows.length ?
    `<table><thead><tr><th>Metric</th><th>Value</th><th>Context</th></tr></thead><tbody>${rows.join('')}</tbody></table>` :
    '<div style="color:var(--muted);text-align:center;padding:20px;">Scoreboard files not found.</div>';
}

setInterval(refresh, 30000);
// ── Morning briefing banner (populated from /api/morning-briefing) ─────────
async function loadMorningBriefing() {
  try {
    const r = await fetch('/api/morning-briefing');
    const j = await r.json();
    if (!j.ok || !j.briefing) return;
    const b = j.briefing;
    // Only show if generated in last 18 hours (don't nag stale briefings)
    const ageMs = Date.now() - new Date(b.generated_at).getTime();
    if (ageMs > 18*3600*1000) return;
    // Dismiss persists per-day
    const dismissKey = 'briefing_dismissed_' + b.generated_at.slice(0,10);
    if (localStorage.getItem(dismissKey)) return;
    const banner = document.getElementById('briefing-banner');
    const text = document.getElementById('briefing-text');
    const time = document.getElementById('briefing-time');
    // Safe DOM: no innerHTML with data
    text.textContent = '';
    const lbl = document.createElement('b'); lbl.textContent = 'Overnight pipeline: ';
    text.appendChild(lbl);
    text.appendChild(document.createTextNode(b.session_summary || '(no summary)'));
    time.textContent = new Date(b.generated_at).toLocaleTimeString('en-GB',{timeZone:'Europe/London'});
    banner.style.display = 'flex';
    banner.querySelector('button').onclick = () => {
      banner.style.display = 'none';
      localStorage.setItem(dismissKey, '1');
    };
  } catch (e) { /* silent */ }
}

// ── Head badges for predictions (HC/AR) ─────────────────────────────────────
let _HEAD_BADGES = {};
async function loadHeadBadges() {
  try {
    const r = await fetch('/api/head-badges');
    const j = await r.json();
    if (j.ok && j.badges) _HEAD_BADGES = j.badges;
  } catch (e) {}
}

// ── Model Status card for dashboard (safe DOM construction) ─────────────────
// ── Model Drift Alarm panel (Target 4) — safe DOM construction ─────────────
async function loadDriftStatus() {
  const panel = document.getElementById('drift-status-panel');
  if (!panel) return;
  // Clear safely
  while (panel.firstChild) panel.removeChild(panel.firstChild);
  try {
    const r = await fetch('/api/drift-status');
    const j = await r.json();
    const alarm = j.alarm || 'UNKNOWN';
    const colorMap = { OK: 'var(--green)', WARNING: 'var(--yellow)', HALT: 'var(--red)',
                       NOT_RUN: 'var(--muted)', UNKNOWN: 'var(--muted)', ERROR: 'var(--red)' };
    const emojiMap = { OK: '\uD83D\uDFE2', WARNING: '\uD83D\uDFE1', HALT: '\uD83D\uDD34',
                       NOT_RUN: '\u26AA', UNKNOWN: '\u26AA', ERROR: '\uD83D\uDD34' };
    const col = colorMap[alarm] || 'var(--muted)';
    const em = emojiMap[alarm] || '\u26AA';
    const fmtNum = (v, dp) => (v == null || v === undefined || Number.isNaN(Number(v))) ? '\u2013' : Number(v).toFixed(dp);
    const cur = j.current || {};
    const thr = j.thresholds || {};
    const insuf = j.insufficient_data || [];
    const reasons = j.reasons || [];

    const mkDiv = (style) => { const d = document.createElement('div'); if (style) d.style.cssText = style; return d; };
    const mkSpan = (text, style) => { const s = document.createElement('span'); s.textContent = text; if (style) s.style.cssText = style; return s; };

    const header = mkDiv('display:flex;align-items:center;gap:14px;margin-bottom:10px;');
    const emDiv = mkSpan(em, 'font-size:36px;');
    header.appendChild(emDiv);
    const hBlock = mkDiv('');
    const alarmDiv = mkSpan(alarm, 'font-size:22px;font-weight:700;color:' + col + ';');
    alarmDiv.style.display = 'block';
    hBlock.appendChild(alarmDiv);
    hBlock.appendChild(mkSpan('Generated ' + (j.generated_utc || '-'), 'font-size:11px;color:var(--muted);'));
    header.appendChild(hBlock);
    panel.appendChild(header);

    if (reasons.length) {
      const box = mkDiv('background:rgba(255,100,100,0.08);border-left:3px solid var(--red);padding:8px 12px;margin-bottom:10px;font-size:12px;');
      const b = document.createElement('b'); b.textContent = 'Trip reasons:'; box.appendChild(b);
      const ul = document.createElement('ul'); ul.style.cssText = 'margin:4px 0 0 16px;padding:0;';
      reasons.forEach(reason => { const li = document.createElement('li'); li.textContent = String(reason); ul.appendChild(li); });
      box.appendChild(ul);
      panel.appendChild(box);
    }
    if (insuf.length) {
      const box = mkDiv('background:rgba(100,100,100,0.08);border-left:3px solid var(--muted);padding:8px 12px;margin-bottom:10px;font-size:12px;color:var(--muted);');
      const b = document.createElement('b'); b.textContent = 'Insufficient data: '; box.appendChild(b);
      box.appendChild(document.createTextNode(insuf.join(' \u00B7 ')));
      panel.appendChild(box);
    }

    const grid = mkDiv('display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;font-size:12px;');
    const mkStat = (label, valueText, helperText) => {
      const cell = mkDiv('');
      const b = document.createElement('b'); b.textContent = label; cell.appendChild(b);
      cell.appendChild(document.createElement('br'));
      cell.appendChild(document.createTextNode(valueText + ' '));
      if (helperText) {
        const hint = document.createElement('span');
        hint.style.color = 'var(--muted)'; hint.textContent = helperText;
        cell.appendChild(hint);
      }
      return cell;
    };
    grid.appendChild(mkStat('Calibration drift', fmtNum(cur.calibration_drift_abs, 4),
      '(warn ' + fmtNum(thr.calibration_drift_abs_warning, 2) + ' / halt ' + fmtNum(thr.calibration_drift_abs_halt, 2) + ')'));
    grid.appendChild(mkStat('Edge drift (\u00A3/bet)', fmtNum(cur.edge_drift_gbp_per_bet, 3),
      '(halt ' + fmtNum(thr.edge_drift_halt_gbp_per_bet, 2) + ', window ' + (thr.edge_drift_window_n_bets || '-') + ')'));
    grid.appendChild(mkStat('Accuracy drift', fmtNum(cur.accuracy_drift_abs, 4),
      '(warn ' + fmtNum(thr.accuracy_drift_below_baseline_warning, 2) + ')'));
    grid.appendChild(mkStat('Recent settled bets', String(cur.n_recent_settled_bets || 0),
      '/ total ' + (cur.total_settled_bets || 0)));
    panel.appendChild(grid);
  } catch (e) {
    const err = mkDiv('color:var(--muted);font-size:13px;');
    err.textContent = 'Unable to load drift status: ' + e;
    panel.appendChild(err);
  }
}

async function loadModelStatusInto(parent) {
  try {
    const r = await fetch('/api/model-status');
    const j = await r.json();
    if (!j.ok) return;
    const card = document.createElement('div'); card.className = 'card';
    const title = document.createElement('div'); title.className = 'card-title';
    title.textContent = 'Model Status'; card.appendChild(title);
    const subtitle = document.createElement('div');
    subtitle.style.cssText = 'font-size:12px;color:var(--muted);margin-bottom:10px;';
    subtitle.textContent = 'Active heads: Handicap v1 + v3-slim-bf (handicap-only regime)';
    card.appendChild(subtitle);
    const mkRow = (label, value, color='') => {
      const row = document.createElement('div'); row.className = 'model-row';
      const l = document.createElement('span'); l.textContent = label;
      const v = document.createElement('span'); v.textContent = value;
      if (color) { v.style.color = color; v.style.fontWeight = '600'; }
      row.appendChild(l); row.appendChild(v);
      return row;
    };
    const roi = j.combined_val_roi != null ? (j.combined_val_roi.toFixed(1) + '%') : 'pending';
    const bets = j.val_bets != null ? j.val_bets.toLocaleString() : '-';
    const hcRoi = j.handicap_roi != null ? j.handicap_roi.toFixed(1) + '%' : '-';
    const arRoi = j.nonhandicap_roi != null ? j.nonhandicap_roi.toFixed(1) + '%' : '-';
    card.appendChild(mkRow('Handicap v1 retrained', j.handicap_v1_retrained || '-'));
    card.appendChild(mkRow('v3-slim-bf retrained', j.slim_bf_retrained || '-'));
    card.appendChild(mkRow('Handicap val ROI', hcRoi, 'var(--green)'));
    card.appendChild(mkRow('All-races val ROI', arRoi));
    card.appendChild(mkRow('Combined val ROI', roi));
    card.appendChild(mkRow('Val bets', bets));
    parent.appendChild(card);
  } catch (e) { /* silent */ }
}

// Patch the dashboard tab to show Model Status
async function loadDashboardWithModelStatus() {
  if (typeof loadDashboard === 'function') await loadDashboard();
  const tab = document.getElementById('tab-dashboard');
  if (tab && !document.getElementById('model-status-injected')) {
    const wrap = document.createElement('div'); wrap.id = 'model-status-injected';
    await loadModelStatusInto(wrap);
    tab.appendChild(wrap);
  }
}
// Wrap showTab so dashboard loads model status + predictions loads badges
const _origShowTab = showTab;
showTab = function(name) {
  _origShowTab(name);
  if (name === 'dashboard') loadDashboardWithModelStatus();
  if (name === 'predictions') loadHeadBadges();
};

window.onload = () => {
  loadBetslip();
  loadMorningBriefing();
  loadHeadBadges();
  fetchBankrollHistory();
  fetchExposure();
  setInterval(fetchExposure, 30000);
  document.getElementById('lastRefresh').textContent = 'Updated: ' + new Date().toLocaleTimeString('en-GB', {timeZone:'Europe/London'});
};
</script>
</body>
</html>"""

@app.route("/")
def index():
    return HTML

# ── Launch ─────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    PORT = 5050
    url  = f"http://localhost:{PORT}"
    print(f"ABIS H2 Portal  →  {url}")
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)
