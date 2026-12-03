"""Daily Steam collector for the AI Brand Response project.

Modes
  smoke  - one call to each source; reports which fields and methods work
  screen - screen candidate games and pick the panel
  daily  - new reviews, re-sweeps, backfill, then comment threads (screens first if due)

Data lives in ./data, which the workflow syncs with the steam_reviews Drive folder.
"""
import argparse
import itertools
import threading
import datetime as dt
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path

import pandas as pd
import yaml

from . import community, detect, discover, steam_api, store
from .http_client import PoliteClient, RateLimited

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DATA_DIR", ROOT / "data"))
STATE = DATA / "state"
TODAY = dt.datetime.now(dt.timezone.utc).date().isoformat()
RUN_ID = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]


def load_cfg():
    with open(ROOT / "config.yaml") as f:
        return yaml.safe_load(f)


def now_ts():
    return int(time.time())


def frac(key):
    """Deterministic 0-1 value from an id (for reproducible random samples)."""
    return int(hashlib.sha1(str(key).encode()).hexdigest()[:8], 16) / 0xFFFFFFFF


def save_parquet(df, path):
    """Write to a temp file then swap it in, so mid-run uploads never see half a file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, path)


def write_parquet(df, rel):
    if df is None or len(df) == 0:
        return None
    save_parquet(df, DATA / rel)
    return str(rel)


def read_parquet(path, columns=None):
    if Path(path).exists():
        return pd.read_parquet(path, columns=columns)
    return None


# The reviews worker and the comment-thread worker run side by side (different Steam hosts,
# each at its own unchanged pace). Both touch state/latest/app=*.parquet, so:
#   STATE_LOCK guards loading and saving those files;
#   BUSY holds the game the reviews worker has in memory, which the thread worker leaves alone.
STATE_LOCK = threading.RLock()
BUSY = set()
_PART = itertools.count(1)       # numbers output files so one run never overwrites its own


class Budget:
    def __init__(self, minutes):
        self.end = time.monotonic() + minutes * 60

    def left(self):
        return self.end - time.monotonic()

    def ok(self, reserve_s=0):
        return self.left() > reserve_s


# ---------------------------------------------------------------- smoke test

def smoke(cfg):
    api = PoliteClient(cfg["api"]["seconds_between_calls"])
    com = PoliteClient(cfg["community"]["seconds_between_calls"], stop_on_429=True)
    rep = {"run_id": RUN_ID, "date": TODAY, "checks": {}}

    def check(name, fn):
        try:
            rep["checks"][name] = {"ok": True, **fn()}
        except Exception as e:  # report everything, never crash the smoke test
            rep["checks"][name] = {"ok": False, "error": f"{type(e).__name__}: {e}"}

    state = {}

    def reviews():
        p = steam_api.fetch_page(api, 1295660, page_size=20)
        revs = p.get("reviews", [])
        state["page"] = p
        with_reply = [r for r in revs if r.get("developer_response")]
        return {
            "top_level_keys": sorted(p.keys()),
            "n_reviews": len(revs),
            "review_keys": sorted(revs[0].keys()) if revs else [],
            "author_keys": sorted((revs[0].get("author") or {}).keys()) if revs else [],
            "has_comment_count": bool(revs) and "comment_count" in revs[0],
            "reviews_with_dev_reply_in_page": len(with_reply),
            "cursor_returned": bool(p.get("cursor")),
        }

    def threads():
        cursor, found = "*", None
        for _ in range(10):
            p = steam_api.fetch_page(api, 1295660, cursor=cursor, page_size=100)
            for r in p.get("reviews", []):
                if (r.get("comment_count") or 0) > 0:
                    found = r
                    break
            if found or not p.get("cursor"):
                break
            cursor = p["cursor"]
        if not found:
            return {"note": "no commented review in first 1,000 recent reviews"}
        sid, rid = found["author"]["steamid"], found["recommendationid"]
        out = {"comment_count_from_api": found.get("comment_count")}
        for method in ("render", "page"):
            try:
                if method == "render":
                    rows, total = community.fetch_thread_render(com, 1295660, sid, rid)
                else:
                    rows, total = community.fetch_thread_page(com, 1295660, sid, rid)
                out[method] = {
                    "ok": True, "n_parsed": len(rows), "total": total,
                    "share_with_unix_timestamp": (
                        sum(1 for x in rows if x["timestamp"]) / len(rows) if rows else None),
                    "example_timestamp_display": rows[0]["timestamp_display"] if rows else None,
                    "example_badges": [x["author_badges"] for x in rows if x["author_badges"]][:3],
                }
            except Exception as e:
                out[method] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return out

    def store_meta():
        d = store.app_details(api, 2073850)
        disclosed, text = store.ai_disclosure(api, 2073850)
        return {"name": (d or {}).get("name"), "ai_disclosed": disclosed,
                "disclosure_start": (text or "")[:200]}

    check("reviews_api", reviews)
    check("comment_threads", threads)
    check("store_and_ai_flag", store_meta)
    rep["calls"] = {"api": api.calls, "community": com.calls}
    write_json(rep, f"smoke/smoke-{RUN_ID}.json")
    print(json.dumps(rep, indent=2))
    return rep


def write_json(obj, rel):
    path = DATA / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, default=str))


# ---------------------------------------------------------------- candidates

def load_candidates():
    """Hand-picked seeds (games/candidates.csv) plus games found by discovery."""
    cands = pd.read_csv(ROOT / "games" / "candidates.csv")[["appid", "expected_name", "source"]]
    found = read_parquet(STATE / "candidates.parquet")
    if found is not None:
        cands = pd.concat([cands, found], ignore_index=True)
    return cands.drop_duplicates("appid", keep="first")


def run_discovery(cfg, api, log):
    dc = cfg["discovery"]
    old = read_parquet(STATE / "candidates.parquet")
    n_old = 0 if old is None else len(old)
    fresh = old is not None and (dt.date.fromisoformat(TODAY) - dt.date.fromisoformat(
        str(old["discovered_date"].max()))).days < dc["refresh_every_days"]
    if n_old >= dc["target_candidates"] and fresh:
        return
    try:
        known = [] if old is None else old["appid"].astype(int).tolist()
        found, pages = discover.discover(api, dc["target_candidates"],
                                         cfg["screening"]["min_total_reviews"], known=known,
                                         max_pages=dc.get("max_pages", 400),
                                         max_dry_pages=dc.get("max_dry_pages", 15))
    except Exception as e:
        log["errors"].append(f"discovery: {type(e).__name__}: {e}")
        return
    new = pd.DataFrame(found)
    if len(new):
        new["source"] = "store_search"
        new["discovered_date"] = TODAY
        out = new if old is None else pd.concat([old, new], ignore_index=True)
        save_parquet(out, STATE / "candidates.parquet")
    elif old is not None:
        old["discovered_date"] = TODAY
        save_parquet(old, STATE / "candidates.parquet")
    log["discovery"] = {"pages": pages, "new_candidates": int(len(new)),
                        "total_candidates": n_old + int(len(new))}


# ---------------------------------------------------------------- screening

def screen(cfg, api, budget, log):
    sc = cfg["screening"]
    cands = load_candidates()
    screen_budget = Budget(min(sc.get("max_minutes_per_run", 150), budget.left() / 60))
    old = read_parquet(STATE / "games.parquet")
    done = {}
    if old is not None:
        for r in old.to_dict("records"):
            done[int(r["appid"])] = r
    rows, stopped_for_time, fresh = [], False, 0
    for c in cands.to_dict("records"):
        appid = int(c["appid"])
        prev = done.get(appid)
        if prev and prev.get("screened_date") and (
                dt.date.fromisoformat(TODAY) - dt.date.fromisoformat(prev["screened_date"])
        ).days < sc["rescreen_every_days"]:
            rows.append(prev)
            continue
        if not screen_budget.ok(0):
            stopped_for_time = True
            if prev:
                rows.append(prev)
            continue
        row = dict(prev or {})
        row.update({"appid": appid, "expected_name": c["expected_name"], "source": c["source"],
                    "in_panel": False, "screened_date": None, "screen_error": None})
        try:
            meta = store.app_details(api, appid) or {}
            row.update(meta)
            row["name_matches"] = (meta.get("name") or "").lower().strip() == \
                str(c["expected_name"]).lower().strip()
            row["ai_disclosed"], row["ai_disclosure_text"] = store.ai_disclosure(api, appid)
            n, n_reply, cursor, total = 0, 0, "*", None
            while n < sc["reviews_per_game"]:
                p = steam_api.fetch_page(api, appid, cursor=cursor,
                                         page_size=cfg["api"]["page_size"],
                                         languages=cfg["api"]["languages"])
                if total is None:
                    total = p.get("total_matching") or \
                        (p.get("query_summary") or {}).get("total_reviews")
                revs = p.get("reviews", [])
                n += len(revs)
                n_reply += sum(1 for r in revs if r.get("developer_response"))
                if not revs or not p.get("cursor") or p["cursor"] == cursor:
                    break
                cursor = p["cursor"]
            rate = n_reply / n if n else 0.0
            row.update({
                "screened_date": TODAY, "screen_n": n, "screen_dev_replies": n_reply,
                "screen_reply_rate": rate, "total_reviews": total,
            })
            big_enough = (total or n) >= sc["min_total_reviews"]
            row["stratum"] = "responsive" if rate >= sc["reply_rate_cutoff"] else "base_rate"
            row["in_panel"] = bool(big_enough and (
                rate >= sc["reply_rate_cutoff"] or frac(appid) < sc["random_keep_share"]))
        except RateLimited as e:
            log["notes"].append(f"screen rate-limited at {appid}: {e}")
            if prev:
                rows.append(prev)
            break
        except Exception as e:
            log["errors"].append(f"screen {appid}: {type(e).__name__}: {e}")
            row["screen_error"] = str(e)[:300]
        rows.append(row)
        fresh += 1
        if fresh % 25 == 0:      # checkpoint: progress survives a crash and shows up on Drive
            save_parquet(pd.DataFrame(rows), STATE / "games.parquet")
    games = pd.DataFrame(rows)
    if stopped_for_time:
        log["notes"].append("screening paused for time; it continues next run")
    log["screening_left"] = int(len(cands) - len(games))
    save_parquet(games, STATE / "games.parquet")
    write_parquet(games, f"screening/screen-{RUN_ID}.parquet")
    log["screened"] = int(len(games))
    log["panel_size"] = int(games.get("in_panel", pd.Series(dtype=bool)).fillna(False).sum())
    return games


# ---------------------------------------------------------------- reviews

class AppState:
    """Latest known version of every review for one game."""

    COLS = ["recommendationid", "content_hash", "first_seen", "last_seen",
            "timestamp_created", "voted_up", "comment_count", "has_dev_response",
            "author_steamid", "thread_scraped_date", "thread_comment_count",
            "thread_priority", "disappeared_date"]

    def __init__(self, appid):
        self.appid = appid
        self.path = STATE / "latest" / f"app={appid}.parquet"
        df = read_parquet(self.path)
        self.rows = {} if df is None else {r["recommendationid"]: r for r in df.to_dict("records")}
        self.versions, self.metrics, self.gone = [], [], []
        self.dev_reply_versions = 0

    def ingest(self, raw_reviews, cfg):
        seen = []
        for raw in raw_reviews:
            row = steam_api.flatten_review(self.appid, raw)
            rid = row["recommendationid"]
            seen.append(rid)
            h = steam_api.content_hash(row)
            prev = self.rows.get(rid)
            if prev is None or prev["content_hash"] != h:
                v = {k: val for k, val in row.items() if k != "author_steamid"}
                v.update({"snapshot_date": TODAY, "run_id": RUN_ID,
                          "change": "new" if prev is None else "changed"})
                self.versions.append(v)
                self.dev_reply_versions += 1 if row["developer_response"] else 0
            if (row["comment_count"] or 0) > 0 or row["developer_response"]:
                self.metrics.append({
                    "appid": self.appid, "recommendationid": rid, "snapshot_date": TODAY,
                    "votes_up": row["votes_up"], "votes_funny": row["votes_funny"],
                    "weighted_vote_score": row["weighted_vote_score"],
                    "comment_count": row["comment_count"], "voted_up": row["voted_up"],
                    "has_dev_response": bool(row["developer_response"])})
            new = dict(prev or {})
            new.update({
                "recommendationid": rid, "content_hash": h,
                "first_seen": (prev or {}).get("first_seen") or TODAY, "last_seen": TODAY,
                "timestamp_created": row["timestamp_created"], "voted_up": row["voted_up"],
                "comment_count": row["comment_count"] or 0,
                "has_dev_response": bool(row["developer_response"]),
                "author_steamid": row["author_steamid"], "disappeared_date": None})
            if new.get("thread_priority") is None or new["has_dev_response"]:
                new["thread_priority"] = 1 if new["has_dev_response"] else (
                    2 if frac(rid) < cfg["threads"]["no_reply_sample_share"] else 3)
            self.rows[rid] = new
        return seen

    def mark_gone(self, start, end, seen):
        """After a complete pass over [start, end], reviews we knew but didn't see are gone."""
        seen = set(seen)
        for rid, r in self.rows.items():
            tc = r.get("timestamp_created") or 0
            if start <= tc <= end and rid not in seen and not r.get("disappeared_date"):
                r["disappeared_date"] = TODAY
                self.gone.append({"appid": self.appid, "recommendationid": rid,
                                  "disappeared_date": TODAY})

    def save(self):
        if self.rows:
            df = pd.DataFrame(list(self.rows.values()))
            for c in self.COLS:
                if c not in df:
                    df[c] = None
            save_parquet(df[self.COLS], self.path)
        tag = f"app={self.appid}-{RUN_ID}-{next(_PART):05d}.parquet"
        write_parquet(pd.DataFrame(self.versions), f"reviews/date={TODAY}/{tag}")
        write_parquet(pd.DataFrame(self.metrics), f"metrics/date={TODAY}/{tag}")
        write_parquet(pd.DataFrame(self.gone), f"disappeared/date={TODAY}/{tag}")
        n = (len(self.versions), len(self.metrics), len(self.gone))
        self.versions, self.metrics, self.gone = [], [], []
        return n


