"""Process-shared v1.1 request state for a resourcectl backend on Unix."""

import fcntl
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


class SwitchBusy(Exception):
    """A different process holds the switch lock."""


def write_json_atomic(path, document):
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(document, stream, allow_nan=False)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class RequestSnapshot:
    def __init__(self, path):
        self.path = Path(path)
        self.lock_path = self.path.with_suffix(".lock")

    def _read(self):
        try:
            with self.path.open(encoding="utf-8") as stream:
                return json.load(stream)
        except FileNotFoundError:
            return {"in_flight_request_id": None, "last_switch_result": None}

    def read(self):
        snapshot = self._read()
        if snapshot["in_flight_request_id"] is None:
            return snapshot

        # Check the writer without waiting behind its operation. If no writer
        # remains, the unfinished request has no verified terminal result.
        with self.lock_path.open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return snapshot
            snapshot = self._read()
            return dict(snapshot, in_flight_request_id=None)

    def execute(self, request_id, action, *, prepare=None):
        """Run an accepted switch and publish its returned v1.1 response."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.lock_path.open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise SwitchBusy from error

            if prepare is not None:
                prepare()
            idle = dict(self._read(), in_flight_request_id=None)
            write_json_atomic(self.path, dict(idle, in_flight_request_id=request_id))
            try:
                result = action()
                if (
                    result.get("schema_version") != "1.1"
                    or result.get("request_id") != request_id
                    or type(result.get("ok")) is not bool
                ):
                    raise ValueError("Invalid terminal switch response")
            except BaseException:
                write_json_atomic(self.path, idle)
                raise

            write_json_atomic(self.path, dict(idle, last_switch_result=result))
            return result
