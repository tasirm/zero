"""MCP (Model Context Protocol) client for external tool servers.

Zero already *serves* MCP (``zero_mcp.py``); this module is the client side:
it talks JSON-RPC 2.0 over stdio to external MCP servers (GitHub, Gmail,
Google Calendar, Notion, ...) so app skills can call their tools.

Design points:

* **Transport abstraction** — :class:`SubprocessTransport` runs a real server
  process; :class:`CallableTransport` and :func:`make_pipe_pair` let tests
  (and in-process servers) plug in without a subprocess.
* **Policy hook** — every ``tools/call`` passes a policy object with
  ``decide(tool_name, args) -> allow | confirm | deny``.  The default
  :class:`ToolCallPolicy` denies write-like tools (create/update/delete/
  send/push/merge/...) unless they are explicitly allowed, so connecting a
  server never silently grants write access.
* **Registry** — :class:`McpServerConfig` entries load/save as JSON.
  Built-in templates for GitHub/Gmail/Calendar/Notion ship disabled, with
  placeholder commands and *env var names only* — never credentials.  Env
  values like ``"${GITHUB_PERSONAL_ACCESS_TOKEN}"`` are resolved from the
  process environment at launch time.
* **Discovery cache** — ``tools/list`` results are cached with a TTL.

Pure stdlib; no Windows imports.
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Protocol, Sequence, Union

__all__ = [
    "McpError",
    "McpTransportError",
    "McpTimeoutError",
    "McpProtocolError",
    "McpRpcError",
    "McpPolicyDenied",
    "McpConfirmationRequired",
    "PolicyDecision",
    "ToolCallPolicy",
    "is_write_like",
    "Transport",
    "CallableTransport",
    "QueueTransport",
    "make_pipe_pair",
    "SubprocessTransport",
    "McpTool",
    "McpToolResult",
    "DiscoveryCache",
    "McpClient",
    "McpServerConfig",
    "McpRegistry",
    "builtin_server_templates",
    "load_registry",
    "save_registry",
    "resolve_env",
    "PROTOCOL_VERSION",
]

PROTOCOL_VERSION = "2024-11-05"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class McpError(Exception):
    """Base error for MCP client failures."""


class McpTransportError(McpError):
    """The transport failed (process died, pipe closed, bad framing)."""


class McpTimeoutError(McpError):
    """No response arrived within the timeout."""


class McpProtocolError(McpError):
    """The server sent something that is not valid JSON-RPC / MCP."""


class McpRpcError(McpError):
    """The server returned a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"MCP error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class McpPolicyDenied(McpError):
    """Policy denied the tool call."""

    def __init__(self, tool_name: str, reason: str = "") -> None:
        super().__init__(reason or f"policy denied tool call: {tool_name}")
        self.tool_name = tool_name


class McpConfirmationRequired(McpError):
    """Policy wants user confirmation but no confirm callback was given."""

    def __init__(self, tool_name: str, arguments: Mapping[str, Any]) -> None:
        super().__init__(f"confirmation required for tool call: {tool_name}")
        self.tool_name = tool_name
        self.arguments = dict(arguments)


# ---------------------------------------------------------------------------
# Tool-call policy
# ---------------------------------------------------------------------------

