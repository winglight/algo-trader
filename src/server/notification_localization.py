"""Localized content builders for system notifications."""

from __future__ import annotations

from datetime import datetime
from typing import Any


def build_service_restart_content(
    *, service_name: str, succeeded: bool, occurred_at: datetime, reason: str, error: str | None = None
) -> dict[str, dict[str, str]]:
    zh_status = "已完成" if succeeded else "未完成"
    en_status = "completed" if succeeded else "failed"
    zh_message = (
        f"{service_name} 服务重启{zh_status}。"
        "此通知仅表示本地研究、回测、模拟或 paper 交易环境的服务状态变化。"
        f"时间：{occurred_at.isoformat()}。原因：{reason}"
    )
    en_message = (
        f"The {service_name} service restart {en_status}. "
        "This notification only indicates a service status change in the local research, "
        "backtesting, simulation, or paper-trading environment. "
        f"Time: {occurred_at.isoformat()}. Reason: {reason}"
    )
    if error:
        zh_message = f"{zh_message}。错误：{error}"
        en_message = f"{en_message}. Error: {error}"
    return {
        "zh": {"title": "服务重启通知", "message": zh_message},
        "en": {"title": "Service Restart Notification", "message": en_message},
    }


def build_ib_gateway_restart_content(
    *, succeeded: bool, occurred_at: datetime, reason: str, error: str | None = None
) -> dict[str, dict[str, str]]:
    zh_status = "已完成" if succeeded else "未完成"
    en_status = "completed" if succeeded else "failed"
    zh_message = (
        f"IB Gateway 连接组件重启{zh_status}。"
        "此通知仅表示本地研究/paper 交易连接环境状态变化，不代表任何真实账户交易或资金管理动作。"
        f"时间：{occurred_at.isoformat()}。原因：{reason}"
    )
    en_message = (
        f"The IB Gateway connection component restart {en_status}. "
        "This notification only indicates a status change in the local research/paper-trading "
        "connection environment and does not represent any live-account trade or fund-management action. "
        f"Time: {occurred_at.isoformat()}. Reason: {reason}"
    )
    if error:
        zh_message = f"{zh_message}。错误：{error}"
        en_message = f"{en_message}. Error: {error}"
    return {
        "zh": {"title": "IB Gateway 连接组件通知", "message": zh_message},
        "en": {"title": "IB Gateway Connection Notification", "message": en_message},
    }


def attach_localized_content(
    metadata: dict[str, Any], content: dict[str, dict[str, str]]
) -> dict[str, Any]:
    return {**metadata, "localized_content": content}


def infer_legacy_localized_content(
    *, title: str | None, message: str, metadata: dict[str, Any]
) -> dict[str, dict[str, str]] | None:
    """Build English UI content for system records created before localization was added."""

    existing = metadata.get("localized_content")
    if isinstance(existing, dict):
        return existing
    service = str(metadata.get("service") or "").strip()
    action = str(metadata.get("action") or "").strip()
    reason = str(metadata.get("reason") or "unknown").strip()
    status = str(metadata.get("status") or "").strip().lower()
    error = metadata.get("error") or metadata.get("detail")

    if title == "市场数据恢复通知" and service == "market_data":
        action_en = {
            "ib_restart": "an IB Gateway restart",
            "service_restart": "a market-data service restart",
        }.get(action, action or "recovery escalation")
        reason_en = {
            "ib_market_data_recovery": "IB market-data recovery",
            "persistent_stream_stale": "the market-data stream remained stale",
            "stream_restart_exhausted": "the stream did not recover after resubscription",
        }.get(reason, reason)
        parts = [f"market-data automatic recovery escalated to {action_en}", f"Reason: {reason_en}"]
        if metadata.get("symbol"):
            parts.append(f"Symbol: {metadata['symbol']}")
        if metadata.get("stream"):
            parts.append(f"Stream: {metadata['stream']}")
        return {
            "zh": {"title": title, "message": message},
            "en": {"title": "Market Data Recovery Notification", "message": ". ".join(parts) + "."},
        }

    if title in {"服务重启通知", "IB Gateway 重启通知", "IB Gateway 连接组件通知"}:
        succeeded = status == "succeeded"
        subject = "IB Gateway" if title != "服务重启通知" else (service or "service")
        en_message = f"The {subject} restart {'completed' if succeeded else 'failed'}. Reason: {reason}"
        if error and not succeeded:
            en_message = f"{en_message}. Error: {error}"
        en_title = "IB Gateway Restart Notification" if title != "服务重启通知" else "Service Restart Notification"
        return {
            "zh": {"title": title, "message": message},
            "en": {"title": en_title, "message": en_message},
        }
    return None
