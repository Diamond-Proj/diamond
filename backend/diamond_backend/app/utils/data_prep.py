import logging
from typing import Dict, List, Tuple

from globus_compute_sdk import Client as GlobusComputeClient

from diamond_backend.app.database.data_manager import Database
from diamond_backend.app.errors import InternalError, RequestMalformed
from diamond_backend.app.flows import (
    FunctionFlowRun,
    get_function_flow_run,
    start_function_flow,
)
from diamond_backend.app.utils.config_loader import load_partitions
from diamond_backend.app.utils.host_machine_mapping import resolve_host

logger = logging.getLogger(__name__)


MEP_DEFAULT_ENDPOINT_CONFIG = {
    # DELTA MEP
    "4a266c83-3c68-4a75-99b3-9c7459f2f7ef": {
        "account": "bcrc-delta-cpu",
        "exclusive": False,
        "partition": "cpu-interactive",
    },
    # ANVIL MEP
    "5aafb4c1-27b2-40d8-a038-a0277611868f": {
        "exclusive": False,
        "partition": "shared",
    },
}


def globus_compute_wrapped_run(
    globus_compute_client: GlobusComputeClient,
    endpoint_id: str,
    function_id: str,
    user_endpoint_config: Dict[str, str] | None = None,
    args: tuple | None = None,
    kwargs: dict | None = None,
):
    """Wrapper over Globus compute clients run function.

    This method uses the create_batch method that allows passing
    user_endpoint_config for the MEP to interface with the batch system
    """
    logger.info(
        "Submitting task with user_config:{} to ep:{}".format(
            user_endpoint_config, endpoint_id
        )
    )
    batch = globus_compute_client.create_batch(
        user_endpoint_config=user_endpoint_config
    )
    batch.add(function_id, args=args, kwargs=kwargs)
    r = globus_compute_client.batch_run(endpoint_id, batch)
    return r["tasks"][function_id][0]


def endpoint_initialization_status(
    global_compute_client: GlobusComputeClient,
    identity_id: str,
    database: Database,
) -> dict[str, dict[str, str | bool]]:
    """This method returns a list of all endpoints and their current user selection state"""

    all_endpoints = global_compute_client.get_endpoints(role="any")
    endpoints_in_db = database.get_endpoints(identity_id=identity_id)

    endpoint_map = {}
    for endpoint in all_endpoints:
        endpoint_map[endpoint["uuid"]] = {
            "name": endpoint["display_name"],
            "is_managed": False,
        }

    for endpoint in endpoints_in_db:
        if endpoint.endpoint_uuid in endpoint_map:
            endpoint_map[endpoint.endpoint_uuid]["is_managed"] = endpoint.is_managed

    return endpoint_map


def register_endpoint(
    globus_compute_client: GlobusComputeClient,
    identity_id,
    endpoint_uuid,
    database,
    logger,
):
    """Save one endpoint for the user."""
    endpoint_status = globus_compute_client.get_endpoint_status(
        endpoint_uuid=endpoint_uuid
    )["status"]
    endpoint_metadata = globus_compute_client.get_endpoint_metadata(
        endpoint_uuid=endpoint_uuid
    )
    endpoint_name = endpoint_metadata["display_name"]
    logger.info(f"Saving endpoint: {endpoint_name} ({endpoint_status})")
    database.save_endpoint(
        identity_id=identity_id,
        endpoint_name=endpoint_name,
        endpoint_host=resolve_host(endpoint_metadata["hostname"]),
        endpoint_uuid=endpoint_uuid,
        endpoint_status=endpoint_status,
        # MEP specific hack
        user_endpoint_config=MEP_DEFAULT_ENDPOINT_CONFIG.get(endpoint_uuid),
    )


def refresh_endpoint_status(
    globus_compute_client: GlobusComputeClient,
    identity_id,
    endpoint_uuid,
    database,
) -> str:
    """Re-read one managed endpoint's status from Globus Compute and save it."""
    try:
        endpoint_status = globus_compute_client.get_endpoint_status(
            endpoint_uuid=endpoint_uuid
        )["status"]
    except Exception as e:
        logger.error(f"Error getting endpoint status for endpoint {endpoint_uuid}: {e}")
        raise InternalError(f"Failed to refresh endpoint {endpoint_uuid}")
    endpoint = database.update_endpoint_status(
        identity_id=identity_id,
        endpoint_uuid=endpoint_uuid,
        endpoint_status=endpoint_status,
    )
    logger.info(
        f"Endpoint {endpoint.endpoint_name} ({endpoint_uuid}) status: {endpoint_status}"
    )
    return endpoint_status


