import logging
from unittest.mock import MagicMock

from diamond_backend.app.utils import data_prep

LOGGER = logging.getLogger("test")


def _database(host="unknown"):
    database = MagicMock()
    database.get_endpoint_host.return_value = host
    return database


def test_save_endpoint_metadata_saves_everything():
    database = _database()

    result = data_prep.save_endpoint_metadata(
        {
            "accounts": ["acct"],
            "partitions": ["cpu"],
            "home_directory": " /u/alice ",
            "accounts_error": None,
            "partitions_error": None,
        },
        "EP",
        "IDENTITY",
        database,
        LOGGER,
    )

    assert result == (["acct"], ["cpu"], "/u/alice")
    database.save_accounts.assert_called_once_with(
        identity_id="IDENTITY", endpoint_uuid="EP", accounts=["acct"]
    )
    database.save_partition.assert_called_once_with(
        identity_id="IDENTITY", endpoint_uuid="EP", partitions=["cpu"]
    )
    database.save_home_directory.assert_called_once_with(
        identity_id="IDENTITY", endpoint_uuid="EP", home_directory="/u/alice"
    )


def test_save_endpoint_metadata_prefers_configured_partitions(monkeypatch):
    monkeypatch.setattr(data_prep, "load_partitions", lambda host: ["from-config"])

    _, partitions, home_directory = data_prep.save_endpoint_metadata(
        {"partitions": ["from-endpoint"]}, "EP", "IDENTITY", _database("delta"), LOGGER
    )

    assert partitions == ["from-config"]
    assert home_directory is None


def test_save_endpoint_metadata_tolerates_unexpected_result():
    database = _database()

    result = data_prep.save_endpoint_metadata(
        "not a dict", "EP", "IDENTITY", database, LOGGER
    )

    assert result == ([], [], None)
    database.save_home_directory.assert_not_called()
