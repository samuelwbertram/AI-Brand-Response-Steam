"""Load the Steam collector's Drive files into BigQuery, a few at a time.

Each run:
  1. lists the parquet files on Drive (reviews/, comments/, metrics/, disappeared/);
  2. asks BigQuery which files it already holds (every row carries `_file`);
  3. downloads only the missing files, in batches, and appends them;
  4. replaces the games table from state/games.parquet;
  5. (re)creates the views in sql/bigquery_views.sql.

A missed or failed run catches up on the next one. Nothing is loaded twice, because a
batch is one BigQuery load job: it lands whole or not at all.
Left out on purpose: raw_json (a second copy of each review, about half the storage)
and author_hash.

Run: python -m loader.bq_load          (needs Google credentials and the `steamdrive:` rclone remote)
Local mode: BQ_LOCAL_DIR=data python -m loader.bq_load
  loads the files a collector run just wrote, straight from its data/ folder (no Drive download).
"""
import datetime as dt
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pandas as pd
from google.cloud import bigquery

from collector import detect

PROJECT = os.environ.get("GCP_PROJECT", "ai-brand-response")
DATASET = os.environ.get("BQ_DATASET", "steam")
LOCATION = os.environ.get("BQ_LOCATION", "australia-southeast1")
REMOTE = os.environ.get("RCLONE_REMOTE", "steamdrive:")
BATCH_FILES = int(os.environ.get("BQ_BATCH_FILES", "1500"))
TIME_BUDGET_MIN = float(os.environ.get("BQ_TIME_BUDGET_MIN", "300"))
ROOT = Path(__file__).resolve().parents[1]
LOCAL = Path(os.environ["BQ_LOCAL_DIR"]).resolve() if os.environ.get("BQ_LOCAL_DIR") else None

# BigQuery table <- Drive folder
SOURCES = {
    "raw_review_versions": "reviews",
    "raw_comments": "comments",
    "raw_daily_votes": "metrics",
    "raw_disappeared": "disappeared",
}
# Drive mode only takes files older than 7 h: newer ones belong to a collector run that loads
# them itself at the end (local mode), so the two never load the same file.
DROP = {"raw_json", "author_hash", "author_steamid"}
EMPTY_LOG = "_empty_files"          # files with no rows (they never show up in a data table)

START = time.time()
client = bigquery.Client(project=PROJECT, location=LOCATION)
DS = f"{PROJECT}.{DATASET}"


def log(msg):
    print(f"[{time.time() - START:7.0f}s] {msg}", flush=True)


def out_of_time():
    return (time.time() - START) / 60 > TIME_BUDGET_MIN


def rclone(*args, **kw):
    # gentle on Drive: rclone's shared client id is rate-limited hard
    args = (*args, "--tpslimit", "8", "--retries", "10", "--low-level-retries", "30")
    r = subprocess.run(["rclone", *args], text=True, capture_output=True, **kw)
    if r.returncode != 0:
        print(f"rclone {' '.join(args[:2])} failed:\n{r.stderr[-3000:]}", flush=True)
        raise subprocess.CalledProcessError(r.returncode, r.args, r.stdout, r.stderr)
    return r


def table_exists(name):
    try:
        client.get_table(f"{DS}.{name}")
        return True
    except Exception:
        return False


def query_set(sql):
    return {r[0] for r in client.query(sql).result()}


def loaded_files(table):
    have = set()
    if table_exists(table):
        have |= query_set(f"SELECT DISTINCT _file FROM `{DS}.{table}`")
    if table_exists(EMPTY_LOG):
        have |= query_set(f"SELECT _file FROM `{DS}.{EMPTY_LOG}` WHERE tbl = '{table}'")
    return have


def local_files(folder):
    base = LOCAL / folder
    return sorted(str(p.relative_to(LOCAL)).replace(os.sep, "/") for p in base.rglob("*.parquet")) \
        if base.exists() else []


def drive_files(folder):
    try:
        out = rclone("lsf", "-R", "--fast-list", "--files-only", "--min-age", "7h", "--include", "*.parquet", f"{REMOTE}{folder}").stdout
    except subprocess.CalledProcessError as e:
        if "directory not found" in (e.stderr or ""):
            return []
        raise
    return sorted(f"{folder}/{p}" for p in out.splitlines() if p.strip())


BQ_TO_PANDAS = {"INTEGER": "Int64", "INT64": "Int64", "FLOAT": "float64", "FLOAT64": "float64",
                "BOOLEAN": "boolean", "BOOL": "boolean", "STRING": "string"}


def conform(df, table):
    """Match column types to the existing table so a batch never fails on int-vs-float etc."""
    if not table_exists(table):
        return df
    for f in client.get_table(f"{DS}.{table}").schema:
        want = BQ_TO_PANDAS.get(f.field_type)
        if f.name in df and want:
            try:
                if want == "string":
                    df[f.name] = df[f.name].astype("string")
                elif want == "boolean":
                    df[f.name] = df[f.name].astype("boolean")
                else:
                    df[f.name] = pd.to_numeric(df[f.name], errors="coerce").astype(want)
            except (TypeError, ValueError):
                df[f.name] = df[f.name].astype("string")
    return df


