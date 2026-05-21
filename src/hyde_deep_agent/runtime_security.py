from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlparse


LOOPBACK_HOSTNAMES = {"localhost"}


def validate_loopback_host(host: str) -> str:
    value = str(host or "").strip()
    if not value:
        raise ValueError("runtime host is required")
    if any(char in value for char in "/?#@"):
        raise ValueError("runtime host must be a bare loopback hostname or IP address")
    if "://" in value:
        raise ValueError("runtime host must not include a URL scheme")
    if value in LOOPBACK_HOSTNAMES:
        return value
    try:
        address = ipaddress.ip_address(value.strip("[]"))
    except ValueError as exc:
        raise ValueError("runtime host must be loopback") from exc
    if not address.is_loopback:
        raise ValueError("runtime host must be loopback")
    return str(address)


def runtime_url(host: str, port: int) -> str:
    safe_host = validate_loopback_host(host)
    safe_port = int(port)
    if safe_port < 1 or safe_port > 65535:
        raise ValueError("runtime port must be between 1 and 65535")
    if ":" in safe_host and not safe_host.startswith("["):
        safe_host = "[%s]" % safe_host
    return "http://%s:%s" % (safe_host, safe_port)


def trusted_runtime_url(settings: Any) -> str:
    return runtime_url(settings.runtime_host, settings.runtime_port)


def validate_runtime_base_url(base_url: str) -> str:
    parsed = urlparse(str(base_url).rstrip("/"))
    if parsed.scheme != "http":
        raise ValueError("runtime URL must use http")
    if parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("runtime URL must contain only scheme, host, and port")
    if parsed.hostname is None:
        raise ValueError("runtime URL host is required")
    host = validate_loopback_host(parsed.hostname)
    for family, _, _, _, sockaddr in socket.getaddrinfo(host, parsed.port or 80):
        ip_value = sockaddr[0]
        if not ipaddress.ip_address(ip_value).is_loopback:
            raise ValueError("runtime URL must resolve only to loopback addresses")
    return runtime_url(host, parsed.port or 80)
