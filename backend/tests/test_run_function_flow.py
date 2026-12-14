"""Coverage for the run_function flow helpers and the endpoint refresh and
Save Path routes, including the 202 polling path for slow endpoints.

submit_flow and get_flow_result are mocked: these tests cover how results,
consent requirements, failures and still-running runs are handled.
"""

import uuid

import pytest
from flask import jsonify

from diamond_backend.app import flows
from diamond_backend.app.database.db import db
from diamond_backend.app.database.models.function import Functions
from diamond_backend.app.errors import (
    FlowConsentRequired,
    FlowRunTimeout,
    InternalError,
    RequestMalformed,
)

COOKIES = {"tokens": "..."}
FUNCTION_IDS = {"get_user_slurm_info": "SLURM-INFO-FN", "setup_diamond_dir": "SETUP-FN"}


def _set_function(name, function_id=None):
    Functions.query.filter_by(name=name).delete()
    if function_id is not None:
        db.session.add(Functions(name=name, function_id=function_id))
    db.session.commit()


@pytest.fixture(autouse=True)
def _registered_functions(test_db):
    for name, function_id in FUNCTION_IDS.items():
        _set_function(name, function_id)


class FakeFlows:
    """Stands in for Globus Flows: each submitted run gets a scripted list of
    statuses, returned one per get_flow_result call (the last one repeats)."""

    def __init__(self, monkeypatch, scripts):
        self.scripts = list(scripts)
        self.runs = {}
        self.submitted = []
        self.submit_response = None
        monkeypatch.setattr(flows, "submit_flow", self.submit_flow)
        monkeypatch.setattr(flows, "get_flow_result", self.get_flow_result)
        monkeypatch.setattr(flows.time, "sleep", lambda *_: None)

    def submit_flow(self, request_json, request_cookies, function_id, fn_params, **kw):
        if self.submit_response is not None:
            return self.submit_response
        run_id = f"RUN-{len(self.submitted) + 1}"
        self.submitted.append(
            {
                "request_json": request_json,
                "function_id": function_id,
                "fn_params": fn_params,
                **kw,
            }
        )
        self.runs[run_id] = {
            "label": request_json["taskName"],
            "tags": [request_json["taskName"], request_json["endpoint"]],
            "statuses": list(self.scripts.pop(0)),
        }
        return jsonify({"flow_run_id": run_id, "flow_id": "FLOW"}), 200

    def get_flow_result(self, request_cookies, run_id):
        run = self.runs[run_id]
        status = (
            run["statuses"].pop(0) if len(run["statuses"]) > 1 else run["statuses"][0]
        )
        body = {"label": run["label"], "tags": run["tags"]}
        if isinstance(status, str):
            return {**body, "status": status}
        return {
            **body,
            "status": "SUCCEEDED",
            "details": {"output": {"run_function": {"details": {"result": [status]}}}},
        }


def test_run_function_flow_returns_result_and_drops_unset_config(monkeypatch):
    fake = FakeFlows(monkeypatch, [["ACTIVE", {"home_directory": "/u/a"}]])

    result = flows.run_function_flow(
        COOKIES,
        function_name="get_user_slurm_info",
        endpoint_id="EP",
        function_kwargs={},
        user_endpoint_config={"account": None, "partition": "cpu", "exclusive": False},
    )

    assert result == {"home_directory": "/u/a"}
    assert fake.submitted[0]["function_id"] == "SLURM-INFO-FN"
    assert fake.submitted[0]["user_endpoint_config"] == {
        "partition": "cpu",
        "exclusive": False,
    }


def test_run_function_flow_missing_scope_raises_consent_required(monkeypatch):
    fake = FakeFlows(monkeypatch, [])
    fake.submit_response = (
        jsonify({"flow_run_id": None, "required_scopes": ["scope-a"]}),
        200,
    )

    with pytest.raises(FlowConsentRequired) as exc:
        flows.run_function_flow(
            COOKIES,
            function_name="get_user_slurm_info",
            endpoint_id="EP",
            function_kwargs={},
        )
    assert exc.value.error_args == ["scope-a"]


