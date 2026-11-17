"""Runner adapter integration registry; core services use only its generic port."""
from ati_shared_sdk.common.options.errors import require
from .base import OptionHostExtension


def provider_extension(provider_id):
    from .ibkr.extension import IBOptionHostExtension
    from .alpaca.extension import AlpacaOptionHostExtension
    return {'IBKR': IBOptionHostExtension, 'ALPACA': AlpacaOptionHostExtension}.get(provider_id, OptionHostExtension)()


def state_extension(adapter):
    # Built-in wiring belongs to the adapter boundary, never a trading service.
    from .ibkr.extension import IBOptionHostExtension
    from .alpaca.extension import AlpacaOptionHostExtension
    native = {'ibkr_paper':IBOptionHostExtension,'alpaca_paper':AlpacaOptionHostExtension}
    custom = getattr(adapter,'create_option_host_extension',None)
    extension = custom() if callable(custom) else native.get(adapter.adapter_id,OptionHostExtension)()
    require(isinstance(extension,OptionHostExtension),'BROKER_OPTIONS_RESPONSE_INVALID','Invalid native host extension.')
    if extension.provider_id is not None:
        require(extension.provider_id==adapter.manifest().provider_id,
                'EXECUTION_TARGET_CHANGED','Native host extension belongs to another provider.')
    return extension
