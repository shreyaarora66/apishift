"""Nightly backups of our own database dumps."""
import shutil

ARCHIVE_FORMAT = "zip"


def backup(folder: str) -> str:
    return shutil.make_archive("/backups/db", ARCHIVE_FORMAT, folder)
