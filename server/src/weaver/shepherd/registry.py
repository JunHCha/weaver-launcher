"""Capture-only instances share the existing hashed-token/revocation journal."""

import re
import secrets
from pathlib import Path
from typing import Literal

from weaver.mobile.store import Device, MobileStore, hash_token
from weaver.private import PrivateFile

Transport = Literal["loopback", "tailnet"]


class Registry:
    def __init__(self, store: MobileStore):
        self.store = store

    def register(
        self,
        instance_id: str,
        token_file: Path,
        *,
        transport: Transport = "loopback",
        node_id: str | None = None,
        login_name: str | None = None,
    ) -> Device:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", instance_id):
            raise ValueError("invalid_instance_id")
        if transport not in ("loopback", "tailnet"):
            raise ValueError("invalid_shepherd_transport")
        if (transport == "tailnet" and (not node_id or not node_id.strip())) or (
            transport == "loopback" and (node_id is not None or login_name is not None)
        ):
            raise ValueError("invalid_shepherd_binding")
        token = "wvr_" + secrets.token_urlsafe(32)
        private = PrivateFile(token_file)
        with private.locked() as parent:
            # Publish before DB commit: an interrupted registration fails closed.
            # Rerunning it repairs the credential without changing namespace/IDs.
            device_id = self.store.register_shepherd(
                instance_id,
                hash_token(token),
                node_id=node_id or "local:" + instance_id,
                login_name=login_name,
                transport=transport,
                publish=lambda: private.write(parent, (token + "\n").encode()),
            )
        device = self.store.device(device_id)
        assert device is not None
        return device

    def transport(self, device_id: str) -> str | None:
        return self.store.shepherd_transport(device_id)

    def revoke(self, instance_id: str) -> bool:
        device_id = self.store.shepherd_device(instance_id)
        return bool(device_id and self.store.revoke(device_id))
