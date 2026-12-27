"""Tests for Teach Mode 2.0, the MCP client, and the app skills layer."""

from __future__ import annotations

import copy
import json
import sys

import pytest

from zero_app.mcp_client import (
    CallableTransport,
    DiscoveryCache,
    McpClient,
    McpConfirmationRequired,
    McpPolicyDenied,
    McpRegistry,
    McpRpcError,
    McpServerConfig,
    McpTimeoutError,
    PolicyDecision,
    SubprocessTransport,
    ToolCallPolicy,
    builtin_server_templates,
    is_write_like,
    make_pipe_pair,
    resolve_env,
)
from zero_app.skills import (
    RiskTier,
    SkillExecutor,
    SkillRouter,
    builtin_skills,
    execute_skill,
    get_skill,
)
from zero_app.teach_mode import (
    SemanticStep,
    SkillIntegrityError,
    SkillSignatureError,
    SkillStore,
    TeachRecorder,
    TeachWorkflow,
    export_skill,
    import_skill,
    parse_command,
    plan_replay,
    record_from_routine,
    step_from_element,
    verify_package,
)


# ---------------------------------------------------------------------------
# Teach Mode: recording
# ---------------------------------------------------------------------------

def test_parse_command_english_verbs():
    step = parse_command("open chrome")
    assert (step.action, step.app, step.element_text) == ("open", "chrome", "chrome")

    step = parse_command("click the Send button")
    assert step.action == "click" and step.element_text == "send"
    assert step.role == "button"

    step = parse_command('type "hello world" in search box')
    assert step.action == "type" and step.value == "hello world"
    assert "search" in step.element_text

    assert parse_command("press ctrl+s").value == "ctrl+s"
    assert parse_command("scroll down").value == "down"
    assert parse_command("wait 3 seconds").value == "3"
    assert parse_command("say good morning").value == "good morning"


def test_parse_command_hinglish_verbs():
    assert parse_command("chrome kholo").action == "open"
    assert parse_command("chrome kholo").element_text == "chrome"
    assert parse_command("send dabao").action == "click"
    assert parse_command("yeh message bhej do").action == "send"
    step = parse_command("likho hello bhai")
    assert step.action == "type" and "hello" in step.value
    assert parse_command("ruko 2 second").action == "wait"
    assert parse_command("bolo namaste").value == "namaste"


def test_record_from_routine_steps():
    workflow = record_from_routine("morning", [
        {"text": "open chrome", "mode": "voice", "ts": 1.0},
        {"text": "click gmail", "mode": "voice", "ts": 2.0},
        {"text": "  ", "mode": "voice", "ts": 3.0},
    ], author="tasir")
    assert workflow.name == "morning" and workflow.author == "tasir"
    assert [s.action for s in workflow.steps] == ["open", "click"]
    assert workflow.intents == ["open chrome", "click gmail"]


def test_step_from_element_keeps_fallback():
    step = step_from_element(
        {"text": "Send", "role": "button", "rect": [10, 20, 110, 60],
         "source": "uia"})
    assert step.element_text == "Send" and step.role == "button"
    assert step.fallback_rect == (10, 20, 110, 60)
    assert step.fallback_center == (60, 40)


def test_workflow_dict_round_trip():
    rec = TeachRecorder("demo", description="d", author="tasir")
    rec.add_command("open notepad")
    rec.add_element_step({"text": "Save", "role": "button",
                          "rect": [0, 0, 50, 20], "source": "dom"})
    workflow = rec.build()
    restored = TeachWorkflow.from_dict(workflow.to_dict())
    assert restored.to_dict() == workflow.to_dict()


# ---------------------------------------------------------------------------
# Teach Mode: replay planning
# ---------------------------------------------------------------------------

def _workflow() -> TeachWorkflow:
    return TeachWorkflow(name="mail", steps=[
        SemanticStep(intent="open gmail", action="open", app="gmail",
                     element_text="gmail"),
        SemanticStep(intent="click compose", action="click", role="button",
                     element_text="Compose",
                     fallback_rect=(0, 0, 100, 40), fallback_center=(50, 20)),
        SemanticStep(intent="wait", action="wait", value="2"),
    ])


