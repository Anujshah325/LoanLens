"""
app/core/rate_limit.py
----------------------
Request rate limiting using slowapi.

Limits are applied per client IP address. In production behind a reverse proxy,
configure the proxy to set the X-Forwarded-For header so the real client IP is used.
"""
from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address)
