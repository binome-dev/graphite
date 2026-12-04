"""An MCP tool's configuration, ``{"mcpServers": {name: connection}}``, as the
MCP tools hold it, save it and connect with it.

A manifest never holds a secret, so a setting of a server that holds one -- a
header, an environment variable, ``auth``, a URL parameter -- refers to the
environment variable holding it, as ``"Bearer ${GITHUB_TOKEN}"``, which
:func:`with_env` expands when connecting: an MCP tool connects with the
values the variables had when it was made (see :func:`variables_set`). A
secret in a setting not named like
one, such as a command's argument, is not recognized: write it as ``${VAR}``
too. See :mod:`grafi.common.secrets`.
"""

import json
import os
import re
from contextlib import AbstractAsyncContextManager
from types import TracebackType
from typing import Annotated
from typing import Any
from typing import Awaitable
from typing import Callable
from typing import Dict
from typing import Iterator
from typing import Mapping
from typing import Optional
from typing import Self
from typing import Set
from typing import Type

from pydantic import BaseModel
from pydantic import BeforeValidator
from pydantic import Field
from pydantic import ModelWrapValidatorHandler
from pydantic import PlainSerializer
from pydantic import PrivateAttr
from pydantic import ValidationError
from pydantic import ValidationInfo
from pydantic import model_validator

from grafi.common.async_lifecycle import best_effort_close
from grafi.common.async_lifecycle import note_on_primary
from grafi.common.manifest import ChecksOwnSecrets
from grafi.common.manifest import ManifestError
from grafi.common.manifest import ManifestPolicy
from grafi.common.manifest import save_refused
from grafi.common.secrets import env_variables_in
from grafi.common.secrets import expand_env
from grafi.common.secrets import held_secret

__all__ = ["MCPConfig", "MCPError", "connect"]


def with_env(config: Any, env: Mapping[str, str] = {}) -> Any:
    """An MCP configuration with each ``${VAR}`` in its strings replaced by the
    value of the environment variable ``VAR`` (the one ``env`` gives, else
    the environment's), as the client is given it.

    Raises:
        ValueError: If a variable referred to is not set, or empty.
    """
    if isinstance(config, str):
        return expand_env(config, env)
    if isinstance(config, Mapping):
        return {key: with_env(value, env) for key, value in config.items()}
    if isinstance(config, list):
        return [with_env(value, env) for value in config]
    return config


def variables_set(config: Any) -> Dict[str, str]:
    """The variables ``config`` refers to, as ``${VAR}``, that are set now,
    with their values: what an MCP tool made now connects with, as a tool
    keeps the key it was made with."""
    referred = env_variables_in(json.dumps(config, default=str))
    return {var: value for var in referred if (value := os.getenv(var))}


class MCPError(Exception):
    """An error from MCP servers connected to with secrets: a server's own
    message, or, of any other error, its kind alone (see :func:`connect`)."""


# A server's message showing a connected value shorter than this is left as it
# is: a port or a flag is no secret, and would match ordinary text.
_SECRET_LENGTH = 8

# A URL in a server's message, up to the next space, whatever quotes it: it
# may be the one connected to, as the client spells it, which the message of
# a client of several servers shows, and a secret in it may hold a quote.
_URL = re.compile(r"(?:https?|wss?)://\S+", re.IGNORECASE)