def pull_range(cfg, api, st, start, end, budget, max_calls=None, cursor="*"):
    """Page through [start, end]. Returns (complete, next_cursor, seen_ids, calls)."""
    seen, calls = [], 0
    while budget.ok(1800) and (max_calls is None or calls < max_calls):
        p = steam_api.fetch_page(api, st.appid, cursor=cursor, page_size=cfg["api"]["page_size"],
                                 languages=cfg["api"]["languages"], date_start=start, date_end=end)
        calls += 1
        revs = p.get("reviews", [])
        seen += st.ingest(revs, cfg)
        nxt = p.get("cursor")
        if not revs or not nxt or nxt == cursor:
            return True, None, seen, calls
        cursor = nxt
    return False, cursor, seen, calls


def panel_summary(games):
    """Small numbers for the run log, so a run can be judged without opening the data."""
    try:
        g = games[games["screened_date"].notna()]
        p = g[g["in_panel"].fillna(False)]
        resp = p[p["stratum"] == "responsive"]
        top = resp.sort_values("screen_reply_rate", ascending=False).head(10)
        return {
            "screened": int(len(g)), "panel": int(len(p)),
            "responsive": int(len(resp)), "base_rate_sample": int(len(p) - len(resp)),
            "ai_disclosed_screened": int((g["ai_disclosed"] == True).sum()),   # noqa: E712
            "ai_disclosed_panel": int((p["ai_disclosed"] == True).sum()),      # noqa: E712
            "dev_replies_seen_in_screening": int(g["screen_dev_replies"].fillna(0).sum()),
            "median_reply_rate_responsive": round(float(resp["screen_reply_rate"].median()), 4)
            if len(resp) else None,
            "top_reply_rates": [
                {"appid": int(r["appid"]), "name": r.get("name"),
                 "rate": round(float(r["screen_reply_rate"]), 3)} for r in top.to_dict("records")],
        }
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}


