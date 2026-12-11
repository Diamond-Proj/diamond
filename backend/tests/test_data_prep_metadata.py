import logging
from unittest.mock import MagicMock

from globus_compute_sdk.errors import TaskPending
from globus_sdk import ComputeAPIError

from diamond_backend.app.utils import data_prep


class FakeComputeAPIError(ComputeAPIError):
    def __init__(self, code="RESOURCE_CONFLICT", http_status=409, message="boom"):
        self.code = code
        self.http_status = http_status
        self.messages = [message]


class DummyResult:
    def __init__(self, stdout: str):
        self.stdout = stdout


def test_wait_for_metadata_result_returns_after_pending(monkeypatch):
    client = MagicMock()
    result = DummyResult("payload")
    client.get_result.side_effect = [TaskPending("pending"), result]
    monkeypatch.setattr(data_prep.time, "sleep", lambda *_: None)

    returned = data_prep._wait_for_metadata_result(
        client,
        "TASK_ID",
        logging.getLogger("test"),
        max_attempts=3,
    )

    assert returned is result


def test_wait_for_metadata_result_times_out(monkeypatch):
    client = MagicMock()

    def _raise_pending(*_args, **_kwargs):
        raise TaskPending("pending")

    client.get_result.side_effect = _raise_pending
    monkeypatch.setattr(data_prep.time, "sleep", lambda *_: None)

    returned = data_prep._wait_for_metadata_result(
        client,
        "TASK_ID",
        logging.getLogger("test"),
        max_attempts=2,
    )

    assert returned is None


def test_submit_metadata_task_retries_on_conflict(monkeypatch):
    client = MagicMock()
    client.batch_run.side_effect = [
        FakeComputeAPIError(),
        {"tasks": {"FUNC_ID": ["TASK_ID"]}},
    ]
    monkeypatch.setattr(data_prep.time, "sleep", lambda *_: None)

    task_id = data_prep._submit_metadata_task_with_retry(
        "ENDPOINT_ID",
        client,
        "FUNC_ID",
        logging.getLogger("test"),
        max_attempts=2,
        user_endpoint_config=None,
    )

    assert task_id == "TASK_ID"


def test_submit_metadata_task_returns_none_on_non_retryable(monkeypatch):
    client = MagicMock()
    client.batch_run.side_effect = [
        FakeComputeAPIError(code="SEMANTICALLY_INVALID", http_status=422)
    ]
    monkeypatch.setattr(data_prep.time, "sleep", lambda *_: None)

    task_id = data_prep._submit_metadata_task_with_retry(
        "ENDPOINT_ID",
        client,
        "FUNC_ID",
        logging.getLogger("test"),
        max_attempts=1,
    )

    assert task_id is None


def _setup_load_accounts_partitions(monkeypatch, metadata):
    client = MagicMock()
    client.get_endpoint_metadata.return_value = {"hostname": "unknown-host"}
    client.register_function.return_value = "FUNC_ID"
    database = MagicMock()
    database.get_endpoint_user_config.return_value = None
    monkeypatch.setattr(
        data_prep, "_get_partitions_from_config", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        data_prep,
        "_get_endpoint_machine_metadata",
        lambda *_args, **_kwargs: metadata,
    )
    return client, database


def test_load_accounts_partitions_saves_home_directory(monkeypatch):
    client, database = _setup_load_accounts_partitions(
        monkeypatch,
        {"accounts": ["acct"], "partitions": ["cpu"], "home_directory": "/u/alice"},
    )

    accounts, partitions, home_directory = data_prep.load_accounts_partitions(
        "EP", "IDENTITY", database, logging.getLogger("test"), client
    )

    assert (accounts, partitions, home_directory) == (["acct"], ["cpu"], "/u/alice")
    database.save_home_directory.assert_called_once_with(
        identity_id="IDENTITY", endpoint_uuid="EP", home_directory="/u/alice"
    )


def test_load_accounts_partitions_skips_missing_home_directory(monkeypatch):
    client, database = _setup_load_accounts_partitions(
        monkeypatch, {"accounts": [], "partitions": [], "home_directory": None}
    )

    _, _, home_directory = data_prep.load_accounts_partitions(
        "EP", "IDENTITY", database, logging.getLogger("test"), client
    )

    assert home_directory is None
    database.save_home_directory.assert_not_called()


def _work_path_client(check_stdout):
    client = MagicMock()
    client.register_function.side_effect = ["CHECK_ID", "CREATE_ID"]
    client.batch_run.side_effect = [
        {"tasks": {"CHECK_ID": ["CHECK_TASK"]}},
        {"tasks": {"CREATE_ID": ["CREATE_TASK"]}},
    ]
    client.get_result.return_value = DummyResult(check_stdout)
    return client


def test_setup_diamond_work_path_creates_and_saves_dirs():
    client = _work_path_client("1\n")
    database = MagicMock()
    database.get_endpoint_user_config.return_value = None

    diamond_dir = data_prep.setup_diamond_work_path(
        client, "IDENTITY", "EP", "/u/alice", database
    )

    assert diamond_dir == "/u/alice/diamond"
    assert client.batch_run.call_count == 2
    database.save_diamond_dir.assert_called_once_with(
        identity_id="IDENTITY", endpoint_uuid="EP", diamond_dir="/u/alice/diamond"
    )


def test_setup_diamond_work_path_rejects_unwritable_path():
    client = _work_path_client("0\n")
    database = MagicMock()
    database.get_endpoint_user_config.return_value = None

    diamond_dir = data_prep.setup_diamond_work_path(
        client, "IDENTITY", "EP", "/u/alice", database
    )

    assert diamond_dir is None
    assert client.batch_run.call_count == 1
    database.save_diamond_dir.assert_not_called()


def test_ensure_default_diamond_dir_keeps_existing(monkeypatch):
    database = MagicMock()
    database.get_diamond_dir.return_value = "/scratch/diamond"
    setup = MagicMock()
    monkeypatch.setattr(data_prep, "setup_diamond_work_path", setup)

    diamond_dir = data_prep.ensure_default_diamond_dir(
        MagicMock(), "IDENTITY", "EP", "/u/alice", database
    )

    assert diamond_dir == "/scratch/diamond"
    setup.assert_not_called()


def test_ensure_default_diamond_dir_uses_home_when_unset(monkeypatch):
    database = MagicMock()
    database.get_diamond_dir.return_value = ""
    setup = MagicMock(return_value="/u/alice/diamond")
    monkeypatch.setattr(data_prep, "setup_diamond_work_path", setup)
    client = MagicMock()

    diamond_dir = data_prep.ensure_default_diamond_dir(
        client, "IDENTITY", "EP", "/u/alice", database
    )

    assert diamond_dir == "/u/alice/diamond"
    setup.assert_called_once_with(client, "IDENTITY", "EP", "/u/alice", database)


def test_ensure_default_diamond_dir_swallows_errors(monkeypatch):
    database = MagicMock()
    database.get_diamond_dir.return_value = None
    monkeypatch.setattr(
        data_prep,
        "setup_diamond_work_path",
        MagicMock(side_effect=Exception("endpoint down")),
    )

    assert (
        data_prep.ensure_default_diamond_dir(
            MagicMock(), "IDENTITY", "EP", "/u/alice", database
        )
        is None
    )
