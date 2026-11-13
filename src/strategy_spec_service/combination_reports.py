"""Persistent combination identities; historical results never enter orders."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from decimal import Decimal
from uuid import uuid4

from .combination_scan_coverage import normalize_candidate_coverage
from .combination_comparison import day_metrics, compare_days

from ati_shared_sdk.common.execution_templates import RUN_TEMPLATE_DEFAULT
from fastapi import HTTPException
from ati_shared_sdk.common.screeners_api import ScreenersServiceResponseError, ScreenersServiceUnavailable


def dump(value):
    return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False, separators=(",", ":"))


class CombinationReports:
    def __init__(self, repository, service=None, *, screeners_client=None, request_headers=None, refresh_service=None):
        self.repo, self.service = repository, service
        self._screeners_client = screeners_client
        self._request_headers = request_headers or {}
        self._refresh_service = refresh_service

    async def ensure_schema(self):
        await self.repo.execute("""
            CREATE TABLE IF NOT EXISTS report_combinations (
                combo_id VARCHAR(64) PRIMARY KEY, local_scope VARCHAR(191) NOT NULL,
                screener_id VARCHAR(191) NOT NULL, package_id BIGINT UNSIGNED NOT NULL,
                version_id BIGINT UNSIGNED NOT NULL, screener_name VARCHAR(191) NOT NULL,
                strategy_name VARCHAR(191) NOT NULL, version_label VARCHAR(191) NOT NULL,
                snapshot_hash VARCHAR(64) NOT NULL, snapshot_json LONGTEXT NOT NULL,
                bundle_storage_json LONGTEXT NOT NULL, auto_update BOOLEAN NOT NULL DEFAULT 0,
                instrument_spec_policy VARCHAR(40) NOT NULL DEFAULT 'historical-only',
                history_start DATE NULL, revision BIGINT NOT NULL DEFAULT 1,
                created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                UNIQUE KEY uq_report_pair_version (local_scope, screener_id, package_id, version_id)
            )
        """)
        indexes = await self.repo.fetch_all("SHOW INDEX FROM report_combinations WHERE Key_name='uq_report_pair'")
        if indexes:
            # Atomic replacement preserves the old uniqueness until the new index exists.
            try:
                await self.repo.execute("ALTER TABLE report_combinations DROP INDEX uq_report_pair, ADD UNIQUE KEY uq_report_pair_version(local_scope,screener_id,package_id,version_id)")
            except Exception:
                if await self.repo.fetch_all("SHOW INDEX FROM report_combinations WHERE Key_name='uq_report_pair'"):
                    raise
        await self.repo._ensure_table_columns("report_combinations", {
            "instrument_spec_policy": "VARCHAR(40) NOT NULL DEFAULT 'historical-only'",
        })
        await self.repo.execute("""
            CREATE TABLE IF NOT EXISTS report_combination_days (
                combo_id VARCHAR(64) NOT NULL, session_date DATE NOT NULL,
                state VARCHAR(40) NOT NULL DEFAULT 'PENDING', reason VARCHAR(191) NULL,
                net_pnl DECIMAL(28,10) NULL, trade_count INT NULL,
                active_revision BIGINT NOT NULL DEFAULT 0,
                PRIMARY KEY(combo_id, session_date)
            )
        """)
        await self.repo.execute("""
            CREATE TABLE IF NOT EXISTS report_operations (
                operation_id VARCHAR(64) PRIMARY KEY, combo_id VARCHAR(64) NOT NULL,
                kind VARCHAR(32) NOT NULL, status VARCHAR(40) NOT NULL,
                input_hash VARCHAR(64) NOT NULL, error_code VARCHAR(191) NULL,
                created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                UNIQUE KEY uq_report_operation_input(combo_id, input_hash)
            )
        """)

    def screeners(self):
        if self._screeners_client is None:
            raise HTTPException(503, detail="Screeners service unavailable")
        return self._screeners_client

    async def _screeners_read(self, method, *args):
        try:
            return await getattr(self.screeners(), method)(*args, headers=self._request_headers)
        except ScreenersServiceResponseError as exc:
            if exc.status_code == 404:
                raise KeyError("screener_definition_not_found") from exc
            raise HTTPException(exc.status_code, detail="Screeners service request failed") from exc
        except ScreenersServiceUnavailable as exc:
            raise HTTPException(503, detail=str(exc)) from exc

    async def _availability(self, *, bundle=None, row=None):
        if self._refresh_service is None:
            return {"autoUpdateAvailable": False,
                    "autoUpdateUnavailableReason": "REPORT_HISTORICAL_ENGINE_UNAVAILABLE"}
        if row is not None:
            capability = await self._refresh_service.capability_for_combination(row)
        else:
            capability = await self._refresh_service.capability(bundle)
        return {"autoUpdateAvailable": capability.available,
                "autoUpdateUnavailableReason": None if capability.available else capability.reason}

    async def options(self):
        screeners = await self._screeners_read("list_definitions")
        packages = await self.repo.list_packages()
        strategies = []
        for package in packages:
            if not package.get("latest_version_id"):
                continue
            bundle = (await self.repo.get_version_bundle(int(package["latest_version_id"]))
                      if self._refresh_service is not None and self._refresh_service.engine is not None else None)
            strategies.append({"packageId": int(package["id"]), "name": package["name"],
                               "versionLabel": package["latest_version_label"],
                               "versionId": int(package["latest_version_id"]),
                               **await self._availability(bundle=bundle)})
        return {
            "screeners": [{"screenerId": s["screener_id"], "name": s["name"]} for s in screeners],
            "strategies": strategies,
        }

    async def preview(self, screener_id, package_id, version_id=None):
        definition = await self._screeners_read("get_definition", screener_id)
        package = await self.repo.get_package(package_id)
        if package is None or not package.get("latest_version_id"):
            raise KeyError("Published strategy not found")
        version_label = package["latest_version_label"]
        if version_id is None:
            version_id = int(package["latest_version_id"])
        else:
            version = await self.repo.get_version(version_id)
            if version is None or int(version["package_id"]) != package_id:
                raise ValueError("REPORT_STRATEGY_VERSION_MISMATCH")
            version_label = version["version_label"]
        bundle = await self.repo.get_version_bundle(version_id)
        if bundle is None:
            raise KeyError("Strategy bundle unavailable")
        spec = bundle.normalized_spec
        if (
            self.service._agent_signal_nodes(bundle)
            or str(bundle.manifest.package_type).upper() == "ML_STRATEGY_PACKAGE"
        ):
            raise ValueError(
                "UNSUPPORTED_REPLAY: strategy requires historical signal/model evidence"
            )
        defaults = RUN_TEMPLATE_DEFAULT.defaults_by_run_type["backtest"]["execution"]
        snapshot = {
            "versionId": version_id,
            "versionLabel": version_label,
            "packageId": package_id,
            "strategyName": package["name"],
            "screenerId": screener_id,
            "screenerName": definition["name"],
            "screenerRevision": definition["revision"],
            "definitionHash": definition["definition_hash"],
            "specHash": spec.spec_hash or bundle.release_metadata.spec_hash,
            "usage": getattr(getattr(spec, 'metadata', None), 'usage', None) or 'GENERAL',
            "execution": defaults,
            "ruleVersion": "screener-combination.v1",
            "selection": {"cadenceMinutes": 20, "minAppearances": 3, "dailyLimit": 3},
        }
        digest = hashlib.sha256(dump(snapshot).encode()).hexdigest()
        return snapshot, digest, bundle

    async def create(self, screener_id, package_id, token, auto_update=False, version_id=None):
        existing = await self.repo.fetch_one(
            "SELECT combo_id FROM report_combinations WHERE local_scope = 'local' AND screener_id = ? AND package_id = ?" + (" AND version_id = ?" if version_id is not None else " ORDER BY created_at DESC LIMIT 1"),
            (screener_id, package_id, version_id) if version_id is not None else (screener_id, package_id),
        )
        if existing:
            return await self.get(existing["combo_id"]), False
        snapshot, digest, bundle = await self.preview(screener_id, package_id, version_id)
        if auto_update and not (await self._availability(bundle=bundle))["autoUpdateAvailable"]:
            raise ValueError("AUTO_UPDATE_UNAVAILABLE")
        if token != digest:
            raise ValueError("INPUT_CHANGED")
        identity = f"combo-{uuid4().hex}"
        encoded = await self.repo._bundle_storage_codec.encode_json_for_storage(
            bundle.model_dump(by_alias=True, mode="json"),
            settings=await self.repo._bundle_encryption_settings_provider.current(),
            context_id=identity,
            ref_kind="report-combination-bundle",
        )
        await self.repo.execute(
            """
            INSERT INTO report_combinations(combo_id,local_scope,screener_id,package_id,version_id,
                screener_name,strategy_name,version_label,snapshot_hash,snapshot_json,bundle_storage_json,auto_update)
            VALUES (?, 'local', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON DUPLICATE KEY UPDATE combo_id = combo_id
        """,
            (
                identity,
                screener_id,
                package_id,
                snapshot["versionId"],
                snapshot["screenerName"],
                snapshot["strategyName"],
                snapshot["versionLabel"],
                digest,
                dump(snapshot),
                dump(asdict(encoded)),
                auto_update,
            ),
        )
        row = await self.repo.fetch_one(
            "SELECT combo_id FROM report_combinations WHERE local_scope = 'local' AND screener_id = ? AND package_id = ?" + (" AND version_id = ?" if version_id is not None else " ORDER BY created_at DESC LIMIT 1"),
            (screener_id, package_id, version_id) if version_id is not None else (screener_id, package_id),
        )
        if auto_update and self._refresh_service is not None:
            self._refresh_service.wake()
        return await self.get(row["combo_id"]), row["combo_id"] == identity

    _DAY_QUERY = """
SELECT d.*,r.gross_pnl,r.fees,r.price_view,h.desired_job_id AS job_id,
                    JSON_EXTRACT(r.evidence_json,'$.portfolioMetrics') AS portfolio_metrics_json,
                    JSON_EXTRACT(result_job.input_json,'$.scanCoverage') AS scan_coverage_json,
                    JSON_EXTRACT(result_job.input_json,'$.scanPlanHash') AS scan_plan_hash,
                    JSON_EXTRACT(result_job.input_json,'$.snapshotHash') AS result_snapshot_hash,
                    JSON_EXTRACT(result_job.input_json,'$.sessionDate') AS result_session_date,
                    JSON_EXTRACT(result_job.input_json,'$.selectionPolicy') AS selection_policy,
                    JSON_EXTRACT(result_job.input_json,'$.consumedScanHashes') AS consumed_scan_hashes,
                    JSON_LENGTH(JSON_EXTRACT(result_job.input_json,'$.selection')) AS selection_count
                    ,JSON_EXTRACT(result_job.input_json,'$.instrumentReferences') AS instrument_references_json
                FROM report_combination_days d
                LEFT JOIN report_combination_job_heads h ON h.combo_id=d.combo_id AND h.session_date=d.session_date
                LEFT JOIN report_combination_day_results r ON r.combo_id=d.combo_id
                    AND r.session_date=d.session_date AND r.revision=d.active_revision
                LEFT JOIN report_combination_jobs result_job ON result_job.job_id=r.job_id
                WHERE d.combo_id=? ORDER BY d.session_date
    """

    @staticmethod
    def _normalize_days(row, days):
        snapshot = json.loads(row["snapshot_json"])
        for day in days:
            def scalar(key):
                value = day.pop(key, None)
                # MySQL JSON_EXTRACT returns quoted strings; SQLite fixtures
                # return scalars. Neither representation changes the identity.
                return json.loads(value) if isinstance(value, str) and value.startswith('"') else value
            manifest = dict(scanPlanHash=scalar("scan_plan_hash"), snapshotHash=scalar("result_snapshot_hash"),
                            sessionDate=scalar("result_session_date"), selectionPolicy=scalar("selection_policy"))
            coverage = day.get("scan_coverage_json")
            day["scan_coverage"] = normalize_candidate_coverage(
                json.loads(coverage) if isinstance(coverage, str) else coverage,
                manifest=manifest, snapshot_hash=row["snapshot_hash"],
                screener_id=row["screener_id"], definition_hash=snapshot.get("definitionHash"),
                session_date=day["session_date"])

    @staticmethod
    def _public_days(days):
        return [
            {"date": str(d["session_date"]), "state": d["state"], "reason": d["reason"],
             "jobId": d.get("job_id"), "selectedCount": d.get("selection_count"),
             "tradeCount": d.get("trade_count"),
             "netRealizedPnl": str(d["net_pnl"]) if d.get("net_pnl") is not None else None,
             "scanCoverage": d.get("scan_coverage"),
             "instrumentReferences": [
                 {key: spec.get(key) for key in ("instrumentId", "symbol", "tickSize", "observedAt", "source", "historicalValidity")}
                 for spec in (json.loads(d["instrument_references_json"]) if isinstance(d.get("instrument_references_json"), str)
                              else d.get("instrument_references_json") or {}).values()
                 if spec.get("usagePolicy") == "verified-current-fallback"
             ]}
            for d in days
        ]

    async def set_instrument_policy(self, identity, policy, expected_revision):
        from .combination_instruments import CURRENT_REFERENCE, HISTORICAL_ONLY
        if policy not in {HISTORICAL_ONLY, CURRENT_REFERENCE}:
            raise ValueError("REPORT_INSTRUMENT_POLICY_INVALID")
        async with self.repo.session_factory() as session:
            row = (await session.execute(
                "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                (identity,))).mappings().first()
            if row is None:
                raise KeyError("Combination not found")
            if row.get("instrument_spec_policy", HISTORICAL_ONLY) != policy:
                if row["revision"] != expected_revision:
                    raise ValueError("OPERATION_CONFLICT")
                await session.execute("""
                    UPDATE report_combinations SET instrument_spec_policy=?,revision=revision+1,
                        updated_at=UTC_TIMESTAMP(6) WHERE combo_id=? AND local_scope='local'
                """, (policy, identity))
        # Saving policy does not start calculation or change frozen evidence.
        return await self.get(identity)

    async def list_days(self, identity, *, page=1, page_size=10):
        if type(page) is not int or page < 1 or page_size != 10:
            raise ValueError("REPORT_PAGE_INVALID")
        # Same combo lock as result writers: count and page are one snapshot.
        # (combo_id, session_date) is unique, making date DESC a total order.
        async with self.repo.session_factory() as session:
            row = (await session.execute(
                "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                (identity,),
            )).mappings().first()
            if row is None:
                raise KeyError("Combination not found")
            count = (await session.execute(
                "SELECT COUNT(*) AS total FROM report_combination_days WHERE combo_id=?",
                (identity,),
            )).mappings().first()
            days = [dict(day) for day in (await session.execute(
                self._DAY_QUERY + " DESC LIMIT ? OFFSET ?",
                (identity, page_size, (page - 1) * page_size),
            )).mappings().all()]
        self._normalize_days(row, days)
        return {"items": self._public_days(days), "page": page, "pageSize": page_size,
                "total": int(count["total"])}

    async def get(self, identity):
        # Keep identity/revision and active immutable facts in one short DB
        # snapshot. Never hold this lock while decoding or compiling a bundle.
        async with self.repo.session_factory() as session:
            row = (await session.execute(
                "SELECT * FROM report_combinations WHERE combo_id = ? AND local_scope = 'local' FOR UPDATE",
                (identity,),
            )).mappings().first()
            if row is None:
                raise KeyError("Combination not found")
            row = dict(row)
            # Summary facts cover the full history. Display rows are independently
            # paged in SQL, never sliced from this aggregate input in the browser.
            days = [dict(day) for day in (await session.execute(
                self._DAY_QUERY, (identity,),
            )).mappings().all()]
            display_days = [dict(day) for day in (await session.execute(
                self._DAY_QUERY + " DESC LIMIT 10", (identity,),
            )).mappings().all()]
        self._normalize_days(row, days)
        self._normalize_days(row, display_days)
        valid = [
            d
            for d in days
            if d["state"] in {"COMPLETE", "COMPLETE_NO_SELECTION", "COMPLETE_NO_TRADES"}
        ]
        values = [d["net_pnl"] for d in valid]
        eligible = [d for d in days if not str(d.get("reason") or "").startswith("SCAN_")
                    and d.get("reason") not in {"REPORT_SCAN_ARCHIVE_UNAVAILABLE", "REPORT_SCREENER_REVISION_CHANGED"}]
        priced_days = [day for day in valid if day["state"] != "COMPLETE_NO_SELECTION"]
        def total_fact(name):
            if not valid or any(day.get(name) is None for day in valid):
                return None
            return str(sum((Decimal(str(day[name])) for day in valid), Decimal(0)))
        return {
            **day_metrics(days, initial_cash=json.loads(row['snapshot_json'])['execution'].get('initialCash')),
            "versionId": int(row["version_id"]) if row.get("version_id") is not None else None,
            "comboId": identity,
            "screenerId": row["screener_id"],
            "packageId": int(row["package_id"]),
            "screenerName": row["screener_name"],
            "strategyName": row["strategy_name"],
            "versionLabel": row["version_label"],
            "autoUpdate": bool(row["auto_update"]),
            "instrumentSpecPolicy": row.get("instrument_spec_policy", "historical-only"),
            **await self._availability(row=row),
            "revision": row["revision"],
            "dataState": "NEW"
            if not days
            else "COMPLETE"
            if len(valid) == len(days) and all(not d.get("scan_coverage") or d["scan_coverage"]["complete"] for d in days)
            else "PARTIAL"
            if valid and len(valid) == len(eligible)
            else "NO_REPLAYABLE_DATA"
            if not eligible
            else "WAITING_DATA",
            "netRealizedPnl": str(sum(values)) if valid else None,
            "grossRealizedPnl": total_fact("gross_pnl"),
            "fees": total_fact("fees"),
            "priceView": "provider-unspecified" if priced_days and all(
                day.get("price_view") == "provider-unspecified" for day in priced_days) else None,
            "currency": "USD",
            "tradeCount": sum(d["trade_count"] or 0 for d in valid),
            "sharpe": None,
            "lifetimeBacktestDays": len(valid),
            "completeDays": len(valid),
            "targetDays": len(eligible),
            "excludedDays": len(days) - len(eligible),
            "historyStart": str(row["history_start"]) if row["history_start"] else None,
            "targetDate": str(eligible[-1]["session_date"]) if eligible else None,
            "updatedAt": str(row["updated_at"]),
            "snapshot": json.loads(row["snapshot_json"]),
            "days": self._public_days(display_days),
            "daysPagination": {"page": 1, "pageSize": 10, "total": len(days)},
        }

    async def list(self):
        rows = await self.repo.fetch_all(
            "SELECT combo_id FROM report_combinations WHERE local_scope = 'local' ORDER BY updated_at DESC,combo_id"
        )
        return [await self.get(r["combo_id"]) for r in rows]

    async def compare(self, identities):
        identities = list(dict.fromkeys(identities))
        if len(identities) < 2:
            raise ValueError("REPORT_COMPARISON_REQUIRES_MULTIPLE_COMBINATIONS")
        records = []
        # One transaction freezes all selected report revisions together.
        async with self.repo.session_factory() as session:
            for identity in sorted(identities):
                row = (await session.execute(
                    "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local' FOR UPDATE",
                    (identity,))).mappings().first()
                if row is None:
                    raise KeyError("Combination not found")
                row = dict(row)
                days = [dict(d) for d in (await session.execute(self._DAY_QUERY, (identity,))).mappings().all()]
                # Preserve selection identities before presentation normalization pops them.
                evidence = [{k: d.get(k) for k in ("scan_plan_hash", "selection_policy", "consumed_scan_hashes")} for d in days]
                self._normalize_days(row, days)
                for day, facts in zip(days, evidence):
                    day.update(facts)
                records.append((row, days))
        return compare_days(records)

    async def set_auto_update(self, identity, enabled, expected_revision):
        if enabled:
            row = await self.repo.fetch_one(
                "SELECT * FROM report_combinations WHERE combo_id=? AND local_scope='local'",
                (identity,),
            )
            if row is None:
                raise KeyError("Combination not found")
            if not (await self._availability(row=row))["autoUpdateAvailable"]:
                raise ValueError("AUTO_UPDATE_UNAVAILABLE")
        atomic_toggle = getattr(self._refresh_service, "set_auto_update", None)
        if atomic_toggle is not None:
            await atomic_toggle(identity, enabled, expected_revision)
        else:
            result = await self.repo.execute(
                "UPDATE report_combinations SET auto_update=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP(6) WHERE combo_id=? AND local_scope='local' AND revision=?",
                (enabled, identity, expected_revision),
            )
            if result.rowcount != 1:
                raise ValueError("OPERATION_CONFLICT")
            if enabled and self._refresh_service is not None:
                self._refresh_service.wake()
        return await self.get(identity)


