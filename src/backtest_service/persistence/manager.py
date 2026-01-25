"""Utilities for persisting backtest artefacts to disk and object storage."""

from __future__ import annotations

import json
import mimetypes
import tarfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, MutableMapping, Protocol, Sequence

__all__ = ["PersistenceManager", "StorageClient"]


class StorageClient(Protocol):
    """Minimal protocol for object storage uploads."""

    async def upload_file(self, local_path: Path, remote_path: str) -> str:
        """Upload ``local_path`` and return a remote URL."""


@dataclass(slots=True)
class _ArtifactRecord:
    path: str
    size: int
    modified_at: datetime
    content_type: str | None
    download_url: str | None


class PersistenceManager:
    """Manage run directories, artefact exports and optional remote sync."""

    ORDERS_FILENAME = "orders.csv"
    ACCOUNT_FILENAME = "account_curve.csv"
    METRICS_FILENAME = "metrics.json"
    CONFIG_FILENAME = "config.json"
    LOG_ARCHIVE = "logs.tar.gz"

    def __init__(
        self,
        base_directory: Path | str,
        *,
        storage_client: StorageClient | None = None,
    ) -> None:
        self._base = Path(base_directory)
        self._base.mkdir(parents=True, exist_ok=True)
        self._storage = storage_client
        self._uploads: MutableMapping[str, MutableMapping[str, str]] = {}

    def run_directory(self, run_id: str) -> Path:
        return self._base / self._safe_identifier(run_id)

    async def create_run_directory(
        self, run_id: str, config: Mapping[str, object]
    ) -> Path:
        directory = self.run_directory(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        config_path = directory / self.CONFIG_FILENAME
        with config_path.open("w", encoding="utf-8") as handle:
            json.dump(config, handle, ensure_ascii=False, indent=2, sort_keys=True)
        return directory

    async def write_orders_csv(
        self, run_id: str, fills: Sequence[Mapping[str, object]]
    ) -> Path:
        directory = self.run_directory(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        columns = [
            "run_id",
            "order_id",
            "symbol",
            "side",
            "quantity",
            "price",
            "fee",
            "slippage",
            "timestamp",
            "pnl",
        ]
        path = directory / self.ORDERS_FILENAME
        with path.open("w", encoding="utf-8", newline="") as handle:
            import csv

            writer = csv.writer(handle)
            writer.writerow(columns)
            for row in fills:
                writer.writerow(
                    [
                        self._stringify(run_id),
                        self._stringify(row.get("order_id")),
                        self._stringify(row.get("symbol")),
                        self._stringify(row.get("side")),
                        self._stringify(row.get("quantity")),
                        self._stringify(row.get("price")),
                        self._stringify(row.get("fee")),
                        self._stringify(row.get("slippage")),
                        self._stringify(row.get("timestamp")),
                        self._stringify(row.get("pnl")),
                    ]
                )
        return path

    async def write_account_curve(
        self, run_id: str, samples: Sequence[Mapping[str, object]]
    ) -> Path:
        directory = self.run_directory(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        columns = [
            "timestamp",
            "equity",
            "cash",
            "market_value",
            "realized_pnl",
            "unrealized_pnl",
            "total_pnl",
            "fees_paid",
        ]
        path = directory / self.ACCOUNT_FILENAME
        with path.open("w", encoding="utf-8", newline="") as handle:
            import csv

            writer = csv.writer(handle)
            writer.writerow(columns)
            for row in samples:
                writer.writerow([self._stringify(row.get(column)) for column in columns])
        return path

    async def write_metrics_json(
        self, run_id: str, metrics: Mapping[str, object]
    ) -> Path:
        directory = self.run_directory(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / self.METRICS_FILENAME
        with path.open("w", encoding="utf-8") as handle:
            json.dump(metrics, handle, ensure_ascii=False, indent=2, sort_keys=True)
        return path

    async def archive_logs(
        self, run_id: str, log_files: Sequence[Path]
    ) -> Path:
        directory = self.run_directory(run_id)
        directory.mkdir(parents=True, exist_ok=True)
        archive_path = directory / self.LOG_ARCHIVE
        with tarfile.open(archive_path, "w:gz") as archive:
            for log_file in log_files:
                if not log_file.exists() or not log_file.is_file():
                    continue
                archive.add(log_file, arcname=log_file.name)
        return archive_path

    async def sync_to_object_storage(self, run_id: str) -> Sequence[str]:
        if self._storage is None:
            return []
        directory = self.run_directory(run_id)
        if not directory.exists():
            return []
        uploads: MutableMapping[str, str] = {}
        for file_path in sorted(directory.rglob("*")):
            if not file_path.is_file():
                continue
            relative = file_path.relative_to(directory).as_posix()
            remote_path = f"{self._safe_identifier(run_id)}/{relative}"
            url = await self._storage.upload_file(file_path, remote_path)
            uploads[relative] = url
        self._uploads[self._safe_identifier(run_id)] = uploads
        return list(uploads.values())

    def list_artifacts(self, run_id: str) -> list[Mapping[str, object]]:
        directory = self.run_directory(run_id)
        if not directory.exists():
            return []
        manifest = self._uploads.get(self._safe_identifier(run_id), {})
        records: list[_ArtifactRecord] = []
        for file_path in sorted(directory.rglob("*")):
            if not file_path.is_file():
                continue
            relative = file_path.relative_to(directory).as_posix()
            stat = file_path.stat()
            modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
            content_type, _ = mimetypes.guess_type(file_path.name)
            records.append(
                _ArtifactRecord(
                    path=relative,
                    size=stat.st_size,
                    modified_at=modified,
                    content_type=content_type,
                    download_url=manifest.get(relative),
                )
            )
        return [
            {
                "path": record.path,
                "size": record.size,
                "modified_at": record.modified_at,
                "content_type": record.content_type,
                "download_url": record.download_url,
            }
            for record in records
        ]

    async def delete_artifacts(self, run_id: str) -> None:
        directory = self.run_directory(run_id)
        if not directory.exists():
            return
        
        # Helper to remove directory recursively
        import shutil
        try:
            shutil.rmtree(directory)
        except OSError:
            # If shutil fails, try to just clear known files (fallback) or log warning
            # For now, we assume standard fs permissions
            pass

    def _safe_identifier(self, run_id: str) -> str:
        return self._safe_identifier_static(run_id)

    @staticmethod
    def _safe_identifier_static(value: str) -> str:
        if isinstance(value, (int, float)):
            return str(value)
        if isinstance(value, datetime):
            timestamp = value
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=timezone.utc)
            return timestamp.astimezone(timezone.utc).isoformat()
        if value is None:
            return ""
        return str(value)

    @staticmethod
    def _safe_identifier(value: str) -> str:
        sanitized = "".join(
            ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in str(value)
        )
        sanitized = sanitized.strip("-") or "run"
        return sanitized[:128]