def test_run_function_flow_failed_and_timed_out(monkeypatch):
    FakeFlows(monkeypatch, [["FAILED"], ["ACTIVE"]])

    with pytest.raises(InternalError):
        flows.run_function_flow(
            COOKIES,
            function_name="get_user_slurm_info",
            endpoint_id="EP",
            function_kwargs={},
        )
    with pytest.raises(FlowRunTimeout):
        flows.run_function_flow(
            COOKIES,
            function_name="get_user_slurm_info",
            endpoint_id="EP",
            function_kwargs={},
            poll_window=0,
        )


def test_unregistered_function_raises_internal_error(monkeypatch):
    _set_function("get_user_slurm_info")
    FakeFlows(monkeypatch, [])

    with pytest.raises(InternalError):
        flows.start_function_flow(
            COOKIES,
            function_name="get_user_slurm_info",
            endpoint_id="EP",
            function_kwargs={},
        )


def test_get_function_flow_run_rejects_run_for_other_endpoint(monkeypatch):
    FakeFlows(monkeypatch, [["ACTIVE"]])
    run_id = flows.start_function_flow(
        COOKIES,
        function_name="get_user_slurm_info",
        endpoint_id="EP",
        function_kwargs={},
    )

    with pytest.raises(RequestMalformed):
        flows.get_function_flow_run(COOKIES, run_id, endpoint_id="OTHER-EP")


@pytest.fixture
def managed_endpoint(test_db, client):
    identity = f"TEST_IDENTITY_FLOWS_{uuid.uuid4()}"
    client.set_cookie("primary_identity", identity)
    endpoint_uuid = str(uuid.uuid4())
    test_db.save_endpoint(
        identity, "EP", "unknown", endpoint_uuid, "online", is_managed=True
    )
    yield identity, endpoint_uuid
    test_db.delete_endpoints(identity)


METADATA = {"home_directory": "/u/alice", "accounts": ["acct"], "partitions": ["cpu"]}
DONE = {
    "status": "success",
    "account_list": ["acct"],
    "partition_list": ["cpu"],
    "home_directory": "/u/alice",
    "diamond_dir": "/u/alice/diamond",
}


def test_refresh_finishes_in_one_request_when_endpoint_is_fast(
    test_db, client, monkeypatch, managed_endpoint
):
    identity, endpoint_uuid = managed_endpoint
    fake = FakeFlows(
        monkeypatch,
        [[METADATA], [{"diamond_dir": "/u/alice/diamond", "error": None}]],
    )

    response = client.post(
        "/api/load_accounts_partitions", json={"endpoint_uuid": endpoint_uuid}
    )

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == DONE
    assert [s["function_id"] for s in fake.submitted] == ["SLURM-INFO-FN", "SETUP-FN"]
    assert test_db.get_diamond_dir(identity, endpoint_uuid) == "/u/alice/diamond"


def test_slow_refresh_returns_202_then_completes_when_polled(
    test_db, client, monkeypatch, managed_endpoint
):
    identity, endpoint_uuid = managed_endpoint
    monkeypatch.setattr("diamond_backend.app.endpoints.INITIAL_FLOW_WAIT_SECONDS", 0)
    FakeFlows(
        monkeypatch,
        [
            ["ACTIVE", "ACTIVE", METADATA],
            ["ACTIVE", {"diamond_dir": "/u/alice/diamond", "error": None}],
        ],
    )

    response = client.post(
        "/api/load_accounts_partitions", json={"endpoint_uuid": endpoint_uuid}
    )
    assert response.status_code == 202
    assert response.get_json() == {"status": "pending", "flow_run_id": "RUN-1"}

    poll = f"/api/load_accounts_partitions/{endpoint_uuid}"
    assert client.get(f"{poll}/RUN-1").status_code == 202

    # Metadata finishes: it is saved and the work path step starts.
    response = client.get(f"{poll}/RUN-1")
    assert response.status_code == 202
    assert response.get_json() == {"status": "pending", "flow_run_id": "RUN-2"}
    assert test_db.get_accounts(identity, endpoint_uuid) == ["acct"]

    response = client.get(f"{poll}/RUN-2")
    assert response.status_code == 200, response.get_json()
    assert response.get_json() == DONE


