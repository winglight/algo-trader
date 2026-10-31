"""Deliver committed report snapshots without client-side per-day refetches."""


async def publish_combination_snapshot(reports, publish, combo_id, kind):
    snapshot = await reports.get(combo_id)
    await publish(combo_id, kind, combination=snapshot)


async def calculate_with_snapshot(refresh, reports, combo_id, *, expected_revision, request_id):
    result = await refresh.request_calculation(
        combo_id, expected_revision=expected_revision, request_id=request_id)
    return {**result, 'combination': await reports.get(combo_id)}