def test_replay_resolves_moved_elements():
    plan = plan_replay(_workflow(), [
        {"text": "Gmail", "role": "link", "rect": [300, 10, 380, 40],
         "source": "dom"},
        {"text": "Compose", "role": "button", "rect": [500, 400, 640, 450],
         "source": "uia"},
    ])
    assert plan.ready and len(plan.resolved) == 3
    assert plan.steps[1].target_center == (570, 425)
    assert not plan.steps[1].using_fallback


def test_replay_unresolved_uses_fallback():
    plan = plan_replay(_workflow(), [
        {"text": "Unrelated", "role": "text", "rect": [0, 0, 10, 10],
         "source": "ocr"},
    ])
    assert not plan.ready
    compose = plan.steps[1]
    assert compose.status == "unresolved"
    assert compose.using_fallback and compose.target_center == (50, 20)
    assert plan.steps[2].status == "resolved"  # wait needs no element


def test_replay_ambiguity_needs_confirmation():
    plan = plan_replay(_workflow(), [
        {"text": "Gmail", "role": "link", "rect": [0, 0, 80, 30], "source": "dom"},
        {"text": "Compose", "role": "button", "rect": [0, 50, 140, 90],
         "source": "uia"},
        {"text": "Compose", "role": "button", "rect": [0, 500, 140, 540],
         "source": "uia"},
    ])
    compose = plan.steps[1]
    assert compose.status == "ambiguous" and compose.needs_confirmation
    assert len(compose.candidates) >= 2
    assert not plan.ready and len(plan.ambiguous) == 1


# ---------------------------------------------------------------------------
# Skill packages: digest, signature, tamper detection, store
# ---------------------------------------------------------------------------

def test_skill_package_round_trip_and_digest(tmp_path):
    path = tmp_path / "mail.zero-skill"
    package = export_skill(_workflow(), path=path)
    assert package["manifest"]["format"] == "zero-skill"
    assert len(package["manifest"]["digest"]) == 64
    assert package["manifest"]["signature"] is None
    loaded = import_skill(path)
    assert loaded.name == "mail" and len(loaded.steps) == 3
    assert import_skill(json.dumps(package)).name == "mail"


def test_skill_package_tamper_detected():
    package = export_skill(_workflow())
    tampered = copy.deepcopy(package)
    tampered["payload"]["steps"][1]["element_text"] = "Delete everything"
    with pytest.raises(SkillIntegrityError):
        verify_package(tampered)
    with pytest.raises(SkillIntegrityError):
        import_skill(tampered)


def test_skill_package_signing():
    package = export_skill(_workflow(), signing_key="user-secret")
    assert package["manifest"]["signature_alg"] == "hmac-sha256"
    assert import_skill(package, signing_key="user-secret",
                        require_signature=True).name == "mail"
    with pytest.raises(SkillSignatureError):
        import_skill(package, signing_key="wrong-key")
    with pytest.raises(SkillSignatureError):
        import_skill(package, require_signature=True)  # signed, no key given

    unsigned = export_skill(_workflow())
    with pytest.raises(SkillSignatureError):
        import_skill(unsigned, require_signature=True)
    with pytest.raises(SkillSignatureError):
        import_skill(unsigned, signing_key="user-secret")


def test_skill_package_resigned_tamper_still_fails():
    # Attacker edits payload AND recomputes the digest; HMAC still catches it.
    from zero_app.teach_mode import compute_digest
    package = export_skill(_workflow(), signing_key="user-secret")
    package["payload"]["name"] = "evil"
    package["manifest"]["digest"] = compute_digest(package["payload"])
    with pytest.raises(SkillSignatureError):
        import_skill(package, signing_key="user-secret")