class _Connection:
    """See :func:`connect`. A class, as the context managers of
    :mod:`grafi.common.async_lifecycle` are."""

    def __init__(
        self, config: Mapping[str, Any], label: str, env: Mapping[str, str]
    ) -> None:
        self._config = config
        self._label = f"{label} connection"
        self._env = env
        self._client: Any = None

    async def __aenter__(self) -> Any:
        from fastmcp import Client  # The MCP tools' dependency, not grafi's.

        try:
            expanded = with_env(self._config, self._env)
        except ValueError as unset:  # Its lines name the values read.
            said = str(unset)  # Which names the variable, not its value.
            raise ValueError(said) from None
        try:
            self._client = Client(expanded)
            return await self._client.__aenter__()
        except Exception as error:
            shown = self._shown(error)
            if shown is error:
                raise
            raise shown from None

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        error: Optional[BaseException],
        traceback: Optional[TracebackType],
    ) -> None:
        async def close() -> None:
            try:
                await self._client.__aexit__(exc_type, error, traceback)
            except Exception as failure:
                shown = self._shown(failure)
                if shown is failure:
                    raise
                raise shown from None

        try:  # Logged, not raised, if it fails.
            await best_effort_close(close, self._label)
        except BaseException as failure:  # Such as a cancellation.
            if not note_on_primary(error, failure):
                raise
        if isinstance(error, Exception):
            shown = self._shown(error)
            if shown is not error:
                # Raised on a line naming it alone: a logger, as loguru's by
                # default, prints the values a traceback's lines name, and
                # `error`, a parameter, would show what is withheld. So with
                # each raise of a shown error here.
                raise shown from None

    def _shown(self, error: Exception) -> Exception:
        """``error`` as it may reach the LLM, an event, a log or a trace: as
        it is, unless the configuration refers to variables."""
        from fastmcp.exceptions import ToolError
        from mcp import McpError

        referred = env_variables_in(json.dumps(self._config, default=str))
        if not referred or isinstance(error, MCPError):
            return error
        if isinstance(error, (ToolError, McpError)):  # The server's own words.
            values = {
                value: f"${{{var}}}"
                for var in referred
                if (value := self._env.get(var) or os.getenv(var))
                and len(value) >= _SECRET_LENGTH
            }
            text = str(error)
            for value in sorted(values, key=len, reverse=True):
                text = text.replace(value, values[value])
            # A variable holding a URL's start, such as a server's base URL,
            # starts a URL in the text now: cut what follows it too.
            for value, reference in values.items():
                if "://" in value:
                    text = re.sub(
                        re.escape(reference) + r"\S+", f"{reference}/...", text
                    )
            return MCPError(_URL.sub(_without_secrets, text))
        kinds = list(dict.fromkeys(_kind(link) for link in _links(error)))
        variables = ", ".join(f"${{{var}}}" for var in dict.fromkeys(referred))
        return MCPError(
            f"{', from '.join(kinds)}. Its message is withheld, as it may "
            f"show what the servers are connected to with ({variables}): the "
            "error is this one's __context__."
        )


def _without_secrets(url: "re.Match[str]") -> str:
    """A URL without the parts that may hold a secret: its user, its path and
    its parameters."""
    scheme, _, rest = url[0].partition("://")
    host = re.split(r"[/?#]", rest, maxsplit=1)[0].rpartition("@")[2]
    return f"{scheme}://{host}" + ("/..." if rest != host else "")


def _links(error: BaseException) -> Iterator[BaseException]:
    """``error``, the errors it was raised from, and those a group holds."""
    seen: Set[int] = set()
    pending = [error]
    while pending:
        link = pending.pop(0)
        if id(link) not in seen:
            seen.add(id(link))
            yield link
            pending += [link.__cause__] if link.__cause__ else []
            pending += getattr(link, "exceptions", ())


def _kind(error: BaseException) -> str:
    """What ``error`` is, with nothing it says: its type, an HTTP error's
    status, and the fields a configuration is invalid in."""
    kind = type(error).__name__
    status = getattr(getattr(error, "response", None), "status_code", None)
    if isinstance(status, int):
        kind += f" (HTTP {status})"
    if isinstance(error, ValidationError):
        fields = (
            f"{'.'.join(map(str, e['loc']))}: {e['type']}"
            for e in error.errors(include_input=False, include_context=False)
        )
        kind += f" ({'; '.join(fields)})"
    return kind


def connect(
    config: Mapping[str, Any], label: str, *, env: Mapping[str, str]
) -> AbstractAsyncContextManager[Any]:
    """A new connection to the servers ``config`` names, as fastmcp's client,
    with each ``${VAR}`` expanded (as ``env`` gives it, else as the
    environment does); released best-effort, as ``label``, so one failing to
    close fails no call it answered. Entering it raises ``ValueError`` if a
    variable referred to is not set, or empty.

    An error's message may show what the connection was made with, in any
    spelling, as an HTTP error's shows its URL. So where the configuration
    refers to variables, an error raised connecting or in the block is raised
    as an :class:`MCPError` instead, and one closing is logged as one, which
    reaches the LLM, the events, grafi's log and its spans in its place (the
    client's own spans, where a tracer records them, hold the error as it
    was: give a server its secret in a header, which no error shows):

    * a server's own error (a tool's, or the protocol's) with its message, a
      value connected with, of 8 characters or more, shown as ``${VAR}``, and
      a URL in it cut to its host, or to the ``${VAR}`` holding its start;
    * any other with its kind alone, such as ``HTTPStatusError (HTTP 401)``.

    So a block makes only the client's calls, and checks what they return
    after it. The error replaced is the ``MCPError``'s ``__context__``.
    """
    return _Connection(config, label, env)


