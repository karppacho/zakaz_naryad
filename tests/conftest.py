from pathlib import Path

import pytest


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
