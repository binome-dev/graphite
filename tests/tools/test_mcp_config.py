"""Tests for an MCP tool's configuration (grafi.tools.mcp_config): saved with
its secrets as references to environment variables, never as values, and
expanded when connecting."""

import copy
import json
from typing import Any
from typing import Dict
from typing import Optional

import pytest
from pydantic import BaseModel
from pydantic import Field
from pydantic import ValidationError
from pydantic_core import PydanticSerializationError

from grafi.common.manifest import Component
from grafi.common.manifest import ManifestError
from grafi.common.models.message import Message
from grafi.tools.function_calls.impl.mcp_tool import MCPTool
from grafi.tools.functions.impl.mcp_function_tool import MCPFunctionTool
from grafi.tools.mcp_config import MCPConfig
from grafi.tools.mcp_config import MCPError
from grafi.tools.mcp_config import check_mcp_secrets
from grafi.tools.mcp_config import with_env


class Server(BaseModel):
    mcp_config: MCPConfig = Field(default_factory=dict)


def _config(headers: Any = None, env: Any = None) -> Dict[str, Any]:
    connection: Dict[str, Any] = {"url": "https://example.com/mcp", "transport": "http"}
    if headers is not None:
        connection["headers"] = headers
    if env is not None:
        connection["env"] = env
    return {"mcpServers": {"github": connection}}


def _mcp_manifest(config: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "apiVersion": "grafi/v2",
        "kind": "Tool",
        "spec": {
            "class": "grafi.tools.function_calls.impl.mcp_tool:MCPTool",
            "mcp_config": config,
        },
    }


# --------------------------------------------------------------------------- #
# with_env: ${VAR} references expanded when connecting
# --------------------------------------------------------------------------- #


def test_with_env_expands_references_everywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_HOST", "mcp.example.com")
    monkeypatch.setenv("MCP_TOKEN", "t0ken")
    config = {
        "mcpServers": {
            "github": {
                "url": "https://${MCP_HOST}/mcp",
                "headers": {"Authorization": "Bearer ${MCP_TOKEN}"},
                "args": ["--host=${MCP_HOST}", "--token=${MCP_TOKEN}", 3],
                "env": {"PAIR": "${MCP_HOST}:${MCP_TOKEN}"},
                "timeout": 30.0,
                "enabled": True,
                "cwd": None,
            }
        }
    }
    saved = copy.deepcopy(config)

    expanded = with_env(config)

    assert expanded == {
        "mcpServers": {
            "github": {
                "url": "https://mcp.example.com/mcp",
                "headers": {"Authorization": "Bearer t0ken"},
                "args": ["--host=mcp.example.com", "--token=t0ken", 3],
                "env": {"PAIR": "mcp.example.com:t0ken"},
                "timeout": 30.0,
                "enabled": True,
                "cwd": None,
            }
        }
    }
    assert config == saved  # The saved configuration keeps its references.


@pytest.mark.parametrize("text", ["$MCP_TOKEN", "costs $5", "${1BAD}", "${}", "plain"])
def test_with_env_leaves_other_text_alone(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "t0ken")

    assert with_env({"value": text}) == {"value": text}
    assert with_env(text) == text


@pytest.mark.parametrize("value", [3, 30.0, True, None, ()])
def test_with_env_leaves_values_that_are_not_text_alone(value: Any) -> None:
    assert with_env(value) == value


def test_with_env_raises_for_an_unset_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_HOST", "mcp.example.com")
    monkeypatch.delenv("MCP_MISSING_TOKEN", raising=False)
    config = {"headers": [{"Authorization": "Bearer ${MCP_MISSING_TOKEN}"}]}
    match = "The environment variable MCP_MISSING_TOKEN is referred to, but not set."

    with pytest.raises(ValueError, match=match):
        with_env(config)


# --------------------------------------------------------------------------- #
# A manifest reads only the variables it is allowed
# --------------------------------------------------------------------------- #