def check_mcp_secrets(config: Mapping[str, Any]) -> None:
    """Raise :class:`ManifestError` for a secret an MCP configuration holds as
    a value, naming the server; see this module."""
    # As fastmcp reads it: the servers may also be the configuration itself.
    servers = config.get("mcpServers", config) or {}
    for server, connection in servers.items() if isinstance(servers, Mapping) else ():
        held = held_secret("", connection, expands=True)
        if held is not None:
            raise save_refused(
                ManifestError(
                    f"The MCP server {server!r} has {held!r} set to a value, and "
                    "a manifest never holds a secret: refer to an environment "
                    'variable holding it, as "${VAR}", which is expanded when '
                    "connecting."
                )
            )


def _save_config(config: Dict[str, Any]) -> Dict[str, Any]:
    check_mcp_secrets(config)
    return config


def _load_config(config: Any, info: ValidationInfo) -> Any:
    """A configuration from a manifest holds no secret, and reads only the
    variables the manifest may."""
    policy = ManifestPolicy.of(info.context)
    if policy is not None and isinstance(config, Mapping):
        check_mcp_secrets(config)
        for var in env_variables_in(json.dumps(config)):  # JSON, as loaded.
            policy.check_env(var)
    return config


# An MCP configuration, saved as it is and connected with with_env(). It checks
# its secrets itself: its servers' names are not settings.
MCPConfig = Annotated[
    Dict[str, Any],
    PlainSerializer(_save_config, when_used="json"),
    BeforeValidator(_load_config),
    ChecksOwnSecrets(),
]


class MCPConnected(BaseModel):
    """What connects to MCP servers, as the MCP tools do: its configuration,
    and the values of the variables it refers to, read when it is made from
    data, which it connects with: it keeps the keys it was made with (one
    unset or empty then is read when it connects), as a copy of it, or it validated
    again, does. A dump refers to the variables; loading it reads them again.
    """

    mcp_config: MCPConfig = Field(default_factory=dict)

    _variables_read: Dict[str, str] = PrivateAttr(default_factory=dict)

    @model_validator(mode="wrap")
    @classmethod
    def _read_variables(
        cls, data: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        component = handler(data)
        if isinstance(data, Mapping):
            component._variables_read = variables_set(component.mcp_config)
        return component

    def _connect(self) -> AbstractAsyncContextManager[Any]:
        """A new connection to its servers, with the values read when it was
        made (see :func:`connect`)."""
        label = getattr(self, "name", None) or type(self).__name__
        return connect(self.mcp_config, label, env=self._variables_read)

    @classmethod
    async def _listed(
        cls,
        kwargs: Mapping[str, Any],
        listing: Callable[[Any], Awaitable[Any]],
        fields: Callable[[Any], Dict[str, Any]],
    ) -> Self:
        """The component ``kwargs`` make, with the ``fields`` made of what
        ``listing(client)`` lists from its servers (the client's calls alone,
        whose errors a connection made with secrets withholds); it keeps the
        variables' values they were listed with, read once, though one
        changes, for another session, meanwhile."""
        if not kwargs.get("mcp_config"):
            raise ValueError(
                f"{cls.__name__} has no servers: give them with "
                ".connections({name: connection, ...})."
            )
        # Made from its arguments first, so they are checked before a server
        # is started, with the one reading of the variables it keeps.
        probe = cls(**kwargs)
        async with probe._connect() as client:
            listed = await listing(client)
        component = cls(**{**kwargs, **fields(listed)})
        component._variables_read = probe._variables_read
        return component
