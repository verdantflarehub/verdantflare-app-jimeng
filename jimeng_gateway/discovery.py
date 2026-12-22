"""etcd v3 lease-based channel registration for jimeng (300s TTL, 60s keepalive)."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
import uuid

import httpx


@dataclass(frozen=True)
class DiscoveryConfig:
    endpoint: str
    scope: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    channel: str = "jimeng"
    execution_url: str = "http://jimeng-channel.verdantflare-app.svc.cluster.local:8000"

    @property
    def prefix(self) -> str:
        return f"/verdantflare/channels/v1/{self.scope}/{self.channel}/"


class EtcdPublisher:
    def __init__(self, config: DiscoveryConfig, version: str, capabilities: list[dict], *, transport=None):
        self.config = config
        self.version = version
        self.capabilities = capabilities
        self.instance_id = str(uuid.uuid4())
        self.lease_id: str | None = None
        self._token: str | None = None
        self.client = httpx.Client(
            base_url=config.endpoint.rstrip("/"),
            timeout=10,
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )

    def _auth_headers(self) -> dict[str, str]:
        if not self._token:
            resp = self.client.post(
                "/v3/auth/authenticate",
                json={"name": self.config.username, "password": self.config.password},
            )
            resp.raise_for_status()
            self._token = resp.json()["token"]
        return {"Authorization": self._token}

    def _put_kv(self, key: str, doc: dict, headers: dict[str, str]) -> None:
        put = self.client.post(
            "/v3/kv/put",
            json={
                "key": base64.b64encode(key.encode()).decode(),
                "value": base64.b64encode(json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()).decode(),
                "lease": self.lease_id,
            },
            headers=headers,
        )
        put.raise_for_status()

    def _put_status(self, state: str, headers: dict[str, str]) -> None:
        status_doc = {
            "schema_version": 1,
            "state": state,
            "observed_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        self._put_kv(self.config.prefix + "status", status_doc, headers)

    def publish(self, state: str = "enabled") -> None:
        headers = self._auth_headers()
        if not self.lease_id:
            grant = self.client.post("/v3/lease/grant", json={"TTL": 300}, headers=headers)
            grant.raise_for_status()
            self.lease_id = str(grant.json()["ID"])
        key = self.config.prefix + "instances/" + self.instance_id
        doc = {
            "schema_version": 1,
            "service_identity": self.config.channel,
            "channel_id": self.config.channel,
            "generation": 1,
            "version": self.version,
            "execution_url": self.config.execution_url.rstrip("/"),
            "types": ["video"],
            "capabilities": [
                {
                    "capability_id": c["capability_id"],
                    "model_id": c["model_id"],
                    "display_name": c.get("display_name", c["model_id"]),
                    "operation": c["operation"],
                    "execution_state": c["execution_state"],
                }
                for c in self.capabilities
            ],
            "state": state,
        }
        self._put_kv(key, doc, headers)
        self._put_status(state, headers)

    def keepalive(self) -> None:
        if not self.lease_id:
            self.publish()
            return
        headers = self._auth_headers()
        resp = self.client.post(
            "/v3/lease/keepalive",
            json={"ID": self.lease_id},
            headers=headers,
        )
        resp.raise_for_status()
        self._put_status("enabled", headers)

    def close(self) -> None:
        try:
            if self.lease_id:
                self.client.post("/v3/lease/revoke", json={"ID": self.lease_id}, headers=self._auth_headers())
        except Exception:
            pass
        self.client.close()
