# Copyright (c) 2025 Mimer Information Technology

# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
#
# See license for more details.

import os
from fastmcp import FastMCP, Context
from fastmcp.exceptions import ToolError
from fastmcp.prompts import Message
from mcp.types import ToolAnnotations
from pydantic import Field
from mimer_mcp_server.database import (
    DDLGenerator,
    SchemaInspector,
    StoredProcedureManager,
    init_db_pool,
    close_db_pool,
    get_connection,
    get_sqlmonitor_stats,
    get_miminfo_stats,
    get_query_plan as _get_query_plan,
    IndexManager,
)
import logging
import mimer_mcp_server.config as config
from mimer_mcp_server.auth import StaticTokenAuthProvider
from typing import Annotated, Literal
import re

from contextlib import asynccontextmanager


def setup_logging(
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
) -> logging.Logger:
    """Set up logging for the MCP server based on configuration."""

    try:
        numeric_level = getattr(logging, log_level.upper())
    except AttributeError:
        raise ValueError(
            f"Invalid log level: {log_level}. "
            f"Must be one of: DEBUG, INFO, WARNING, ERROR, CRITICAL"
        )

    logger = logging.getLogger("mimer_mcp_server")
    logger.setLevel(numeric_level)

    # Create console handler
    console = logging.StreamHandler()
    console.setLevel(numeric_level)
    formatter = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    console.setFormatter(formatter)
    logger.addHandler(console)
    logger.info(f"Logging level set to {numeric_level}")

    return logger


logger = setup_logging(config.LOG_LEVEL)


@asynccontextmanager
async def lifespan(server: FastMCP):
    """Manage database connection pool lifecycle for the FastMCP server.

    This context manager:
    - Initializes the database connection pool on server startup
    - Keeps it alive for the duration of the server's lifetime
    - Closes it on server shutdown
    """

    # Startup: Initialize the database connection pool
    logger.debug("Starting up: Initializing the database connection pool")
    try:
        init_db_pool()
        logger.info("Database connection pool established successfully")
    except Exception as e:
        logger.error(f"Failed to initialize database connection pool: {e}")
        raise

    try:
        yield
    finally:
        # Shutdown: Close the database connection pool (if initialized)
        logger.info("Shutting down: Closing the database connection pool")
        try:
            close_db_pool()
            logger.info("Database connection pool closed successfully")
        except Exception as e:
            logger.error(f"Failed to close database connection pool: {e}")


# Create MCP server
mcp = FastMCP(name="Mimer MCP Server", lifespan=lifespan)
READ_ONLY_INTERNAL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    idempotentHint=True,
    openWorldHint=False,
)
# Shared annotation profile for reversible write tools.
# Use this for state-changing operations that are not read-only,
# are generally non-idempotent, and are not inherently destructive.
# If a new write tool can permanently delete/overwrite data, prefer
# an explicit per-tool annotation with destructiveHint=True.
WRITE_OPERATION_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)


