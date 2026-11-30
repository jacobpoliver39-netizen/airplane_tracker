import pytest

from run_servers import load_env_file


def write_env(tmp_path, text):
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_env_file_reads_key_value_lines(tmp_path):
    path = write_env(tmp_path, "JACOBSKY_API_KEY=abc\nJACOBSKY_POLL_INTERVAL=20\n")
    environ = {}

    load_env_file(path, environ)

    assert environ == {"JACOBSKY_API_KEY": "abc", "JACOBSKY_POLL_INTERVAL": "20"}


def test_load_env_file_does_not_override_existing_variables(tmp_path):
    path = write_env(tmp_path, "JACOBSKY_API_KEY=from-file\n")
    environ = {"JACOBSKY_API_KEY": "from-shell"}

    load_env_file(path, environ)

    assert environ == {"JACOBSKY_API_KEY": "from-shell"}


def test_load_env_file_skips_comments_and_strips_export_and_quotes(tmp_path):
    path = write_env(
        tmp_path,
        "# a comment\n"
        "\n"
        "export OPENSKY_CLIENT_ID=\"my id\"\n"
        "OPENSKY_CLIENT_SECRET='s=e#cret'\n"
        "EMPTY=\n",
    )
    environ = {}

    load_env_file(path, environ)

    assert environ == {
        "OPENSKY_CLIENT_ID": "my id",
        "OPENSKY_CLIENT_SECRET": "s=e#cret",
        "EMPTY": "",
    }


def test_load_env_file_ignores_missing_file(tmp_path):
    environ = {}

    load_env_file(tmp_path / "missing.env", environ)

    assert environ == {}


@pytest.mark.parametrize("line", ["JUST_A_NAME", "BAD NAME=x", "=value"])
def test_load_env_file_rejects_malformed_lines(tmp_path, line):
    path = write_env(tmp_path, f"OK=1\n{line}\n")

    with pytest.raises(ValueError, match=r"\.env:2"):
        load_env_file(path, {})
