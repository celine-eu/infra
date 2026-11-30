"""A deployment whose run is due while another of its runs holds the slot cancels the new
run instead of queueing it.

The deploy Job used to write `concurrency_limit: 1` plus a sibling `collision_strategy: SKIP`.
`prefect deploy` (3.6, `cli/deploy/_core.py`) reads a strategy only from
`concurrency_limit.collision_strategy`, and Prefect knows `ENQUEUE` and `CANCEL_NEW`, not
`SKIP`: the line was ignored and every deployment ran with the default `ENQUEUE`. On
2026-11-26 the cluster was down from about 10:30 to 13:15 UTC; when it came back every
scheduled run of those hours executed one after the other (35 of rec-registry-mirror, 15 of
rec-metering, 12 of rec-it), two rec-metering runs started in the same second and their
MERGEs wrote the same rows twice.

With `CANCEL_NEW` a backlog collapses to the one run that takes the slot. A flow with a
single late run (a daily one) still runs it.

    task test:prefect-pipelines
"""

from __future__ import annotations

from test_flow_runs_read_secrets_by_reference import prefect_yaml
from test_flow_secrets_come_from_the_secret import VALUES, render


def deployment(values: dict) -> dict:
    _, docs = render(values)
    [dep] = prefect_yaml(docs)["deployments"]
    return dep


def test_the_limit_and_its_strategy_are_one_object_prefect_reads():
    assert deployment(VALUES)["concurrency_limit"] == {
        "limit": 1,
        "collision_strategy": "CANCEL_NEW",
    }


def test_no_strategy_is_written_where_prefect_ignores_it():
    assert "collision_strategy" not in deployment(VALUES)


def test_a_flow_can_still_raise_its_limit():
    flow = {**VALUES["flows"][0], "concurrencyLimit": 3}
    dep = deployment({**VALUES, "flows": [flow]})
    assert dep["concurrency_limit"]["limit"] == 3
    assert dep["concurrency_limit"]["collision_strategy"] == "CANCEL_NEW"
