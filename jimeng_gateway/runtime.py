"""Coordinated dual-listener runtime with periodic OAuth refresh and etcd lease keepalive."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import signal
import socket

import uvicorn

from . import __version__
from .dashboard import DashboardAssets
from .discovery import DiscoveryConfig, EtcdPublisher
from .gateway import GatewayError, JimengGateway
from .server import create_execution_app, create_management_app


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self):
        yield


async def _periodic_oauth_refresh(gateway: JimengGateway, stop: asyncio.Event, interval_sec: int = 7200) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_sec)
            return
        except TimeoutError:
            pass
        if gateway.get_account().get("authorized"):
            try:
                await asyncio.to_thread(gateway.refresh_oauth_token)
            except GatewayError:
                pass


async def _etcd_keepalive(publisher: EtcdPublisher, stop: asyncio.Event) -> None:
    try:
        await asyncio.to_thread(publisher.publish, "enabled")
    except Exception:
        pass
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=60)
            return
        except TimeoutError:
            pass
        try:
            await asyncio.to_thread(publisher.keepalive)
        except Exception:
            pass


async def run() -> None:
    root = Path(os.environ.get("JIMENG_DATA_DIR", "/data/jimeng"))
    org_id = os.environ["JIMENG_ORGANIZATION_ID"]
    exec_token = os.environ["JIMENG_INTERNAL_TOKEN"]
    mgmt_token = os.environ["JIMENG_MANAGEMENT_TOKEN"]
    channel_yaml = Path(os.environ.get("JIMENG_CHANNEL_YAML", "/etc/jimeng/channel.yaml"))
    dash_dir = Path(os.environ.get("JIMENG_DASHBOARD_DIR", "/app/dashboard"))
    assets = DashboardAssets(dash_dir) if dash_dir.is_dir() else None

    gateway = JimengGateway(
        root=root,
        organization_id=org_id,
        channel_yaml=channel_yaml if channel_yaml.is_file() else None,
        first_validation_json=os.environ.get("JIMENG_FIRST_VALIDATION_JSON", ""),
    )

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, lambda *_: stop.set())
        except (ValueError, OSError):
            pass

    publisher = None
    if os.environ.get("CHANNEL_DISCOVERY_ETCD_URL") and os.environ.get("CHANNEL_DISCOVERY_SCOPE_ID"):
        publisher = EtcdPublisher(
            DiscoveryConfig(
                endpoint=os.environ["CHANNEL_DISCOVERY_ETCD_URL"],
                scope=os.environ["CHANNEL_DISCOVERY_SCOPE_ID"],
                username=os.environ["CHANNEL_DISCOVERY_ETCD_USERNAME"],
                password=os.environ["CHANNEL_DISCOVERY_ETCD_PASSWORD"],
            ),
            __version__,
            gateway.metadata["capabilities"],
        )

    apps = [
        create_execution_app(gateway, exec_token),
        create_management_app(gateway, management_token=mgmt_token, assets=assets),
    ]

    with ExitStack() as stack:
        sockets = []
        for port in (8000, 8001):
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_STREAM))
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", port))
            sock.setblocking(False)
            sockets.append(sock)

        servers = [
            _Server(
                uvicorn.Config(
                    app,
                    host="0.0.0.0",
                    port=port,
                    workers=1,
                    access_log=False,
                    log_level="warning",
                    lifespan="on",
                )
            )
            for app, port in zip(apps, (8000, 8001), strict=True)
        ]

        bg_tasks = [asyncio.create_task(_periodic_oauth_refresh(gateway, stop))]
        if publisher:
            bg_tasks.append(asyncio.create_task(_etcd_keepalive(publisher, stop)))

        srv_tasks = [asyncio.create_task(s.serve(sockets=[sock])) for s, sock in zip(servers, sockets, strict=True)]
        wait_stop = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait([*srv_tasks, wait_stop], return_when=asyncio.FIRST_COMPLETED)
        finally:
            gateway.accepting = False
            stop.set()
            for s in servers:
                s.should_exit = True
            await asyncio.gather(*srv_tasks, *bg_tasks, wait_stop, return_exceptions=True)
            if publisher:
                publisher.close()


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
