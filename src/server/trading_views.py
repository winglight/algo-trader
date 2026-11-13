"""Trading System presentation boundary; never filter native financial evidence."""
from typing import Any, Mapping


def is_option_record(record: Mapping[str, Any]) -> bool:
    for field, values in (
        ('sec_type', {'OPT', 'FOP', 'OPTION', 'FUTURE_OPTION'}),
        ('asset_class', {'US_OPTION', 'OPTION', 'OPTIONS', 'FUTURE_OPTION'}),
        ('order_source', {'OPTIONS', 'OPTION'}),
    ):
        if str(record.get(field) or '').strip().upper() in values:
            return True
    metadata = record.get('adapter_metadata')
    extensions = metadata.get('extensions') if isinstance(metadata, Mapping) else None
    return isinstance(extensions, Mapping) and 'options_v9' in extensions


def trading_positions(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a browser snapshot, retaining account/source clocks and correct count."""
    positions = payload.get('positions')
    if not isinstance(positions, list):
        return dict(payload)
    visible = [position for position in positions
               if not isinstance(position, Mapping) or not is_option_record(position)]
    return {**payload, 'positions': visible, 'count': len(visible)}


def trading_event(message: Mapping[str, Any]) -> Mapping[str, Any] | None:
    event, payload = message.get('event'), message.get('payload')
    if not isinstance(payload, Mapping):
        return message
    if event in {'orders.status', 'orders.fill'} and is_option_record(payload):
        return None
    if event == 'positions.update':
        return {**message, 'payload': trading_positions(payload)}
    return message
