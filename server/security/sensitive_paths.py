"""Single source of truth for the credential stores.

Three readers, one list:
  - server/security/command_validator.py matches command text against
    regexes built from it (validator_path_patterns): a command that names a
    credential store for anything but listing it needs a person's yes.
  - The file tools ask is_sensitive_path before a read or a write.
  - server/sandbox.py denies the literal paths (credential_store_paths) in
    the read-only profile of a read-only scope.

/etc/passwd is command-check only: denying it in an OS profile breaks NSS
(every user and group lookup reads it), but a command that names it is
still suspicious.
"""

import os
import re

# Home-relative credential stores. No leading ~/, builders add the prefix
# they need.
HOME_PATHS = [
    ".ssh",  # SSH keys
    ".aws",  # AWS credentials
    ".snowflake",  # Snowflake CLI connections
    ".gnupg",  # GPG
    ".docker",  # Docker auth
    ".kube",  # Kubernetes
    ".config/gcloud",  # Google Cloud
    ".azure",  # Azure
    ".npmrc",  # npm tokens
    ".pypirc",  # PyPI tokens
    ".git-credentials",  # Git credentials
    ".config/git/credentials",
    ".netrc",
    # Login-persistence and shell startup files. A write here runs code at the
    # next shell or login (a persistence foothold), and these files commonly
    # hold exported secrets too, so a read is a credential-leak vector like
    # .netrc. The assistant never edits them; the user owns them.
    ".zshrc",
    ".zprofile",
    ".zshenv",
    ".bashrc",
    ".bash_profile",
    ".profile",
    ".config/fish/config.fish",
    "Library/LaunchAgents",  # macOS per-user launch agents (login persistence)
    # Browser profiles & cookies (session tokens)
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Chromium",
    "Library/Application Support/Firefox",
    "Library/Application Support/BraveSoftware",
    "Library/Containers/com.apple.Safari",
    "Library/Cookies",
    ".mozilla",
    ".config/google-chrome",
    ".config/chromium",
    ".config/BraveSoftware",
    # macOS Keychains
    "Library/Keychains",
    # Shell history (frequently contains tokens/passwords)
    ".bash_history",
    ".zsh_history",
    ".local/share/fish/fish_history",
    # Password managers
    ".password-store",
    ".config/op",
    ".1password",
    # Other CLI credential stores
    ".config/gh/hosts.yml",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".gem/credentials",
    ".terraform.d/credentials.tfrc.json",
    ".config/doctl/config.yaml",
    ".netlify",
    ".config/heroku",
]

# Absolute system paths.
ABSOLUTE_PATHS = [
    "/etc/shadow",
    "/etc/sudoers",
    "/etc/ssl/private",
]

# Checked only by the command check (see module docstring).
VALIDATOR_ONLY_ABSOLUTE_PATHS = [
    "/etc/passwd",
]

# Validator-only raw regexes: catch relative references the path-derived
# patterns miss (e.g. ``cat .ssh/id_rsa`` from inside $HOME).
VALIDATOR_EXTRA_REGEXES = [
    r"\.ssh/id_",
    r"\.ssh/authorized_keys",
    r"\.ssh/known_hosts",
]


def credential_store_paths() -> list[str]:
    """The credential stores as literal filesystem paths."""
    return [os.path.expanduser(f"~/{p}") for p in HOME_PATHS] + ABSOLUTE_PATHS


def is_sensitive_path(path: str) -> bool:
    """True if `path` sits inside (or equals) any denylisted location, SSH
    keys, cloud credentials, browser profiles, system secrets, etc.

    Resolves both `path` and every denylist entry through realpath() before
    comparing, so callers don't need to pre-resolve their input and a
    symlinked prefix (e.g. macOS's /etc -> /private/etc) can't slip past a
    literal string comparison.
    """
    real_path = os.path.realpath(path)
    for denied in credential_store_paths():
        real_denied = os.path.realpath(denied)
        if real_path == real_denied or real_path.startswith(real_denied + os.sep):
            return True
    return False


def holds_sensitive_path(path: str) -> bool:
    """True if `path` is a denylisted location (is_sensitive_path) or a folder
    that holds one. A folder opened as the workspace exposes everything below
    it, so opening ``~`` would hand over ``~/.ssh``: a prompt-injected "open my
    home folder" must be refused like "open ~/.ssh".
    """
    real = os.path.realpath(os.path.expanduser(path))
    if is_sensitive_path(real):
        return True
    root = real.rstrip(os.sep) + os.sep
    return any(os.path.realpath(denied).startswith(root) for denied in credential_store_paths())


def validator_path_patterns() -> list[re.Pattern]:
    """Compiled regexes for command-text matching.

    Each home path matches both ``~/<p>`` and any absolute/relative
    ``/<p>`` reference; trailing ``\\b`` (or ``/``) keeps lookalikes such
    as ``~/.awsome`` from tripping the ``.aws`` rule.
    """
    patterns = [re.compile(rf"~/{re.escape(p)}\b|/{re.escape(p)}(?:/|\b)") for p in HOME_PATHS]
    patterns += [
        re.compile(re.escape(p) + r"\b") for p in ABSOLUTE_PATHS + VALIDATOR_ONLY_ABSOLUTE_PATHS
    ]
    patterns += [re.compile(p) for p in VALIDATOR_EXTRA_REGEXES]
    return patterns
