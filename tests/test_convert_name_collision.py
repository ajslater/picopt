"""A conversion must not overwrite a file that already has the new name."""

import shutil
from collections.abc import Iterator
from tarfile import TarFile

import pytest

from picopt import PROGRAM_NAME, cli
from tests import CONTAINER_DIR, IMAGES_DIR, get_test_dir

__all__ = ()

TMP_ROOT = get_test_dir()
PNG_PATH = IMAGES_DIR / "test_png.png"
GIF_PATH = IMAGES_DIR / "test_gif.gif"
WEBP_PATH = IMAGES_DIR / "test_webp_lossy.webp"
PNG_MAGIC = b"\x89PNG"
WEBP_MAGIC = b"RIFF"


def _run(*args: str) -> None:
    cli.main((PROGRAM_NAME, "-r", *args, str(TMP_ROOT)))


class TestConvertNameCollision:
    """Converting keeps the original format when the new name is taken."""

    @pytest.fixture(autouse=True)
    def _setup_and_teardown(self) -> Iterator[None]:
        shutil.rmtree(TMP_ROOT, ignore_errors=True)
        TMP_ROOT.mkdir(parents=True)
        yield
        shutil.rmtree(TMP_ROOT, ignore_errors=True)

    def test_existing_file_kept(self) -> None:
        """logo.png beside logo.webp stays a PNG; logo.webp is untouched."""
        shutil.copy(PNG_PATH, TMP_ROOT / "logo.png")
        shutil.copy(WEBP_PATH, TMP_ROOT / "logo.webp")

        _run("-c", "WEBP")

        assert (TMP_ROOT / "logo.webp").read_bytes() == WEBP_PATH.read_bytes()
        png = (TMP_ROOT / "logo.png").read_bytes()
        assert png.startswith(PNG_MAGIC)
        assert len(png) < PNG_PATH.stat().st_size

    def test_two_files_same_target(self) -> None:
        """Only the first of icon.gif and icon.png becomes icon.webp."""
        shutil.copy(GIF_PATH, TMP_ROOT / "icon.gif")
        shutil.copy(PNG_PATH, TMP_ROOT / "icon.png")

        _run("-c", "WEBP")

        assert sorted(path.name for path in TMP_ROOT.iterdir()) == [
            "icon.png",
            "icon.webp",
        ]
        assert (TMP_ROOT / "icon.webp").read_bytes().startswith(WEBP_MAGIC)
        assert (TMP_ROOT / "icon.png").read_bytes().startswith(PNG_MAGIC)

    def test_existing_archive_kept(self) -> None:
        """book.tar beside book.zip stays a tar; book.zip is untouched."""
        zip_path = CONTAINER_DIR / "test_zip.zip"
        shutil.copy(CONTAINER_DIR / "test_tar.tar", TMP_ROOT / "book.tar")
        shutil.copy(zip_path, TMP_ROOT / "book.zip")

        _run("-x", "TAR", "-c", "ZIP")

        assert (TMP_ROOT / "book.zip").read_bytes() == zip_path.read_bytes()
        with TarFile(TMP_ROOT / "book.tar") as tf:
            assert tf.getnames()

    def test_archive_entries_unique(self) -> None:
        """Members of an archive don't convert onto each other's names."""
        tar_path = TMP_ROOT / "images.tar"
        with TarFile(tar_path, "w") as tf:
            tf.add(PNG_PATH, "logo.png")
            tf.add(WEBP_PATH, "logo.webp")
            tf.add(GIF_PATH, "icon.gif")
            tf.add(PNG_PATH, "icon.png")

        _run("-x", "TAR", "-c", "WEBP")

        with TarFile(tar_path) as tf:
            names = tf.getnames()
            assert sorted(names) == ["icon.png", "icon.webp", "logo.png", "logo.webp"]
            logo_webp = tf.extractfile("logo.webp")
            assert logo_webp
            assert logo_webp.read() == WEBP_PATH.read_bytes()
