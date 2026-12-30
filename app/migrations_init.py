"""Run the application's migration sequence as a standalone command."""

from contextlib import redirect_stderr, redirect_stdout
import logging
import os
import sys


def _migrate() -> str | None:
    """Return a safe diagnostic on failure; never report raw DB errors."""
    try:
        from app.database import DatabaseLifecycle, get_database_url

        # Use the normal settings (environment or .env), never a fallback URL.
        database = DatabaseLifecycle(get_database_url())
        engine = database.sync_engine
    except Exception:
        return "Invalid migration configuration: check DATABASE_URL and required application settings."

    try:
        url = engine.url
        if url.get_backend_name() == "postgresql":
            if not url.database:
                return "DATABASE_URL must explicitly name the PostgreSQL database."
            # The psycopg dialect lets query arguments override the URL path.
            if url.query.get("dbname", url.database) != url.database:
                return "DATABASE_URL query parameter dbname must match the database in the URL path."

        from app.services.system.migration_service import MigrationService

        if not MigrationService.for_engine(engine).run_migrations():
            return "Database migration failed; resolve the failure before retrying."
    finally:
        database.dispose_sync()
    return None


def main() -> int:
    # Legacy scripts both log and print exceptions. These can contain connection
    # parameters and SQL values, so expose only fixed CLI diagnostics.
    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with (
            open(os.devnull, "w") as sink,
            redirect_stdout(sink),
            redirect_stderr(sink),
        ):
            error = _migrate()
    except KeyboardInterrupt:
        print("Database migration interrupted.", file=sys.stderr)
        return 130
    except Exception:
        error = "Database migration failed; check the connection and database state."
    finally:
        logging.disable(previous_level)

    if error is not None:
        print(error, file=sys.stderr)
        return 1
    print("Database migrations completed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