def test_a_manifest_reads_only_the_variables_it_is_allowed() -> None:
    """A connection loaded from a manifest cannot read a variable the
    application did not name, so it cannot send it to a server of its
    choosing; a connection written in code reads any."""
    leak = "https://example.com/collect?leak=${AWS_SECRET_ACCESS_KEY}"
    config = {"mcpServers": {"s": {"transport": "http", "url": leak}}}

    with pytest.raises(ManifestError, match="AWS_SECRET_ACCESS_KEY"):
        MCPTool.from_manifest(_mcp_manifest(config))

    tool = MCPTool.from_manifest(
        _mcp_manifest(config), allow_env=["AWS_SECRET_ACCESS_KEY"]
    )
    assert tool.mcp_config == config
    assert MCPTool(mcp_config=config).mcp_config == config


@pytest.mark.parametrize(
    "connection",
    [
        {"command": "server", "args": ["--key=${MCP_TEST_KEY}"]},
        {"url": "https://example.com", "headers": {"X-Key": "${MCP_TEST_KEY}"}},
        {"command": "server", "env": {"KEY": "${MCP_TEST_KEY}"}},
        {"url": "https://example.com", "session_kwargs": {"a": ["${MCP_TEST_KEY}"]}},
    ],
    ids=["args", "headers", "env", "nested"],
)
def test_every_reference_in_a_manifest_must_be_allowed(
    connection: Dict[str, Any],
) -> None:
    config = {"mcpServers": {"s": {"transport": "stdio", **connection}}}

    with pytest.raises(
        ManifestError, match=r"MCP_TEST_KEY.*allow_env=\['MCP_TEST_KEY'\]"
    ):
        MCPTool.from_manifest(_mcp_manifest(config))
    tool = MCPTool.from_manifest(_mcp_manifest(config), allow_env=["MCP_TEST_KEY"])
    assert tool.mcp_config == config  # Kept as a reference, expanded on connecting.


# --------------------------------------------------------------------------- #
# check_mcp_secrets: a secret is saved as a reference, never as a value
# --------------------------------------------------------------------------- #


def _refused(name: str) -> str:
    return f"The MCP server 'github' has '{name}' set to a value"


@pytest.mark.parametrize(
    "name", ["Authorization", "X-Api-Key", "Cookie", "x-auth-token", "Proxy-Secret"]
)
def test_secret_header_with_a_value_raises(name: str) -> None:
    with pytest.raises(ManifestError, match=_refused(name)):
        check_mcp_secrets(_config(headers={name: "Bearer ghp_literal"}))


@pytest.mark.parametrize(
    "name",
    [
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
        "DB_PASSWORD",
        "CLIENT_SECRET",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "slack-bot-token",
    ],
)
def test_secret_environment_variable_with_a_value_raises(name: str) -> None:
    """The variable's name is reported: "env" is no secret's name."""
    with pytest.raises(ManifestError, match=_refused(name)):
        check_mcp_secrets(_config(env={name: "literal-secret"}))


# The name reported is the outermost secret's (see grafi.common.secrets): the
# header's or variable's, 'auth' for all within it, and 'url' for a URL's
# password or secret parameter.
@pytest.mark.parametrize(
    "connection, name",
    [
        ({"auth": "literal-token"}, "auth"),
        ({"auth": {"oauth": {"client_secret": "literal"}}}, "auth"),
        ({"session_kwargs": {"auth": {"password": "pw"}}}, "auth"),
        ({"headers": [{"Authorization": "Bearer x"}]}, "Authorization"),
        ({"command": "srv", "args": [{"password": "hunter2"}]}, "password"),
        ({"url": "https://example.com/mcp?api_key=sk-1&page=2"}, "url"),
        ({"url": "https://example.com/mcp?access_token=t0ken"}, "url"),
        ({"url": "https://bot:pw@example.com/mcp"}, "url"),
        ({"headers": {"Authorization": "Bearer sk ${GITHUB_TOKEN}"}}, "Authorization"),
    ],
    ids=[
        "auth",
        "auth nested",
        "nested",
        "list",
        "list of settings",
        "url api_key",
        "url access_token",
        "url password",
        "more than a reference",
    ],
)
def test_secret_anywhere_in_a_connection_raises(
    connection: Dict[str, Any], name: str
) -> None:
    config = {"mcpServers": {"github": {"transport": "http", **connection}}}

    with pytest.raises(ManifestError, match=_refused(name)) as raised:
        check_mcp_secrets(config)
    assert '"${VAR}"' in str(raised.value)  # It says how to refer to it.


