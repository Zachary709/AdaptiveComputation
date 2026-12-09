import asyncio
import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import AsyncExitStack
from pathlib import Path

import httpx


SERVER = Path(__file__).parent / "fixtures" / "connections_server.py"
SERVICE = Path(__file__).resolve().parents[1]


def test_event_streams_send_keepalives_and_finish_on_server_shutdown(tmp_path: Path):
    async def scenario():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        environment = {**os.environ, "PYTHONPATH": str(SERVICE)}
        with (tmp_path / "server.log").open("w", encoding="utf-8") as log:
            server = subprocess.Popen(
                [sys.executable, str(SERVER), str(tmp_path), str(port)],
                env=environment, stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=25) as client:
                    deadline = time.monotonic() + 10
                    while True:
                        assert server.poll() is None
                        try:
                            response = await client.get("/healthz")
                        except httpx.ConnectError:
                            assert time.monotonic() < deadline
                            await asyncio.sleep(0.05)
                            continue
                        response.raise_for_status()
                        break
                    async with AsyncExitStack() as stack:
                        responses = [await stack.enter_async_context(client.stream("GET", "/api/v1/events")) for _ in range(3)]
                        readers = [response.aiter_raw() for response in responses]
                        for response, reader in zip(responses, readers):
                            assert response.status_code == 200
                            assert b"event: snapshot" in await reader.__anext__()
                        pings = await asyncio.gather(*(reader.__anext__() for reader in readers))
                        assert all(b": ping - " in content for content in pings)
                        started = time.monotonic()
                        server.send_signal(signal.SIGTERM)

                        async def drain(reader):
                            async for _content in reader:
                                pass

                        await asyncio.wait_for(asyncio.gather(*(drain(reader) for reader in readers)), timeout=10)
                        returncode = await asyncio.to_thread(server.wait, 10)
                        elapsed = time.monotonic() - started
                        assert returncode in (0, -signal.SIGTERM)
                        assert elapsed < 10
                        contents = (tmp_path / "server.log").read_text(encoding="utf-8")
                        assert "Application shutdown complete" in contents
                        assert "Finished server process" in contents
                        assert "ERROR" not in contents
                        (tmp_path / "verification.json").write_text(json.dumps({
                            "streams": len(readers), "keepalives": len(pings),
                            "server_exit_code": returncode, "shutdown_seconds": elapsed,
                        }, indent=2) + "\n", encoding="utf-8")
            finally:
                if server.poll() is None:
                    server.kill()
                    server.wait(timeout=10)
    asyncio.run(scenario())
