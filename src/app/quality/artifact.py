from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from src import config

from src.domain.quality_artifact import EXACT_COST_POLICY_VERSION as EXACT_COST_POLICY_VERSION, read_quality_artifact


class QualityArtifactStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (config.peek_data_dir() / "quality" / "status.v1.json")

    def publish(self, payload: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f"{self.path.suffix}.tmp")
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self.path)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def read(self) -> dict[str, Any] | None:
        return read_quality_artifact(self.path)
