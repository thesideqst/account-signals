"""Publish the finished episode: rebuild the table the app reads, sync it to Lakebase.

Separate from narration so a database failure retries only this. While the two
shared a task, every Lakebase outage re-recorded, and re-billed, the audio.

The sync is waited on, and a failed sync fails the run. It used to be started
and forgotten, so from 2026-10-21 to 2026-11-27 every sync failed while the job
stayed green.

On success this pings an optional heartbeat URL (secret
account_signals/heartbeat_url). A monitor outside Databricks alerts when the
ping does not come, which is the only way to hear about a day the workspace
slept through: no run exists to fail.
"""
import sys
import time
import urllib.request

SYNC_DONE = {"COMPLETED", "FAILED", "CANCELED"}


def wait_for(read, done, tries: int = 80, delay: float = 15, sleep=time.sleep):
    """Poll `read` until its value is in `done`, and return that value."""
    value = None
    for _ in range(tries):
        value = read()
        if value in done:
            return value
        sleep(delay)
    raise TimeoutError(f"still {value} after {tries * delay / 60:.0f} minutes")


def sync(pipelines, pipeline_id: str, sleep=time.sleep) -> None:
    """Run the Lakebase sync to completion. Raises unless it completed."""
    # An update already in flight may have read the table before it was rebuilt,
    # so let it finish and then start our own.
    wait_for(lambda: pipelines.get(pipeline_id).state.value,
             {"IDLE", "FAILED"}, sleep=sleep)
    update_id = pipelines.start_update(pipeline_id=pipeline_id).update_id
    print(f"started Lakebase sync {update_id}")
    state = wait_for(
        lambda: pipelines.get_update(pipeline_id, update_id).update.state.value,
        SYNC_DONE, sleep=sleep)
    if state != "COMPLETED":
        raise RuntimeError(
            f"Lakebase sync {update_id} ended {state}; the app is still showing "
            f"the previous episodes. See the events on pipeline {pipeline_id}.")
    print("Lakebase sync completed")


def heartbeat() -> None:
    """Tell the outside monitor an episode published. Never fails the run."""
    from databricks.sdk.runtime import dbutils

    try:
        url = dbutils.secrets.get(scope="account_signals", key="heartbeat_url")
    except Exception:
        print("no heartbeat_url secret; nothing outside Databricks is watching")
        return
    try:
        urllib.request.urlopen(url, timeout=10).close()
        print("heartbeat sent")
    except Exception as e:
        # The type only: the message can carry the URL, which is a credential.
        print(f"WARNING heartbeat failed: {type(e).__name__}")


def main() -> None:
    from databricks.sdk import WorkspaceClient
    from pyspark.sql import SparkSession

    catalog, schema = sys.argv[1], sys.argv[2]
    sync_pipeline_id = sys.argv[3] if len(sys.argv) > 3 else ""
    spark = SparkSession.builder.getOrCreate()

    spark.sql(f"""
        CREATE OR REPLACE TABLE {catalog}.{schema}.gold_briefing_serving AS
        SELECT b.briefing_id, b.account_id, b.period_end, b.generated_at,
               b.mode, b.mode_reason, b.episode_title, b.mode_label, b.takeaways, b.questions, b.lineage,
               b.script_text, b.word_count,
               a.audio_path, a.audio_bytes, a.voice
        -- Every episode, not just the newest. Built from gold_briefing_current
        -- this table held exactly one row by definition, so "past episodes"
        -- could never show anything but today's.
        FROM {catalog}.{schema}.gold_briefing b
        -- Newest audio row per episode only. narrate appends and is
        -- retried, so the same briefing_id can be in gold_briefing_audio more
        -- than once. Joined as-is that duplicates the
        -- episode here, and the Lakebase sync, keyed on briefing_id, then
        -- rejects the whole table. Retries overwrite the same MP3 path, so the
        -- newest row is the one that describes the file.
        LEFT JOIN (
            SELECT * FROM {catalog}.{schema}.gold_briefing_audio
            QUALIFY row_number() OVER (
                PARTITION BY briefing_id ORDER BY generated_at DESC) = 1
        ) a
          ON a.briefing_id = b.briefing_id
        -- Episodes hidden from the app stay hidden. The Unity Catalog record
        -- survives; only the served copy drops them.
        WHERE b.briefing_id NOT IN (
            SELECT briefing_id FROM account_signals_pg.app.hidden_episodes
        )
    """)
    print(f"refreshed {catalog}.{schema}.gold_briefing_serving")

    # The Lakebase copy uses SNAPSHOT scheduling, which does not refresh on its
    # own. The pipeline id differs per workspace; blank means no Lakebase copy.
    # A sync that rebuilds the Postgres table also drops the app's read grant,
    # which still has to be reapplied by hand (ARCHITECTURE.md, Known risks).
    if sync_pipeline_id:
        sync(WorkspaceClient().pipelines, sync_pipeline_id)
    else:
        print("WARNING no sync_pipeline_id; the app will not see this episode")
    heartbeat()


if __name__ == "__main__":
    main()