def test_skill_store_save_list_search_delete(tmp_path):
    store = SkillStore(tmp_path / "skills")
    store.save(_workflow())
    store.save(TeachWorkflow(name="open notes", steps=[
        SemanticStep(intent="open notion", action="open",
                     element_text="notion")]), signing_key="k")
    assert store.list_names() == ["mail", "open notes"]
    assert store.load("mail").steps[1].element_text == "Compose"
    assert [w.name for w in store.search("compose")] == ["mail"]
    assert [w.name for w in store.search("notion")] == ["open notes"]
    assert store.search("nonexistent-thing") == []
    assert store.delete("mail") and not store.delete("mail")
    assert store.list_names() == ["open notes"]


# ---------------------------------------------------------------------------
# MCP client: fake in-process server
# ---------------------------------------------------------------------------

TOOLS = [
    {"name": "list_issues", "description": "List issues",
     "inputSchema": {"type": "object"}},
    {"name": "create_issue", "description": "Create an issue",
     "inputSchema": {"type": "object"}},
    {"name": "search_emails", "description": "Search mail",
     "inputSchema": {"type": "object"}},
]


class FakeMcpServer:
    """In-process MCP server speaking JSON-RPC over a callable transport."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.initialized = False

    def handle(self, message: dict):
        method = message.get("method")
        if "id" not in message:  # notification
            if method == "notifications/initialized":
                self.initialized = True
            return None
        rid = message["id"]
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05",
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fake", "version": "0.1"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            params = message.get("params") or {}
            self.calls.append((params.get("name"), params.get("arguments") or {}))
            if params.get("name") == "explode":
                return {"jsonrpc": "2.0", "id": rid,
                        "error": {"code": -32602, "message": "bad tool"}}
            result = {"content": [{"type": "text",
                                   "text": f"called {params.get('name')}"}],
                      "isError": False}
        else:
            return {"jsonrpc": "2.0", "id": rid,
                    "error": {"code": -32601, "message": f"unknown {method}"}}
        return {"jsonrpc": "2.0", "id": rid, "result": result}


def make_client(server=None, **kwargs):
    server = server or FakeMcpServer()
    client = McpClient(CallableTransport(server.handle),
                       server_name="fake", **kwargs)
    return client, server


def test_mcp_initialize_ping_and_tools():
    client, server = make_client()
    info = client.initialize()
    assert info["serverInfo"]["name"] == "fake"
    assert client.initialized and server.initialized
    assert client.ping() is True
    tools = client.list_tools()
    assert [t.name for t in tools] == ["list_issues", "create_issue",
                                       "search_emails"]
    assert tools[1].write_like and not tools[0].write_like


def test_mcp_call_tool_read_allowed_write_denied_by_default():
    client, server = make_client()
    client.initialize()
    result = client.call_tool("list_issues", {"owner": "tasirm", "repo": "zero"})
    assert result.text() == "called list_issues" and not result.is_error
    with pytest.raises(McpPolicyDenied):
        client.call_tool("create_issue", {"title": "bug"})
    assert [c[0] for c in server.calls] == ["list_issues"]  # never sent


def test_mcp_policy_confirm_flow():
    policy = ToolCallPolicy(confirm=["create_issue"])
    client, server = make_client(policy=policy)  # no confirm callback
    with pytest.raises(McpConfirmationRequired):
        client.call_tool("create_issue", {"title": "bug"})

    client, server = make_client(policy=policy,
                                 confirm=lambda name, args: True)
    assert client.call_tool("create_issue", {"title": "bug"}).text() \
        == "called create_issue"

    client, server = make_client(policy=policy,
                                 confirm=lambda name, args: False)
    with pytest.raises(McpPolicyDenied):
        client.call_tool("create_issue", {"title": "bug"})
    assert server.calls == []


def test_mcp_policy_callable_and_overrides():
    assert is_write_like("sendMessage") and is_write_like("gmail.send")
    assert is_write_like("merge_pull_request") and not is_write_like("get_issue")
    policy = ToolCallPolicy(risk_overrides={"create_issue": "allow",
                                            "list_issues": "deny"})
    assert policy.decide("create_issue", {}) is PolicyDecision.ALLOW
    assert policy.decide("list_issues", {}) is PolicyDecision.DENY
    client, _ = make_client(policy=lambda name, args: "allow")
    assert client.call_tool("create_issue", {}).text() == "called create_issue"


def test_mcp_rpc_error_and_timeout():
    client, _ = make_client(policy=ToolCallPolicy(allow=["*"]))
    with pytest.raises(McpRpcError) as exc:
        client.call_tool("explode", {})
    assert exc.value.code == -32602

    silent = McpClient(CallableTransport(lambda msg: None), timeout=0.05)
    with pytest.raises(McpTimeoutError):
        silent.ping()


def test_mcp_pipe_pair_transport():
    client_end, server_end = make_pipe_pair()
    server = FakeMcpServer()
    import threading

    def serve():
        while True:
            try:
                message = server_end.receive(timeout=2.0)
            except McpTimeoutError:
                return
            response = server.handle(message)
            if response is not None:
                server_end.send(response)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    client = McpClient(client_end, server_name="pipe")
    client.initialize()
    assert client.call_tool("search_emails", {"query": "invoice"}).text() \
        == "called search_emails"
    client.close()
    thread.join(timeout=3)


def test_mcp_subprocess_transport():
    script = (
        "import sys, json\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if 'id' not in msg: continue\n"
        "    if msg['method'] == 'initialize':\n"
        "        result = {'protocolVersion': '2024-11-05', 'capabilities': {},"
        " 'serverInfo': {'name': 'sub', 'version': '1'}}\n"
        "    elif msg['method'] == 'tools/list':\n"
        "        result = {'tools': [{'name': 'list_issues'}]}\n"
        "    else:\n"
        "        result = {}\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'],"
        " 'result': result}), flush=True)\n"
    )
    transport = SubprocessTransport(sys.executable, ["-c", script])
    with McpClient(transport, server_name="sub", timeout=5) as client:
        client.initialize()
        assert client.server_info["name"] == "sub"
        assert [t.name for t in client.list_tools()] == ["list_issues"]
        assert client.ping() is True


def test_discovery_cache_ttl():
    now = [1000.0]
    cache = DiscoveryCache(ttl_seconds=60, clock=lambda: now[0])
    client, _ = make_client(cache=cache)
    first = client.list_tools()
    now[0] += 30
    assert client.list_tools() == first  # served from cache
    now[0] += 31  # past TTL
    assert cache.get("fake") is None
    assert [t.name for t in client.list_tools()] == [t.name for t in first]


# ---------------------------------------------------------------------------
# MCP registry + templates
# ---------------------------------------------------------------------------

def test_builtin_templates_have_no_hardcoded_credentials():
    templates = builtin_server_templates()
    assert [t.name for t in templates] == [
        "github", "gmail", "google-calendar", "notion"]
    for template in templates:
        assert not template.enabled
        assert template.command and template.args
        for value in template.env.values():
            assert value.startswith("${") and value.endswith("}")


def test_registry_save_load_round_trip(tmp_path):
    registry = McpRegistry.with_builtin_templates()
    registry.require("github").enabled = True
    registry.add(McpServerConfig(
        name="custom", command="python", args=["server.py"],
        env={"TOKEN": "${CUSTOM_TOKEN}"},
        risk_overrides={"create_issue": "confirm"}))
    path = registry.save(tmp_path / "mcp.json")
    loaded = McpRegistry.load(path)
    assert loaded.names() == registry.names()
    assert loaded.require("github").enabled is True
    assert loaded.require("custom").policy().decide("create_issue", {}) \
        is PolicyDecision.CONFIRM
    assert [s.name for s in loaded.list(enabled_only=True)] == ["github"]
    assert McpRegistry.load(tmp_path / "missing.json").names() == []


def test_resolve_env():
    env = {"A": "${MY_TOKEN}", "B": "$OTHER", "C": "literal", "D": "${MISSING}"}
    resolved = resolve_env(env, environ={"MY_TOKEN": "s3cret", "OTHER": "x"})
    assert resolved == {"A": "s3cret", "B": "x", "C": "literal", "D": ""}


# ---------------------------------------------------------------------------
# App skills: definitions, router, execution
# ---------------------------------------------------------------------------

def test_builtin_skill_definitions():
    skills = builtin_skills()
    assert [s.id for s in skills] == ["github", "gmail", "calendar", "notion"]
    github = get_skill("github")
    assert github.required_mcp_server == "github"
    assert github.tool_mapping["create_issue"] == "create_issue"
    assert github.intent("create_issue").risk_tier is RiskTier.MEDIUM
    assert get_skill("nope") is None


@pytest.mark.parametrize("text,skill_id,intent_id", [
    ("github issues dikhao", "github", "list_issues"),
    ("show open pull requests on github", "github", "list_pull_requests"),
    ("ek naya issue banao login bug ke liye", "github", "create_issue"),
    ("gmail me invoice search karo", "gmail", "search"),
    ("email draft banao boss ke liye", "gmail", "draft"),
    ("kal ke calendar events dikhao", "calendar", "list_events"),
    ("calendar me event banao kal", "calendar", "create_event"),
    ("notion me meeting notes search karo", "notion", "search"),
    ("notion me page banao", "notion", "create_page"),
])
def test_router_matching(text, skill_id, intent_id):
    match = SkillRouter().match(text)
    assert match is not None, text
    assert (match.skill_id, match.intent_id) == (skill_id, intent_id)
    assert match.confidence >= 0.5


def test_router_no_match_and_argument_extraction():
    router = SkillRouter()
    assert router.match("weather kaisa hai aaj") is None
    match = router.match("github issues dikhao tasirm/zero ke")
    assert match.arguments["owner"] == "tasirm"
    assert match.arguments["repo"] == "zero"
    match = router.match('gmail me "invoice 42" search karo')
    assert "invoice" in match.arguments["query"]


class RecordingClient:
    def __init__(self):
        self.calls = []

    def call_tool(self, name, arguments=None):
        self.calls.append((name, dict(arguments or {})))

        class Result:
            is_error = False

            def text(self):
                return f"ran {name}"

        return Result()


def test_execute_skill_read_runs_write_needs_confirmation():
    router = SkillRouter()
    client = RecordingClient()

    read = router.match("github issues dikhao")
    result = execute_skill(read, client, arguments={"owner": "tasirm",
                                                    "repo": "zero"})
    assert result.ok and result.text == "ran list_issues"
    assert client.calls[-1][1]["repo"] == "zero"

    write = router.match("issue banao login bug")
    denied = execute_skill(write, client)  # no confirm callback
    assert not denied.ok and "denied" in denied.error
    assert all(name != "create_issue" for name, _ in client.calls)

    confirmed = execute_skill(write, client,
                              arguments={"title": "login bug"},
                              confirm=lambda match, args: True)
    assert confirmed.ok and client.calls[-1][0] == "create_issue"
    assert client.calls[-1][1]["title"] == "login bug"


def test_skill_executor_routes_and_uses_factory():
    made = {}

    def factory(server_name, policy):
        client, _server = make_client(policy=policy)
        made[server_name] = client
        return client

    executor = SkillExecutor(client_factory=factory,
                             confirm=lambda match, args: True)
    result = executor.execute_text("github issues dikhao",
                                   arguments={"owner": "tasirm",
                                              "repo": "zero"})
    assert result is not None and result.ok
    assert result.text == "called list_issues"
    assert "github" in made

    write = executor.execute_text("issue banao crash on start",
                                  arguments={"title": "crash"})
    assert write is not None and write.ok  # confirmed, policy allowed through
    assert executor.execute_text("kuch random baat") is None


def test_skill_executor_missing_client_is_result_not_crash():
    executor = SkillExecutor(clients={})
    result = executor.execute_text("github issues dikhao")
    assert result is not None and not result.ok
    assert "github" in result.error