def collect_reviews(cfg, api, games, budget, log, parallel=False):
    progress_path = STATE / "progress.json"
    prog = json.loads(progress_path.read_text()) if progress_path.exists() else {}
    panel = games[games["in_panel"].fillna(False)]["appid"].astype(int).tolist()
    day_index = dt.date.fromisoformat(TODAY).toordinal()
    if parallel:   # whole run, ending 20 min early so it is done before the last thread save
        api_deadline = Budget(max(0, budget.left() / 60 - 20))
    else:
        api_deadline = Budget(budget.left() / 60 * cfg.get("api_time_share", 0.5))
    counts = {"incremental_calls": 0, "resweep_calls": 0, "backfill_calls": 0,
              "versions": 0, "metric_rows": 0, "disappeared": 0}
    bf_start = int(dt.datetime.fromisoformat(cfg["api"]["backfill_start"])
                   .replace(tzinfo=dt.timezone.utc).timestamp())
    deep_cfg = cfg["api"].get("deep_backfill_start")
    deep_start = int(dt.datetime.fromisoformat(deep_cfg).replace(tzinfo=dt.timezone.utc)
                     .timestamp()) if deep_cfg else None
    # The deep backfill (before backfill_start) only begins once every panel game has
    # reached backfill_start, so the paper's 2022+ window always finishes first.
    deep_open = bool(deep_start) and all(
        prog.get(str(a), {}).get("backfill_done") for a in panel)
    t_now = now_ts()

    # One-off repairs: reviews whose text is missing from reviews/ (listed by the report's data
    # check) get their stored hash cleared, so the next pull that sees them saves them again.
    repair_path = STATE / "repair_missing.parquet"
    rep = read_parquet(repair_path)
    if rep is not None and len(rep):
        n_fix = 0
        for appid, grp in rep.groupby("appid"):
            with STATE_LOCK:
                st = AppState(int(appid))
                keys = {str(k): k for k in st.rows}
                for rid in grp["recommendationid"].astype(str):
                    if rid in keys:
                        st.rows[keys[rid]]["content_hash"] = None
                        n_fix += 1
                st.save()
        os.replace(repair_path, STATE / f"repair_done_{RUN_ID}.parquet")
        log["notes"].append(f"repair: {n_fix} reviews queued to be saved again")

    # Three passes so every game gets its cheap daily update before any backfill.
    for phase in ("incremental", "resweep", "backfill"):
        for appid in panel:
            if not api_deadline.ok(0):
                log["notes"].append(f"API time share used up during {phase}")
                break
            p = prog.setdefault(str(appid), {})
            with STATE_LOCK:
                BUSY.clear()
                BUSY.add(appid)
                st = AppState(appid)
            try:
                if phase == "incremental":
                    start = t_now - cfg.get("incremental_window_days", 14) * 86400
                    done, _, seen, c = pull_range(cfg, api, st, start, t_now, api_deadline)
                    counts["incremental_calls"] += c
                    p["incremental_last"] = TODAY
                elif phase == "resweep":
                    if (appid + day_index) % cfg["resweep"]["every_days"] or not p.get("backfill_done"):
                        continue
                    start = t_now - cfg["resweep"]["window_days"] * 86400
                    done, _, seen, c = pull_range(cfg, api, st, start, t_now, api_deadline)
                    counts["resweep_calls"] += c
                    if done:
                        st.mark_gone(start, t_now - 86400, seen)
                        p["resweep_last"] = TODAY
                elif p.get("backfill_done"):
                    if not deep_open or p.get("deep_backfill_done"):
                        continue
                    done, cur, seen, c = pull_range(
                        cfg, api, st, deep_start, bf_start - 1, api_deadline,
                        max_calls=cfg.get("backfill_calls_per_game_per_run", 1500),
                        cursor=p.get("deep_backfill_cursor", "*"))
                    counts["deep_backfill_calls"] = counts.get("deep_backfill_calls", 0) + c
                    p["deep_backfill_cursor"] = cur
                    p["deep_backfill_done"] = bool(done)
                else:
                    p.setdefault("backfill_end", t_now)
                    done, cur, seen, c = pull_range(
                        cfg, api, st, bf_start, p["backfill_end"], api_deadline,
                        max_calls=cfg.get("backfill_calls_per_game_per_run", 1500),
                        cursor=p.get("backfill_cursor", "*"))
                    counts["backfill_calls"] += c
                    p["backfill_cursor"] = cur
                    p["backfill_done"] = bool(done)
            except RateLimited as e:
                log["notes"].append(f"API rate-limited ({phase}, {appid}): {e}")
                st.save()
                api_deadline = Budget(0)
                break
            except Exception as e:
                log["errors"].append(f"{phase} {appid}: {type(e).__name__}: {e}")
            v, m, g = st.save()
            counts["versions"] += v
            counts["metric_rows"] += m
            counts["disappeared"] += g
            counts["versions_with_dev_reply"] = counts.get("versions_with_dev_reply", 0) + \
                st.dev_reply_versions
            progress_path.write_text(json.dumps(prog, indent=1))
    with STATE_LOCK:
        BUSY.clear()
    log["reviews"] = counts
    log["panel_summary"] = panel_summary(games)
    log["backfill_remaining"] = [a for a in panel if not prog.get(str(a), {}).get("backfill_done")]
    log["deep_backfill_open"] = deep_open
    log["deep_backfill_remaining"] = sum(
        1 for a in panel if not prog.get(str(a), {}).get("deep_backfill_done"))


