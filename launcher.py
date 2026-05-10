"""
NEXUS-PRIME Bot Launcher

Handles asyncio runner selection based on Python version and OS,
with conditional uvloop support for Linux environments.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from typing import Optional

log = logging.getLogger("nexus.launcher")


def _configure_logging() -> None:
    """Configure root logging before the bot starts."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _get_loop_factory() -> Optional[object]:
    """
    Return uvloop.new_event_loop if available and on Linux; else None.

    uvloop is Linux-only at the binary level. On macOS it may install but
    performs worse than the native event loop, so we guard with sys.platform.
    """
    if sys.platform == "linux":
        try:
            import uvloop  # type: ignore[import]

            log.info("uvloop available — using high-performance event loop")
            return uvloop.new_event_loop
        except ImportError:
            log.info("uvloop not installed — falling back to asyncio default loop")
    else:
        log.info(
            "Platform is %s — uvloop skipped, using asyncio default loop",
            sys.platform,
        )
    return None


async def _main() -> None:
    """
    Bootstrap and run the Red-DiscordBot instance for NEXUS-PRIME.

    Red's redbot.__main__.main() drives the bot lifecycle. We wrap it
    here so that we can attach OS signal handlers before handing off.
    """
    import redbot.__main__ as red_main  # type: ignore[import]

    # Red reads sys.argv for its CLI, so we preserve whatever the caller
    # passed. Optionally inject default args when none are present.
    if len(sys.argv) == 1:
        # Default instance name; operators can override via CLI.
        sys.argv.extend(["nexus-prime"])

    log.info("Starting NEXUS-PRIME bot (Red-DiscordBot v3.5+)")
    await red_main.main()


def _install_signal_handlers(loop: asyncio.AbstractEventLoop) -> None:
    """
    Attach SIGINT and SIGTERM handlers for clean shutdown on Unix systems.

    On Windows, signal handling via the event loop is not supported, so
    we skip this and rely on KeyboardInterrupt propagation instead.
    """
    if sys.platform == "win32":
        return

    def _handle_signal(sig: signal.Signals) -> None:
        log.info("Received signal %s — initiating clean shutdown", sig.name)
        tasks = asyncio.all_tasks(loop)
        for task in tasks:
            task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _handle_signal, sig)


def run() -> None:
    """
    Entry point: select the best available asyncio runner and start the bot.

    Strategy:
    1. Python 3.12+ with uvloop (Linux only)  → asyncio.Runner with loop_factory
    2. Python 3.12+ without uvloop            → asyncio.Runner with default loop
    3. Python < 3.12                           → asyncio.run() fallback
    """
    _configure_logging()
    loop_factory = _get_loop_factory()

    # asyncio.Runner was stabilised in Python 3.11 and is the preferred
    # mechanism from 3.12 onwards because it supports loop_factory.
    if sys.version_info >= (3, 11):
        log.info(
            "Python %d.%d detected — using asyncio.Runner",
            sys.version_info.major,
            sys.version_info.minor,
        )
        runner_kwargs: dict = {}
        if loop_factory is not None:
            runner_kwargs["loop_factory"] = loop_factory

        try:
            with asyncio.Runner(**runner_kwargs) as runner:
                _install_signal_handlers(runner.get_loop())
                runner.run(_main())
        except (KeyboardInterrupt, SystemExit):
            log.info("Shutdown complete")
        except Exception:
            log.exception("Unhandled exception in main runner")
            sys.exit(1)
    else:
        # Fallback for Python 3.10 / 3.11 without asyncio.Runner factory support.
        log.info(
            "Python %d.%d detected — using asyncio.run() fallback",
            sys.version_info.major,
            sys.version_info.minor,
        )
        if loop_factory is not None:
            # Manually create and set the loop before asyncio.run().
            loop = loop_factory()
            asyncio.set_event_loop(loop)
            _install_signal_handlers(loop)
            try:
                loop.run_until_complete(_main())
            except (KeyboardInterrupt, SystemExit):
                log.info("Shutdown complete")
            except Exception:
                log.exception("Unhandled exception in main loop")
                sys.exit(1)
            finally:
                try:
                    _cancel_all_tasks(loop)
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.run_until_complete(loop.shutdown_default_executor())
                finally:
                    asyncio.set_event_loop(None)
                    loop.close()
        else:
            try:
                asyncio.run(_main())
            except (KeyboardInterrupt, SystemExit):
                log.info("Shutdown complete")
            except Exception:
                log.exception("Unhandled exception in asyncio.run()")
                sys.exit(1)


def _cancel_all_tasks(loop: asyncio.AbstractEventLoop) -> None:
    """Cancel all outstanding tasks on the given loop during teardown."""
    tasks = asyncio.all_tasks(loop)
    if not tasks:
        return
    log.debug("Cancelling %d outstanding task(s)", len(tasks))
    for task in tasks:
        task.cancel()
    loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
    for task in tasks:
        if task.cancelled():
            continue
        if task.exception() is not None:
            loop.call_exception_handler(
                {
                    "message": "Unhandled exception during shutdown",
                    "exception": task.exception(),
                    "task": task,
                }
            )


if __name__ == "__main__":
    run()