class PolicyDecision(str, Enum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"

    @classmethod
    def coerce(cls, value: Any) -> "PolicyDecision":
        if isinstance(value, cls):
            return value
        if isinstance(value, bool):
            return cls.ALLOW if value else cls.DENY
        return cls(str(value).strip().lower())


_WRITE_VERBS = frozenset({
    "create", "update", "delete", "send", "push", "merge", "add", "remove",
    "edit", "post", "put", "patch", "upload", "invite", "cancel", "close",
    "archive", "move", "rename", "write", "insert", "reply", "forward",
    "schedule", "book", "pay", "transfer", "share", "publish", "approve",
})


def is_write_like(tool_name: str) -> bool:
    """True when a tool name contains a write verb token.

    ``create_issue`` / ``sendMessage`` / ``gmail.send`` are write-like;
    ``list_issues`` / ``search`` / ``get_issue`` are not.
    """
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", tool_name or "")
    tokens = [t for t in re.split(r"[^a-zA-Z]+", name.lower()) if t]
    return any(t in _WRITE_VERBS for t in tokens)


class ToolCallPolicy:
    """Default policy: reads allowed, writes denied unless explicitly allowed.

    ``allow`` / ``confirm`` / ``deny`` are sets of tool names (exact match;
    ``"*"`` matches everything).  Precedence: deny > allow > confirm >
    write-like default.  ``risk_overrides`` maps tool name -> decision
    string and is applied like the matching set (used by server configs).
    """

    def __init__(
        self,
        allow: Optional[Sequence[str]] = None,
        confirm: Optional[Sequence[str]] = None,
        deny: Optional[Sequence[str]] = None,
        risk_overrides: Optional[Mapping[str, str]] = None,
        deny_writes_by_default: bool = True,
    ) -> None:
        self.allow = set(allow or ())
        self.confirm = set(confirm or ())
        self.deny = set(deny or ())
        self.deny_writes_by_default = deny_writes_by_default
        for tool, decision in (risk_overrides or {}).items():
            d = PolicyDecision.coerce(decision)
            target = {PolicyDecision.ALLOW: self.allow,
                      PolicyDecision.CONFIRM: self.confirm,
                      PolicyDecision.DENY: self.deny}[d]
            target.add(tool)

    def _matches(self, names: set[str], tool_name: str) -> bool:
        return tool_name in names or "*" in names

    def decide(self, tool_name: str,
               arguments: Optional[Mapping[str, Any]] = None) -> PolicyDecision:
        if self._matches(self.deny, tool_name):
            return PolicyDecision.DENY
        if self._matches(self.allow, tool_name):
            return PolicyDecision.ALLOW
        if self._matches(self.confirm, tool_name):
            return PolicyDecision.CONFIRM
        if self.deny_writes_by_default and is_write_like(tool_name):
            return PolicyDecision.DENY
        return PolicyDecision.ALLOW


PolicyLike = Union[ToolCallPolicy, Callable[[str, Mapping[str, Any]], Any], None]


def _decide(policy: PolicyLike, tool_name: str,
            arguments: Mapping[str, Any]) -> PolicyDecision:
    if policy is None:
        policy = ToolCallPolicy()
    decide = getattr(policy, "decide", None)
    if callable(decide):
        return PolicyDecision.coerce(decide(tool_name, arguments))
    if callable(policy):
        return PolicyDecision.coerce(policy(tool_name, arguments))
    raise TypeError("policy must be a ToolCallPolicy or a callable")


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------

class Transport(Protocol):
    """One JSON-RPC message in, one message out (newline framing for stdio)."""

    def send(self, message: Mapping[str, Any]) -> None: ...
    def receive(self, timeout: float) -> dict[str, Any]: ...
    def close(self) -> None: ...


class CallableTransport:
    """In-process transport: *handler* maps a request dict to a response.

    The handler may return a dict, a list of dicts (e.g. a notification
    followed by the response), or ``None`` for notifications.  This is how
    tests run a fake MCP server without a subprocess.
    """

    def __init__(self, handler: Callable[[dict[str, Any]], Any]) -> None:
        self._handler = handler
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def send(self, message: Mapping[str, Any]) -> None:
        if self.closed:
            raise McpTransportError("transport is closed")
        msg = dict(message)
        self.sent.append(msg)
        result = self._handler(msg)
        if result is None:
            return
        if isinstance(result, list):
            for item in result:
                if isinstance(item, Mapping):
                    self._inbox.put(dict(item))
        elif isinstance(result, Mapping):
            self._inbox.put(dict(result))
        else:
            raise McpProtocolError(f"handler returned non-message: {result!r}")

    def receive(self, timeout: float) -> dict[str, Any]:
        try:
            return self._inbox.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            raise McpTimeoutError("no message from in-process server") from None

    def close(self) -> None:
        self.closed = True


class QueueTransport:
    """One end of an in-process pipe pair (see :func:`make_pipe_pair`)."""

    def __init__(self) -> None:
        self._inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        self._peer: Optional["QueueTransport"] = None
        self.closed = False

    def send(self, message: Mapping[str, Any]) -> None:
        if self.closed or self._peer is None:
            raise McpTransportError("transport is closed")
        self._peer._inbox.put(dict(message))

    def receive(self, timeout: float) -> dict[str, Any]:
        try:
            return self._inbox.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            raise McpTimeoutError("no message on pipe") from None

    def close(self) -> None:
        self.closed = True


def make_pipe_pair() -> tuple[QueueTransport, QueueTransport]:
    """Return (client_end, server_end) wired to each other."""
    a, b = QueueTransport(), QueueTransport()
    a._peer, b._peer = b, a
    return a, b


_ENV_REF_RE = re.compile(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$")


def resolve_env(env: Mapping[str, str],
                environ: Optional[Mapping[str, str]] = None) -> dict[str, str]:
    """Resolve ``"${VAR}"`` / ``"$VAR"`` env values from the environment.

    Unset variables resolve to an empty string so a missing credential fails
    visibly at the server instead of leaking a placeholder.  Literal values
    pass through unchanged.
    """
    source = os.environ if environ is None else environ
    out: dict[str, str] = {}
    for key, value in env.items():
        m = _ENV_REF_RE.match(str(value).strip())
        out[key] = source.get(m.group(1), "") if m else str(value)
    return out


class SubprocessTransport:
    """Stdio transport running a real MCP server process (newline JSON)."""

    def __init__(self, command: str, args: Optional[Sequence[str]] = None,
                 env: Optional[Mapping[str, str]] = None,
                 cwd: Optional[str] = None) -> None:
        if not command:
            raise McpTransportError("server command is empty")
        full_env = dict(os.environ)
        full_env.update(resolve_env(env or {}))
        try:
            self._proc = subprocess.Popen(
                [command, *(args or [])],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                env=full_env, cwd=cwd)
        except OSError as exc:
            raise McpTransportError(f"cannot start MCP server {command!r}: {exc}") from exc
        self._inbox: queue.Queue[Optional[dict[str, Any]]] = queue.Queue()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        assert self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue  # servers sometimes log to stdout; skip noise
                if isinstance(msg, dict):
                    self._inbox.put(msg)
        finally:
            self._inbox.put(None)  # EOF marker

    def send(self, message: Mapping[str, Any]) -> None:
        if self._proc.poll() is not None or self._proc.stdin is None:
            raise McpTransportError("MCP server process is not running")
        try:
            self._proc.stdin.write(json.dumps(message) + "\n")
            self._proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise McpTransportError(f"cannot write to MCP server: {exc}") from exc

    def receive(self, timeout: float) -> dict[str, Any]:
        try:
            msg = self._inbox.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            raise McpTimeoutError("timed out waiting for MCP server") from None
        if msg is None:
            raise McpTransportError("MCP server closed its output stream")
        return msg

    def close(self) -> None:
        proc = self._proc
        if proc.poll() is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()


# ---------------------------------------------------------------------------
# Tools and results
# ---------------------------------------------------------------------------

@dataclass
class McpTool:
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "McpTool":
        return cls(name=str(data.get("name", "")),
                   description=str(data.get("description", "")),
                   input_schema=dict(data.get("inputSchema") or {}),
                   raw=dict(data))

    @property
    def write_like(self) -> bool:
        return is_write_like(self.name)


@dataclass
class McpToolResult:
    content: list[dict[str, Any]] = field(default_factory=list)
    is_error: bool = False
    structured: Any = None
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "McpToolResult":
        content = data.get("content") or []
        return cls(content=[dict(c) for c in content if isinstance(c, Mapping)],
                   is_error=bool(data.get("isError", False)),
                   structured=data.get("structuredContent"),
                   raw=dict(data))

    def text(self) -> str:
        parts = [str(c.get("text", "")) for c in self.content
                 if c.get("type") == "text" and c.get("text")]
        return "\n".join(parts)


class DiscoveryCache:
    """TTL cache for ``tools/list`` results, keyed by server name."""

    def __init__(self, ttl_seconds: float = 300.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl = float(ttl_seconds)
        self._clock = clock
        self._entries: dict[str, tuple[float, list[McpTool]]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Optional[list[McpTool]]:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            stored_at, tools = entry
            if self._clock() - stored_at > self.ttl:
                del self._entries[key]
                return None
            return list(tools)

    def set(self, key: str, tools: Sequence[McpTool]) -> None:
        with self._lock:
            self._entries[key] = (self._clock(), list(tools))

    def invalidate(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

ConfirmCallback = Callable[[str, Mapping[str, Any]], bool]


class McpClient:
    """JSON-RPC 2.0 MCP client over a :class:`Transport`."""

    def __init__(
        self,
        transport: Transport,
        timeout: float = 15.0,
        policy: PolicyLike = None,
        confirm: Optional[ConfirmCallback] = None,
        client_name: str = "zero",
        client_version: str = "1.0.0",
        server_name: str = "",
        cache: Optional[DiscoveryCache] = None,
    ) -> None:
        self.transport = transport
        self.timeout = float(timeout)
        self.policy = policy if policy is not None else ToolCallPolicy()
        self.confirm = confirm
        self.client_name = client_name
        self.client_version = client_version
        self.server_name = server_name or "default"
        self.cache = cache if cache is not None else DiscoveryCache()
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}
        self.protocol_version: str = ""
        self.notifications: list[dict[str, Any]] = []
        self._next_id = 0
        self._lock = threading.Lock()
        self._initialized = False

    # -- plumbing ---------------------------------------------------------
    def _request(self, method: str, params: Optional[Mapping[str, Any]] = None,
                 timeout: Optional[float] = None) -> Any:
        with self._lock:
            self._next_id += 1
            request_id = self._next_id
            message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id,
                                       "method": method}
            if params is not None:
                message["params"] = dict(params)
            self.transport.send(message)
            deadline = time.monotonic() + (timeout or self.timeout)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise McpTimeoutError(
                        f"timed out waiting for {method} response")
                msg = self.transport.receive(remaining)
                if not isinstance(msg, Mapping):
                    raise McpProtocolError(f"non-object message: {msg!r}")
                if msg.get("id") != request_id:
                    # Server notification or stray message: keep and continue.
                    self.notifications.append(dict(msg))
                    continue
                if "error" in msg and msg["error"]:
                    err = msg["error"]
                    if isinstance(err, Mapping):
                        raise McpRpcError(int(err.get("code", -32000)),
                                          str(err.get("message", "unknown error")),
                                          err.get("data"))
                    raise McpProtocolError(f"malformed error object: {err!r}")
                if "result" not in msg:
                    raise McpProtocolError(f"response without result: {msg!r}")
                return msg["result"]

    def _notify(self, method: str,
                params: Optional[Mapping[str, Any]] = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        self.transport.send(message)

    # -- MCP methods --------------------------------------------------------
    def initialize(self, timeout: Optional[float] = None) -> dict[str, Any]:
        result = self._request("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": self.client_name,
                           "version": self.client_version},
        }, timeout=timeout)
        if not isinstance(result, Mapping):
            raise McpProtocolError("initialize result is not an object")
        self.protocol_version = str(result.get("protocolVersion", ""))
        self.capabilities = dict(result.get("capabilities") or {})
        self.server_info = dict(result.get("serverInfo") or {})
        self._notify("notifications/initialized")
        self._initialized = True
        return dict(result)

    @property
    def initialized(self) -> bool:
        return self._initialized

    def ping(self, timeout: Optional[float] = None) -> bool:
        self._request("ping", {}, timeout=timeout)
        return True

    def list_tools(self, use_cache: bool = True,
                   timeout: Optional[float] = None) -> list[McpTool]:
        if use_cache:
            cached = self.cache.get(self.server_name)
            if cached is not None:
                return cached
        result = self._request("tools/list", {}, timeout=timeout)
        if not isinstance(result, Mapping):
            raise McpProtocolError("tools/list result is not an object")
        tools = [McpTool.from_dict(t) for t in result.get("tools", [])
                 if isinstance(t, Mapping) and t.get("name")]
        self.cache.set(self.server_name, tools)
        return tools

    def call_tool(self, name: str,
                  arguments: Optional[Mapping[str, Any]] = None,
                  timeout: Optional[float] = None,
                  policy: PolicyLike = None) -> McpToolResult:
        """Call a tool after a policy check.

        Denied calls raise :class:`McpPolicyDenied`; calls needing
        confirmation ask the confirm callback, or raise
        :class:`McpConfirmationRequired` when there is none.
        """
        args = dict(arguments or {})
        decision = _decide(policy if policy is not None else self.policy,
                           name, args)
        if decision is PolicyDecision.DENY:
            raise McpPolicyDenied(name)
        if decision is PolicyDecision.CONFIRM:
            if self.confirm is None:
                raise McpConfirmationRequired(name, args)
            if not self.confirm(name, args):
                raise McpPolicyDenied(name, f"user declined tool call: {name}")
        result = self._request("tools/call",
                               {"name": name, "arguments": args},
                               timeout=timeout)
        if not isinstance(result, Mapping):
            raise McpProtocolError("tools/call result is not an object")
        return McpToolResult.from_dict(result)

    def close(self) -> None:
        try:
            self.transport.close()
        except Exception:
            pass

    def __enter__(self) -> "McpClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Server registry + built-in app-skill templates
# ---------------------------------------------------------------------------

@dataclass
class McpServerConfig:
    """One external MCP server entry.  Env values are ``${VAR}`` references."""

    name: str
    command: str
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = False
    risk_overrides: dict[str, str] = field(default_factory=dict)
    description: str = ""
    timeout: float = 15.0

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "command": self.command,
                "args": list(self.args), "env": dict(self.env),
                "enabled": self.enabled,
                "risk_overrides": dict(self.risk_overrides),
                "description": self.description, "timeout": self.timeout}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "McpServerConfig":
        return cls(
            name=str(data.get("name", "")),
            command=str(data.get("command", "")),
            args=[str(a) for a in data.get("args", [])],
            env={str(k): str(v) for k, v in (data.get("env") or {}).items()},
            enabled=bool(data.get("enabled", False)),
            risk_overrides={str(k): str(v) for k, v in
                            (data.get("risk_overrides") or {}).items()},
            description=str(data.get("description", "")),
            timeout=float(data.get("timeout", 15.0)),
        )

    def policy(self) -> ToolCallPolicy:
        return ToolCallPolicy(risk_overrides=self.risk_overrides)

    def build_transport(self) -> SubprocessTransport:
        return SubprocessTransport(self.command, self.args, env=self.env)

    def create_client(self, policy: PolicyLike = None,
                      confirm: Optional[ConfirmCallback] = None,
                      cache: Optional[DiscoveryCache] = None) -> McpClient:
        return McpClient(
            self.build_transport(), timeout=self.timeout,
            policy=policy if policy is not None else self.policy(),
            confirm=confirm, server_name=self.name, cache=cache)


def builtin_server_templates() -> list[McpServerConfig]:
    """Configurable MCP server templates for the built-in app skills.

    All ship disabled with placeholder ``npx`` commands the user can edit;
    credentials are referenced by env var name only, never embedded.
    """
    return [
        McpServerConfig(
            name="github", command="npx",
            args=["-y", "@modelcontextprotocol/server-github"],
            env={"GITHUB_PERSONAL_ACCESS_TOKEN":
                 "${GITHUB_PERSONAL_ACCESS_TOKEN}"},
            description="GitHub issues and pull requests via MCP"),
        McpServerConfig(
            name="gmail", command="npx",
            args=["-y", "@gongrzhe/server-gmail-autoauth-mcp"],
            env={"GMAIL_CREDENTIALS_PATH": "${GMAIL_CREDENTIALS_PATH}",
                 "GMAIL_TOKEN_PATH": "${GMAIL_TOKEN_PATH}"},
            description="Gmail search and drafts via MCP"),
        McpServerConfig(
            name="google-calendar", command="npx",
            args=["-y", "@cocal/google-calendar-mcp"],
            env={"GOOGLE_OAUTH_CREDENTIALS": "${GOOGLE_OAUTH_CREDENTIALS}"},
            description="Google Calendar events via MCP"),
        McpServerConfig(
            name="notion", command="npx",
            args=["-y", "@notionhq/notion-mcp-server"],
            env={"NOTION_TOKEN": "${NOTION_TOKEN}"},
            description="Notion search and pages via MCP"),
    ]


class McpRegistry:
    """Named collection of :class:`McpServerConfig` with JSON persistence."""

    def __init__(self, servers: Optional[Sequence[McpServerConfig]] = None) -> None:
        self._servers: dict[str, McpServerConfig] = {}
        for server in servers or ():
            self.add(server)

    @classmethod
    def with_builtin_templates(cls) -> "McpRegistry":
        return cls(builtin_server_templates())

    def add(self, config: McpServerConfig) -> McpServerConfig:
        if not config.name:
            raise ValueError("MCP server config needs a name")
        self._servers[config.name] = config
        return config

    def get(self, name: str) -> Optional[McpServerConfig]:
        return self._servers.get(name)

    def require(self, name: str) -> McpServerConfig:
        config = self.get(name)
        if config is None:
            raise KeyError(f"no MCP server configured named {name!r}")
        return config

    def remove(self, name: str) -> bool:
        return self._servers.pop(name, None) is not None

    def list(self, enabled_only: bool = False) -> list[McpServerConfig]:
        servers = sorted(self._servers.values(), key=lambda s: s.name)
        return [s for s in servers if s.enabled] if enabled_only else servers

    def names(self) -> list[str]:
        return sorted(self._servers)

    def to_dict(self) -> dict[str, Any]:
        return {"servers": [s.to_dict() for s in self.list()]}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "McpRegistry":
        raw = data.get("servers", []) if isinstance(data, Mapping) else []
        return cls([McpServerConfig.from_dict(s) for s in raw
                    if isinstance(s, Mapping)])

    def save(self, path: Union[str, Path]) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2, ensure_ascii=False),
                     encoding="utf-8")
        return p

    @classmethod
    def load(cls, path: Union[str, Path]) -> "McpRegistry":
        p = Path(path)
        if not p.exists():
            return cls()
        return cls.from_dict(json.loads(p.read_text(encoding="utf-8")))


def load_registry(path: Union[str, Path]) -> McpRegistry:
    return McpRegistry.load(path)


def save_registry(registry: McpRegistry, path: Union[str, Path]) -> Path:
    return registry.save(path)
