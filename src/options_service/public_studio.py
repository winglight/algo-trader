"""Explicit browser-facing origin, independent of the private exchange endpoint."""
from urllib.parse import urlsplit
from ati_shared_sdk.common.options.errors import require


def public_studio_origin(value):
    if value is None or not value.strip():
        return None
    try:
        parsed = urlsplit(value.strip())
        valid = (parsed.scheme in {'http', 'https'} and bool(parsed.hostname)
            and parsed.username is None and parsed.password is None and parsed.path in {'', '/'}
            and not parsed.query and not parsed.fragment and not any(c.isspace() for c in value))
        parsed.port
    except ValueError:
        valid = False
    require(valid, 'STUDIO_PUBLIC_ORIGIN_INVALID', 'Use a public http(s) Studio origin without credentials, path or query.')
    return parsed.scheme + '://' + parsed.netloc
