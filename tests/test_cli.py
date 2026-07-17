import pytest

from freeapi import __version__
from freeapi.cli import main


def test_global_version_flag(capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"freeapi {__version__}"