# ---------------------------------------------------------------- threads

def _round_robin(items):
    """One thread per game in turn, so a huge game can't use up the day's thread time."""
    by_game = {}
    for it in sorted(items, key=lambda t: (t[3],)):          # stable order within a game
        by_game.setdefault(it[2], []).append(it)
    games = sorted(by_game, key=lambda a: frac(f"{TODAY}|{a}"))  # game order changes daily
    out, i = [], 0
    while any(i < len(by_game[g]) for g in games):
        out.extend(by_game[g][i] for g in games if i < len(by_game[g]))
        i += 1
    return out


def order_thread_queue(queue, no_reply_share):
    """Thread order for a run.

    1. New threads: developer-reply reviews (priority 1) and the no-reply comparison sample
       (priority 2) mixed, about `no_reply_share` from priority 2; one game at a time in turn.
    2. Re-checks of known threads (priorities 1 and 2), also game by game.
    3. Everything else (priority 3), game by game.
    """
    new1 = _round_robin([q for q in queue if q[0] == 1 and not q[1]])
    new2 = _round_robin([q for q in queue if q[0] == 2 and not q[1]])
    mixed, a, b = [], 0, 0
    while a < len(new1) or b < len(new2):
        want_b = b < len(new2) and (a >= len(new1) or (b + 1) / (a + b + 1) <= no_reply_share)
        if want_b:
            mixed.append(new2[b]); b += 1
        else:
            mixed.append(new1[a]); a += 1
    rechecks = _round_robin([q for q in queue if q[0] in (1, 2) and q[1]])
    rest = _round_robin([q for q in queue if q[0] not in (1, 2)])
    return mixed + rechecks + rest


