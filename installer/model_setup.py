"""Install the official Beat This! checkpoint into the existing model cache."""

import ctypes
import hashlib
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.request import urlopen

URL = "https://cloud.cp.jku.at/public.php/dav/files/7ik4RrBKTS273gp/final0.ckpt"
DIGEST = "8c328b45f59d8dd3dff219253ff6a8d6482be57d0133a29140e2febbf8eb8331"
MODEL = Path.home() / ".cache/torch/hub/checkpoints/beat_this-final0.ckpt"


def verified(path):
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest() == DIGEST


def install():
    if verified(MODEL):
        return
    MODEL.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=MODEL.parent) as directory:
        partial = Path(directory) / MODEL.name
        with urlopen(URL, timeout=30) as response, partial.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        if not verified(partial):
            raise ValueError("The model did not match the RoomSync release checksum.")
        partial.replace(MODEL)


if __name__ == "__main__":
    quiet = "--quiet" in sys.argv
    try:
        install()
    except (OSError, ValueError) as error:
        if not quiet:
            ctypes.windll.user32.MessageBoxW(
                None, f"Model setup failed. Try again later.\n\n{error}", "RoomSync model setup", 0x10
            )
        raise SystemExit(1) from error
    if not quiet:
        ctypes.windll.user32.MessageBoxW(None, "Beat This! is ready.", "RoomSync model setup", 0x40)
