import logging

from flask import jsonify, request

from diamond_backend.app import app, g_database
from diamond_backend.app.errors import RequestMalformed
from diamond_backend.app.flows import get_function_flow_run
from diamond_backend.app.utils.config_loader import load_partitions
from diamond_backend.app.utils.data_prep import (
    INITIAL_FLOW_WAIT_SECONDS,
    advance_endpoint_metadata,
    diamond_work_path_response,
    endpoint_initialization_status,
    refresh_endpoint_status,
    register_endpoint,
    start_diamond_work_path,
    start_endpoint_metadata,
)
from diamond_backend.app.utils.decorators import authenticated
from diamond_backend.app.utils.login_flow import initialize_globus_compute_client

logger = logging.getLogger(__name__)


@app.route("/api/refresh_endpoint/<endpoint_uuid>", methods=["POST"])
@authenticated
def diamond_refresh_endpoint(endpoint_uuid: str):
    """Refresh the status of one of the user's managed endpoints"""
    identity_id = request.cookies.get("primary_identity")
    globus_compute_client = initialize_globus_compute_client()
    endpoint_status = refresh_endpoint_status(
        globus_compute_client,
        identity_id,
        endpoint_uuid,
        g_database,
    )
    return jsonify(
        {"endpoint_uuid": endpoint_uuid, "endpoint_status": endpoint_status}
    ), 200


@app.route("/api/load_accounts_partitions", methods=["POST"])
@authenticated
def diamond_load_accounts_partitions():
    """Refresh accounts, partitions and the home directory for an endpoint.

    Returns 200 with the metadata if the endpoint answers quickly, otherwise
    202 with a flow_run_id to poll at the GET route below.
    """
    identity_id = request.cookies.get("primary_identity")
    endpoint_uuid = request.json.get("endpoint_uuid")
    flow_run_id = start_endpoint_metadata(
        request.cookies, identity_id, endpoint_uuid, g_database
    )
    body, status_code = advance_endpoint_metadata(
        request.cookies,
        identity_id,
        endpoint_uuid,
        flow_run_id,
        g_database,
        logger,
        wait_seconds=INITIAL_FLOW_WAIT_SECONDS,
    )
    return jsonify(body), status_code


@app.route(
    "/api/load_accounts_partitions/<endpoint_uuid>/<flow_run_id>", methods=["GET"]
)
@authenticated
def diamond_poll_load_accounts_partitions(endpoint_uuid: str, flow_run_id: str):
    """Check on an endpoint refresh that returned 202."""
    identity_id = request.cookies.get("primary_identity")
    body, status_code = advance_endpoint_metadata(
        request.cookies, identity_id, endpoint_uuid, flow_run_id, g_database, logger
    )
    return jsonify(body), status_code


@app.route("/api/set_diamond_work_path", methods=["POST"])
@authenticated
def diamond_set_diamond_work_path():
    """Create the diamond dirs under a work path and save it.

    Returns 200 when done, 400 if the path is not usable, or 202 with a
    flow_run_id to poll at the GET route below.
    """
    identity_id = request.cookies.get("primary_identity")
    endpoint_uuid = request.json.get("endpoint_uuid")
    diamond_work_path = request.json.get("diamond_work_path")

    flow_run_id = start_diamond_work_path(
        request.cookies, identity_id, endpoint_uuid, diamond_work_path, g_database
    )
    run = get_function_flow_run(
        request.cookies,
        flow_run_id,
        endpoint_id=endpoint_uuid,
        wait_seconds=INITIAL_FLOW_WAIT_SECONDS,
    )
    body, status_code = diamond_work_path_response(
        run, identity_id, endpoint_uuid, g_database
    )
    return jsonify(body), status_code


@app.route("/api/set_diamond_work_path/<endpoint_uuid>/<flow_run_id>", methods=["GET"])
@authenticated
def diamond_poll_set_diamond_work_path(endpoint_uuid: str, flow_run_id: str):
    """Check on a Save Path request that returned 202."""
    identity_id = request.cookies.get("primary_identity")
    run = get_function_flow_run(request.cookies, flow_run_id, endpoint_id=endpoint_uuid)
    body, status_code = diamond_work_path_response(
        run, identity_id, endpoint_uuid, g_database
    )
    return jsonify(body), status_code


@app.route("/api/endpoint_overview", methods=["GET"])
@authenticated
def get_endpoint_management_overview():
    """Returns a dict of all endpoints from Globus Compute API and internal DB
    Returns:
        Dict: {<endpoint_uuid>: {name: <ep_name>, is_managed: <bool>}, ...}
    """

    identity_id = request.cookies.get("primary_identity")
    globus_compute_client = initialize_globus_compute_client()
    logger.info(f"Endpoint management overview for {identity_id} requested")
    return endpoint_initialization_status(
        globus_compute_client, identity_id, g_database
    )


