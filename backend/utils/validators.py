"""Input validation helpers."""
import os
import re
import uuid
from werkzeug.utils import secure_filename

ALLOWED_EXTENSIONS = {"csv", "xlsx", "xls"}

DATASET_TOO_LARGE_MESSAGE = (
    "This dataset is too large for this server. Please use a smaller file or the local version."
)


class DatasetTooLargeError(ValueError):
    """Raised when an uploaded dataset exceeds configured row/cell or memory limits."""

    def __init__(self, message: str = DATASET_TOO_LARGE_MESSAGE):
        super().__init__(message)
        self.status_code = 413


def allowed_file(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def safe_filename(filename: str) -> str:
    return secure_filename(filename)


def validate_session(session_id: str) -> bool:
    try:
        uuid.UUID(session_id)
        return True
    except (ValueError, AttributeError):
        return False
