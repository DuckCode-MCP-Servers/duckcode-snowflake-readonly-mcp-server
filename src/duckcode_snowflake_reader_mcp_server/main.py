#!/usr/bin/env python3

"""Duckcode Snowflake Reader MCP server entry point."""

from __future__ import annotations

import argparse
import json
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Dict, Mapping, Optional

import snowflake.connector
from snowflake.connector import DictCursor
from mcp.server.fastmcp import FastMCP


REQUIRED_FIELDS = {
    "account",
    "user",
    "password",
    "warehouse",
    "database",
    "schema",
    "role",
}
OPTIONAL_FIELDS = {
    "authenticator",
    "private_key_path",
    "private_key_passphrase",
}
ALLOWED_FIELDS = REQUIRED_FIELDS | OPTIONAL_FIELDS


class ConfigurationError(RuntimeError):
    """Raised when connection configuration is missing or invalid."""


@dataclass(frozen=True)
class SnowflakeConnectionConfig:
    """Validated Snowflake connection settings."""

    account: str
    user: str
    password: str
    warehouse: str
    database: str
    schema: str
    role: str
    authenticator: Optional[str] = None
    private_key_path: Optional[str] = None
    private_key_passphrase: Optional[str] = None

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "SnowflakeConnectionConfig":
        missing = [field for field in REQUIRED_FIELDS if not payload.get(field)]
        if missing:
            raise ConfigurationError(
                "Missing required Snowflake settings: " + ", ".join(sorted(missing))
            )

        disallowed = sorted(set(payload.keys()) - ALLOWED_FIELDS)
        if disallowed:
            raise ConfigurationError(
                "Unsupported Snowflake settings detected: " + ", ".join(disallowed)
            )

        def sanitize(field: str) -> Optional[str]:
            if field not in payload:
                return None
            value = payload[field]
            if value is None:
                return None
            if not isinstance(value, str):
                raise ConfigurationError(f"Value for '{field}' must be provided as a string")
            trimmed = value.strip()
            if field in REQUIRED_FIELDS and not trimmed:
                raise ConfigurationError(f"Value for '{field}' cannot be empty")
            return trimmed

        return cls(
            account=sanitize("account") or "",
            user=sanitize("user") or "",
            password=sanitize("password") or "",
            warehouse=sanitize("warehouse") or "",
            database=sanitize("database") or "",
            schema=sanitize("schema") or "",
            role=sanitize("role") or "",
            authenticator=sanitize("authenticator"),
            private_key_path=sanitize("private_key_path"),
            private_key_passphrase=sanitize("private_key_passphrase"),
        )

    def as_connector_kwargs(self) -> Dict[str, Any]:
        details: Dict[str, Any] = {
            "account": self.account,
            "user": self.user,
            "password": self.password,
            "warehouse": self.warehouse,
            "database": self.database,
            "schema": self.schema,
            "role": self.role,
        }

        if self.authenticator:
            details["authenticator"] = self.authenticator
        if self.private_key_path:
            details["private_key_path"] = self.private_key_path
        if self.private_key_passphrase:
            details["private_key_passphrase"] = self.private_key_passphrase

        return details


class SnowflakeConnectionManager:
    """Lazy Snowflake connection manager with lifecycle awareness."""

    def __init__(self) -> None:
        self._connection: Optional[snowflake.connector.SnowflakeConnection] = None
        self._config: Optional[SnowflakeConnectionConfig] = None

    def configure(self, config: SnowflakeConnectionConfig) -> None:
        self._config = config
        self.close()

    def get_connection(self) -> snowflake.connector.SnowflakeConnection:
        if self._config is None:
            raise ConfigurationError("Snowflake connection is not configured")
        if self._connection is None:
            try:
                self._connection = snowflake.connector.connect(
                    **self._config.as_connector_kwargs()
                )
            except Exception as exc:  # pragma: no cover - surfacing connector errors
                raise ConfigurationError("Unable to establish Snowflake connection") from exc
        return self._connection

    def close(self) -> None:
        if self._connection is not None:
            try:
                self._connection.close()
            finally:
                self._connection = None


