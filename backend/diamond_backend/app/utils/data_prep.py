import json
import logging
import os
import time
from typing import Dict, List, Tuple

from globus_compute_sdk import Client as GlobusComputeClient
from globus_compute_sdk.errors import TaskPending
from globus_sdk import ComputeAPIError

from diamond_backend.app.database.data_manager import Database
from diamond_backend.app.errors import InternalError
from diamond_backend.app.utils.config_loader import load_partitions
from diamond_backend.app.utils.functions import (
    check_diamond_work_path,
    create_diamond_dir,
    get_machine_metadata,
)
from diamond_backend.app.utils.host_machine_mapping import resolve_host

_METADATA_SUBMIT_MAX_ATTEMPTS = 3
_METADATA_POLL_MAX_ATTEMPTS = 15
_METADATA_INITIAL_DELAY = 1.0
_METADATA_MAX_DELAY = 8.0
_RETRYABLE_COMPUTE_ERROR_CODES = {"RESOURCE_CONFLICT"}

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


def _is_retryable_compute_error(error: ComputeAPIError) -> bool:
    """Return True if Globus Compute error is safe to retry."""
    code = getattr(error, "code", None)
    status = getattr(error, "http_status", None)
    return (code and code in _RETRYABLE_COMPUTE_ERROR_CODES) or status == 409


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


def _submit_metadata_task_with_retry(
    endpoint_uuid: str,
    globus_compute_client: GlobusComputeClient,
    metadata_func_id: str,
    logger: logging.Logger,
    max_attempts: int = _METADATA_SUBMIT_MAX_ATTEMPTS,
    user_endpoint_config: Dict[str, str] | None = None,
) -> str | None:
    """Submit the metadata task, retrying transient Compute errors."""
    delay = _METADATA_INITIAL_DELAY
    for attempt in range(1, max_attempts + 1):
        try:
            return globus_compute_wrapped_run(
                globus_compute_client,
                endpoint_id=endpoint_uuid,
                function_id=metadata_func_id,
                user_endpoint_config=user_endpoint_config,
            )
        except ComputeAPIError as exc:
            if not _is_retryable_compute_error(exc) or attempt == max_attempts:
                logger.error(
                    "Error running metadata function for endpoint %s: %s",
                    endpoint_uuid,
                    exc,
                )
                return None

            logger.warning(
                "Metadata function submission conflict for %s (attempt %s/%s). "
                "Retrying in %.1fs.",
                endpoint_uuid,
                attempt,
                max_attempts,
                delay,
            )
            time.sleep(delay)
            delay = min(delay * 2, _METADATA_MAX_DELAY)
    return None


def _wait_for_metadata_result(
    globus_compute_client: GlobusComputeClient,
    metadata_task_id: str,
    logger: logging.Logger,
    max_attempts: int = _METADATA_POLL_MAX_ATTEMPTS,
) -> object | None:
    """Poll Globus Compute for the metadata task result."""
    delay = _METADATA_INITIAL_DELAY
    for attempt in range(1, max_attempts + 1):
        try:
            return globus_compute_client.get_result(metadata_task_id)
        except TaskPending:
            logger.info(
                "Metadata task %s still pending (attempt %s/%s).",
                metadata_task_id,
                attempt,
                max_attempts,
            )
            time.sleep(delay)
            delay = min(delay * 1.5, _METADATA_MAX_DELAY)
        except Exception as exc:  # pragma: no cover - defensive
            logger.error(
                "Unexpected error retrieving metadata for task %s: %s",
                metadata_task_id,
                exc,
            )
            return None

    logger.error(
        "Metadata task %s pending after %s attempts; giving up.",
        metadata_task_id,
        max_attempts,
    )
    return None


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


def _diamond_dirs_for(diamond_work_path: str) -> tuple[str, str, str]:
    """Return (diamond_dir, log_dir, image_dir); a path already ending in 'diamond' is used as is."""
    if diamond_work_path.endswith("diamond"):
        diamond_dir = diamond_work_path
    else:
        diamond_dir = os.path.join(diamond_work_path, "diamond")
    return (
        diamond_dir,
        os.path.join(diamond_dir, "logs"),
        os.path.join(diamond_dir, "images"),
    )


def setup_diamond_work_path(
    globus_compute_client: GlobusComputeClient,
    identity_id: str,
    endpoint_uuid: str,
    diamond_work_path: str,
    database: Database,
) -> str | None:
    """Check the work path is writable on the endpoint, create the diamond
    directories under it and save the diamond dir.

    Returns the saved diamond dir, or None if the path is not writable.
    """
    diamond_dir, diamond_log_dir, diamond_image_dir = _diamond_dirs_for(
        diamond_work_path
    )
    user_endpoint_config = database.get_endpoint_user_config(
        identity_id=identity_id, endpoint_uuid=endpoint_uuid
    )

    check_func_id = globus_compute_client.register_function(check_diamond_work_path)
    check_task_id = globus_compute_wrapped_run(
        globus_compute_client,
        endpoint_id=endpoint_uuid,
        function_id=check_func_id,
        user_endpoint_config=user_endpoint_config,
        kwargs={"diamond_work_path": diamond_work_path},
    )
    check_result = _wait_for_metadata_result(
        globus_compute_client, check_task_id, logger
    )
    # The check is a ShellFunction that echoes 1 (writable) or 0.
    check_output = getattr(check_result, "stdout", check_result)
    if str(check_output or "").strip() != "1":
        logger.warning(
            f"Diamond work path {diamond_work_path} is not writable on "
            f"endpoint {endpoint_uuid} (check output: {check_output!r})"
        )
        return None

    create_func_id = globus_compute_client.register_function(create_diamond_dir)
    globus_compute_wrapped_run(
        globus_compute_client,
        endpoint_id=endpoint_uuid,
        function_id=create_func_id,
        user_endpoint_config=user_endpoint_config,
        kwargs={
            "diamond_dir": diamond_dir,
            "diamond_log_dir": diamond_log_dir,
            "diamond_image_dir": diamond_image_dir,
        },
    )

    database.save_diamond_dir(
        identity_id=identity_id,
        endpoint_uuid=endpoint_uuid,
        diamond_dir=diamond_dir,
    )
    return diamond_dir


