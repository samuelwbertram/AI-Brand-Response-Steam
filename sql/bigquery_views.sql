-- AI Brand Response – Steam data: BigQuery views (the loader recreates these every run).
-- Same views as setup.sql (DuckDB), reading the raw_* tables the loader fills.
-- {ds} becomes the dataset, e.g. ai-brand-response.steam. Don't use semicolons inside a view.

-- games: every screened game. in_panel = TRUE for the games the collector follows.
CREATE OR REPLACE VIEW `{ds}.games` AS
SELECT appid, name AS game, developers, publishers, genres, release_date, is_free,
       price_final_aud, ai_disclosed, in_panel, stratum,
       screen_reply_rate, total_reviews AS reviews_on_steam, screened_date
FROM `{ds}.raw_games`;

-- review_versions: every stored version of every review
CREATE OR REPLACE VIEW `{ds}.review_versions` AS
SELECT * EXCEPT (_file),
       TIMESTAMP_SECONDS(CAST(timestamp_created AS INT64))       AS created_at,
       TIMESTAMP_SECONDS(CAST(timestamp_dev_responded AS INT64)) AS dev_replied_at
FROM `{ds}.raw_review_versions`;

-- reviews: the latest version of each review (use this one most of the time)
CREATE OR REPLACE VIEW `{ds}.reviews` AS
SELECT *, developer_response IS NOT NULL AS has_dev_reply
FROM `{ds}.review_versions`
WHERE TRUE
QUALIFY ROW_NUMBER() OVER (PARTITION BY recommendationid
                           ORDER BY snapshot_date DESC, timestamp_updated DESC) = 1;

-- comments: comments under reviews, with the call-out flags (cand_*, any_candidate, callout_target)
CREATE OR REPLACE VIEW `{ds}.comments` AS
SELECT * EXCEPT (_file),
       TIMESTAMP_SECONDS(CAST(`timestamp` AS INT64)) AS commented_at
FROM `{ds}.raw_comments`;

-- daily_votes: one row per review per day, for reviews with comments or a developer reply
CREATE OR REPLACE VIEW `{ds}.daily_votes` AS
SELECT * EXCEPT (_file)
FROM `{ds}.raw_daily_votes`;

-- ---------------------------------------------------------------------------------------
-- Dashboard summary views (one per approved page that has Steam data).
-- p3 (after a call-out, like/reply growth) is YouTube only.
-- p5 (detection accuracy) needs the hand-checked call-out sheets, which aren't loaded yet.
-- Call-out counts are keyword-net candidates until the hand checks and LLM coding are done.
-- ---------------------------------------------------------------------------------------

-- p1: call-outs over time (by week the comment was written)
CREATE OR REPLACE VIEW `{ds}.p1_callouts_over_time` AS
SELECT DATE_TRUNC(DATE(commented_at), WEEK(MONDAY)) AS week,
       COUNT(*)                                    AS comments,
       COUNTIF(any_candidate)                      AS candidate_callouts,
       SAFE_DIVIDE(COUNTIF(any_candidate), COUNT(*)) AS candidate_share
FROM `{ds}.comments`
WHERE commented_at IS NOT NULL
GROUP BY week;

-- p2: who gets called out, what kind of call-out, under praise or criticism
CREATE OR REPLACE VIEW `{ds}.p2_callout_targets` AS
SELECT COALESCE(c.callout_target, 'unclear')                     AS target,
       CASE WHEN c.cand_ai_written THEN 'ai_written'
            WHEN c.cand_bot THEN 'bot'
            WHEN c.cand_paid_shill THEN 'paid_shill'
            WHEN c.cand_fake THEN 'fake'
            WHEN c.cand_no_experience THEN 'no_experience' END    AS callout_type,
       CASE WHEN r.voted_up THEN 'praise (positive review)'
            WHEN r.voted_up = FALSE THEN 'criticism (negative review)'
            ELSE 'unknown' END                                    AS review_valence,
       COALESCE(r.has_dev_reply, FALSE)                           AS review_has_dev_reply,
       COUNT(*)                                                   AS candidate_callouts
FROM `{ds}.comments` c
LEFT JOIN `{ds}.reviews` r USING (appid, recommendationid)
WHERE c.any_candidate
GROUP BY target, callout_type, review_valence, review_has_dev_reply;

-- p4: brand (developer) responses per game
CREATE OR REPLACE VIEW `{ds}.p4_brand_responses` AS
SELECT g.appid, g.game, g.stratum, g.ai_disclosed,
       COUNT(*)                                          AS reviews,
       COUNTIF(r.has_dev_reply)                          AS reviews_with_dev_reply,
       SAFE_DIVIDE(COUNTIF(r.has_dev_reply), COUNT(*))   AS dev_reply_rate,
       SAFE_DIVIDE(COUNTIF(r.has_dev_reply AND NOT r.voted_up), COUNTIF(NOT r.voted_up))
                                                         AS dev_reply_rate_negative,
       SAFE_DIVIDE(COUNTIF(r.has_dev_reply AND r.voted_up), COUNTIF(r.voted_up))
                                                         AS dev_reply_rate_positive,
       APPROX_QUANTILES(TIMESTAMP_DIFF(r.dev_replied_at, r.created_at, HOUR), 2)[OFFSET(1)]
                                                         AS median_hours_to_reply