connection_manager = SnowflakeConnectionManager()
_PARSED_ARGS: Optional[argparse.Namespace] = None


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse CLI arguments supporting multiple secure credential sources."""
    parser = argparse.ArgumentParser(
        description="Duckcode Snowflake Reader MCP server",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--connection",
        dest="connection_json",
        help="Snowflake connection JSON (overrides values from --connection-file)",
    )
    parser.add_argument(
        "--connection-file",
        type=Path,
        help="Path to a JSON file containing Snowflake connection settings",
    )
    parser.add_argument(
        "--env-prefix",
        dest="env_prefix",
        help=(
            "Environment variable prefix to source secrets (e.g. DUCKCODE_SNOWFLAKE_). "
            "Values with this prefix override file or inline JSON values."
        ),
    )
    return parser.parse_args(argv)


def _parse_json_payload(raw: str, source: str) -> Dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigurationError(f"Invalid JSON provided via {source}") from exc

    if not isinstance(payload, Mapping):
        raise ConfigurationError(f"Configuration from {source} must be a JSON object")

    return dict(payload)


def _load_json_file(path: Path) -> Dict[str, Any]:
    if not path:
        return {}
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigurationError(f"Connection file '{path}' was not found") from exc
    except OSError as exc:
        raise ConfigurationError(f"Unable to read connection file '{path}'") from exc

    return _parse_json_payload(content, source=str(path))


def _load_env_values(prefix: str) -> Dict[str, Any]:
    normalized = prefix.rstrip("_") + "_"
    values: Dict[str, Any] = {}

    for field in ALLOWED_FIELDS:
        env_key = f"{normalized}{field}".upper()
        if env_key in os.environ:
            values[field] = os.environ[env_key]

    if not values:
        raise ConfigurationError(
            f"No environment variables found using prefix '{normalized}'"
        )

    return values


def _build_connection_config(arguments: argparse.Namespace) -> SnowflakeConnectionConfig:
    combined: Dict[str, Any] = {}

    if getattr(arguments, "connection_file", None):
        combined.update(_load_json_file(arguments.connection_file))

    if getattr(arguments, "connection_json", None):
        combined.update(
            _parse_json_payload(arguments.connection_json, source="--connection")
        )

    if getattr(arguments, "env_prefix", None):
        combined.update(_load_env_values(arguments.env_prefix))

    if not combined:
        raise ConfigurationError(
            "Provide Snowflake credentials via --connection, --connection-file, or --env-prefix"
        )

    return SnowflakeConnectionConfig.from_mapping(combined)


@asynccontextmanager
async def app_lifespan(_: FastMCP) -> AsyncIterator[None]:
    if _PARSED_ARGS is None:
        raise ConfigurationError("Server invoked without parsed CLI arguments")

    try:
        config = _build_connection_config(_PARSED_ARGS)
        connection_manager.configure(config)
        yield
    except ConfigurationError as exc:
        raise RuntimeError(str(exc)) from exc
    finally:
        connection_manager.close()


mcp = FastMCP("duckcode-snowflake-reader", lifespan=app_lifespan)


def _fetch_all(cursor_sql: str, params: Optional[tuple[Any, ...]] = None) -> str:
    connection = connection_manager.get_connection()
    with connection.cursor(DictCursor) as cursor:
        cursor.execute(cursor_sql, params)
        rows = cursor.fetchall()
    return json.dumps(rows, default=str, indent=2)


def validate_table_name(table_name: str) -> bool:
    """Ensure table identifiers contain safe characters only."""

    pattern = r"^[A-Za-z0-9_\.]+$"
    return bool(re.match(pattern, table_name))


READ_ONLY_STARTERS = {"SELECT", "SHOW", "DESC", "DESCRIBE", "WITH", "EXPLAIN"}
FORBIDDEN_KEYWORDS = {
    "ALTER",
    "COMMIT",
    "CREATE",
    "DELETE",
    "DROP",
    "GRANT",
    "INSERT",
    "MERGE",
    "REVOKE",
    "ROLLBACK",
    "TRUNCATE",
    "UPDATE",
}


def validate_sql_query(sql: str) -> bool:
    """Check that the SQL statement is read-only and does not contain dangerous tokens."""

    if not sql or not sql.strip():
        return False

    sql_upper = sql.upper()
    if ";" in sql_upper:
        return False

    if any(keyword in sql_upper for keyword in FORBIDDEN_KEYWORDS):
        return False

    first_token = sql_upper.split(None, 1)[0]
    return first_token in READ_ONLY_STARTERS


@mcp.resource("snowflake://tables")
def list_tables() -> str:
    """Return metadata for tables visible to the configured Snowflake role."""

    try:
        return _fetch_all("SHOW TABLES")
    except ConfigurationError as exc:
        raise RuntimeError(str(exc)) from exc
    except Exception as exc:  # pragma: no cover - surface connector/runtime errors
        raise RuntimeError(f"Failed to list tables: {exc}") from exc


@mcp.resource("snowflake://schema/{table_name}")
def get_table_schema(table_name: str) -> str:
    """Return column metadata for a fully qualified table."""

    if not validate_table_name(table_name):
        raise ValueError("Table name contains unsupported characters")

    try:
        return _fetch_all("DESC TABLE IDENTIFIER(?)", (table_name,))
    except ConfigurationError as exc:
        raise RuntimeError(str(exc)) from exc
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"Failed to retrieve table schema: {exc}") from exc


@mcp.tool()
def query(sql: str) -> str:
    """Execute a read-only Snowflake query and return the results as JSON."""

    if not validate_sql_query(sql):
        raise ValueError("Only single-statement read-only queries are permitted")

    try:
        return _fetch_all(sql)
    except ConfigurationError as exc:
        raise RuntimeError(str(exc)) from exc
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"Failed to execute query: {exc}") from exc


def main() -> None:
    global _PARSED_ARGS
    try:
        _PARSED_ARGS = parse_args()
        mcp.run()
    except KeyboardInterrupt:
        print("\nDuckcode Snowflake Reader MCP server stopped by user")


if __name__ == "__main__":
    main()
