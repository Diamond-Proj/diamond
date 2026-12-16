# Globus compute helper functions
from globus_compute_sdk import ShellFunction


def _escape_shell_braces(cmd: str) -> str:
    return cmd.replace("{", "{{").replace("}", "}}")


def _make_shell_function(cmd: str, **kwargs) -> ShellFunction:
    """Create a ShellFunction compatible with older endpoints."""
    shell_fn = ShellFunction(cmd, **kwargs)
    if not hasattr(shell_fn, "return_dict"):
        setattr(shell_fn, "return_dict", False)
    return shell_fn


def get_user_slurm_info(**_params):
    # Accepts the account/partition task params the flow requires; unused here.
    # Runs on the endpoint, so it stays self-contained (stdlib imports only).
    import getpass
    import os
    import subprocess

    # Nested on purpose: Globus Compute ships only this function's source, so a
    # module-level helper would raise NameError on the endpoint. Copy it into
    # other remote functions that need it.
    def run_command(cmd):
        """Return (unique non-empty output lines in order, error or None)."""
        try:
            result = subprocess.run(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
        except OSError as e:
            return [], str(e)
        if result.returncode != 0:
            return [], result.stderr.strip() or f"exit code {result.returncode}"
        lines = []
        for line in result.stdout.splitlines():
            # sinfo marks the default partition with a trailing '*'.
            value = line.strip().rstrip("*")
            if value and value not in lines:
                lines.append(value)
        return lines, None

    accounts, accounts_error = run_command(
        [
            "sacctmgr",
            "show",
            "associations",
            "--noheader",
            "-P",
            f"user={getpass.getuser()}",
            "format=Account",
        ]
    )
    partitions, partitions_error = run_command(["sinfo", "-h", "-o", "%P"])

    return {
        "home_directory": os.path.expanduser("~"),
        "accounts": accounts,
        "accounts_error": accounts_error,
        "partitions": partitions,
        "partitions_error": partitions_error,
    }


def setup_diamond_dir(**params):
    """Create the diamond, logs and images dirs under a writable work path.

    Runs on the endpoint through the run_function flow, so it stays
    self-contained (stdlib imports only). Returns the created diamond dir, or
    an error if the work path does not exist or is not writable.
    """
    import os

    work_path = os.path.expanduser(os.path.expandvars(params["diamond_work_path"]))
    if not (os.path.isdir(work_path) and os.access(work_path, os.W_OK)):
        return {
            "diamond_dir": None,
            "error": f"{work_path} does not exist or is not writable",
        }

    if os.path.basename(os.path.normpath(work_path)) == "diamond":
        diamond_dir = work_path
    else:
        diamond_dir = os.path.join(work_path, "diamond")
    try:
        for path in (
            diamond_dir,
            os.path.join(diamond_dir, "logs"),
            os.path.join(diamond_dir, "images"),
        ):
            os.makedirs(path, exist_ok=True)
    except OSError as e:
        return {"diamond_dir": None, "error": str(e)}
    return {"diamond_dir": diamond_dir, "error": None}


def submit_slurm_job(**params):
    import os
    import subprocess
    from pathlib import Path

    script = params["submit_task_script"]

    location = os.path.expanduser(os.path.expandvars(params["location"]))
    submit_file = Path(location) / f"{params['task_name']}.sh"
    submit_file.write_text(script)
    result = subprocess.run(
        ["bash", submit_file],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if result.returncode != 0:
        return f"{result.stdout}\n[exit code {result.returncode}]"
    return result.stdout


get_partitions = _make_shell_function('sinfo -h -o "%P"')


get_accounts = _make_shell_function(
    "sacctmgr show associations --noheader -P user=$USER format=Account"
)


get_container_status = _make_shell_function('squeue --name={name} -h -o "%T"')


fetch_task_status = _make_shell_function(
    "sacct -j {batch_job_id} -o State -n | head -n 1"
)


# TODO: merge two log reader functions
def log_reader_wrapper(log_file_path):
    """Wrapper function to read log file content"""
    import os

    abs_log_path = os.path.expanduser(os.path.expandvars(log_file_path))
    try:
        with open(abs_log_path, "r") as f:
            content = f.read()
            # Check if build is complete
            is_complete = "INFO:    Build complete:" in content
            return {"content": content, "is_complete": is_complete}
    except Exception as e:
        return {
            "content": f"Error reading log file: {str(e)}",
            "is_complete": False,
            "error": str(e),
        }


def get_task_log(log_file_path, eof_flag="EOF"):
    import os

    abs_log_path = os.path.expanduser(os.path.expandvars(log_file_path))
    try:
        with open(abs_log_path, "r") as f:
            content = f.read()
            is_complete = content.endswith(eof_flag)
            return {"content": content, "is_complete": is_complete}
    except Exception as e:
        return {
            "content": f"Error reading log file: {str(e)}",
            "is_complete": False,
            "error": str(e),
        }


def list_directory_entries(dir_path, max_entries=200):
    """List an artifact path on the endpoint, returning names, sizes, and types.

    The path may be a directory (inference output dir) or a single file (a
    finetuned model checkpoint); whether it is a file or directory is only
    knowable here on the endpoint. A file path lists as its single entry.
    """
    import os

    abs_path = os.path.expanduser(os.path.expandvars(dir_path))
    if os.path.isfile(abs_path):
        try:
            size = os.path.getsize(abs_path)
        except Exception:
            size = None
        return {
            "entries": [
                {"name": os.path.basename(abs_path), "is_dir": False, "size": size}
            ],
            "truncated": False,
        }

    try:
        names = sorted(os.listdir(abs_path))
    except Exception as e:
        return {"error": str(e), "entries": [], "truncated": False}

    entries = []
    for name in names[:max_entries]:
        full_path = os.path.join(abs_path, name)
        is_dir = os.path.isdir(full_path)
        size = None
        if not is_dir:
            try:
                size = os.path.getsize(full_path)
            except Exception:
                size = None
        entries.append({"name": name, "is_dir": is_dir, "size": size})
    return {"entries": entries, "truncated": len(names) > max_entries}


def read_file_base64(artifact_path, filename, max_bytes=5242880):
    """Read one artifact file on the endpoint, returned base64-encoded.

    `artifact_path` is the task's stored artifact path (a directory or a single
    file); `filename` names the entry to read. Resolution happens here because
    only the endpoint knows whether `artifact_path` is a file or a directory.
    Results travel back over the Globus Compute data plane (~10MB cap after
    another serialization pass), so max_bytes must stay well below that.
    """
    import base64
    import os

    if (
        not filename
        or filename in (".", "..")
        or ("/" in filename)
        or ("\\" in filename)
    ):
        return {"error": "Invalid filename"}

    abs_artifact = os.path.expanduser(os.path.expandvars(artifact_path))
    if os.path.isdir(abs_artifact):
        abs_path = os.path.join(abs_artifact, filename)
    elif os.path.isfile(abs_artifact) and os.path.basename(abs_artifact) == filename:
        abs_path = abs_artifact
    else:
        return {"error": f"{filename}: No such file or directory"}

    try:
        size = os.path.getsize(abs_path)
        if size > max_bytes:
            return {
                "error": f"File is {size} bytes and exceeds the {max_bytes} byte "
                "download limit"
            }
        with open(abs_path, "rb") as file_handle:
            content = file_handle.read(max_bytes + 1)
        return {
            "content_b64": base64.b64encode(content).decode("ascii"),
            "size": len(content),
        }
    except Exception as e:
        return {"error": str(e)}


def stage_base64_file(file_path, content_b64):
    """Write a base64-encoded payload to file_path on the endpoint.

    Runs as a registered Python function so the payload travels over the
    Globus Compute data plane instead of a shell command line, which is
    capped by MAX_ARG_STRLEN (~128KB).
    """
    import base64
    import os

    abs_path = os.path.expanduser(os.path.expandvars(file_path))
    parent_dir = os.path.dirname(abs_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(abs_path, "wb") as file_handle:
        file_handle.write(base64.b64decode(content_b64))
    return abs_path