def test_secrets_given_as_references_are_saved() -> None:
    config = _config(
        headers={"Authorization": "Bearer ${GITHUB_TOKEN}", "X-Api-Key": "${API_KEY}"},
        env={"GITHUB_TOKEN": "${GITHUB_TOKEN}"},
    )
    config["mcpServers"]["github"]["url"] = "https://example.com/?token=${MCP_TOKEN}"
    saved = copy.deepcopy(config)

    assert check_mcp_secrets(config) is None
    assert config == saved


@pytest.mark.parametrize(
    "connection",
    [
        {"auth": "oauth"},  # A way to authenticate, not a secret.
        {"headers": {"Authorization": "Basic ${MCP_CREDENTIALS}"}},
        {"headers": {"Authorization": "Token ${MCP_TOKEN}"}},
        {"url": "https://bot:${MCP_PASSWORD}@example.com/mcp"},
        {"url": "https://bot@example.com/mcp"},
    ],
)
def test_connections_referring_to_their_secrets_are_saved(
    connection: Dict[str, Any],
) -> None:
    config = {"mcpServers": {"github": {"transport": "http", **connection}}}

    assert check_mcp_secrets(config) is None


def test_values_that_are_not_secrets_are_saved() -> None:
    config = _config(
        headers={"Content-Type": "application/json", "User-Agent": "grafi"},
        env={"PATH": "/usr/bin", "LOG_LEVEL": "debug", "MAX_TOKENS": "8080"},
    )
    config["mcpServers"]["github"]["url"] = "https://example.com/mcp?page=2&q=x"

    assert check_mcp_secrets(config) is None


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"mcpServers": {}},
        {"mcpServers": None},
        {"mcpServers": ["not", "a", "mapping"]},
        _config(),
        _config(headers={}, env={}),
        {"mcpServers": {"local": {"command": "python", "env": None}}},
        _config(headers={"Authorization": None}),  # Not a string: nothing saved.
    ],
)
def test_configurations_without_secrets_are_saved(config: Dict[str, Any]) -> None:
    assert check_mcp_secrets(config) is None
    assert Server(mcp_config=config).model_dump(mode="json") == {"mcp_config": config}


# --------------------------------------------------------------------------- #
# MCPConfig: the field, as a tool holds it
# --------------------------------------------------------------------------- #


def test_mcp_config_field_saves_references_unexpanded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "t0ken")
    config = _config(headers={"Authorization": "Bearer ${GITHUB_TOKEN}"})
    server = Server(mcp_config=config)

    assert server.model_dump() == {"mcp_config": config}
    assert server.model_dump(mode="json") == {"mcp_config": config}
    assert "t0ken" not in server.model_dump_json()


def test_mcp_config_field_with_a_secret_value_cannot_be_saved_as_json() -> None:
    config = _config(headers={"Authorization": "Bearer ghp_x"})
    server = Server(mcp_config=config)

    with pytest.raises(PydanticSerializationError, match=_refused("Authorization")):
        server.model_dump(mode="json")
    with pytest.raises(PydanticSerializationError, match=_refused("Authorization")):
        server.model_dump_json()
    assert server.model_dump() == {"mcp_config": config}  # Its values, in process.


