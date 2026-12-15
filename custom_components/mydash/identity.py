"""The home keeps its signing key; the platform only receives the public key."""
import asyncio
import base64
import hashlib

import aiohttp
from homeassistant.helpers.storage import Store
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

CONF_HOME_PRIVATE_KEY = "home_private_key"


class IdentityRefused(Exception):
    """A fresh proof cannot be issued without signing in again."""


class HomeIdentity:
    def __init__(self, private_key: str):
        self.private_key = private_key
        self._key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_key, validate=True))
        public = self._key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.public_key = base64.b64encode(public).decode("ascii")

    @classmethod
    def generate(cls):
        raw = Ed25519PrivateKey.generate().private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        return cls(base64.b64encode(raw).decode("ascii"))

    def sign(self, purpose: str, nonce: str) -> str:
        message = f"mydash-home-v1:{purpose}:{nonce}".encode()
        return base64.b64encode(self._key.sign(message)).decode("ascii")


async def connection_headers(session, url, token, identity):
    headers = {"Authorization": f"Bearer {token}", "X-HA-Public-Key": identity.public_key}
    async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=15)) as response:
        if response.status in (401, 403, 409):
            raise IdentityRefused
        response.raise_for_status()
        challenge = await response.json()
    nonce = challenge["nonce"]
    return {**headers, "X-HA-Nonce": nonce, "X-HA-Signature": identity.sign("connect", nonce)}


async def alexa_token_headers(session, url, token, identity):
    headers = {"Authorization": f"Bearer {token}", "X-HA-Public-Key": identity.public_key}
    async with session.post(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10), allow_redirects=False) as response:
        if response.status in (401, 403, 409):
            raise IdentityRefused
        response.raise_for_status()
        challenge = await response.json()
    nonce = challenge["nonce"]
    return {**headers, "X-HA-Nonce": nonce, "X-HA-Signature": identity.sign("alexa-token", nonce)}


async def async_home_identity(hass, account, stored_key=None):
    account_hash = hashlib.sha256(account.strip().lower().encode()).hexdigest()
    locks = hass.data.setdefault("mydash_identity_locks", {})
    async with locks.setdefault(account_hash, asyncio.Lock()):
        store = Store(hass, 1, f"mydash.identity.{account_hash}", private=True, atomic_writes=True)
        pending = await store.async_load()
        pending_key = pending.get("private_key") if pending else None
        key = stored_key or pending_key
        identity = HomeIdentity(key) if key else HomeIdentity.generate()
        if pending_key == identity.private_key:
            return identity
        # Persist before a remote pin can succeed; a configured key supersedes an older pending attempt.
        await store.async_save({"private_key": identity.private_key})
        return identity