@mcp.tool(
    description="List all available schemas in the database",
    tags={"read"},
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def list_schemas() -> list[str]:
    """List all available schemas in the database.

    Returns:
        A list of schema names."""

    try:
        with get_connection() as con:
            logger.debug("Listing schemas")
            with con.cursor() as cursor:
                cursor.execute("SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA")
                return [row[0] for row in cursor.fetchall()]
    except Exception as e:
        logger.error(f"Error listing schemas: {e}")
        raise ToolError(f"Error listing schemas: {e}")


@mcp.tool(
    description="List table names from the specified schema",
    tags={"read"},
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def list_table_names(
    schema: Annotated[str, "Schema name to filter tables"],
) -> list[str]:
    """List table names from the specified schema.

    Args:
        schema (str): The schema name to filter tables.

    Returns:
        A list of table names in the given schema.

    Raises:
        ValueError: if the schema does not exist or no tables are found."""
    try:
        with get_connection() as con:
            logger.debug(f"Listing table names for schema '{schema}'")
            cursor = con.cursor()
            query = (
                "SELECT TABLE_NAME "
                "FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_TYPE = 'BASE TABLE' "
                "AND TABLE_SCHEMA <> 'SYSTEM' "
                "AND TABLE_SCHEMA = ?"
            )
            cursor.execute(query, [schema])
            tables = cursor.fetchall()

            if not tables:
                # Check if schema exists
                if not SchemaInspector(con).schema_exists(schema):
                    message = (
                        f"Schema '{schema}' does not exist or no tables found in it."
                    )
                    logger.error(message)
                    cursor.close()
                    raise ValueError(message)

            result = [table[0] for table in tables]
            cursor.close()
            return result
    except Exception as e:
        logger.error(f"Error listing table names for schema '{schema}': {e}")
        raise ToolError(f"Error listing table names for schema '{schema}': {e}")


@mcp.tool(
    description="Get detailed table schemas and sample rows",
    tags={"read"},
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def get_table_info(
    table_names: Annotated[list[str], "Names of the tables"],
    schema: Annotated[str, "Schema name"],
    sample_size: Annotated[int, "Number of sample rows to include"] = 3,
) -> str:
    """Get detailed table schemas and sample rows.

    Args:
        table_names (list[str]): List of table names to get info for.
        schema (str): The schema name to get info for.
        sample_size (int): Number of sample rows to include.

    Returns:
        Formatted string with CREATE TABLE and sample rows.
    """
    logger.debug(f"Getting table info for tables '{table_names}' in schema '{schema}'")
    try:
        with get_connection() as con:
            return DDLGenerator(con).format_table_info_with_samples(
                table_names,
                schema,
                sample_size,
            )
    except Exception as e:
        logger.error(
            f"Error getting table info for tables '{table_names}' in schema '{schema}': {e}"
        )
        raise ToolError(
            f"Error getting table info for tables '{table_names}' in schema '{schema}': {e}"
        )


@mcp.tool(
    description="Execute a SQL SELECT query and return the results as a list of dictionaries",
    timeout=300.0,
    tags={
        "write" if config.DB_READONLY.lower() not in {"1", "true", "yes"} else "read"
    },
    annotations=(
        READ_ONLY_INTERNAL_ANNOTATIONS
        if config.DB_READONLY.lower() in {"1", "true", "yes"}
        else ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=True,
            idempotentHint=False,
            openWorldHint=False,
        )
    ),
)
async def execute_query(
    query: Annotated[str, "SQL query to execute"],
    params: Annotated[list[str], "Parameters for the SQL query"] = [],
    ctx: Context = None,
) -> list[dict]:
    """Execute a SQL query and return the results as a list of dictionaries.

    Args:
        query (str): The SQL query to execute.
        params (list[str]): Parameters for the SQL query.
        ctx (Context): Injected by FastMCP — not exposed as an MCP input parameter.

    Returns:
        A list of rows, each represented as a dictionary mapping column names to values.

    Raises:
        ValueError: if the query is not a SELECT statement.
    """
    logger.debug(f"Executing query: {query}")
    readonly = config.DB_READONLY.lower() in {"1", "true", "yes"}
    if readonly and not re.match(r"^\s*SELECT\b", query, re.IGNORECASE):
        raise ToolError("Only SELECT queries are allowed.")
    await ctx.report_progress(progress=0)
    try:
        with get_connection() as con:
            with con.cursor() as cursor:
                cursor.execute(query, params)
                columns = [desc[0] for desc in cursor.description]
                rows = cursor.fetchall()
                result = [dict(zip(columns, row)) for row in rows]
                logger.debug(f"Read query returned {len(result)} rows")
                await ctx.report_progress(progress=1)
                return result
    except Exception as e:
        logger.error(f"Database error executing query '{query}': {e}")
        raise ToolError(f"Database error executing query '{query}': {e}")


@mcp.tool(
    description="List all stored procedures in the database",
    tags={"read"},
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def list_stored_procedures() -> list[dict]:
    """List all stored procedures in the database (only 'READS SQL DATA' procedures).

    Returns:
        A list of stored procedures with schema and name.
    """
    try:
        with get_connection() as con:
            return StoredProcedureManager(con).list_stored_procedures()
    except Exception as e:
        logger.error(f"Error listing stored procedures: {e}")
        raise ToolError(f"Error listing stored procedures: {e}")


@mcp.tool(
    description="Get the definition of a stored procedure",
    tags={"read"},
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def get_stored_procedure_definition(
    procedure_schema: Annotated[str, "Schema name of the stored procedure"],
    procedure_name: Annotated[str, "Name of the stored procedure"],
) -> str:
    """Get the definition of a stored procedure.

    Args:
        procedure_schema (str): Schema name of the stored procedure.
        procedure_name (str): Name of the stored procedure.

    Returns:
        The DDL definition of the stored procedure.
    """
    try:
        with get_connection() as con:
            return StoredProcedureManager(con).get_stored_procedure_definition(
                procedure_schema, procedure_name
            )
    except Exception as e:
        logger.error(
            f"Error getting stored procedure definition for {procedure_schema}.{procedure_name}: {e}"
        )
        raise ToolError(
            f"Error getting stored procedure definition for {procedure_schema}.{procedure_name}: {e}"
        )


@mcp.tool(
    description="Get the parameters of a stored procedure",
    tags={"read"},
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def get_stored_procedure_parameters(
    procedure_schema: Annotated[str, "Schema name of the stored procedure"],
    procedure_name: Annotated[str, "Name of the stored procedure"],
) -> dict:
    """Get the parameters of a stored procedure.

    Args:
        procedure_schema (str): Schema name of the stored procedure.
        procedure_name (str): Name of the stored procedure.

    Returns:
        A dictionary of parameter names and their types.
    """
    try:
        with get_connection() as con:
            return StoredProcedureManager(con).get_stored_procedure_parameters(
                procedure_schema, procedure_name
            )
    except Exception as e:
        logger.error(
            f"Error getting stored procedure parameters for {procedure_schema}.{procedure_name}: {e}"
        )
        raise ToolError(
            f"Error getting stored procedure parameters for {procedure_schema}.{procedure_name}: {e}"
        )


@mcp.tool(
    description="Execute a stored procedure in the database. Call this tool with the appropriate stored procedure name and parameters based on what procedures are available (use list_stored_procedures first if unsure).",
    tags={"read"},
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def execute_stored_procedure(
    procedure_schema: Annotated[str, "Schema name of the stored procedure"],
    procedure_name: Annotated[str, "Name of the stored procedure"],
    parameters: Annotated[
        str,
        "JSON string of parameters for the stored procedure mapping parameter names to values",
    ],
) -> dict:
    """Execute a stored procedure in the database. Call this tool with the appropriate stored procedure name and parameters based on what procedures are available (use list_stored_procedures first if unsure).

    Args:
        procedure_schema (str): Schema name of the stored procedure.
        procedure_name (str): Name of the stored procedure.
        parameters (str): JSON string of parameters for the stored procedure mapping parameter names to values.

    Returns:
        The result of the stored procedure execution as a dictionary.
    """
    try:
        with get_connection() as con:
            return StoredProcedureManager(con).execute_stored_procedure(
                procedure_schema, procedure_name, parameters
            )
    except Exception as e:
        logger.error(
            f"Error executing stored procedure {procedure_schema}.{procedure_name}: {e}"
        )
        raise ToolError(
            f"Error executing stored procedure {procedure_schema}.{procedure_name}: {e}"
        )


@mcp.tool(
    description="Get database statistics",
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def get_database_stats() -> str:
    """Get Mimer SQL database statistics using miminfo and sqlmonitor tools.

    Returns:
        A string containing the database statistics.
    """
    try:
        miminfo_stats = get_miminfo_stats()
        sqlmonitor_stats = get_sqlmonitor_stats()
        return (
            f"MIMINFO Stats:\n{miminfo_stats}\n\nSQLMONITOR Stats:\n{sqlmonitor_stats}"
        )
    except Exception as e:
        logger.error(f"Error retrieving database statistics: {e}")
        raise ToolError(f"Error retrieving database statistics: {e}")


@mcp.tool(
    description="List all indexes in the specified schema",
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def list_indexes(
    schema: Annotated[str, "Schema name to filter indexes"],
) -> list[dict]:
    """List all indexes in the specified schema.

    Args:
        schema (str): The schema name to filter indexes.
    Returns:
        A list of indexes in the given schema.
    """
    try:
        with get_connection() as con:
            logger.debug(f"Listing indexes for schema '{schema}'")
            index_manager = IndexManager(con)
            indexes = index_manager.list_indexes(schema)
            return indexes
    except Exception as e:
        logger.error(f"Error listing indexes for schema '{schema}': {e}")
        raise ToolError(f"Error listing indexes for schema '{schema}': {e}")


@mcp.tool(
    description="Create an index on the specified table and columns",
    tags={"write"},
    annotations=WRITE_OPERATION_ANNOTATIONS,
)
def create_index(
    schema: Annotated[str, "Schema name where the table resides"],
    table: Annotated[str, "Table name on which to create the index"],
    index_name: Annotated[str, "Name of the index to create"],
    columns: Annotated[list[str], "List of column names to include in the index"],
) -> None:
    """Create an index on the specified table and columns.

    Args:
        schema (str): Schema name where the table resides.
        table (str): Table name on which to create the index.
        index_name (str): Name of the index to create.
        columns (list[str]): List of column names to include in the index.
    """
    try:
        with get_connection() as con:
            logger.debug(f"Creating index '{index_name}' on table '{schema}.{table}'")
            index_manager = IndexManager(con)
            index_manager.create_index(schema, table, index_name, columns)
            logger.info(
                f"Index '{index_name}' created successfully on '{schema}.{table}'"
            )
    except Exception as e:
        logger.error(f"Error creating index '{index_name}' on '{schema}.{table}': {e}")
        raise ToolError(
            f"Error creating index '{index_name}' on '{schema}.{table}': {e}"
        )


if config.DB_READONLY.lower() in {"1", "true", "yes"}:
    mcp.disable(tags={"write"})


@mcp.tool(
    description="Get the query plan for a SQL query",
    annotations=READ_ONLY_INTERNAL_ANNOTATIONS,
)
def get_query_plan(
    sql_query: Annotated[str, "SQL query to get the execution plan for"],
) -> dict:
    """Get the execution plan for a SQL query using BSQL EXPLAIN.

    Args:
        sql_query (str): The SQL query to get the execution plan for.

    Returns:
        dict: Contains 'success' boolean, 'plan' with the query plan XML,
              and 'error' message if applicable
    """
    try:
        logger.debug(f"Getting query plan for SQL query: {sql_query}")
        result = _get_query_plan(sql_query)
        return result
    except Exception as e:
        logger.error(f"Error getting query plan for SQL query: {e}")
        raise ToolError(f"Error getting query plan for SQL query: {e}")


# Basic prompt
@mcp.prompt(
    description="Generates a user message for optimizing a SQL query.",
)
def query_optimization(
    query: str = Field(description="The SQL query to optimize."),
) -> str:
    """Generates a user message for optimizing a SQL query."""
    return f"""You are a SQL query optimization specialist in Mimer SQL. Given a multi-table SQL query, 
use mimer sql mcp server to gather query plan and optimize the query. 

<original_query>{query}</original_query>

<instructions>

1. **Analyze**: generate the optimal execution plan using the tools from Mimer MCP Server. You should represent the execution plan using a bracket sequence, where HashJoin, NestLoopJoin, or MergeJoin are used to join the tables in the SQL query.

2. **Rewrite**: rewrite the {{ORIGINAL_QUERY}} based on the optimimal execution plan for Mimer SQL. Use context7 to look up for SQL best practices. <tips>To force a join order, use {{ORDER}}, e.g., SELECT * FROM {{ORDER}} table1 t1 JOIN table2 t2 ON t1.id = t2.id.</tips>

3. **Validate**: Execute {{ORIGINAL_QUERY}} and the revised query against Mimer, compare both results. Costs should be decreased. If results differ, return to step 2 until {{FINAL_OPTIMIZED_QUERY}} returns the same result as {{ORIGINAL_QUERY}}.

Let’s think step by step and show your reasoning before showing the final output.
</instructions>

**Output Format:**
<SQL>
{{FINAL_OPTIMIZED_QUERY}}
</SQL>
"""


def main():
    """Entry point for the Mimer MCP server"""

    # Start the server
    logger.info("Starting Mimer MCP server...")
    transport = os.getenv("MCP_TRANSPORT", "stdio")

    if transport == "stdio":
        mcp.run()
    elif transport == "http":
        host = os.getenv("MCP_HTTP_HOST", "127.0.0.1")
        port = int(os.getenv("MCP_HTTP_PORT", "3333"))
        if not config.MCP_HTTP_AUTH_TOKEN:
            raise ValueError(
                "MCP_HTTP_AUTH_TOKEN must be set when MCP_TRANSPORT=http. "
                "The HTTP transport has no network-level restriction on who can "
                "connect, so a bearer token is required to stop any client that "
                "can reach the port from using the server's database credentials."
            )
        mcp.auth = StaticTokenAuthProvider(config.MCP_HTTP_AUTH_TOKEN)
        logger.info(f"Starting MCP HTTP server on {host}:{port} (bearer token auth enabled)")
        mcp.run(transport="http", host=host, port=port)
    else:
        raise ValueError(f"Unknown MCP_TRANSPORT: {transport}")


if __name__ == "__main__":
    main()
