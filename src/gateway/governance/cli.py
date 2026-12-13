"""CLI entry point: ``gateway verify-audit`` (see pyproject [project.scripts])."""

import argparse
import asyncio
import sys

from gateway.governance.audit_log import verify_audit_chain as _verify


async def _run(db_path: str | None, secret: str | None) -> int:
    result = await _verify(db_path=db_path, secret=secret)
    status = "OK" if result.ok else "CORRUPTED"
    print(f"audit chain {status}: {result.entries_checked} entries checked")
    if result.corrupted_ids:
        print(f"corrupted entry ids: {result.corrupted_ids}")
        if result.reason:
            print(result.reason)
    return 0 if result.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gateway")
    sub = parser.add_subparsers(dest="command", required=True)
    verify = sub.add_parser("verify-audit", help="verify the HMAC audit chain")
    verify.add_argument(
        "--db", default=None, help="audit SQLite path (default: AUDIT_LOG_PATH env)"
    )
    verify.add_argument(
        "--secret", default=None, help="HMAC secret (default: AUDIT_SECRET env)"
    )
    args = parser.parse_args(argv)
    if args.command == "verify-audit":
        return asyncio.run(_run(args.db, args.secret))
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