FROM `{ds}.reviews` r
JOIN `{ds}.games` g USING (appid)
GROUP BY g.appid, g.game, g.stratum, g.ai_disclosed;

-- p6: collector health (rows and files that reached BigQuery per collection day)
CREATE OR REPLACE VIEW `{ds}.p6_collector_health` AS
SELECT `date`, 'review_versions' AS stream, COUNT(*) AS rows_loaded, COUNT(DISTINCT _file) AS files
FROM `{ds}.raw_review_versions` GROUP BY `date`
UNION ALL
SELECT `date`, 'comments', COUNT(*), COUNT(DISTINCT _file) FROM `{ds}.raw_comments` GROUP BY `date`
UNION ALL
SELECT `date`, 'daily_votes', COUNT(*), COUNT(DISTINCT _file) FROM `{ds}.raw_daily_votes` GROUP BY `date`;

-- p4b: brand responses to AI call-outs (one row per review thread with comments)
--   reply_timing: did the developer's official reply come before or after the first flagged call-out?
--   reply_changed_after_callout: the reply text changed or was removed after the call-out
--     (only changes the collector saw, re-sweeps cover the last 90 days weekly)
--   Limits: candidates are the keyword net, unchecked, a later reply need not answer the call-out,
--   Steam stores the latest reply time, so an edit can look like a late reply,
--   developer comments inside threads are not identified yet.
CREATE OR REPLACE VIEW `{ds}.p4b_callout_threads` AS
WITH c AS (
  SELECT appid, recommendationid,
         COUNT(*)                                                        AS comments,
         COUNTIF(any_candidate)                                          AS callouts,
         COUNTIF(any_candidate AND callout_target = 'developer_reply')   AS callouts_at_dev_reply,
         COUNTIF(any_candidate AND callout_target = 'review_or_comment') AS callouts_at_review_or_comment,
         MIN(IF(any_candidate, commented_at, NULL))                      AS first_callout_at,
         MIN(commented_at)                                               AS first_comment_at
  FROM `{ds}.comments`
  GROUP BY appid, recommendationid
),
v AS (
  SELECT recommendationid, developer_response, SAFE_CAST(snapshot_date AS DATE) AS seen_on,
         LAG(developer_response) OVER (PARTITION BY recommendationid
                                       ORDER BY snapshot_date, timestamp_updated) AS prev_response,
         ROW_NUMBER() OVER (PARTITION BY recommendationid
                            ORDER BY snapshot_date, timestamp_updated) AS version_no
  FROM `{ds}.review_versions`
),
e AS (
  SELECT recommendationid, MAX(seen_on) AS last_reply_change
  FROM v
  WHERE version_no > 1 AND prev_response IS NOT NULL
    AND developer_response IS DISTINCT FROM prev_response
  GROUP BY recommendationid
)
SELECT c.*, g.game, g.stratum, g.ai_disclosed,
       r.voted_up, r.has_dev_reply, r.created_at AS review_created_at, r.dev_replied_at,
       c.callouts > 0 AS has_callout,
       CASE WHEN c.callouts = 0 THEN 'no call-out in thread'
            WHEN r.dev_replied_at IS NULL THEN 'call-out, no developer reply'
            WHEN r.dev_replied_at < c.first_callout_at THEN 'reply before call-out'
            ELSE 'reply after call-out' END AS reply_timing,
       IF(r.dev_replied_at >= c.first_callout_at,
          TIMESTAMP_DIFF(r.dev_replied_at, c.first_callout_at, HOUR), NULL) AS hours_callout_to_reply,
       IF(r.dev_replied_at >= c.first_comment_at,
          TIMESTAMP_DIFF(r.dev_replied_at, c.first_comment_at, HOUR), NULL) AS hours_first_comment_to_reply,
       COALESCE(e.last_reply_change >= DATE(c.first_callout_at), FALSE) AS reply_changed_after_callout
FROM c
JOIN `{ds}.reviews` r USING (appid, recommendationid)
LEFT JOIN `{ds}.games` g USING (appid)
LEFT JOIN e USING (recommendationid);

-- p4b examples: each flagged call-out next to the review and the developer's reply
CREATE OR REPLACE VIEW `{ds}.p4b_examples` AS
SELECT t.game, t.reply_timing, t.reply_changed_after_callout,
       c.commented_at, c.callout_target, c.comment_text AS callout_comment,
       r.voted_up, r.review, r.developer_response, r.dev_replied_at
FROM `{ds}.comments` c
JOIN `{ds}.reviews` r USING (appid, recommendationid)
JOIN `{ds}.p4b_callout_threads` t USING (appid, recommendationid)
WHERE c.any_candidate;