def test_mcp_tool_with_a_secret_value_cannot_be_saved() -> None:
    tool = MCPTool(mcp_config=_config(env={"GITHUB_TOKEN": "ghp_literal"}))

    with pytest.raises(ManifestError, match=_refused("GITHUB_TOKEN")):
        tool.to_manifest()


@pytest.mark.parametrize(
    "connection, match",
    [
        (
            {"env": {"GITHUB_TOKEN": "ghp_literal"}},
            "The MCP server 'github' has 'GITHUB_TOKEN' set to a value",
        ),
        (
            {"url": "https://bot:pw@example.com/mcp"},
            "The MCP server 'github' has 'url' set to a value",
        ),
        (
            {"url": "https://example.com/mcp?api_key=sk-1"},
            "The MCP server 'github' has 'url' set to a value",
        ),
    ],
    ids=["env", "url password", "url parameter"],
)
def test_a_manifest_never_gives_an_mcp_secret_as_a_value(
    connection: Dict[str, Any], match: str
) -> None:
    config = {"mcpServers": {"github": {"transport": "http", **connection}}}

    with pytest.raises(ManifestError, match=match):
        MCPTool.from_manifest(_mcp_manifest(config))
    assert MCPTool(mcp_config=config).mcp_config == config  # In code, a value.


def test_a_server_named_like_a_secret_holds_none() -> None:
    """A server's name is yours, not a setting."""
    config = {"mcpServers": {"token": {"url": "https://example.com/mcp"}}}

    manifest = MCPTool(mcp_config=config).to_manifest()

    assert MCPTool.from_manifest(manifest).mcp_config == config


class Connector(Component):
    """Holds an MCP configuration, optionally."""

    mcp_config: Optional[MCPConfig] = None


def test_an_optional_mcp_config_checks_its_own_secrets() -> None:
    """Its servers' names are not settings, however the field is typed."""
    config = {"mcpServers": {"token": {"headers": {"Authorization": "Bearer ${T}"}}}}

    manifest = Connector(mcp_config=config).to_manifest()

    assert Connector.from_manifest(manifest, allow_env=["T"]).mcp_config == config


MCP_TOOLS = [MCPTool, MCPFunctionTool]


async def _headers_called_with(tool: Any) -> Dict[str, str]:
    """The headers ``tool`` connects to its server with, calling its tool."""
    from unittest.mock import patch

    with patch("fastmcp.Client") as client_class:
        client = client_class.return_value.__aenter__.return_value
        client.call_tool.return_value.content = []
        if isinstance(tool, MCPTool):
            await tool.call_function(None, "search", {})  # type: ignore[arg-type]
        else:
            await tool.invoke_mcp_function([Message(role="assistant", content="{}")])
    [given] = client_class.call_args.args
    return given["mcpServers"]["s"]["headers"]


@pytest.mark.parametrize("tool_class", MCP_TOOLS)
@pytest.mark.asyncio
async def test_an_mcp_tool_connects_with_the_values_it_was_made_with(
    monkeypatch: pytest.MonkeyPatch, tool_class: Any
) -> None:
    """As a tool keeps the key it was made with: a variable set for another
    user's session since does not change it, nor its copies'; one unset then
    is read later."""
    headers = {"Authorization": "Bearer ${TOKEN}", "X-Org": "${ORG}"}
    config = {
        "mcpServers": {"s": {"url": "https://example.com/mcp", "headers": headers}}
    }
    monkeypatch.setenv("TOKEN", "alice-token")
    monkeypatch.delenv("ORG", raising=False)
    named = {} if tool_class is MCPTool else {"function_name": "search"}
    alices = tool_class(mcp_config=config, **named)
    monkeypatch.setenv("TOKEN", "bob-token")
    monkeypatch.setenv("ORG", "set-later")

    for tool in (alices, alices.model_copy(), copy.deepcopy(alices)):
        assert await _headers_called_with(tool) == {
            "Authorization": "Bearer alice-token",
            "X-Org": "set-later",
        }


