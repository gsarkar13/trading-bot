"""Outbound connections that must come from the registered static IPv4 (D98).

Brokers accept orders and token requests only from the IPv4 address registered with
them. A server that also has an IPv6 address (AWS Lightsail can) would otherwise reach a
broker over IPv6 whenever the broker's host has an IPv6 address, and the broker would see
an unknown address (Flattrade: "INVALID_IP"). Binding the local side to 0.0.0.0 makes the
connection IPv4, i.e. from the static IP the static-IP check verifies.
"""

from __future__ import annotations

import httpx2 as httpx

IPV4_ANY = "0.0.0.0"  # noqa: S104 - binds the outgoing side only, nothing listens


def ipv4_transport() -> httpx.HTTPTransport:
    return httpx.HTTPTransport(local_address=IPV4_ANY, retries=1)


def ipv4_async_transport() -> httpx.AsyncHTTPTransport:
    return httpx.AsyncHTTPTransport(local_address=IPV4_ANY, retries=1)