METADATA_FUNCTION = "get_user_slurm_info"
SETUP_DIR_FUNCTION = "setup_diamond_dir"
# How long a request waits for a run before telling the client to poll.
INITIAL_FLOW_WAIT_SECONDS = 15


def _pending(flow_run_id: str) -> Tuple[dict, int]:
    return {"status": "pending", "flow_run_id": flow_run_id}, 202


def start_diamond_work_path(
    request_cookies,
    identity_id: str,
    endpoint_uuid: str,
    diamond_work_path: str,
    database: Database,
) -> str:
    """Start creating the diamond dirs under the work path on the endpoint.
    Returns the flow run ID; finish it with diamond_work_path_response."""
    return start_function_flow(
        request_cookies,
        function_name=SETUP_DIR_FUNCTION,
        endpoint_id=endpoint_uuid,
        function_kwargs={"diamond_work_path": diamond_work_path},
        user_endpoint_config=database.get_endpoint_user_config(
            identity_id=identity_id, endpoint_uuid=endpoint_uuid
        ),
    )


def _save_diamond_dir_result(
    run: FunctionFlowRun, identity_id: str, endpoint_uuid: str, database: Database
) -> str | None:
    """Save the diamond dir from a succeeded setup_diamond_dir run.
    Returns None if the work path was not usable on the endpoint."""
    result = run.result if isinstance(run.result, dict) else {}
    diamond_dir = result.get("diamond_dir")
    if not diamond_dir:
        logger.warning(
            f"Could not set up diamond work path on endpoint {endpoint_uuid}: "
            f"{result.get('error', run.result)}"
        )
        return None
    database.save_diamond_dir(
        identity_id=identity_id,
        endpoint_uuid=endpoint_uuid,
        diamond_dir=diamond_dir,
    )
    return diamond_dir


def diamond_work_path_response(
    run: FunctionFlowRun, identity_id, endpoint_uuid: str, database: Database
) -> Tuple[dict, int]:
    """Response body and status for a Save Path run at its latest check."""
    if run.function_name != SETUP_DIR_FUNCTION:
        raise RequestMalformed(f"flow run {run.run_id} is not a work path setup")
    if run.status == "pending":
        return _pending(run.run_id)
    if run.status == "failed":
        raise InternalError("Setting up the work path failed on the endpoint")
    diamond_dir = _save_diamond_dir_result(run, identity_id, endpoint_uuid, database)
    if diamond_dir is None:
        return {"error": "Diamond work path does not exist or is not writable"}, 400
    return {"status": "success", "diamond_dir": diamond_dir}, 200


def _get_partitions_from_config(
    endpoint_uuid: str,
    endpoint_host: str | None,
    logger: logging.Logger,
) -> List[str] | None:
    """Try to get partitions from the config file for the endpoint's host"""
    if not endpoint_host or endpoint_host == "unknown":
        logger.info(f"Unknown host for endpoint {endpoint_uuid}, cannot use config")
        return None
    try:
        partitions = load_partitions(endpoint_host)
        # TODO: add partitions to all supported machines
        logger.info(f"Found partitions in config for {endpoint_host}: {partitions}")
        return partitions
    except Exception as e:
        logger.warning(
            f"Error loading partitions from config for endpoint {endpoint_uuid}: {e}"
        )
        return None


def start_endpoint_metadata(
    request_cookies,
    identity_id: str,
    endpoint_uuid: str,
    database: Database,
) -> str:
    """Start get_user_slurm_info on the endpoint. Returns the flow run ID;
    advance it with advance_endpoint_metadata."""
    return start_function_flow(
        request_cookies,
        function_name=METADATA_FUNCTION,
        endpoint_id=endpoint_uuid,
        function_kwargs={},
        user_endpoint_config=database.get_endpoint_user_config(
            identity_id=identity_id, endpoint_uuid=endpoint_uuid
        ),
    )


