"""Why the database ``POSTGRES_URL`` names cannot serve this server.

Both are configuration errors: the message says what to change, and the
server stops with it rather than with a traceback.
"""

from aion.core.exceptions import ConfigurationError

__all__ = ["DatabasePermissionError", "DatabaseUnavailableError"]


class DatabaseUnavailableError(ConfigurationError, RuntimeError):
    """``POSTGRES_URL`` is set, and the database it names does not accept a connection.

    The message carries the driver's reason, such as a refused connection, a
    rejected password or a missing database, and never the password.
    """


class DatabasePermissionError(ConfigurationError, PermissionError):
    """The database user may not create the SDK's schema or its tables, so migrations cannot run.

    The message names the user, the database and the statement that would
    grant what is missing.
    """
