"""Private per-user Upstox credential storage for the local Linux client."""
import os
from pathlib import Path
import stat
import tempfile


def token_path():
    return Path.home() / ".config" / "quantdesk" / "upstox-token"


def access_token():
    override = os.environ.get("UPSTOX_ACCESS_TOKEN", "").strip()
    if override:
        return override
    path = token_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd) as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("Upstox credential file must be owner-only. Run results.py --save-token")
        return stream.read().strip()


def save_token(value):
    value = value.strip()
    if not value or any(c.isspace() for c in value):
        raise ValueError("Enter the token only, without spaces")
    path = token_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("Unsafe credential directory ownership or permissions")
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            stream.write(value+"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)
