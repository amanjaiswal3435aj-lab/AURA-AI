import json

import pytest
from pydantic import ValidationError

from aura.core.config import Settings


@pytest.mark.parametrize(
    "filename",
    [
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CON.txt",
        "NUL.db",
        "COM1",
        "COM9.log",
        "LPT1",
        "LPT9.db",
        "CONIN$",
        "CONOUT$",
        "COM¹.txt",
        "LPT³.db",
        "file:stream.db",
        "bad?.db",
        "bad*.db",
        "bad<name.db",
        "bad>name.db",
        'bad"name.db',
        "bad|name.db",
        "trailing.",
        "bad\x01.db",
    ],
)
def test_rejects_unsafe_windows_database_filenames(filename):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_filename=filename)


@pytest.mark.parametrize(
    "filename",
    [
        "aura.db",
        "aura-data_2026.db",
        "report.final.sqlite3",
        "CONSOLE.db",
        "COM10.db",
        "LPT10.db",
    ],
)
def test_accepts_valid_database_filenames(filename):
    settings = Settings(
        _env_file=None,
        database_filename=filename,
    )

    assert settings.database_filename == filename


def test_approved_directories_accept_valid_json_paths(tmp_path):
    first = tmp_path / "one"
    second = tmp_path / "two"

    encoded = json.dumps([str(first), str(second)])

    settings = Settings(
        _env_file=None,
        agent_approved_directories=encoded,
    )

    assert settings.agent_approved_directories == (
        first.resolve(),
        second.resolve(),
    )


def test_database_path_remains_inside_data_directory(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        database_filename="aura.db",
    )

    assert settings.to_database_config().db_path == (tmp_path.resolve() / "aura.db")
