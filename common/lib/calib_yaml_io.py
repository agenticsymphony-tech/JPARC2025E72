"""Safe YAML reads and atomic publication for shared calibration sessions."""
import os
import tempfile
import time
from pathlib import Path

import yaml


#_____________________________________________________________________________
def write_text_atomic(path, text):
    """Write complete UTF-8 text beside its destination and publish it by rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing_mode = path.stat().st_mode & 0o777
    except OSError:
        existing_mode = None

    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", delete=False,
        ) as stream:
            staged = Path(stream.name)
            stream.write(str(text))
            stream.flush()
            os.fsync(stream.fileno())
        if existing_mode is not None:
            staged.chmod(existing_mode)
        os.replace(staged, path)
    finally:
        if staged is not None and staged.exists():
            staged.unlink()
    return path


#_____________________________________________________________________________
def write_yaml_atomic(path, document):
    """Write YAML beside its destination and publish it with one rename."""
    text = yaml.safe_dump(
        document, sort_keys=False, default_flow_style=False, allow_unicode=True,
    )
    return write_text_atomic(path, text)


#_____________________________________________________________________________
def read_yaml_retry(path, *, require_mapping=False, attempts=3, delay_s=0.05):
    """Retry transient empty/partial YAML reads during concurrent publication."""
    path = Path(path)
    last_exception = None
    document = None
    for attempt in range(max(1, int(attempts))):
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
            last_exception = None
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            last_exception = exc
        else:
            if not require_mapping or isinstance(document, dict):
                return document
        if attempt + 1 < max(1, int(attempts)):
            time.sleep(max(0.0, float(delay_s)))

    if last_exception is not None:
        raise last_exception
    return document
