"""Verified HTTPS for this application's runtime; no disabled verification."""
import ssl
ENABLED = False

def enable():
    global ENABLED
    if ENABLED:
        return True
    try:
        import certifi
        import truststore
    except ImportError:
        return False
    truststore.inject_into_ssl()
    original = ssl._create_default_https_context
    def context(*args, **kwargs):
        value = original(*args, **kwargs)
        value.load_verify_locations(cafile=certifi.where())
        return value
    value = context()
    if not value.check_hostname or value.verify_mode != ssl.CERT_REQUIRED:
        raise RuntimeError('HTTPS 证书校验未启用。')
    ssl._create_default_https_context = context
    ENABLED = True
    return True
