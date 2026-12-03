"""Prepare credentials and identity for a systemd monitoring pilot."""
import argparse
from pathlib import Path
import shutil

from dotenv import dotenv_values
from pydantic import ValidationError

from models import Settings, load_settings
from utils.database import run_psql


def resolved_agent_env(source, deployed, local_identity, deployed_identity, *, telegram=True):
    previous = dotenv_values(deployed)
    local = dotenv_values(source)
    keys = {field.upper() for field in Settings.model_fields}
    values = {key: value for key, value in previous.items() if key in keys and value is not None}
    values.update({key: value for key, value in local.items() if key in keys and value is not None})

    def saved_id(path):
        return path.read_text().strip() if path.is_file() else ""

    def chosen(value):
        return (value or "").strip()

    identity = (chosen(previous.get("SERVER_ID")) or saved_id(deployed_identity)
                or chosen(local.get("SERVER_ID")) or saved_id(local_identity))
    values["SERVER_ID"] = identity
    values.update(DB_ENABLED="true", DB_AUTO_CREATE="false", TELEGRAM_ENABLED="true" if telegram else "false",
                  COMPONENTS_ENABLED="true", NETWORK_ENABLED="true")
    if any(any(character in value for character in ("\r", "\n", "\x00")) or "${" in value
           for value in values.values()):
        raise ValueError("Agent environment values must resolve to single-line literals.")
    return values


def quoted(value):
    return "'" + value.replace(chr(92), chr(92) * 2).replace("'", chr(92) + "'") + "'"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    parser.add_argument("--env", type=Path, required=True)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--deployed", type=Path)
    parser.add_argument("--local-id", type=Path)
    parser.add_argument("--service-id", type=Path)
    parser.add_argument("--no-telegram", action="store_true")
    args = parser.parse_args()
    try:
        if args.source is not None:
            values = resolved_agent_env(args.source, args.deployed, args.local_id, args.service_id,
                                        telegram=not args.no_telegram)
            args.env.write_text("".join(f"{key}={quoted(value)}\n" for key, value in values.items()))
        settings = load_settings(args.settings, args.env, telegram_off=False)
        if not settings.db_enabled or (not args.no_telegram and not settings.telegram_enabled):
            raise ValueError("Enable PostgreSQL and Telegram for fleet monitoring.")
        if args.source is None:
            access = run_psql(settings, shutil.which("psql"), """
                SELECT CASE
                  WHEN to_regclass('public.agent_health_events') IS NULL THEN 'missing table'
                  WHEN NOT has_table_privilege(to_regclass('public.agent_health_events'), 'INSERT')
                    OR NOT has_table_privilege(to_regclass('public.agent_health_events'), 'SELECT')
                    OR NOT has_database_privilege(current_database(), 'TEMP')
                  THEN 'missing writer privileges'
                  ELSE 'ready'
                END;
            """, output=True)
            if access != "ready":
                print(f"Database writer preflight failed: {access or 'connection failed'}.")
                return 1
            print("Database writer preflight passed.")
    except ValidationError as error:
        for issue in error.errors(include_url=False, include_input=False, include_context=False):
            setting = ".".join(str(part).upper() for part in issue["loc"]) or "Agent settings"
            print(f"{setting}: {issue['msg']}")
        return 1
    except (OSError, ValueError) as error:
        print(f"Agent setup failed: {error}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