def collect_threads(cfg, com, games, budget, log, wait_for=None):
    panel = games[games["in_panel"].fillna(False)]["appid"].astype(int).tolist()
    recheck = cfg["threads"]["recheck_every_days"]
    queue = []
    for appid in panel:
        st = AppState(appid)
        for r in st.rows.values():
            cc = r.get("comment_count") or 0
            if cc <= 0 or r.get("disappeared_date") or not r.get("author_steamid"):
                continue
            last = r.get("thread_scraped_date")
            due = (last is None or cc != r.get("thread_comment_count") or
                   (dt.date.fromisoformat(TODAY) - dt.date.fromisoformat(last)).days >= recheck)
            if due:
                queue.append((int(r.get("thread_priority") or 3), last is not None,
                              appid, r["recommendationid"], r["author_steamid"], cc))
    queue = order_thread_queue(queue, cfg["threads"].get("no_reply_share_of_queue", 0.3))
    log["threads_queued"] = len(queue)

    seen_path = STATE / "comments_seen.parquet"
    seen_df = read_parquet(seen_path)
    seen = set() if seen_df is None else set(seen_df["comment_id"].astype(str))
    method = (json.loads((STATE / "progress.json").read_text()).get("_thread_method")
              if (STATE / "progress.json").exists() else None)
    new_rows, updates = [], {}
    tot = {"scraped": 0, "new_comments": 0, "candidates": 0, "parts": 0, "unavailable": 0}

    def flush():
        for appid in list(updates):
            with STATE_LOCK:
                if appid in BUSY:      # the reviews worker has this game open; next flush
                    continue
                st = AppState(appid)
                for rid, cc in updates.pop(appid).items():
                    if rid in st.rows:
                        st.rows[rid]["thread_scraped_date"] = TODAY
                        st.rows[rid]["thread_comment_count"] = cc
                st.save()
        if new_rows:
            tot["parts"] += 1
            write_parquet(pd.DataFrame(new_rows),
                          f"comments/date={TODAY}/part-{RUN_ID}-{tot['parts']:03d}.parquet")
            tot["new_comments"] += len(new_rows)
            tot["candidates"] += int(sum(r["any_candidate"] for r in new_rows))
        save_parquet(pd.DataFrame({"comment_id": sorted(seen)}), seen_path)
        new_rows.clear()

    try:
        for prio, _, appid, rid, sid, cc in queue:
            if not budget.ok(900):
                log["notes"].append("thread time used up")
                break
            try:
                rows, total, method = community.fetch_thread(
                    com, appid, sid, rid, cfg["community"]["comments_per_call"], method)
            except ValueError as e:
                tot["unavailable"] += 1
                if tot["unavailable"] <= 5:
                    log["errors"].append(f"thread {rid}: {e}")
                updates.setdefault(appid, {})[rid] = cc   # retry at the weekly re-check only
                continue
            tot["scraped"] += 1
            tot[f"priority_{prio}"] = tot.get(f"priority_{prio}", 0) + 1
            for row in rows:
                if row["comment_id"] in seen:
                    continue
                seen.add(row["comment_id"])
                row.update(detect.candidate_flags(row["comment_text"]))
                row.update({"thread_priority": prio, "first_seen": TODAY, "run_id": RUN_ID})
                new_rows.append(row)
            updates.setdefault(appid, {})[rid] = cc
            if tot["scraped"] % 200 == 0:   # about every 10 minutes at 3 s a page
                flush()
    except RateLimited as e:
        log["notes"].append(f"community rate-limited after {tot['scraped']} threads: {e}")
    flush()
    if wait_for is not None:       # reviews worker done -> no game is busy -> save the rest
        wait_for.join()
        flush()
    if method:
        pp = STATE / "progress.json"
        prog = json.loads(pp.read_text()) if pp.exists() else {}
        prog["_thread_method"] = method
        pp.write_text(json.dumps(prog, indent=1))
    log["threads"] = {"scraped": tot["scraped"], "new_comments": tot["new_comments"],
                      "candidate_callouts": tot["candidates"], "unavailable": tot["unavailable"],
                      "by_priority": {k[9:]: v for k, v in tot.items() if k.startswith("priority_")},
                      "method": method}


