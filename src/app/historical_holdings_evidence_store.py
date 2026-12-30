"""Immutable content-addressed local store for user-submitted historical holdings evidence."""
from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping, Optional

from src import config
from src.domain.nav.holdings_evidence import (
    HoldingsEvidenceError,
    validate_historical_holdings_evidence_payload,
)
from src.process_lock import host_quiesce_shared, resolve_quiesce_data_dir


_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


class HistoricalHoldingsEvidenceStore:
    """Save, list, and validate immutable ``mino.historical_holdings_evidence.v1`` artifacts."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root is not None else (config.get_data_dir() / "historical_holdings_evidence")

    def _path(self, *, account: str, digest: str) -> Path:
        if not account or account in {".", ".."} or "/" in account or "\\" in account:
            raise HoldingsEvidenceError("invalid_account", f"invalid account directory: {account!r}")
        if not _DIGEST_RE.fullmatch(digest):
            raise HoldingsEvidenceError("invalid_digest", f"invalid artifact digest: {digest!r}")
        return self.root / account / f"{digest}.json"

    def prepare(
        self,
        payload: Mapping[str, Any],
        *,
        expected_account: Optional[str] = None,
    ) -> dict[str, Any]:
        """Validate submission without writing to disk (supports --dry-run preview)."""
        artifact = validate_historical_holdings_evidence_payload(
            payload,
            expected_account=expected_account,
        )
        return {
            "account": artifact["account"],
            "mode": artifact["mode"],
            "artifact_digest": artifact["artifact_digest"],
            "artifact": artifact,
            "path": str(self._path(account=artifact["account"], digest=artifact["artifact_digest"])),
        }

    def save(self, prepared: Mapping[str, Any]) -> dict[str, Any]:
        """Atomically persist validated artifact with 0600 permissions and fsync."""
        raw_artifact = prepared.get("artifact")
        if not isinstance(raw_artifact, Mapping):
            raise HoldingsEvidenceError("invalid_prepared", "prepared payload missing artifact")
        artifact = validate_historical_holdings_evidence_payload(raw_artifact)
        account = artifact["account"]
        digest = artifact["artifact_digest"]
        path = self._path(account=account, digest=digest)
        encoded = json.dumps(
            artifact,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        with host_quiesce_shared(data_dir=resolve_quiesce_data_dir(self.root.parent)):
            path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                existing = path.read_bytes()
                if existing != encoded:
                    raise HoldingsEvidenceError("digest_collision", "historical holdings evidence digest collision")
            else:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(encoded)
                    handle.flush()
                    os.fsync(handle.fileno())
                dir_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        return {
            "account": account,
            "mode": artifact["mode"],
            "artifact_digest": digest,
            "path": str(path),
        }

    @classmethod
    def validate_file(
        cls,
        file_path: Path,
        *,
        expected_account: Optional[str] = None,
        expected_digest: Optional[str] = None,
    ) -> dict[str, Any]:
        payload = json.loads(Path(file_path).read_text(encoding="utf-8"))
        artifact = validate_historical_holdings_evidence_payload(
            payload,
            expected_account=expected_account,
        )
        if expected_digest is not None and artifact["artifact_digest"] != expected_digest:
            raise HoldingsEvidenceError(
                "digest_mismatch",
                f"artifact digest mismatch: expected={expected_digest}, actual={artifact['artifact_digest']}",
            )
        return artifact

    def list_for_account(self, account: str) -> list[dict[str, Any]]:
        acct_dir = self.root / account
        if not acct_dir.is_dir():
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(acct_dir.glob("*.json")):
            digest = path.stem
            artifact = self.validate_file(path, expected_account=account, expected_digest=digest)
            out.append(artifact)
        return out

    def find_candidates_for_date(self, account: str, target_date: date) -> list[dict[str, Any]]:
        """Return matching submitted evidence artifacts for ``target_date`` (dated_full_snapshot first)."""
        day_str = target_date.isoformat()
        snapshots: list[dict[str, Any]] = []
        declarations: list[dict[str, Any]] = []
        for art in self.list_for_account(account):
            if art["mode"] == "dated_full_snapshot" and art["as_of"] == day_str:
                snapshots.append(art)
            elif (
                art["mode"] == "window_change_declaration"
                and art["base_snapshot_date"] < day_str <= art["end_date"]
            ):
                declarations.append(art)
        # Prefer exact dated_full_snapshot first, then most recent attested declaration.
        snapshots.sort(key=lambda a: str(a.get("attested_at") or ""), reverse=True)
        declarations.sort(key=lambda a: (str(a.get("base_snapshot_date") or ""), str(a.get("attested_at") or "")), reverse=True)
        return snapshots + declarations
