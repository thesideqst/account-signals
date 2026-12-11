"""Make sure Lakebase is reachable before a job depends on it.

The endpoint has been found disabled four times with no known cause, and it
does not come back by itself. Federated queries report that only as
FAILED_JDBC.CONNECTION. So the briefing and grading jobs run this first: it
re-enables the endpoint if it is off, then waits for a federated query to
answer, which is the path those jobs actually use.

This cannot help on a day the workspace itself is dormant: no job runs at all.

A DELIBERATE disable is undone too. To keep Lakebase off, pause the jobs.

Plain REST rather than `w.postgres`, so it does not depend on which SDK
version serverless happens to ship.
"""
import sys
import time

PROBE = "SELECT briefing_id FROM account_signals_pg.app.hidden_episodes LIMIT 1"


def ensure_enabled(api, endpoint: str) -> bool:
    """Re-enable `endpoint` if it is disabled. True if it had to be."""
    path = f"/api/2.0/postgres/{endpoint}"
    if not api("GET", path).get("status", {}).get("disabled"):
        return False
    api("PATCH", path, query={"update_mask": "spec.disabled"},
        body={"spec": {"disabled": False}})
    return True


def wait_until(check, tries: int = 20, delay: float = 15, sleep=time.sleep) -> None:
    """Call `check` until it stops raising; re-raise the last error if it never does."""
    for attempt in range(1, tries + 1):
        try:
            check()
            return
        except Exception as e:
            print(f"  not reachable yet ({attempt}/{tries}): {str(e)[:120]}")
            if attempt == tries:
                raise
            sleep(delay)


def main() -> None:
    from databricks.sdk import WorkspaceClient
    from pyspark.sql import SparkSession

    endpoint = sys.argv[1]
    spark = SparkSession.builder.getOrCreate()
    if ensure_enabled(WorkspaceClient().api_client.do, endpoint):
        print(f"WARNING {endpoint} was disabled; re-enabled it")
    wait_until(lambda: spark.sql(PROBE).collect())
    print("Lakebase is reachable")


if __name__ == "__main__":
    main()