def save_endpoint_metadata(
    metadata,
    endpoint_uuid: str,
    identity_id: str,
    database: Database,
    logger: logging.Logger,
) -> Tuple[List[str], List[str], str | None]:
    """Save accounts, partitions and the home directory from get_user_slurm_info."""
    if not isinstance(metadata, dict):
        logger.error(f"Unexpected metadata for endpoint {endpoint_uuid}: {metadata!r}")
        metadata = {}

    configured_partitions = _get_partitions_from_config(
        endpoint_uuid,
        database.get_endpoint_host(endpoint_uuid=endpoint_uuid),
        logger,
    )
    account_list = metadata.get("accounts") or []
    partition_list = configured_partitions or metadata.get("partitions") or []

    if metadata.get("accounts_error"):
        logger.warning(
            f"Accounts retrieval reported error for {endpoint_uuid}: "
            f"{metadata['accounts_error']}"
        )
    if not configured_partitions and metadata.get("partitions_error"):
        logger.warning(
            f"Partition retrieval reported error for {endpoint_uuid}: "
            f"{metadata['partitions_error']}"
        )

    if account_list:
        database.save_accounts(
            identity_id=identity_id,
            endpoint_uuid=endpoint_uuid,
            accounts=account_list,
        )
    else:
        logger.warning(f"No accounts retrieved for endpoint {endpoint_uuid}")

    if partition_list:
        logger.info(f"Using partitions for endpoint {endpoint_uuid}: {partition_list}")
        database.save_partition(
            identity_id=identity_id,
            endpoint_uuid=endpoint_uuid,
            partitions=partition_list,
        )
    else:
        logger.warning(f"No partitions available for endpoint {endpoint_uuid}")

    home_directory = metadata.get("home_directory")
    if isinstance(home_directory, str) and home_directory.strip():
        home_directory = home_directory.strip()
        logger.info(f"Home directory for endpoint {endpoint_uuid}: {home_directory}")
        database.save_home_directory(
            identity_id=identity_id,
            endpoint_uuid=endpoint_uuid,
            home_directory=home_directory,
        )
    else:
        home_directory = None
        logger.warning(f"No home directory retrieved for endpoint {endpoint_uuid}")

    return account_list, partition_list, home_directory


def _endpoint_metadata_body(
    identity_id: str, endpoint_uuid: str, database: Database
) -> dict:
    endpoint = next(
        (
            ep
            for ep in database.get_endpoints(identity_id=identity_id)
            if ep.endpoint_uuid == endpoint_uuid
        ),
        None,
    )
    return {
        "status": "success",
        "account_list": (endpoint.accounts if endpoint else None) or [],
        "partition_list": (endpoint.partitions if endpoint else None) or [],
        "home_directory": endpoint.home_directory if endpoint else None,
        "diamond_dir": (endpoint.diamond_dir if endpoint else None) or None,
    }


def advance_endpoint_metadata(
    request_cookies,
    identity_id,
    endpoint_uuid: str,
    flow_run_id: str,
    database: Database,
    logger: logging.Logger,
    wait_seconds: float = 0,
) -> Tuple[dict, int]:
    """Move an endpoint refresh along and return its response body and status.

    A refresh runs get_user_slurm_info, saves what it returns, then, if the
    endpoint has no work path yet, runs setup_diamond_dir under the home
    directory. While a run is still going this returns 202 with the run to
    poll next; once done, 200 with the saved metadata. The work path step
    never fails the refresh.
    """
    run = get_function_flow_run(
        request_cookies,
        flow_run_id,
        endpoint_id=endpoint_uuid,
        wait_seconds=wait_seconds,
    )
    if run.function_name not in (METADATA_FUNCTION, SETUP_DIR_FUNCTION):
        raise RequestMalformed(f"flow run {flow_run_id} is not an endpoint refresh")
    if run.status == "pending":
        return _pending(flow_run_id)

    if run.function_name == METADATA_FUNCTION:
        if run.status == "failed":
            raise InternalError("Fetching endpoint metadata failed on the endpoint")
        _, _, home_directory = save_endpoint_metadata(
            run.result, endpoint_uuid, identity_id, database, logger
        )
        has_work_path = database.get_diamond_dir(
            identity_id=identity_id, endpoint_uuid=endpoint_uuid
        )
        if home_directory and not has_work_path:
            try:
                setup_run_id = start_diamond_work_path(
                    request_cookies,
                    identity_id,
                    endpoint_uuid,
                    home_directory,
                    database,
                )
            except Exception as e:
                logger.error(
                    f"Could not start default work path for {endpoint_uuid}: {e}"
                )
            else:
                return advance_endpoint_metadata(
                    request_cookies,
                    identity_id,
                    endpoint_uuid,
                    setup_run_id,
                    database,
                    logger,
                    wait_seconds=wait_seconds,
                )
    elif run.status == "succeeded":
        diamond_dir = _save_diamond_dir_result(
            run, identity_id, endpoint_uuid, database
        )
        if diamond_dir:
            logger.info(f"Default diamond dir for {endpoint_uuid}: {diamond_dir}")
    else:
        logger.error(f"Default work path run {flow_run_id} failed for {endpoint_uuid}")

    return _endpoint_metadata_body(identity_id, endpoint_uuid, database), 200
