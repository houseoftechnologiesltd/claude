"""File-based kill switch.

A file on disk, not a config flag or an API call, because the person who needs
to stop the bot at 3am should be able to do it with ``touch`` over SSH while
the process keeps running. Checked before every single order.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)


class KillSwitch:
    def __init__(self, path: str):
        self.path = Path(path)

    @property
    def engaged(self) -> bool:
        return self.path.exists()

    def reason(self) -> str:
        if not self.engaged:
            return ""
        try:
            text = self.path.read_text().strip()
        except OSError:
            text = ""
        return text or "kill switch file present"

    def engage(self, reason: str) -> None:
        try:
            self.path.write_text(reason)
            log.critical("KILL SWITCH ENGAGED: %s", reason)
        except OSError as exc:  # pragma: no cover
            log.critical("could not write kill switch file: %s", exc)

    def release(self) -> None:
        try:
            self.path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass
