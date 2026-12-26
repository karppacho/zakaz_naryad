import os
from pathlib import Path

import pytest


def pytest_runtest_setup(item):
    for marker, flag in (("chrome", "ZAKAZ_RUN_BROWSER_CHECK"),
                         ("contract_edge", "ZAKAZ_RUN_CONTRACT_EDGE")):
        if item.get_closest_marker(marker) and os.environ.get(flag) != "1":
            pytest.skip(f"Set {flag}=1 to run these browser checks")


@pytest.fixture
def create_symlink():
    """Only Windows accounts with the required privilege can create symlinks."""
    def create(link: Path, target: Path, *, target_is_directory: bool = False):
        try:
            link.symlink_to(target, target_is_directory=target_is_directory)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                pytest.skip("Windows account lacks permission to create symbolic links")
            raise

    return create
