"""Every reader of the credential store list sees the same stores."""

import os

from server.security.command_validator import validate_command
from server.security.sensitive_paths import (
    ABSOLUTE_PATHS,
    HOME_PATHS,
    VALIDATOR_ONLY_ABSOLUTE_PATHS,
    credential_store_paths,
    is_sensitive_path,
)


def test_no_duplicates_across_lists():
    combined = HOME_PATHS + ABSOLUTE_PATHS + VALIDATOR_ONLY_ABSOLUTE_PATHS
    assert len(combined) == len(set(combined))


def test_the_command_check_and_the_file_tools_agree_on_every_store():
    for path in credential_store_paths():
        assert is_sensitive_path(os.path.join(path, "x")), path
        assert validate_command(f"cat {path}/x") is not None, path


def test_the_stores_named_by_the_user_are_listed():
    for store in (".ssh", ".aws", ".snowflake", "Library/Keychains", ".zsh_history"):
        assert store in HOME_PATHS


def test_validator_blocks_shared_core_paths():
    for cmd in [
        "cat ~/.ssh/id_rsa",
        "cat ~/.kube/config",
        "cat ~/.aws/credentials",
        "cat /etc/shadow x",
        "grep secret /etc/passwd",
        "cat ~/.config/git/credentials",
    ]:
        assert validate_command(cmd) is not None, f"{cmd!r} should be blocked"


def test_validator_passes_lookalikes():
    for cmd in [
        "aws s3 ls",
        "ls ~/.awsome",
        "echo docker ps",
        "kubectl get pods",
    ]:
        assert validate_command(cmd) is None, f"{cmd!r} should pass"
