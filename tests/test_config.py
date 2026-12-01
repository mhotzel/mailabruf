import pytest

from mailabruf.config import ConfigError, load_config

ACCOUNT = """
host = "imap.strato.de"
username = "info@example.de"
password = "secret"
"""


def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


def test_defaults_and_target_dir_from_global_config(tmp_path):
    write(tmp_path / "config.toml", '[defaults]\ntarget_dir = "archive"\nstate_dir = "/tmp/st"\n')
    write(tmp_path / "accounts" / "strato.toml", ACCOUNT)

    config = load_config(tmp_path)

    account = config.accounts["strato"]
    assert account.port == 993 and account.ssl and not account.starttls
    assert account.target_dir == tmp_path / "archive" / "strato"
    assert str(config.state_dir) == "/tmp/st"
    assert config.warnings == []
    assert config.select() == [account]


def test_account_target_dir_and_starttls(tmp_path):
    write(
        tmp_path / "accounts" / "a.toml",
        ACCOUNT + 'target_dir = "~/Mail"\nssl = false\nstarttls = true\nenabled = false\n',
    )
    config = load_config(tmp_path)
    account = config.accounts["a"]
    assert account.port == 143
    assert not account.target_dir.is_relative_to(tmp_path)
    assert config.select() == []
    assert config.select(["a"]) == [account]


@pytest.mark.parametrize(
    "extra, message",
    [
        ("", "target_dir"),
        ('target_dir = "x"\nprot = 1\n', "unknown key"),
        ('target_dir = "x"\nport = "993"\n', "'port' must be"),
        ('target_dir = "x"\nstarttls = true\n', "mutually exclusive"),
        ('target_dir = "x"\nssl = false\n', "unencrypted"),
    ],
)
def test_invalid_account(tmp_path, extra, message):
    write(tmp_path / "accounts" / "a.toml", ACCOUNT + extra)
    with pytest.raises(ConfigError, match=message):
        load_config(tmp_path)


def test_missing_password(tmp_path):
    write(tmp_path / "accounts" / "a.toml", 'host = "h"\nusername = "u"\ntarget_dir = "x"\n')
    with pytest.raises(ConfigError, match="password"):
        load_config(tmp_path)


def test_no_accounts(tmp_path):
    with pytest.raises(ConfigError, match="no account files"):
        load_config(tmp_path)


def test_permission_warning(tmp_path):
    write(tmp_path / "accounts" / "a.toml", ACCOUNT + 'target_dir = "x"\n', mode=0o644)
    config = load_config(tmp_path)
    assert "chmod 600" in config.warnings[0]


CREDENTIALS = 'username = "info@example.de"\npassword = "secret"\n'
ACCOUNT_WITHOUT_CREDENTIALS = 'host = "imap.strato.de"\ntarget_dir = "x"\n'


def test_credentials_file(tmp_path):
    write(tmp_path / "accounts" / "a.toml", ACCOUNT_WITHOUT_CREDENTIALS, mode=0o644)
    write(tmp_path / "credentials" / "a.toml", CREDENTIALS)
    config = load_config(tmp_path)
    account = config.accounts["a"]
    assert (account.username, account.password) == ("info@example.de", "secret")
    assert config.warnings == []


def test_credentials_file_readable_by_others_is_rejected(tmp_path):
    write(tmp_path / "accounts" / "a.toml", ACCOUNT_WITHOUT_CREDENTIALS)
    write(tmp_path / "credentials" / "a.toml", CREDENTIALS, mode=0o640)
    with pytest.raises(ConfigError, match="chmod 600"):
        load_config(tmp_path)


def test_credentials_in_both_files_is_rejected(tmp_path):
    write(tmp_path / "accounts" / "a.toml", ACCOUNT + 'target_dir = "x"\n')
    write(tmp_path / "credentials" / "a.toml", 'password = "other"\n')
    with pytest.raises(ConfigError, match="'password' is set in both"):
        load_config(tmp_path)


def test_credentials_file_unknown_key(tmp_path):
    write(tmp_path / "accounts" / "a.toml", ACCOUNT_WITHOUT_CREDENTIALS)
    write(tmp_path / "credentials" / "a.toml", CREDENTIALS + 'host = "x"\n')
    with pytest.raises(ConfigError, match="unknown key"):
        load_config(tmp_path)


def test_unknown_account_selected(tmp_path):
    write(tmp_path / "accounts" / "a.toml", ACCOUNT + 'target_dir = "x"\n')
    with pytest.raises(ConfigError, match="unknown account"):
        load_config(tmp_path).select(["b"])