@app.route("/api/list_endpoint_details", methods=["GET"])
@authenticated
def diamond_list_endpoint_details():
    identity_id = request.cookies.get("primary_identity")
    all_endpoints = []
    for endpoint in g_database.get_endpoints(identity_id=identity_id):
        all_endpoints.append(
            {
                "endpoint_name": endpoint.endpoint_name,
                "endpoint_uuid": endpoint.endpoint_uuid,
                "endpoint_host": endpoint.endpoint_host,
                "endpoint_status": endpoint.endpoint_status,
                "diamond_dir": endpoint.diamond_dir,
                "home_directory": endpoint.home_directory,
                "accounts": endpoint.accounts or [],
                "partitions": endpoint.partitions or [],
                "is_managed": endpoint.is_managed,
            }
        )

    sorted_endpoints = sorted(all_endpoints, key=lambda x: x["endpoint_name"])
    sorted_active_first_endpoints = sorted(
        sorted_endpoints, key=lambda x: x["endpoint_status"], reverse=True
    )
    return sorted_active_first_endpoints


@app.route("/api/list_active_managed_endpoints", methods=["GET"])
@authenticated
def diamond_list_active_managed_endpoints():
    identity_id = request.cookies.get("primary_identity")
    active_managed_endpoints = []
    for endpoint in g_database.get_managed_endpoints(identity_id=identity_id):
        if endpoint.endpoint_status == "online":
            active_managed_endpoints.append(
                {
                    "endpoint_name": endpoint.endpoint_name,
                    "endpoint_uuid": endpoint.endpoint_uuid,
                    "endpoint_host": endpoint.endpoint_host,
                    "endpoint_status": endpoint.endpoint_status,
                    "diamond_dir": endpoint.diamond_dir,
                    "home_directory": endpoint.home_directory,
                    "is_managed": endpoint.is_managed,
                }
            )
        else:
            continue
    return active_managed_endpoints


@app.route("/api/get_diamond_dir", methods=["GET"])
@authenticated
def diamond_get_diamond_dir():
    identity_id = request.cookies.get("primary_identity")
    endpoint_uuid = request.args.get("endpoint_uuid")
    diamond_dir = g_database.get_diamond_dir(
        identity_id=identity_id, endpoint_uuid=endpoint_uuid
    )
    return jsonify({"diamond_dir": diamond_dir})


# TODO: task submission and the image builder should read partitions from
# /api/list_endpoint_details (which includes them) instead of this per-endpoint
# route; remove it once they migrate.
@app.route("/api/list_partitions", methods=["POST"])
@authenticated
def diamond_get_partitions():
    # try to get the partitions from the config file, if not found, get from the database
    endpoint_host = g_database.get_endpoint_host(
        endpoint_uuid=request.json.get("endpoint")
    )
    partition_list = load_partitions(endpoint_host)
    if not partition_list:
        partition_list = g_database.get_partitions(
            identity_id=request.cookies.get("primary_identity"),
            endpoint_uuid=request.json.get("endpoint"),
        )
    return jsonify(partition_list)


@app.route("/api/manage_endpoint/<endpoint_uuid>", methods=["PUT"])
@authenticated
def update_endpoint_managed_status(endpoint_uuid: str):
    """Allows updating the is_managed status of specific endpoints

    Returns:
        {"message": <user_string>, "new_status": <bool>}
    """
    identity_id = request.cookies["primary_identity"]

    try:
        is_managed: bool = request.json["is_managed"]  # type: ignore[index]
        assert isinstance(is_managed, bool)
    except KeyError:
        raise RequestMalformed("Missing JSON field 'is_managed'")

    logger.info(f"Endpoint management update for {endpoint_uuid} requested")

    # The Available tab is built from the Globus Compute API, so a user who has
    # never clicked "Refresh Endpoints" has no rows in the DB yet.
    if not g_database.exists_endpoint(
        identity_id=identity_id, endpoint_uuid=endpoint_uuid
    ):
        register_endpoint(
            initialize_globus_compute_client(),
            identity_id,
            endpoint_uuid,
            g_database,
            logger,
        )

    g_database.update_endpoint_managed_status(
        identity_id=identity_id, endpoint_uuid=endpoint_uuid, is_managed=is_managed
    )

    g_database.set_profile_initialization_state(identity_id, initialized=True)

    return jsonify(
        {
            "message": f"Endpoint:{endpoint_uuid} managed status updated to {is_managed}",
            "new_status": is_managed,
        }
    )


@app.route("/api/user_endpoint_config/<endpoint_uuid>", methods=["GET"])
@authenticated
def get_endpoint_config(endpoint_uuid: str):
    """Returns user_endpoint_config for the endpoint"""
    identity_id = request.cookies.get("primary_identity")
    user_endpoint_config = g_database.get_endpoint_user_config(
        identity_id=identity_id,
        endpoint_uuid=endpoint_uuid,
    )
    return jsonify(
        {"endpoint_uuid": endpoint_uuid, "user_endpoint_config": user_endpoint_config}
    )


@app.route("/api/user_endpoint_config/<endpoint_uuid>", methods=["PUT"])
@authenticated
def update_endpoint_config(endpoint_uuid: str):
    identity_id = request.cookies.get("primary_identity")
    user_endpoint_config = request.json.get("user_endpoint_config")  # type: ignore[union-attr]
    g_database.update_endpoint_user_config(
        identity_id=identity_id,
        endpoint_uuid=endpoint_uuid,
        user_endpoint_config=user_endpoint_config,
    )
    return jsonify(
        {
            "message": f"Endpoint:{endpoint_uuid} user config update",
            "user_endpoint_config": user_endpoint_config,
        }
    )