# ---------------------------------------------------------------- main

def daily(cfg, force_screen=False):
    STATE.mkdir(parents=True, exist_ok=True)
    budget = Budget(cfg["time_budget_minutes"])
    api = PoliteClient(cfg["api"]["seconds_between_calls"], cfg["api"]["max_retries"])
    com = PoliteClient(cfg["community"]["seconds_between_calls"],
                       stop_on_429=cfg["community"]["stop_on_first_429"])
    log = {"run_id": RUN_ID, "date": TODAY, "notes": [], "errors": []}
    t0 = time.time()
    try:
        games = read_parquet(STATE / "games.parquet")
        due = games is None or force_screen or "screened_date" not in games or \
            games["screened_date"].isna().any() or any(
            (dt.date.fromisoformat(TODAY) - dt.date.fromisoformat(d)).days
            >= cfg["screening"]["rescreen_every_days"] for d in games["screened_date"].dropna())
        parallel = bool(cfg.get("parallel", True)) and games is not None

        def api_side(g):
            """Store/API host: discovery, screening, then reviews."""
            try:
                run_discovery(cfg, api, log)
                new_cands = g is None or not set(
                    load_candidates()["appid"]).issubset(set(g["appid"]))
                if due or new_cands:
                    g = screen(cfg, api, budget, log)
                collect_reviews(cfg, api, g, budget, log, parallel=parallel)
            except Exception as e:
                log["errors"].append(f"api side: {type(e).__name__}: {e}")
            return g

        if parallel:
            # Community host: comment threads for the panel as it stood at the start.
            worker = threading.Thread(target=api_side, args=(games,), name="api-side")
            worker.start()
            try:
                collect_threads(cfg, com, games, budget, log, wait_for=worker)
            finally:
                worker.join()
        else:
            games = api_side(games)
            collect_threads(cfg, com, games, budget, log)
        log["parallel"] = parallel
    finally:
        log["error_kinds"] = {"api": api.error_kinds, "community": com.error_kinds}
        log["calls"] = {"api": api.calls, "api_errors": api.errors,
                        "community": com.calls, "community_errors": com.errors}
        log["minutes"] = round((time.time() - t0) / 60, 1)
        log["code_commit"] = os.environ.get("GITHUB_SHA")
        write_json(log, f"runs/{RUN_ID}.json")
        print(json.dumps(log, indent=2, default=str))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["smoke", "screen", "daily"])
    args = ap.parse_args(argv)
    cfg = load_cfg()
    if args.mode == "smoke":
        rep = smoke(cfg)
        sys.exit(0 if rep["checks"].get("reviews_api", {}).get("ok") else 1)
    daily(cfg, force_screen=(args.mode == "screen"))


if __name__ == "__main__":
    main()