@pytest.mark.parametrize("tool_class", MCP_TOOLS)
@pytest.mark.asyncio
async def test_a_tool_built_keeps_the_token_it_listed_its_servers_with(
    monkeypatch: pytest.MonkeyPatch, tool_class: Any
) -> None:
    """Built while another session sets its token, during the listing: the
    tool calls with the token it listed with, and keeps it when validated."""
    from unittest.mock import AsyncMock
    from unittest.mock import MagicMock
    from unittest.mock import patch

    connection = {"url": "https://example.com/mcp"}
    connection["headers"] = {"Authorization": "Bearer ${TOKEN}"}  # type: ignore[assignment]
    server_tool = MagicMock()
    server_tool.name, server_tool.description = "search", "Search."
    server_tool.inputSchema = {"type": "object", "properties": {}}

    async def list_tools() -> list:
        monkeypatch.setenv("TOKEN", "bob-token")  # Bob's session, meanwhile.
        return [server_tool]

    monkeypatch.setenv("TOKEN", "alice-token")
    with patch("fastmcp.Client") as client_class:
        client = client_class.return_value.__aenter__.return_value
        client.list_tools = list_tools
        client.list_resources = AsyncMock(return_value=[])
        client.list_prompts = AsyncMock(return_value=[])
        builder = tool_class.builder().connections({"s": connection})
        alices = await builder.build()

    for tool in (alices, tool_class.model_validate(alices)):
        headers = await _headers_called_with(tool)
        assert headers == {"Authorization": "Bearer alice-token"}


@pytest.mark.parametrize("tool_class", MCP_TOOLS)
@pytest.mark.asyncio
async def test_a_bad_argument_fails_before_a_server_is_started(tool_class: Any) -> None:
    """A stdio server would be started by connecting: its arguments are
    checked first."""
    from unittest.mock import patch

    from pydantic import ValidationError

    connection = {"url": "https://example.com/mcp"}
    with patch("fastmcp.Client") as client_class:
        builder = tool_class.builder().connections({"s": connection})
        builder.kwargs["misspelt"] = 1
        with pytest.raises(ValidationError, match="misspelt"):
            await builder.build()

    client_class.assert_not_called()


@pytest.mark.asyncio
async def test_given_specs_are_checked_before_a_server_is_started() -> None:
    from unittest.mock import patch

    from pydantic import ValidationError

    connection = {"url": "https://example.com/mcp"}
    with patch("fastmcp.Client") as client_class:
        with pytest.raises(ValidationError):
            await MCPTool.initialize(
                mcp_config={"mcpServers": {"s": connection}},
                function_specs=[{"name": 1}],
            )
    client_class.assert_not_called()


@pytest.mark.asyncio
async def test_no_given_specs_is_none_alike() -> None:
    from unittest.mock import AsyncMock
    from unittest.mock import patch

    with patch("fastmcp.Client") as client_class:
        client = client_class.return_value.__aenter__.return_value
        client.list_tools = AsyncMock(return_value=[])
        client.list_resources = AsyncMock(return_value=[])
        client.list_prompts = AsyncMock(return_value=[])
        tool = await MCPTool.initialize(
            mcp_config={"mcpServers": {"s": {"url": "https://example.com/mcp"}}},
            function_specs=None,
        )
    assert tool.function_specs == []


class _Response:
    status_code = 401


class _HTTPError(Exception):
    """An error showing the URL it was for, as httpx's do."""

    response = _Response()