def ensure_default_diamond_dir(
    globus_compute_client: GlobusComputeClient,
    identity_id: str,
    endpoint_uuid: str,
    home_directory: str | None,
    database: Database,
) -> str | None:
    """Set the diamond dir under the home directory if none is set yet.

    Returns the endpoint's diamond dir afterwards (existing, new, or None).
    """
    existing = database.get_diamond_dir(
        identity_id=identity_id, endpoint_uuid=endpoint_uuid
    )
    if existing or not home_directory:
        return existing or None
    try:
        diamond_dir = setup_diamond_work_path(
            globus_compute_client,
            identity_id,
            endpoint_uuid,
            home_directory,
            database,
        )
    except Exception as e:
        logger.error(
            f"Failed to set default diamond dir for endpoint {endpoint_uuid}: {e}"
        )
        return None
    if diamond_dir:
        logger.info(f"Default diamond dir for endpoint {endpoint_uuid}: {diamond_dir}")
    return diamond_dir


def _get_endpoint_machine_metadata(
    endpoint_uuid: str,
    globus_compute_client: GlobusComputeClient,
    metadata_func_id: str,
    logger: logging.Logger,
    user_endpoint_config: dict[str, str] | None,
) -> Dict:
    """Get machine metadata for an endpoint"""
    metadata_task_id = _submit_metadata_task_with_retry(
        endpoint_uuid,
        globus_compute_client,
        metadata_func_id,
        logger,
        user_endpoint_config=user_endpoint_config,
    )
    if not metadata_task_id:
        return {}

    metadata_result = _wait_for_metadata_result(
        globus_compute_client,
        metadata_task_id,
        logger,
    )
    if metadata_result is None:
        return {}

    metadata_output = getattr(metadata_result, "stdout", None)
    if not metadata_output and metadata_result not in (None, ""):
        metadata_output = str(metadata_result)

    if not metadata_output:
        logger.error(f"No metadata output returned for endpoint {endpoint_uuid}")
        return {}

    try:
        metadata = json.loads(metadata_output)
    except json.JSONDecodeError as exc:
        logger.error(
            f"Unable to decode metadata for endpoint {endpoint_uuid}: {exc}. "
            f"Raw output: {metadata_output}"
        )
        raise

    logger.info(f"Metadata output for {endpoint_uuid}: {metadata}")
    return metadata


def _get_partitions_from_config(
    endpoint_uuid: str,
    endpoint_metadata: Dict,
    logger: logging.Logger,
) -> List[str] | None:
    """Try to get partitions from config file first"""
    try:
        endpoint_host = resolve_host(endpoint_metadata["hostname"])
        if endpoint_host == "unknown":
            logger.info(f"Unknown host for endpoint {endpoint_uuid}, cannot use config")
            return None

        partitions = load_partitions(endpoint_host)
        # TODO: add partitions to all supported machines
        logger.info(f"Found partitions in config for {endpoint_host}: {partitions}")
        return partitions
    except Exception as e:
        logger.warning(
            f"Error loading partitions from config for endpoint {endpoint_uuid}: {e}"
        )
        return None


def load_accounts_partitions(
    endpoint_uuid: str,
    identity_id: str,
    database: Database,
    logger: logging.Logger,
    globus_compute_client: GlobusComputeClient,
) -> Tuple[List[str], List[str], str | None]:
    """Load accounts, partitions and the user's home directory for an endpoint"""
    try:
        endpoint_metadata = globus_compute_client.get_endpoint_metadata(
            endpoint_uuid=endpoint_uuid
        )
    except ComputeAPIError as e:
        logger.error(f"Error getting endpoint metadata for {endpoint_uuid}: {e}")
        return [], [], None

    configured_partitions = _get_partitions_from_config(
        endpoint_uuid,
        endpoint_metadata,
        logger,
    )

    user_endpoint_config = database.get_endpoint_user_config(
        identity_id=identity_id, endpoint_uuid=endpoint_uuid
    )
    metadata_func_id = globus_compute_client.register_function(get_machine_metadata)
    metadata = _get_endpoint_machine_metadata(
        endpoint_uuid,
        globus_compute_client,
        metadata_func_id,
        logger,
        user_endpoint_config,
    )

    account_list = metadata.get("accounts", []) if metadata else []
    partition_list = (
        configured_partitions
        if configured_partitions
        else metadata.get("partitions", [])
    )

    if metadata:
        if metadata.get("accounts_error"):
            logger.warning(
                f"Accounts retrieval reported error for {endpoint_uuid}: "
                f"{metadata['accounts_error']}"
            )
        if not configured_partitions and metadata.get("partition_error"):
            logger.warning(
                f"Partition retrieval reported error for {endpoint_uuid}: "
                f"{metadata['partition_error']}"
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

    home_directory = metadata.get("home_directory") if metadata else None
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
