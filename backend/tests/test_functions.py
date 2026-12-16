from unittest.mock import MagicMock, patch

from diamond_backend.app.utils.functions import (
    _escape_shell_braces,
    get_user_slurm_info,
    setup_diamond_dir,
)


def test_escape_shell_braces():
    """Test the _escape_shell_braces function."""
    test_cmd = "echo {test} and {another}"
    expected = "echo {{test}} and {{another}}"
    result = _escape_shell_braces(test_cmd)
    assert result == expected


@patch("os.path.expanduser", return_value="/home/testuser")
@patch("getpass.getuser", return_value="testuser")
@patch("subprocess.run")
def test_get_user_slurm_info_returns_accounts_and_partitions(
    mock_run, _mock_getuser, _mock_expanduser
):
    mock_run.side_effect = [
        MagicMock(returncode=0, stdout="acct1\nacct2\nacct1\n", stderr=""),
        MagicMock(returncode=0, stdout="cpu*\ngpu\ncpu\n", stderr=""),
    ]

    result = get_user_slurm_info(account="acct1", partition="cpu")

    assert result == {
        "home_directory": "/home/testuser",
        "accounts": ["acct1", "acct2"],
        "accounts_error": None,
        "partitions": ["cpu", "gpu"],
        "partitions_error": None,
    }
    sacctmgr_cmd = mock_run.call_args_list[0].args[0]
    assert sacctmgr_cmd[0] == "sacctmgr"
    assert "user=testuser" in sacctmgr_cmd
    assert mock_run.call_args_list[1].args[0] == ["sinfo", "-h", "-o", "%P"]


@patch("os.path.expanduser", return_value="/home/testuser")
@patch("getpass.getuser", return_value="testuser")
@patch("subprocess.run")
def test_get_user_slurm_info_reports_slurm_errors(
    mock_run, _mock_getuser, _mock_expanduser
):
    mock_run.side_effect = [
        FileNotFoundError("sacctmgr not found"),
        MagicMock(returncode=1, stdout="", stderr="slurm_load_partitions failed"),
    ]

    result = get_user_slurm_info()

    assert result["home_directory"] == "/home/testuser"
    assert result["accounts"] == []
    assert result["accounts_error"] == "sacctmgr not found"
    assert result["partitions"] == []
    assert result["partitions_error"] == "slurm_load_partitions failed"


def test_setup_diamond_dir_creates_dirs_under_work_path(tmp_path):
    result = setup_diamond_dir(diamond_work_path=str(tmp_path))

    diamond_dir = tmp_path / "diamond"
    assert result == {"diamond_dir": str(diamond_dir), "error": None}
    assert (diamond_dir / "logs").is_dir()
    assert (diamond_dir / "images").is_dir()


def test_setup_diamond_dir_reuses_path_ending_in_diamond(tmp_path):
    work_path = tmp_path / "diamond"
    work_path.mkdir()

    result = setup_diamond_dir(diamond_work_path=str(work_path))

    assert result["diamond_dir"] == str(work_path)
    assert (work_path / "logs").is_dir()


def test_setup_diamond_dir_rejects_missing_path(tmp_path):
    result = setup_diamond_dir(diamond_work_path=str(tmp_path / "missing"))

    assert result["diamond_dir"] is None
    assert "does not exist or is not writable" in result["error"]