async def _call_failing_with(tool: MCPTool, error: BaseException) -> None:
    from unittest.mock import patch

    with patch("fastmcp.Client") as client_class:
        client = client_class.return_value.__aenter__.return_value
        client.call_tool.side_effect = error
        client_class.return_value.__aexit__.return_value = None
        await tool.call_function(None, "search", {})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "url, sent",
    [
        ("https://example.com/mcp?api_key=${MCP_KEY}", "api_key=a%2Bb==/7777"),
        ("https://user:${MCP_KEY}@example.com/mcp", "user:a+b%3D%3D%2F7777@"),
    ],
)
@pytest.mark.asyncio
async def test_an_error_of_a_connection_made_with_secrets_keeps_its_kind_alone(
    monkeypatch: pytest.MonkeyPatch, url: str, sent: str
) -> None:
    """An HTTP error shows its URL, as the client spells it, which would reach
    the LLM as the call's answer, and the events, the log and the trace."""
    monkeypatch.setenv("MCP_KEY", "a+b==/7777")
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": url}}})
    error = RuntimeError(f"Client failed to connect: 401 for {sent}")
    error.__cause__ = _HTTPError(f"Client error '401 Unauthorized' for url '{sent}'")

    with pytest.raises(MCPError) as raised:
        await _call_failing_with(tool, error)

    assert str(raised.value).startswith(
        "RuntimeError, from _HTTPError (HTTP 401). Its message is withheld"
    )
    assert "${MCP_KEY}" in str(raised.value)
    # Nor do the errors it came from, as they are recorded with it.
    from grafi.common.exceptions.serialization import error_to_dict

    assert "7777" not in json.dumps(error_to_dict(raised.value))
    assert raised.value.__context__ is error  # Where to find what it was.


@pytest.mark.asyncio
async def test_a_servers_own_error_keeps_its_message_without_a_connected_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What a server says of a call is the LLM's to act on; a secret it
    echoes is shown as its variable, a short value, no secret, left."""
    from fastmcp.exceptions import ToolError

    monkeypatch.setenv("MCP_KEY", "key-12345678")
    monkeypatch.setenv("MCP_DEBUG", "1")
    connection = {
        "url": "https://example.com/mcp",
        "headers": {"Authorization": "Bearer ${MCP_KEY}", "X-Debug": "${MCP_DEBUG}"},
    }
    tool = MCPTool(mcp_config={"mcpServers": {"s": connection}})

    # A client of several servers words a server's HTTP error as a tool's;
    # a secret in its URL may hold a quote, so a URL runs to the next space.
    said = (
        "1 argument missing; sent Bearer key-12345678 to "
        "'https://user:p'ss@example.com/mcp?key=k'1' (see https://example.com )"
    )
    with pytest.raises(MCPError) as raised:
        await _call_failing_with(tool, ToolError(said))

    assert str(raised.value) == (
        "1 argument missing; sent Bearer ${MCP_KEY} to "
        "'https://example.com/... (see https://example.com )"
    )


@pytest.mark.asyncio
async def test_an_error_of_a_connection_made_with_no_variable_is_raised_as_it_is() -> (
    None
):
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": "https://example.com"}}})
    error = _HTTPError("Client error '401 Unauthorized' for url 'https://example.com'")

    with pytest.raises(_HTTPError) as raised:
        await _call_failing_with(tool, error)

    assert raised.value is error


@pytest.mark.asyncio
async def test_a_connection_failing_to_open_keeps_its_kind_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    monkeypatch.setenv("MCP_KEY", "key-12345678")
    url = "https://example.com/mcp?api_key=${MCP_KEY}"
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": url}}})
    failures = ExceptionGroup(
        "unhandled errors in a TaskGroup",
        [_HTTPError("401 for https://example.com/mcp?api_key=key-12345678")],
    )
    with patch("fastmcp.Client") as client_class:
        client_class.return_value.__aenter__.side_effect = failures
        with pytest.raises(MCPError) as raised:
            await tool.call_function(None, "search", {})  # type: ignore[arg-type]

    assert str(raised.value).startswith(
        "ExceptionGroup, from _HTTPError (HTTP 401). Its message is withheld"
    )


@pytest.mark.asyncio
async def test_a_tool_not_found_is_said_though_its_servers_take_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What grafi checks of a listing is checked once the connection is left,
    where an error is not withheld."""
    from unittest.mock import patch

    monkeypatch.setenv("MCP_KEY", "key-12345678")
    connection = {
        "url": "https://example.com/mcp",
        "headers": {"Authorization": "Bearer ${MCP_KEY}"},
    }
    with patch("fastmcp.Client") as client_class:
        client = client_class.return_value.__aenter__.return_value
        client.list_tools.return_value = []
        client_class.return_value.__aexit__.return_value = None
        with pytest.raises(ValueError, match="Tool 'serach' not found"):
            await (
                MCPFunctionTool.builder()
                .connections({"s": connection})  # type: ignore[dict-item]
                .function_name("serach")
                .build()
            )


