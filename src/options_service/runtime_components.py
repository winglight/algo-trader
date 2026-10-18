"""Metadata of this process, not a claim about remote execution deployments."""
import sys
from importlib.metadata import PackageNotFoundError, version


def runtime_components():
    try:
        package_version = version('ati-shared-sdk')
    except PackageNotFoundError:
        package_version = None
    definitions = [('LIFECYCLE', '生命周期协调', 'ati_shared_sdk.common.options.lifecycle_allocation', None),
        ('VALUATION', '期权估值模型', 'ati_shared_sdk.common.options.valuation', 'MODEL_VERSION')]
    items = []
    for identity, name, module_name, attribute in definitions:
        module = sys.modules.get(module_name)
        algorithm = getattr(module, attribute, None) if module is not None and attribute else None
        items.append(dict(component=identity, name=name, module=module_name, loaded=module is not None,
            package='ati-shared-sdk', package_version=package_version, algorithm_version=algorithm,
            reason_codes=(['MODULE_NOT_LOADED'] if module is None else []) + ([] if algorithm else ['ALGORITHM_VERSION_UNDECLARED']),
            scope='LOCAL_OPTIONS_PROCESS_ONLY'))
    return items
