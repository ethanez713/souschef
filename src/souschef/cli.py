"""Command line entry points for setup and maintenance."""

from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import make_url

from souschef.config import get_settings
from souschef.storage import Storage

BACKUP_PREFIX = "backups"


def _snapshots(storage: Storage) -> list[str]:
    return [k for k in storage.keys(BACKUP_PREFIX) if k.endswith(".db")]


def cmd_init(_args: argparse.Namespace) -> int:
    """Create the schema, generate missing keys, and load the ingredient catalog."""
    from souschef.config import ensure_local_secrets
    from souschef.core.seeding import seed_ingredients
    from souschef.db import session_scope
    from souschef.schema import upgrade_schema

    settings = get_settings()
    generated = ensure_local_secrets()
    if generated:
        print(f"Generated {', '.join(generated)} in {settings.config_dir}")

    if not settings.database_url:
        settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    upgrade_schema(settings.sqlalchemy_url)

    with session_scope() as session:
        created, updated, aliases = seed_ingredients(session)
    print(f"Catalog ready: {created} new, {updated} updated, {aliases} aliases added.")
    return 0


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _save_snapshot() -> str:
    """Snapshot the configured database into storage and return its key."""
    from souschef.snapshots import snapshot_postgres, snapshot_sqlite
    from souschef.storage import get_storage

    settings = get_settings()
    key = f"{BACKUP_PREFIX}/{_snapshot_stem()}-{_stamp()}.db"
    with tempfile.TemporaryDirectory() as scratch:
        staged = Path(scratch) / "snapshot.db"
        if settings.database_url:
            snapshot_postgres(settings.sqlalchemy_url, staged)
        else:
            snapshot_sqlite(settings.db_path, staged)
        get_storage().write(key, staged.read_bytes())
    return key


def _snapshot_stem() -> str:
    """Hosted and local snapshots share a directory; each is pruned on its own."""
    return "hosted" if get_settings().database_url else "souschef"


def cmd_backup(args: argparse.Namespace) -> int:
    """Snapshot the database into the storage backend."""
    from souschef.storage import get_storage

    settings = get_settings()
    if not settings.database_url and not settings.db_path.is_file():
        print(f"No database at {settings.db_path}", file=sys.stderr)
        return 1

    key = _save_snapshot()
    storage = get_storage()
    prefix = f"{BACKUP_PREFIX}/{_snapshot_stem()}-"
    snapshots = [k for k in _snapshots(storage) if k.startswith(prefix)]
    stale = snapshots[: -max(1, args.keep)]
    for old in stale:
        storage.delete(old)

    print(f"Saved {key} to {storage.location}")
    if stale:
        print(f"Removed {len(stale)} older snapshot(s), keeping {args.keep}.")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    """Replace the live database with a snapshot. Stop a local app first."""
    from souschef.storage import get_storage

    settings = get_settings()
    storage = get_storage()
    snapshots = _snapshots(storage)

    if not args.snapshot:
        if not snapshots:
            print(f"No snapshots in {storage.location}. Run: souschef backup")
            return 1
        print("Snapshots, oldest first:")
        for key in snapshots:
            print(f"  {key}")
        print("\nRestore one with: souschef restore <key>")
        return 0

    key = args.snapshot if "/" in args.snapshot else f"{BACKUP_PREFIX}/{args.snapshot}"
    if key not in snapshots:
        print(f"No such snapshot: {key}", file=sys.stderr)
        return 1

    if settings.database_url:
        _restore_hosted(storage.read(key))
    else:
        _restore_file(settings.db_path, storage.read(key))
    print(f"Restored {key} into {settings.database_label}")
    return 0


def _restore_hosted(data: bytes) -> None:
    from souschef.snapshots import has_data, restore_postgres

    url = get_settings().sqlalchemy_url
    if has_data(url):
        print(f"Previous database saved as {_save_snapshot()}")
    with tempfile.TemporaryDirectory() as scratch:
        staged = Path(scratch) / "snapshot.db"
        staged.write_bytes(data)
        print(f"Copied {restore_postgres(staged, url)} rows")


