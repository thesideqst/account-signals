"""Lakebase recovery and publishing: the two ways a run failed unseen."""
import importlib.util
import pathlib
from types import SimpleNamespace as NS

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / "src"


def _module(rel):
    # Safe to import whole: both files keep Databricks imports inside functions.
    spec = importlib.util.spec_from_file_location(pathlib.Path(rel).stem, SRC / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lakebase = _module("sync/ensure_lakebase.py")
publish = _module("briefing/publish.py")


def no_sleep(_):
    pass


@pytest.mark.parametrize("disabled", [True, False])
def test_enables_only_a_disabled_endpoint(disabled):
    calls = []

    def api(method, path, query=None, body=None):
        calls.append((method, query, body))
        return {"status": {"disabled": disabled}}

    assert lakebase.ensure_enabled(api, "projects/p") is disabled
    patched = ("PATCH", {"update_mask": "spec.disabled"}, {"spec": {"disabled": False}})
    assert (patched in calls) is disabled


def test_missing_disabled_field_means_enabled():
    assert lakebase.ensure_enabled(lambda *a, **k: {"status": {}}, "p") is False


def test_waits_out_a_slow_wake():
    results = iter([RuntimeError("JDBC"), RuntimeError("JDBC"), None])

    def check():
        r = next(results)
        if r:
            raise r

    lakebase.wait_until(check, sleep=no_sleep)


def test_lakebase_that_never_wakes_fails_the_task():
    def check():
        raise RuntimeError("JDBC")

    with pytest.raises(RuntimeError, match="JDBC"):
        lakebase.wait_until(check, tries=3, sleep=no_sleep)


def pipelines(states, idle=("IDLE",)):
    states, idle = iter(states), iter(idle)
    return NS(
        get=lambda pid: NS(state=NS(value=next(idle))),
        start_update=lambda pipeline_id: NS(update_id="u1"),
        get_update=lambda pid, uid: NS(update=NS(state=NS(value=next(states)))))


def test_completed_sync_passes_after_waiting_for_an_earlier_one():
    publish.sync(pipelines(["RUNNING", "COMPLETED"], ["RUNNING", "IDLE"]), "p", sleep=no_sleep)


@pytest.mark.parametrize("end", ["FAILED", "CANCELED"])
def test_failed_sync_fails_the_run(end):
    """Every sync for five weeks failed behind a green job."""
    with pytest.raises(RuntimeError, match=end):
        publish.sync(pipelines(["RUNNING", end]), "p", sleep=no_sleep)


def test_stuck_sync_times_out():
    with pytest.raises(TimeoutError):
        publish.wait_for(lambda: "RUNNING", {"IDLE"}, tries=2, sleep=no_sleep)
