# aion.db

`aion.db` provides PostgreSQL models, migrations, and task repositories for the
Aion SDK. Its third-party dependencies — SQLAlchemy, Alembic, psycopg — come
with either agent server extra: `pip install "aionto-sdk[langgraph-server]"` or
`pip install "aionto-sdk[adk-server]"`.

The migrations in `aion.db.postgres.migrations` build every table in the `aion`
schema, including the ones on a2a-sdk's models; `docs/development/a2a-sdk-mapping.md`
maps each a2a-sdk revision to the SDK revision that applies it.
`aion.server.database` runs them together with the installed frameworks'
migrations, for `aion db migrate`, `aion db check` and a starting server.

## Schemas

The SDK keeps three schemas: its own tables in `aion`, LangGraph's in
`aion_langgraph`, ADK's in `aion_adk`. `POSTGRES_SCHEMA_PREFIX` puts all three
behind a prefix of the deployment (`support` gives `support_aion`, `support_aion_langgraph`,
`support_aion_adk`), so deployments that share a database each keep their own
tables and their own database user. `DatabaseSettings` validates the prefix
before anything connects: letters, digits, `_` and `-`, a letter first, at most
48 characters (the longest whose schema names PostgreSQL keeps whole), and not
`pg_` in front.

- `aion.db.schema_names` names the schemas: `sdk_schema()`,
  `langgraph_schema()`, `adk_schema()` and `schema_names(prefix)` read the
  configured prefix on every call. A name keeps its case (`MyTestDB` gives
  `MyTestDB_aion`), so SQL text names a schema only through
  `quote_identifier`, `qualified` or `search_path_option`; written without
  quotes, PostgreSQL folds it to lower case and finds another schema.
  Runtime and migration connections select the same schema through a direct
  connection or Supabase's session pooler.
- `aion.db.postgres.schemas` creates a schema only when it is missing
  (`ensure_schema` and its SQLAlchemy forms), so a database user that owns
  the schemas an administrator made for it needs no right to create schemas;
  a missing schema it cannot create raises `SchemaUnavailableError`, which
  names the `CREATE SCHEMA ... AUTHORIZATION ...` that fixes it.
- Each set of tables is migrated under an advisory lock of its schema
  (`MIGRATION_LOCK`, `LANGGRAPH_SETUP_LOCK`, `ADK_SETUP_LOCK`). Without a
  prefix it is the single `bigint` key every release takes; with one, a pair
  of a class per set of tables and a hash of the schema name. Replicas of one
  deployment take turns, and deployments with different prefixes migrate side
  by side. A replica waiting for the SDK lock releases its transaction
  between attempts so LangGraph can build indexes concurrently in other
  schemas. The wait respects PostgreSQL's lock and statement timeouts.

Startup and `aion db migrate` check the SDK and each installed framework
independently. A current SDK revision skips Alembic. LangGraph skips setup
when its checkpoint and supported store migrations are current. Neither
needs `CREATE` on a current schema. Other plugins still run setup unless
their check covers every setup step. Google ADK, for example, also prepares
tables and indexes outside its session check and may need `CREATE`.

PostgreSQL enforces permissions on the operations that run. A denied
operation stops preparation and identifies the schema. The explicit
`validate_permissions()` diagnostic creates and rolls back test objects
only when called directly.

See [`tests/integration/db/README.md`](../../../tests/integration/db/README.md) for running the integration tests.
