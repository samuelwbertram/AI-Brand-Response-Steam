"""Print dashboard summaries from the BigQuery views as one JSON line (for the demo dashboard).

Run: python -m loader.export_summary   (needs Google credentials)
Aggregates only, plus a small set of short example call-outs (public Steam text, no author ids).
"""
import json
import os

from google.cloud import bigquery

PROJECT = os.environ.get("GCP_PROJECT", "ai-brand-response")
DS = f"{PROJECT}.{os.environ.get('BQ_DATASET', 'steam')}"
client = bigquery.Client(project=PROJECT, location=os.environ.get("BQ_LOCATION", "australia-southeast1"))

Q = {
    "headline": f"""
      SELECT (SELECT COUNT(*) FROM `{DS}.games` WHERE in_panel) AS panel_games,
             (SELECT COUNTIF(ai_disclosed) FROM `{DS}.games` WHERE in_panel) AS panel_ai_disclosed,
             (SELECT COUNT(*) FROM `{DS}.raw_review_versions`) AS review_versions,
             (SELECT COUNT(*) FROM `{DS}.reviews`) AS reviews,
             (SELECT COUNTIF(has_dev_reply) FROM `{DS}.reviews`) AS reviews_with_dev_reply,
             (SELECT COUNT(*) FROM `{DS}.comments`) AS comments,
             (SELECT COUNTIF(any_candidate) FROM `{DS}.comments`) AS flagged_callouts,
             (SELECT COUNT(*) FROM `{DS}.p4b_callout_threads`) AS threads,
             (SELECT COUNTIF(has_callout) FROM `{DS}.p4b_callout_threads`) AS threads_with_callout,
             (SELECT MIN(DATE(created_at)) FROM `{DS}.reviews`) AS first_review,
             (SELECT MAX(DATE(created_at)) FROM `{DS}.reviews`) AS last_review""",
    "p1_weekly": f"""
      SELECT FORMAT_DATE('%Y-%m-%d', week) AS week, comments, candidate_callouts
      FROM `{DS}.p1_callouts_over_time` WHERE week >= '2024-01-01' ORDER BY week""",
    "p2_targets": f"""
      SELECT target, callout_type, review_valence, review_has_dev_reply, candidate_callouts
      FROM `{DS}.p2_callout_targets`""",
    "p4_groups": f"""
      SELECT stratum, ai_disclosed, COUNT(*) AS games, SUM(reviews) AS reviews,
             SUM(reviews_with_dev_reply) AS reviews_with_dev_reply,
             APPROX_QUANTILES(median_hours_to_reply, 2 IGNORE NULLS)[OFFSET(1)] AS median_of_game_median_hours
      FROM `{DS}.p4_brand_responses` GROUP BY stratum, ai_disclosed""",
    "p4_valence": f"""
      SELECT voted_up, COUNT(*) AS reviews, COUNTIF(has_dev_reply) AS with_reply,
             APPROX_QUANTILES(TIMESTAMP_DIFF(dev_replied_at, created_at, HOUR), 2 IGNORE NULLS)[OFFSET(1)] AS median_hours
      FROM `{DS}.reviews` GROUP BY voted_up""",
    "p4_top_games": f"""
      SELECT game, stratum, ai_disclosed, reviews, reviews_with_dev_reply, ROUND(dev_reply_rate, 4) AS dev_reply_rate,
             median_hours_to_reply
      FROM `{DS}.p4_brand_responses` WHERE reviews >= 1000 ORDER BY reviews_with_dev_reply DESC LIMIT 15""",
    "p4b_timing": f"""
      SELECT reply_timing, COUNT(*) AS threads, COUNTIF(reply_changed_after_callout) AS reply_changed_after_callout,
             APPROX_QUANTILES(hours_callout_to_reply, 2 IGNORE NULLS)[OFFSET(1)] AS median_hours_callout_to_reply,
             APPROX_QUANTILES(hours_first_comment_to_reply, 2 IGNORE NULLS)[OFFSET(1)] AS median_hours_first_comment_to_reply
      FROM `{DS}.p4b_callout_threads` GROUP BY reply_timing""",
    "p4b_compare": f"""
      SELECT has_callout, stratum, COUNT(*) AS threads, COUNTIF(has_dev_reply) AS with_reply,
             COUNTIF(dev_replied_at >= first_comment_at) AS replied_after_first_comment,
             APPROX_QUANTILES(hours_first_comment_to_reply, 2 IGNORE NULLS)[OFFSET(1)] AS median_hours_first_comment_to_reply
      FROM `{DS}.p4b_callout_threads` GROUP BY has_callout, stratum""",
    "p4b_dev_reply_callouts": f"""
      SELECT COUNTIF(callouts_at_dev_reply > 0) AS threads_calling_out_dev_reply,
             COUNTIF(callouts_at_dev_reply > 0 AND reply_changed_after_callout) AS of_which_reply_changed,
             SUM(callouts_at_dev_reply) AS callouts_at_dev_reply
      FROM `{DS}.p4b_callout_threads`""",
    "p4b_top_games": f"""
      SELECT game, COUNTIF(has_callout) AS threads_with_callout,
             COUNTIF(reply_timing = 'reply after call-out') AS reply_after,
             COUNTIF(reply_timing = 'reply before call-out') AS reply_before,
             COUNTIF(reply_timing = 'call-out, no developer reply') AS no_reply
      FROM `{DS}.p4b_callout_threads` GROUP BY game HAVING threads_with_callout >= 5
      ORDER BY threads_with_callout DESC LIMIT 15""",
    "p4b_examples": f"""
      SELECT game, reply_timing, reply_changed_after_callout, callout_target, voted_up,
             FORMAT_TIMESTAMP('%Y-%m-%d', commented_at) AS callout_date,
             FORMAT_TIMESTAMP('%Y-%m-%d', dev_replied_at) AS reply_date,
             SUBSTR(callout_comment, 1, 220) AS callout_comment,
             SUBSTR(review, 1, 220) AS review, SUBSTR(developer_response, 1, 260) AS developer_response
      FROM `{DS}.p4b_examples`
      WHERE developer_response IS NOT NULL AND callout_target IN ('developer_reply', 'review_or_comment')
      ORDER BY reply_timing, FARM_FINGERPRINT(callout_comment) LIMIT 24""",
    "p4c_by_target": f"""
      SELECT level, target, stratum, ai_disclosed, items, with_reply, reply_before, reply_after, median_hours_to_reply
      FROM `{DS}.p4c_responses_by_target`""",
    "product_weekly": f"""
      SELECT FORMAT_DATE('%Y-%m-%d', DATE_TRUNC(DATE(created_at), WEEK(MONDAY))) AS week,
             COUNT(*) AS reviews, COUNTIF(product_callout) AS product_callouts
      FROM `{DS}.review_product_callouts` WHERE created_at >= '2024-01-01' GROUP BY week ORDER BY week""",
    "product_by_game": f"""
      SELECT game, ai_disclosed, stratum, COUNT(*) AS reviews, COUNTIF(product_callout) AS product_callouts,
             COUNTIF(product_callout AND has_dev_reply) AS product_callouts_with_reply
      FROM `{DS}.review_product_callouts` GROUP BY game, ai_disclosed, stratum
      HAVING product_callouts >= 5 ORDER BY product_callouts DESC LIMIT 20""",
    "product_examples": f"""
      SELECT game, ai_disclosed, voted_up, FORMAT_TIMESTAMP('%Y-%m-%d', created_at) AS review_date,
             FORMAT_TIMESTAMP('%Y-%m-%d', dev_replied_at) AS reply_date,
             SUBSTR(review, 1, 260) AS review, SUBSTR(developer_response, 1, 260) AS developer_response
      FROM `{DS}.review_product_callouts` WHERE product_callout
      ORDER BY developer_response IS NULL, FARM_FINGERPRINT(CONCAT(game, SUBSTR(review, 1, 40))) LIMIT 16""",
    "comment_examples_by_target": f"""
      SELECT callout_target, game, FORMAT_TIMESTAMP('%Y-%m-%d', commented_at) AS callout_date,
             FORMAT_TIMESTAMP('%Y-%m-%d', dev_replied_at) AS reply_date,
             SUBSTR(callout_comment, 1, 220) AS callout_comment, SUBSTR(review, 1, 200) AS review,
             SUBSTR(developer_response, 1, 220) AS developer_response
      FROM `{DS}.p4b_examples`
      WHERE callout_target IN ('review_or_comment', 'developer_reply', 'game')
      QUALIFY ROW_NUMBER() OVER (PARTITION BY callout_target
                                 ORDER BY developer_response IS NULL, FARM_FINGERPRINT(callout_comment)) <= 5""",
    "p6_health": f"""
      SELECT FORMAT_DATE('%Y-%m-%d', `date`) AS day, stream, rows_loaded
      FROM `{DS}.p6_collector_health` WHERE `date` >= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY) ORDER BY day""",
}


def main():
    out = {}
    for name, sql in Q.items():
        try:
            rows = [dict(r) for r in client.query(sql).result()]
            out[name] = json.loads(json.dumps(rows, default=str))
        except Exception as e:
            out[name] = {"error": str(e)[:300]}
    print("DASHBOARD_JSON " + json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
