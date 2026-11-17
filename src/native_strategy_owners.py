"""Exact identities for standalone native SPEC order owners, without deployments."""

import re


def screener_binding_owner(value):
    return (
        isinstance(value, str)
        and re.fullmatch(r"screener-binding:binding-[0-9a-f]{32}", value) is not None
    )


def standalone_spec_owner(value):
    return (
        screener_binding_owner(value)
        or isinstance(value, str)
        and re.fullmatch(r"copilot-plan:[0-9a-f]{64}", value) is not None
    )


def standalone_strategy_matches(owner, strategy):
    if screener_binding_owner(owner):
        return strategy == "screener:" + owner.split(":", 1)[1]
    return standalone_spec_owner(owner) and strategy == "copilot"
