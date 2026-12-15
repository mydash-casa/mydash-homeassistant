"""Fail closed when a local proxy could bypass authentication or ban its own address."""
from dataclasses import dataclass
from ipaddress import ip_address
import socket
from typing import Any

import aiohttp
from homeassistant.components import network
from homeassistant.components.http.config import DATA_STORE
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.network import get_url
from homeassistant.util.network import is_local
from yarl import URL

HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade"}
IDENTITY_HEADERS = {"forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "cf-connecting-ip", "true-client-ip", "x-real-ip", "x-mydash-remote"}


class UnsafeRemoteAccess(Exception):
    """The local HTTP server cannot safely accept public requests."""


def sanitize_headers(headers):
    if not isinstance(headers, list) or len(headers) > 256:
        raise ValueError("Invalid headers")
    pairs = []
    for item in headers:
        if not isinstance(item, (list, tuple)) or len(item) != 2 or not all(isinstance(v, str) for v in item):
            raise ValueError("Invalid header")
        if any(c in item[0] + item[1] for c in "\r\n\0"):
            raise ValueError("Invalid header")
        pairs.append(tuple(item))
    nominated = {part.strip().lower() for key, value in pairs if key.lower() == "connection" for part in value.split(",")}
    return [(key, value) for key, value in pairs if key.lower() not in HOP_HEADERS | nominated]


@dataclass(frozen=True)
class RemotePolicy:
    base_url: str
    source_ip: str
    forwarded: bool
    providers: Any

    def _deny_trusted(self, address):
        for provider in self.providers:
            if provider.type != "trusted_networks":
                continue
            if any(address in network for network in provider.trusted_networks):
                raise UnsafeRemoteAccess("trusted_networks")

    def validate(self):
        self._deny_trusted(ip_address(self.source_ip))
        if not self.forwarded:
            raise UnsafeRemoteAccess("forwarded_required")

    def headers(self, incoming):
        self.validate()
        clean = sanitize_headers(incoming)
        headers = [(k, v) for k, v in clean if k.lower() not in IDENTITY_HEADERS | {"content-length", "sec-websocket-key", "sec-websocket-version", "sec-websocket-extensions"}]
        clients = [v for k, v in clean if k.lower() == "cf-connecting-ip"]
        if len(clients) != 1:
            raise UnsafeRemoteAccess("client_ip")
        try:
            address = ip_address(clients[0])
        except ValueError as error:
            raise UnsafeRemoteAccess("client_ip") from error
        # A forwarded address must not unlock the trusted-networks provider either.
        if is_local(address):
            raise UnsafeRemoteAccess("local_client")
        self._deny_trusted(address)
        headers.extend([("X-Forwarded-For", str(address)), ("X-Forwarded-Proto", "https")])
        return headers


class PinnedResolver(aiohttp.abc.AbstractResolver):
    def __init__(self, address):
        self.address = address

    async def resolve(self, host, port=0, family=socket.AF_INET):
        family = socket.AF_INET6 if ":" in self.address else socket.AF_INET
        return [{"hostname": host, "host": self.address, "port": port, "family": family, "proto": 0, "flags": socket.AI_NUMERICHOST}]

    async def close(self):
        return


def _local_address(host, port):
    # Binding the source to the resolved destination proves it belongs to this host.
    # The connector pins both ends, so later DNS changes cannot alter this decision.
    for family, _, _, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        candidate = ip_address(address[0])
        if candidate.is_unspecified or candidate.is_multicast or (candidate.is_reserved and not candidate.is_loopback) or "%" in address[0]:
            continue
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.bind((address[0], 0))
            return address[0]
        except OSError:
            continue
    raise UnsafeRemoteAccess("local_server")


async def _resolve_local_server(hass, url):
    try:
        address = await hass.async_add_executor_job(_local_address, url.host, url.port)
        return url, address
    except OSError as error:
        # An IP fallback cannot preserve the certificate identity of an HTTPS URL.
        if url.scheme == "https":
            raise UnsafeRemoteAccess("local_server") from error

    return await _fallback_local_server(hass)


def _served_address(server, source):
    address = ip_address(source)
    if "%" in source:
        raise UnsafeRemoteAccess("local_server_unresolved")
    hosts = getattr(server, "server_host", None)
    if not hosts or any(host in ("0.0.0.0", "::") for host in hosts):
        return str(address)
    if str(address) not in hosts:
        raise UnsafeRemoteAccess("local_server_unresolved")
    return str(address)


async def _fallback_candidate(hass, source):
    # A local bind alone does not prove that HA listens on a VPN or bridge address.
    host = _served_address(hass.http, source)
    url = URL.build(scheme="http", host=host, port=hass.http.server_port)
    address = await hass.async_add_executor_job(_local_address, url.host, url.port)
    return url, address


async def _fallback_local_server(hass):
    try:
        adapters = await network.async_get_adapters(hass)
        for family in ("ipv4", "ipv6"):
            for adapter in adapters:
                if not adapter["enabled"]:
                    continue
                for candidate in adapter[family]:
                    try:
                        return await _fallback_candidate(hass, candidate["address"])
                    except (OSError, ValueError, UnsafeRemoteAccess):
                        continue
        source = await network.async_get_source_ip(hass)
        return await _fallback_candidate(hass, source)
    except (OSError, HomeAssistantError, ValueError, UnsafeRemoteAccess) as error:
        raise UnsafeRemoteAccess("local_server_unresolved") from error


async def create_policy(hass):
    url = URL(get_url(hass, allow_internal=True, allow_external=False, allow_cloud=False, prefer_external=False))
    if url.scheme not in ("http", "https") or not url.host or url.user or url.path not in ("", "/") or url.query_string or url.fragment:
        raise UnsafeRemoteAccess("local_server")
    server = hass.http
    if server is None:
        raise UnsafeRemoteAccess("local_server")
    url, address = await _resolve_local_server(hass, url)
    if url.port != server.server_port:
        raise UnsafeRemoteAccess("local_server")
    store = hass.data.get(DATA_STORE)
    config = getattr(store, str(store.active_config_type), {}) if store else {}
    if not config:
        raise UnsafeRemoteAccess("http_config")
    # Enum values are strings in current HA; unknown versions must not assume proxy trust.
    forwarded = bool(config and config.get("use_x_forwarded_for") and any(ip_address(address) in network for network in server.trusted_proxies))
    policy = RemotePolicy(str(url.origin()), address, forwarded, hass.auth.auth_providers)
    policy.validate()
    return policy