def read_batch(local_root, rels, table):
    frames, empty = [], []
    for rel in rels:
        df = pd.read_parquet(local_root / rel)
        if df.empty:
            empty.append(rel)
            continue
        df = df.drop(columns=[c for c in DROP if c in df.columns])
        part = next((p for p in rel.split("/") if p.startswith("date=")), None)
        df["date"] = pd.to_datetime(part[5:]).date() if part else None
        df["_file"] = rel
        frames.append(df)
    if not frames:
        return None, empty
    df = pd.concat(frames, ignore_index=True)
    if table == "raw_comments":
        df = detect.retag(df)           # current call-out rules, as the overview sheet uses
    # columns that are all-null in this batch carry no type; leave them out (BigQuery fills NULL)
    df = df[[c for c in df.columns if df[c].notna().any() or c in ("_file", "date")]]
    for c in df.columns:                # mixed object columns -> text
        if df[c].dtype == object and c != "date":
            kinds = {type(v) for v in df[c].dropna().head(5000)}
            if kinds and kinds <= {int, float}:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            elif len(kinds) > 1:
                df[c] = df[c].astype("string")
    return conform(df, table), empty


def append(df, table):
    cfg = bigquery.LoadJobConfig(
        write_disposition="WRITE_APPEND",
        schema_update_options=["ALLOW_FIELD_ADDITION", "ALLOW_FIELD_RELAXATION"])
    client.load_table_from_dataframe(df, f"{DS}.{table}", job_config=cfg).result()


def log_empty(table, rels):
    if rels:
        df = pd.DataFrame({"tbl": table, "_file": rels,
                           "logged_at": pd.Timestamp.now(tz="UTC")})
        append(df, EMPTY_LOG)


def load_folder(table, folder, tmp):
    found = local_files(folder) if LOCAL else drive_files(folder)
    todo = sorted(set(found) - loaded_files(table))
    log(f"{table}: {len(todo)} new files {'in ' + str(LOCAL) if LOCAL else 'on Drive'}")
    done_rows = 0
    for i in range(0, len(todo), BATCH_FILES):
        if out_of_time():
            log(f"{table}: time budget reached, {len(todo) - i} files left for the next run")
            return done_rows, False
        batch = todo[i:i + BATCH_FILES]
        if LOCAL:
            df, empty = read_batch(LOCAL, batch, table)
            if df is not None:
                append(df, table)
                done_rows += len(df)
            log_empty(table, empty)
            log(f"{table}: {len(batch)} files, {0 if df is None else len(df)} rows")
            continue
        local = tmp / table
        shutil.rmtree(local, ignore_errors=True)
        local.mkdir(parents=True)
        lst = tmp / "files.txt"
        # rclone wants paths relative to the folder we copy from
        lst.write_text("\n".join(r.split("/", 1)[1] for r in batch) + "\n")
        rclone("copy", f"{REMOTE}{folder}", str(local / folder), "--files-from", str(lst),
               "--transfers", "8", "--checkers", "8")
        df, empty = read_batch(local, batch, table)
        if df is not None:
            append(df, table)
            done_rows += len(df)
        log_empty(table, empty)
        log(f"{table}: batch {i // BATCH_FILES + 1}: {len(batch)} files, "
            f"{0 if df is None else len(df)} rows")
    return done_rows, True


def load_games(tmp):
    src = LOCAL / "state" / "games.parquet" if LOCAL else tmp / "games.parquet"
    if LOCAL and not src.exists():
        log("raw_games: no local games.parquet, left as is")
        return
    if not LOCAL:
        rclone("copy", f"{REMOTE}state/games.parquet", str(tmp))
    df = pd.read_parquet(src)
    df["_loaded_at"] = pd.Timestamp.now(tz="UTC")
    cfg = bigquery.LoadJobConfig(write_disposition="WRITE_TRUNCATE")
    client.load_table_from_dataframe(df, f"{DS}.raw_games", job_config=cfg).result()
    log(f"raw_games: replaced, {len(df)} rows")


def make_views():
    sql = (ROOT / "sql" / "bigquery_views.sql").read_text()
    sql = sql.replace("{ds}", DS)
    for stmt in [s.strip() for s in sql.split(";")]:
        body = "\n".join(l for l in stmt.splitlines() if not l.strip().startswith("--")).strip()
        if body:
            try:
                client.query(body).result()
            except Exception as e:      # e.g. a raw table that the first runs haven't reached yet
                log(f"view skipped: {body.splitlines()[0][:80]} -> {str(e)[:200]}")
    log("views refreshed")


def main():
    ds = bigquery.Dataset(DS)
    ds.location = LOCATION
    client.create_dataset(ds, exists_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="bqload-"))
    summary, complete = {}, True
    try:
        load_games(tmp)
        for table, folder in SOURCES.items():
            rows, finished = load_folder(table, folder, tmp)
            summary[table] = rows
            complete &= finished
            if not finished:
                break
        make_views()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    log(f"done: {summary}; {'all caught up' if complete else 'more to load next run'}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### BigQuery load {dt.date.today()}\n\n")
            for t, n in summary.items():
                f.write(f"- {t}: {n:,} new rows\n")
            f.write(f"\n{'All caught up.' if complete else 'Time budget reached; the next run continues.'}\n")


if __name__ == "__main__":
    sys.exit(main())
