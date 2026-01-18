"""Convert optimizer task results back to the legacy field layout.

This helper is intended for rollback scenarios where downstream
integrations (for example reporting jobs or SQL imports) still expect the
previous result schema.  The script accepts JSON input that follows the
new structure and emits dictionaries using legacy keys so that the
payload can be re-ingested without code changes.

Usage examples::

    # Convert a batch of results from a file and write to stdout.
    python scripts/maintenance/convert_task_results_to_legacy.py \
        --input ./data/new_results.json

    # Convert and persist the legacy payload to a new file.
    python scripts/maintenance/convert_task_results_to_legacy.py \
        --input ./data/new_results.json --output ./data/legacy.json

    # Read from stdin and write to stdout.
    cat payload.json | python scripts/maintenance/convert_task_results_to_legacy.py

The script purposely relies only on the standard library so that it can
be executed from bastion hosts or ephemeral maintenance containers where
the normal project dependencies are not installed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final


DEFAULT_FIELD_MAPPING: Final[dict[str, Sequence[str]]] = {
    # Identifiers
    "task_id": ("task_id", "taskId", "id"),
    "job_id": ("legacy_job_id", "job_id", "jobId"),
    # Status & lifecycle
    "status": ("status", "state"),
    "queued_at": ("queued_at", "timestamps.queued_at", "timestamps.queue"),
    "started_at": (
        "started_at",
        "timestamps.started_at",
        "timestamps.start",
        "timestamps.started",
    ),
    "completed_at": (
        "completed_at",
        "timestamps.completed_at",
        "timestamps.finish",
        "timestamps.finished",
    ),
    # Result payload
    "result_summary": (
        "result.summary",
        "payload.summary",
        "summary",
    ),
    "best_parameters": (
        "result.best_parameters",
        "payload.bestParameters",
        "result.parameters",
        "best_parameters",
    ),
    "metrics": (
        "result.metrics",
        "metrics",
        "payload.metrics",
    ),
    "samples": ("result.samples", "payload.samples", "samples"),
    "error": ("error", "result.error", "payload.error"),
}


@dataclass(frozen=True)
class ConversionConfig:
    """Runtime configuration for the conversion process."""

    field_mapping: Mapping[str, Sequence[str]]

    @classmethod
    def from_json(cls, mapping_path: str | None) -> "ConversionConfig":
        if mapping_path is None:
            return cls(field_mapping=DEFAULT_FIELD_MAPPING)
        try:
            with open(mapping_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except OSError as exc:  # pragma: no cover - defensive
            raise SystemExit(f"无法读取映射文件 {mapping_path}: {exc}") from exc
        except json.JSONDecodeError as exc:  # pragma: no cover - defensive
            raise SystemExit(
                f"映射文件 {mapping_path} 不是合法的 JSON: {exc}"
            ) from exc
        if not isinstance(data, Mapping):
            raise SystemExit("映射文件内容必须是 JSON 对象（字典）")
        parsed: dict[str, Sequence[str]] = {}
        for key, value in data.items():
            if isinstance(value, str):
                parsed[key] = (value,)
            elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
                parsed[key] = tuple(str(item) for item in value)
            else:
                raise SystemExit(
                    f"映射字段 {key!r} 的值必须是字符串或字符串数组，实际为 {type(value)!r}"
                )
        return cls(field_mapping=parsed)


def _extract_path_value(payload: Mapping[str, Any], dotted_path: str) -> Any:
    """Retrieve a nested value using dotted-path notation."""

    current: Any = payload
    for part in dotted_path.split("."):
        if current is None:
            return None
        if isinstance(current, Mapping):
            current = current.get(part)
        elif isinstance(current, Sequence) and part.isdigit():
            index = int(part)
            if 0 <= index < len(current):
                current = current[index]
            else:
                return None
        else:
            return None
    return current


def _normalise_record(
    record: Mapping[str, Any],
    *,
    config: ConversionConfig,
) -> dict[str, Any]:
    """Convert a single record into the legacy schema."""

    legacy_payload: dict[str, Any] = {"raw_payload": deepcopy(record)}
    for legacy_field, candidates in config.field_mapping.items():
        value: Any | None = None
        for candidate in candidates:
            value = _extract_path_value(record, candidate)
            if value is not None:
                break
        legacy_payload[legacy_field] = value

    legacy_payload.setdefault("metadata", record.get("metadata", {}))

    # Derive duration if timestamps are available.
    started_at = legacy_payload.get("started_at")
    completed_at = legacy_payload.get("completed_at")
    try:
        if isinstance(started_at, str) and isinstance(completed_at, str):
            start_dt = datetime.fromisoformat(started_at)
            end_dt = datetime.fromisoformat(completed_at)
            legacy_payload["duration_seconds"] = max(
                0.0, (end_dt - start_dt).total_seconds()
            )
    except ValueError:
        # Ignore unparsable timestamps – consumers still get the raw strings.
        pass

    # Ensure dict defaults for commonly consumed fields.
    for key in ("result_summary", "best_parameters", "metrics"):
        if legacy_payload[key] is None:
            legacy_payload[key] = {}

    return legacy_payload


def _load_input(path: str | None) -> Iterable[Mapping[str, Any]]:
    """Load JSON objects from a file or stdin."""

    try:
        if path:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        else:
            payload = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"无法解析输入 JSON 数据: {exc}") from exc
    except OSError as exc:  # pragma: no cover - defensive
        raise SystemExit(f"无法读取输入文件 {path}: {exc}") from exc

    if isinstance(payload, Mapping):
        return [payload]
    if isinstance(payload, list):
        if all(isinstance(item, Mapping) for item in payload):
            return payload  # type: ignore[return-value]
        raise SystemExit("输入数组中的元素必须全部是对象 (dict)")
    raise SystemExit("输入必须是对象或对象数组")


def _dump_output(records: Iterable[Mapping[str, Any]], *, output_path: str | None) -> None:
    """Write converted records to disk or stdout."""

    serialisable = list(records)
    try:
        if output_path:
            with open(output_path, "w", encoding="utf-8") as handle:
                json.dump(serialisable, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
        else:
            json.dump(serialisable, sys.stdout, ensure_ascii=False, indent=2)
            sys.stdout.write("\n")
    except OSError as exc:  # pragma: no cover - defensive
        raise SystemExit(f"无法写入输出文件 {output_path}: {exc}") from exc


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="将新任务结果转换为旧版字段结构，便于紧急回滚时使用。"
    )
    parser.add_argument(
        "--input",
        dest="input_path",
        help="包含新结果结构的 JSON 文件。不提供时从 stdin 读取。",
    )
    parser.add_argument(
        "--output",
        dest="output_path",
        help="将转换结果写入的文件路径。缺省时输出到 stdout。",
    )
    parser.add_argument(
        "--mapping",
        dest="mapping_path",
        help="自定义字段映射 JSON 文件。缺省时使用脚本内置映射。",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    config = ConversionConfig.from_json(args.mapping_path)
    raw_records = _load_input(args.input_path)
    converted = [_normalise_record(record, config=config) for record in raw_records]
    _dump_output(converted, output_path=args.output_path)
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())