def _restore_file(db_path: Path, data: bytes) -> None:
    from souschef.schema import upgrade_schema

    staged = db_path.with_name(db_path.name + ".restoring")
    staged.parent.mkdir(parents=True, exist_ok=True)
    staged.write_bytes(data)
    staged.chmod(0o600)
    upgrade_schema(make_url(f"sqlite+pysqlite:///{staged}"))

    if db_path.is_file():
        aside = f"{db_path.name}.replaced-{_stamp()}"
        # The write-ahead log moves too. It can hold the newest writes of the database
        # it belongs to, and SQLite would replay it into the restored one.
        for suffix in ("", "-wal", "-shm"):
            part = db_path.with_name(db_path.name + suffix)
            if part.exists():
                part.replace(db_path.with_name(aside + suffix))
        print(f"Previous database moved to {db_path.with_name(aside)}")
    staged.replace(db_path)


def cmd_rebuild(args: argparse.Namespace) -> int:
    """Recompute pantry levels by replaying the event ledger."""
    from sqlalchemy import select

    from souschef.core.inventory import rebuild_from_ledger
    from souschef.db import session_scope
    from souschef.models import User

    with session_scope() as session:
        users = session.scalars(select(User).order_by(User.id)).all()
        if args.user:
            users = [u for u in users if u.username == args.user.strip().casefold()]
            if not users:
                print(f"No such user: {args.user}", file=sys.stderr)
                return 1

        total = 0
        for user in users:
            count = rebuild_from_ledger(session, user.id)
            print(f"  {user.username}: {count} pantry rows")
            total += count

    print(f"Rebuilt {total} pantry rows from the ledger.")
    return 0


def cmd_users(_args: argparse.Namespace) -> int:
    """List accounts."""
    from sqlalchemy import select

    from souschef.db import session_scope
    from souschef.models import User

    with session_scope() as session:
        users = session.scalars(select(User).order_by(User.id)).all()
        if not users:
            print("No accounts yet.")
            return 0
        for user in users:
            flags = " ".join(
                f for f in ("admin" if user.is_admin else "", "" if user.is_active else "disabled")
                if f
            )
            print(f"  {user.id:>3}  {user.username:<24} {flags}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from souschef.config import LOOPBACK_HOSTS

    if args.host not in LOOPBACK_HOSTS:
        print(
            "there is no sign-in, reach it from other devices via `tailscale serve`",
            file=sys.stderr,
        )
        return 2

    # The app already logs method and path. Uvicorn's access line includes the
    # query string, which is where a shared recipe URL sits.
    uvicorn.run(
        "souschef.web.app:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
        access_log=False,
    )
    return 0


def cmd_config(_args: argparse.Namespace) -> int:
    from souschef.storage import get_storage

    settings = get_settings()
    print(f"data dir      : {settings.data_dir}")
    print(f"config dir    : {settings.config_dir}")
    print(f"database      : {settings.database_label}")
    print(f"files         : {settings.storage_backend} -> {get_storage().location}")
    print(f"external calls: {'BLOCKED' if settings.no_external else 'allowed'}")
    print(f"secret key    : {'set' if settings.secret_key else 'MISSING'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="souschef", description="Pantry-aware meal planner")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database and load the catalog").set_defaults(
        func=cmd_init
    )
    sub.add_parser("config", help="show the effective configuration").set_defaults(
        func=cmd_config
    )
    sub.add_parser("users", help="list accounts").set_defaults(func=cmd_users)

    rebuild = sub.add_parser("rebuild", help="replay the ledger into pantry levels")
    rebuild.add_argument("--user", default=None, help="one username (default: everyone)")
    rebuild.set_defaults(func=cmd_rebuild)

    backup = sub.add_parser("backup", help="snapshot the database")
    backup.add_argument("--keep", type=int, default=14, help="snapshots to retain (default 14)")
    backup.set_defaults(func=cmd_backup)

    restore = sub.add_parser("restore", help="restore a snapshot (list them with no argument)")
    restore.add_argument("snapshot", nargs="?", default="")
    restore.set_defaults(func=cmd_restore)

    serve = sub.add_parser("serve", help="run the web app")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--reload", action="store_true")
    serve.set_defaults(func=cmd_serve)

    parser.add_argument(
        "--log-level", default=None, help="DEBUG, INFO, WARNING, ERROR (default from env)"
    )

    args = parser.parse_args(argv)

    from souschef.logconfig import configure
    from souschef.snapshots import SnapshotError

    configure(args.log_level, force=True)
    try:
        return args.func(args)
    except SnapshotError as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
