"""Production process supervisor with health probing, crash recovery, and single-instance lock."""

from __future__ import annotations

import asyncio
import random
import signal
import sys
from contextlib import suppress

import httpx
import structlog

from backend.app.config import Settings
from backend.app.logging import configure_logging
from backend.app.runtime import DuplicateInstanceError, SingleInstanceLock

logger = structlog.get_logger(__name__)


async def _probe_health(client: httpx.AsyncClient, url: str) -> bool:
    try:
        resp = await client.get(url, timeout=4.0)
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


async def supervise_backend(
    settings: Settings,
    *,
    health_interval_seconds: float = 15.0,
    startup_grace_seconds: float = 30.0,
    max_consecutive_health_failures: int = 3,
    stop_event: asyncio.Event | None = None,
) -> int:
    """Launch and supervise single-worker Uvicorn bound strictly to localhost."""
    settings.ensure_directories()
    configure_logging(
        level=settings.jarvis_log_level,
        json_logs=settings.jarvis_log_json,
        log_dir=settings.jarvis_log_dir,
        log_filename="jarvis_supervisor.log",
        max_bytes=settings.jarvis_log_max_bytes,
        backup_count=settings.jarvis_log_backup_count,
    )

    host = settings.jarvis_host.strip()
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Supervisor refuses non-localhost JARVIS_HOST binding.")

    stop = stop_event or asyncio.Event()
    lock = SingleInstanceLock(settings.jarvis_data_dir, name="jarvis_supervisor")
    lock.acquire()

    attempt = 0
    health_url = f"http://127.0.0.1:{settings.jarvis_port}/health/ready"

    try:
        async with httpx.AsyncClient() as client:
            while not stop.is_set():
                cmd = [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "backend.app.main:app",
                    "--host",
                    host,
                    "--port",
                    str(settings.jarvis_port),
                    "--workers",
                    "1",
                    "--log-level",
                    settings.jarvis_log_level.lower(),
                ]
                logger.info(
                    "supervisor.starting_backend",
                    port=settings.jarvis_port,
                    attempt=attempt,
                )
                proc = await asyncio.create_subprocess_exec(*cmd)

                started_at = asyncio.get_running_loop().time()
                consecutive_failures = 0
                clean_exit = False

                while not stop.is_set():
                    if proc.returncode is not None:
                        clean_exit = proc.returncode == 0
                        break
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=health_interval_seconds)
                        clean_exit = proc.returncode == 0
                        break
                    except TimeoutError:
                        elapsed = asyncio.get_running_loop().time() - started_at
                        if elapsed < startup_grace_seconds:
                            continue
                        healthy = await _probe_health(client, health_url)
                        if healthy:
                            consecutive_failures = 0
                            attempt = 0
                        else:
                            consecutive_failures += 1
                            logger.warning(
                                "supervisor.health_probe_failed",
                                consecutive_failures=consecutive_failures,
                            )
                            if consecutive_failures >= max_consecutive_health_failures:
                                logger.error("supervisor.restarting_unhealthy_backend")
                                await _terminate_child(proc)
                                break

                if stop.is_set():
                    await _terminate_child(proc)
                    break

                if clean_exit:
                    logger.info("supervisor.backend_exited_cleanly")
                    break

                attempt += 1
                base_delay = min(60.0, 2.0 * (2 ** min(attempt - 1, 5)))
                backoff = base_delay * (0.8 + 0.4 * random.random())
                logger.warning(
                    "supervisor.backend_restart_scheduled",
                    returncode=proc.returncode,
                    delay_seconds=round(backoff, 2),
                )
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
        return 0
    finally:
        lock.release()


async def _terminate_child(
    proc: asyncio.subprocess.Process, grace_seconds: float = 12.0
) -> None:
    if proc.returncode is not None:
        return
    with suppress(ProcessLookupError):
        proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
    except TimeoutError:
        with suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()


def main() -> int:
    settings = Settings()
    stop_event = asyncio.Event()

    async def _runner() -> int:
        loop = asyncio.get_running_loop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                with suppress(NotImplementedError):
                    loop.add_signal_handler(sig, stop_event.set)
        return await supervise_backend(settings, stop_event=stop_event)

    try:
        return asyncio.run(_runner())
    except DuplicateInstanceError as exc:
        logger.error("supervisor.duplicate_instance", error=str(exc))
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
