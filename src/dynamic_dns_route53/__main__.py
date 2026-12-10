"""Entrypoint: `python -m dynamic_dns_route53 [--validate-only]`.

This is the single place that logs the final error of a run and sets the exit code.
"""

import argparse
import logging
import signal
import sys
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from types import FrameType
from typing import NoReturn

from dynamic_dns_route53 import __version__
from dynamic_dns_route53.config import load_config
from dynamic_dns_route53.errors import ConfigError, DdnsError, Terminated
from dynamic_dns_route53.logs import configure_logging
from dynamic_dns_route53.settings import load_settings
from dynamic_dns_route53.sync import RunResult, SideEffects, run_sync

logger = logging.getLogger("dynamic_dns_route53")

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_TERMINATED = 128 + signal.SIGTERM


def _terminate(signum: int, frame: FrameType | None) -> NoReturn:
    raise Terminated(
        f"terminated by {signal.Signals(signum).name}, e.g. because the Job's "
        "activeDeadlineSeconds was reached"
    )


@contextmanager
def _sigterm_raises() -> Generator[None]:
    """Turn SIGTERM into an exception, so a killed run still ends with a run_failed line."""
    previous = signal.signal(signal.SIGTERM, _terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m dynamic_dns_route53",
        description="Keeps DNS records of one domain in AWS Route53 up to date.",
    )
    parser.add_argument(
        "--validate-only",
        action="store_true",
        help="only validate the settings and the config file, without network or AWS access",
    )
    parser.add_argument("--version", action="version", version=__version__)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, effects: SideEffects | None = None) -> int:
    args = _parse_args(argv)
    with _sigterm_raises():
        return _run(args, effects)


def _run(args: argparse.Namespace, effects: SideEffects | None) -> int:
    mode = "validate_only" if args.validate_only else "sync"
    started = time.monotonic()
    configure_logging("INFO")  # until the settings are loaded

    result = RunResult()

    def duration_ms() -> int:
        return round((time.monotonic() - started) * 1000)

    def failed(**fields: object) -> dict[str, object]:
        extra: dict[str, object] = {
            "event": "run_failed",
            "mode": mode,
            "duration_ms": duration_ms(),
            **fields,
        }
        if mode == "sync":
            extra["route53_api_calls"] = result.route53_api_calls
            if result.change_id is not None:
                extra["change_id"] = result.change_id  # the change may still be applied
        return extra

    try:
        settings = load_settings()
        configure_logging(settings.log_level)
        config = load_config(settings.config_file)
        logger.info(
            "config file is valid",
            extra={
                "event": "config_valid",
                "config_file": str(settings.config_file),
                "record_count": len(config.records),
                "hosted_zone_id": config.hosted_zone_id,
            },
        )
        if args.validate_only:
            logger.info(
                "validation finished",
                extra={"event": "run_finished", "mode": mode, "duration_ms": duration_ms()},
            )
            return EXIT_OK
        run_sync(config, settings, effects, result)
        actions = result.actions
        logger.info(
            "run finished: %d unchanged, %d created, %d updated%s, %d Route53 API call(s)",
            actions["unchanged"],
            actions["create"],
            actions["update"],
            f", {actions['dry_run']} dry run" if settings.dry_run else "",
            result.route53_api_calls,
            extra={
                "event": "run_finished",
                "mode": mode,
                "dry_run": settings.dry_run,
                "records_unchanged": actions["unchanged"],
                "records_created": actions["create"],
                "records_updated": actions["update"],
                "records_dry_run": actions["dry_run"],
                "route53_api_calls": result.route53_api_calls,
                "change_id": result.change_id,
                "duration_ms": duration_ms(),
            },
        )
        return EXIT_OK
    except DdnsError as exc:
        extra = failed(error_type=type(exc).__name__, error=str(exc))
        if isinstance(exc, ConfigError):
            extra["error_count"] = len(exc.details)
        logger.error("run failed: %s", exc, extra=extra)
        return EXIT_FAILED
    except Terminated as exc:
        logger.error(
            "run failed: %s", exc, extra=failed(error_type=type(exc).__name__, error=str(exc))
        )
        return EXIT_TERMINATED
    except Exception as exc:
        logger.exception("run failed with an unexpected error: %s", exc, extra=failed())
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