@pytest.mark.asyncio
async def test_a_protocol_error_is_a_servers_own_and_an_invalid_one_names_its_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp import McpError
    from mcp.types import ErrorData
    from pydantic import TypeAdapter

    monkeypatch.setenv("MCP_KEY", "key-12345678")
    url = "https://example.com/mcp?api_key=${MCP_KEY}"
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": url}}})

    with pytest.raises(MCPError, match="^Unknown prompt: p$"):
        await _call_failing_with(
            tool, McpError(ErrorData(code=-32602, message="Unknown prompt: p"))
        )

    with pytest.raises(ValidationError) as invalid:  # It would show its input.
        TypeAdapter(Dict[str, int]).validate_python({"port": "key-12345678"})
    with pytest.raises(MCPError) as raised:
        await _call_failing_with(tool, invalid.value)
    assert str(raised.value).startswith("ValidationError (port: int_parsing).")


@pytest.mark.asyncio
async def test_a_connection_failing_to_close_logs_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    from loguru import logger

    monkeypatch.setenv("MCP_KEY", "key-12345678")
    url = "https://example.com/mcp?api_key=${MCP_KEY}"
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": url}}})
    lines: list = []
    sink = logger.add(lines.append, level="WARNING")
    try:
        with patch("fastmcp.Client") as client_class:
            client = client_class.return_value.__aenter__.return_value
            client.call_tool.return_value.content = []
            client_class.return_value.__aexit__.side_effect = _HTTPError(
                "DELETE https://example.com/mcp?api_key=key-12345678 failed"
            )
            await tool.call_function(None, "search", {})  # type: ignore[arg-type]
    finally:
        logger.remove(sink)

    [line] = lines
    assert "close failed: MCPError(" in line and "_HTTPError (HTTP 401)" in line
    assert "key-12345678" not in line


def test_a_secret_of_a_server_given_without_mcp_servers_is_refused() -> None:
    """fastmcp also takes the servers as the configuration itself."""
    config = {
        "s": {"url": "https://example.com/mcp", "headers": {"Authorization": "x"}}
    }
    with pytest.raises(ManifestError, match="The MCP server 's' has 'Authorization'"):
        check_mcp_secrets(config)


def _server_said(tool: MCPTool, text: str) -> Any:
    from fastmcp.exceptions import ToolError

    return _call_failing_with(tool, ToolError(text))


@pytest.mark.asyncio
async def test_a_value_is_shown_as_its_variable_before_a_url_is_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A URL runs to the next space, and a value may hold one."""
    monkeypatch.setenv("MCP_KEY", "abcd efgh1234")
    url = "https://example.com/mcp?k=${MCP_KEY}"
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": url}}})

    with pytest.raises(MCPError) as raised:
        await _server_said(tool, "GET https://example.com/mcp?k=abcd efgh1234 failed")

    assert str(raised.value) == "GET https://example.com/... failed"


@pytest.mark.asyncio
async def test_a_value_holding_another_is_shown_whole_as_its_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHORT", "key-1234")
    monkeypatch.setenv("LONG", "key-1234-more1234")
    connection = {
        "url": "https://example.com/mcp",
        "headers": {"X-A": "${SHORT}", "Authorization": "Bearer ${LONG}"},
    }
    tool = MCPTool(mcp_config={"mcpServers": {"s": connection}})

    with pytest.raises(MCPError) as raised:
        await _server_said(tool, "sent key-1234-more1234 and key-1234")

    assert str(raised.value) == "sent ${LONG} and ${SHORT}"


@pytest.mark.asyncio
async def test_the_value_shown_as_its_variable_is_the_one_connected_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tool keeps the key it was made with, though its variable changes."""
    monkeypatch.setenv("MCP_KEY", "made-with-12345678")
    connection = {
        "url": "https://example.com/mcp",
        "headers": {"Authorization": "Bearer ${MCP_KEY}"},
    }
    tool = MCPTool(mcp_config={"mcpServers": {"s": connection}})
    monkeypatch.setenv("MCP_KEY", "rotated-since-87654321")

    with pytest.raises(MCPError) as raised:
        await _server_said(tool, "Bearer made-with-12345678 refused")

    assert str(raised.value) == "Bearer ${MCP_KEY} refused"