def test_refresh_still_succeeds_when_work_path_step_fails(
    test_db, client, monkeypatch, managed_endpoint
):
    identity, endpoint_uuid = managed_endpoint
    FakeFlows(monkeypatch, [[METADATA], ["FAILED"]])

    response = client.post(
        "/api/load_accounts_partitions", json={"endpoint_uuid": endpoint_uuid}
    )

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {**DONE, "diamond_dir": None}


def test_refresh_reports_failed_metadata_run(client, monkeypatch, managed_endpoint):
    _, endpoint_uuid = managed_endpoint
    FakeFlows(monkeypatch, [["FAILED"]])

    response = client.post(
        "/api/load_accounts_partitions", json={"endpoint_uuid": endpoint_uuid}
    )

    assert response.status_code == 500
    assert response.get_json()["code"] == "INTERNAL_ERROR"


def test_refresh_reports_missing_consent(client, monkeypatch, managed_endpoint):
    _, endpoint_uuid = managed_endpoint
    fake = FakeFlows(monkeypatch, [])
    fake.submit_response = (
        jsonify({"flow_run_id": None, "required_scopes": ["scope-a"]}),
        200,
    )

    response = client.post(
        "/api/load_accounts_partitions", json={"endpoint_uuid": endpoint_uuid}
    )

    assert response.status_code == 403, response.get_json()
    assert response.get_json()["code"] == "FLOW_CONSENT_REQUIRED"


def test_refresh_poll_rejects_run_for_other_endpoint(
    client, monkeypatch, managed_endpoint
):
    _, endpoint_uuid = managed_endpoint
    fake = FakeFlows(monkeypatch, [["ACTIVE"]])
    fake.submit_flow(
        {"endpoint": "OTHER-EP", "taskName": "get_user_slurm_info"},
        COOKIES,
        "SLURM-INFO-FN",
        {},
    )

    response = client.get(f"/api/load_accounts_partitions/{endpoint_uuid}/RUN-1")

    assert response.status_code == 400


def test_save_path_polls_until_done(test_db, client, monkeypatch, managed_endpoint):
    identity, endpoint_uuid = managed_endpoint
    monkeypatch.setattr("diamond_backend.app.endpoints.INITIAL_FLOW_WAIT_SECONDS", 0)
    FakeFlows(
        monkeypatch, [["ACTIVE", {"diamond_dir": "/scratch/diamond", "error": None}]]
    )

    response = client.post(
        "/api/set_diamond_work_path",
        json={"endpoint_uuid": endpoint_uuid, "diamond_work_path": "/scratch"},
    )
    assert response.status_code == 202

    response = client.get(f"/api/set_diamond_work_path/{endpoint_uuid}/RUN-1")
    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {
        "status": "success",
        "diamond_dir": "/scratch/diamond",
    }
    assert test_db.get_diamond_dir(identity, endpoint_uuid) == "/scratch/diamond"


def test_save_path_rejects_unwritable_path(
    test_db, client, monkeypatch, managed_endpoint
):
    identity, endpoint_uuid = managed_endpoint
    FakeFlows(monkeypatch, [[{"diamond_dir": None, "error": "not writable"}]])

    response = client.post(
        "/api/set_diamond_work_path",
        json={"endpoint_uuid": endpoint_uuid, "diamond_work_path": "/nope"},
    )

    assert response.status_code == 400
    assert test_db.get_diamond_dir(identity, endpoint_uuid) == ""
