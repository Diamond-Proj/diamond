import uuid
from unittest.mock import Mock, patch

import pytest
from globus_compute_sdk.sdk.client import Client

from diamond_backend.app.errors import EndpointNotFound, InternalError
from diamond_backend.app.utils.data_prep import refresh_endpoint_status


@pytest.fixture
def refresh_identity(test_db, client):
    """A fresh identity per test, so the shared rows seeded in conftest are never refreshed."""
    identity = f"TEST_IDENTITY_REFRESH_{uuid.uuid4()}"
    client.set_cookie("primary_identity", identity)
    yield identity
    test_db.delete_endpoints(identity)
    test_db.delete_endpoints(f"{identity}_OTHER")


def _compute_client(status="online"):
    compute_client = Mock(spec=Client)
    compute_client.get_endpoint_status.return_value = {"status": status}
    return compute_client


def _status(test_db, identity, endpoint_uuid):
    return next(
        ep.endpoint_status
        for ep in test_db.get_endpoints(identity_id=identity)
        if ep.endpoint_uuid == endpoint_uuid
    )


def test_refresh_updates_only_the_callers_managed_row(test_db, refresh_identity):
    other_identity = f"{refresh_identity}_OTHER"
    endpoint_uuid = str(uuid.uuid4())
    test_db.save_endpoint(
        refresh_identity, "EP", "host", endpoint_uuid, "offline", is_managed=True
    )
    # Same (shared MEP) uuid managed by another user must stay untouched.
    test_db.save_endpoint(
        other_identity, "EP", "host", endpoint_uuid, "offline", is_managed=True
    )
    compute_client = _compute_client("online")

    status = refresh_endpoint_status(
        compute_client, refresh_identity, endpoint_uuid, test_db
    )

    assert status == "online"
    compute_client.get_endpoint_status.assert_called_once_with(
        endpoint_uuid=endpoint_uuid
    )
    assert _status(test_db, refresh_identity, endpoint_uuid) == "online"
    assert _status(test_db, other_identity, endpoint_uuid) == "offline"


def test_refresh_unmanaged_endpoint_raises_not_found(test_db, refresh_identity):
    endpoint_uuid = str(uuid.uuid4())
    test_db.save_endpoint(refresh_identity, "EP", "host", endpoint_uuid, "offline")

    with pytest.raises(EndpointNotFound):
        refresh_endpoint_status(
            _compute_client("online"), refresh_identity, endpoint_uuid, test_db
        )

    assert _status(test_db, refresh_identity, endpoint_uuid) == "offline"


def test_refresh_globus_failure_raises_internal_error(test_db, refresh_identity):
    endpoint_uuid = str(uuid.uuid4())
    test_db.save_endpoint(
        refresh_identity, "EP", "host", endpoint_uuid, "offline", is_managed=True
    )
    compute_client = Mock(spec=Client)
    compute_client.get_endpoint_status.side_effect = Exception("Globus unavailable")

    with pytest.raises(InternalError):
        refresh_endpoint_status(
            compute_client, refresh_identity, endpoint_uuid, test_db
        )

    assert _status(test_db, refresh_identity, endpoint_uuid) == "offline"


def test_route_returns_refreshed_status(test_db, client, refresh_identity):
    endpoint_uuid = str(uuid.uuid4())
    test_db.save_endpoint(
        refresh_identity, "EP", "host", endpoint_uuid, "offline", is_managed=True
    )

    with patch(
        "diamond_backend.app.endpoints.initialize_globus_compute_client",
        return_value=_compute_client("online"),
    ):
        response = client.post(f"/api/refresh_endpoint/{endpoint_uuid}")

    assert response.status_code == 200, response.get_json()
    assert response.get_json() == {
        "endpoint_uuid": endpoint_uuid,
        "endpoint_status": "online",
    }
    assert _status(test_db, refresh_identity, endpoint_uuid) == "online"


@pytest.mark.parametrize("case", ["unmanaged", "unknown", "other_identity"])
def test_route_returns_404_for_endpoint_not_managed_by_caller(
    test_db, client, refresh_identity, case
):
    other_identity = f"{refresh_identity}_OTHER"
    endpoint_uuid = str(uuid.uuid4())
    if case == "unmanaged":
        test_db.save_endpoint(refresh_identity, "EP", "host", endpoint_uuid, "offline")
    elif case == "other_identity":
        test_db.save_endpoint(
            other_identity, "EP", "host", endpoint_uuid, "offline", is_managed=True
        )

    with patch(
        "diamond_backend.app.endpoints.initialize_globus_compute_client",
        return_value=_compute_client("online"),
    ):
        response = client.post(f"/api/refresh_endpoint/{endpoint_uuid}")

    assert response.status_code == 404, response.get_json()
    assert response.get_json()["code"] == "ENDPOINT_NOT_FOUND"
    if case == "other_identity":
        assert _status(test_db, other_identity, endpoint_uuid) == "offline"


def test_route_returns_500_when_globus_fails(test_db, client, refresh_identity):
    endpoint_uuid = str(uuid.uuid4())
    test_db.save_endpoint(
        refresh_identity, "EP", "host", endpoint_uuid, "offline", is_managed=True
    )
    compute_client = Mock(spec=Client)
    compute_client.get_endpoint_status.side_effect = Exception("Globus unavailable")

    with patch(
        "diamond_backend.app.endpoints.initialize_globus_compute_client",
        return_value=compute_client,
    ):
        response = client.post(f"/api/refresh_endpoint/{endpoint_uuid}")

    assert response.status_code == 500, response.get_json()
    assert response.get_json()["code"] == "INTERNAL_ERROR"
    assert _status(test_db, refresh_identity, endpoint_uuid) == "offline"


def test_list_endpoint_details_returns_saved_metadata(
    test_db, client, refresh_identity
):
    endpoint_uuid = str(uuid.uuid4())
    test_db.save_endpoint(
        refresh_identity, "EP", "host", endpoint_uuid, "online", is_managed=True
    )
    test_db.save_home_directory(refresh_identity, endpoint_uuid, "/u/alice")
    test_db.save_accounts(refresh_identity, endpoint_uuid, ["acct"])
    test_db.save_partition(refresh_identity, endpoint_uuid, ["cpu"])

    response = client.get("/api/list_endpoint_details")

    assert response.status_code == 200, response.get_json()
    endpoint = next(
        ep for ep in response.get_json() if ep["endpoint_uuid"] == endpoint_uuid
    )
    assert endpoint["home_directory"] == "/u/alice"
    assert endpoint["diamond_dir"] == ""
    assert endpoint["accounts"] == ["acct"]
    assert endpoint["partitions"] == ["cpu"]