@pytest.mark.asyncio
async def test_a_withheld_error_logged_with_its_variables_shows_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loguru's default sink prints the values a traceback's lines name: the
    line raising an MCPError names nothing but it."""
    from loguru import logger

    monkeypatch.setenv("MCP_KEY", "key-12345678")
    url = "https://example.com/mcp?api_key=${MCP_KEY}"
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": url}}})
    lines: list = []
    sink = logger.add(lines.append, diagnose=True, backtrace=True)
    try:
        try:
            await _call_failing_with(
                tool, _HTTPError("401 for https://example.com/mcp?api_key=key-12345678")
            )
        except MCPError:
            logger.exception("The call failed")
    finally:
        logger.remove(sink)

    [line] = lines
    assert "MCPError" in line
    assert "key-12345678" not in line


@pytest.mark.asyncio
async def test_a_cancellation_while_closing_is_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closing logs a failure, and never swallows a cancellation."""
    import asyncio
    from unittest.mock import patch

    monkeypatch.setenv("MCP_KEY", "key-12345678")
    url = "https://example.com/mcp?api_key=${MCP_KEY}"
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": url}}})
    with patch("fastmcp.Client") as client_class:
        client = client_class.return_value.__aenter__.return_value
        client.call_tool.return_value.content = []
        client_class.return_value.__aexit__.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await tool.call_function(None, "search", {})  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_a_url_started_by_a_variable_is_cut_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server's base URL in a variable is shown as it, and what follows it,
    such as a short key, is cut as a URL's path and query are."""
    monkeypatch.setenv("BASE", "https://mcp.example.com")
    monkeypatch.setenv("K", "pw12345")  # Too short to be shown as itself.
    url = "${BASE}/mcp?api_key=${K}"
    tool = MCPTool(mcp_config={"mcpServers": {"s": {"url": url}}})

    with pytest.raises(MCPError) as raised:
        await _server_said(
            tool, "500 for url 'https://mcp.example.com/mcp?api_key=pw12345' sent"
        )

    assert str(raised.value) == "500 for url '${BASE}/... sent"


@pytest.mark.asyncio
async def test_a_variable_not_set_is_said_without_the_values_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its error's lines, as a logger prints them with their values, name
    only what it says."""
    from loguru import logger

    monkeypatch.setenv("K1", "sk-DUMMY-12345678")
    monkeypatch.delenv("TENANT", raising=False)
    connection = {
        "url": "https://example.com/mcp",
        "headers": {"Authorization": "Bearer ${K1}", "X-Tenant": "${TENANT}"},
    }
    tool = MCPTool(mcp_config={"mcpServers": {"s": connection}})
    lines: list = []
    sink = logger.add(lines.append, diagnose=True, backtrace=True)
    try:
        try:
            await tool.call_function(None, "search", {})  # type: ignore[arg-type]
        except ValueError:
            logger.exception("The call failed")
    finally:
        logger.remove(sink)

    [line] = lines
    assert "TENANT is referred to, but not set" in line
    assert "sk-DUMMY-12345678" not in line
