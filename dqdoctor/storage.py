"""Shared, UTF-8 document loading and replace-on-success output files."""
from __future__ import annotations

import errno
import json
import os
import tempfile
import time
from pathlib import Path

import yaml


class _UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        return _unique_pairs(
            (self.construct_object(k, deep=deep), self.construct_object(v, deep=deep))
            for k, v in node.value
        )


def _unique_pairs(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError("duplicate mapping key")
        result[k] = v
    return result


def _retry_sharing_violation(operation):
    # Windows may deny both rename and open while another handle lacks
    # FILE_SHARE_DELETE. Bound total backoff to 315 ms per operation.
    for attempt in range(7):
        try:
            return operation()
        except PermissionError as exc:
            if os.name != "nt" or attempt == 6 or (
                getattr(exc, "winerror", None) not in (5, 32, 33) and exc.errno != errno.EACCES
            ):
                raise
            time.sleep(0.005 * (2**attempt))


def read_text(path: Path) -> str:
    return _retry_sharing_violation(lambda: path.read_text(encoding="utf-8-sig"))


def read_document(path: Path):
    """Reject duplicate keys. Parser errors must not echo document contents."""
    try:
        text = read_text(path)
        if path.suffix.lower() == ".json":
            return json.loads(text, object_pairs_hook=_unique_pairs)
        return yaml.load(text, Loader=_UniqueLoader)
    except (yaml.YAMLError, json.JSONDecodeError) as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark else getattr(exc, "lineno", None)
        location = f" at line {line}" if line else ""
        raise ValueError(f"Cannot parse {path}{location}") from None
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        detail = " (duplicate mapping key)" if str(exc) == "duplicate mapping key" else ""
        raise ValueError(f"Cannot parse {path}{detail}") from None


def atomic_write(path: Path, content: str | bytes) -> Path:
    """Replace an output only after writing its entire content to a unique sibling."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = content.encode("utf-8") if isinstance(content, str) else content
    stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _retry_sharing_violation(lambda: temp.replace(path))
    finally:
        temp.unlink(missing_ok=True)
    return path


def check_paths(outputs: list[Path], inputs: list[Path | None]) -> None:
    """Prevent replacing input data or one report with another."""
    protected = {p.resolve() for p in inputs if p is not None}
    for output in outputs:
        target = output.resolve()
        if target in protected:
            raise ValueError(f"Output path conflicts with another file: {output}")
        if output.is_dir():
            raise ValueError(f"Output path is a directory: {output}")
        protected.add(target)
