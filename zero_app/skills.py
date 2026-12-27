"""App skills layer: named capabilities backed by MCP tool servers.

A *skill* (GitHub, Gmail, Google Calendar, Notion) bundles intents the user
can ask for ("github issues dikhao", "gmail me invoice dhundho", "calendar
me event banao") and maps each intent to an MCP tool name plus an argument
template.  :class:`SkillRouter` matches free text (English + Hinglish) to a
skill + intent with a confidence score, and :class:`SkillExecutor` runs the
match through an MCP client after a policy check — read intents run freely,
write intents need confirmation (or an explicit allow) under the default
policy from :mod:`zero_app.mcp_client`.

The executor is deliberately duck-typed: anything with
``call_tool(name, arguments)`` works, which keeps it mockable in tests and
lets the app pass real :class:`~zero_app.mcp_client.McpClient` instances
built from the server registry.

Pure stdlib; no Windows imports.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Mapping, Optional, Sequence

from .mcp_client import (
    McpConfirmationRequired,
    McpPolicyDenied,
    PolicyDecision,
    PolicyLike,
    ToolCallPolicy,
    _decide,
)

__all__ = [
    "RiskTier",
    "SkillIntent",
    "SkillDefinition",
    "SkillMatch",
    "SkillResult",
    "SkillRouter",
    "SkillExecutor",
    "execute_skill",
    "builtin_skills",
    "get_skill",
    "extract_arguments",
]


class RiskTier(str, Enum):
    LOW = "low"        # read-only
    MEDIUM = "medium"  # creates/updates user-visible content
    HIGH = "high"      # destructive or hard to undo


@dataclass
class SkillIntent:
    """One thing a skill can do, mapped to an MCP tool."""

    id: str
    description: str
    tool: str
    keywords: list[str] = field(default_factory=list)
    arg_template: dict[str, Any] = field(default_factory=dict)
    risk_tier: RiskTier = RiskTier.LOW

    @property
    def triggers(self) -> list[str]:
        return list(self.keywords)


@dataclass
class SkillDefinition:
    """A named app skill: intents + the MCP server that backs them."""

    id: str
    name: str
    description: str
    server: str  # required MCP server name in the registry
    intents: list[SkillIntent] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    risk_tier: RiskTier = RiskTier.LOW

    @property
    def required_mcp_server(self) -> str:
        return self.server

    @property
    def triggers(self) -> list[str]:
        out: list[str] = []
        for intent in self.intents:
            out.extend(intent.keywords)
        return out

    @property
    def tool_mapping(self) -> dict[str, str]:
        return {intent.id: intent.tool for intent in self.intents}

    def intent(self, intent_id: str) -> Optional[SkillIntent]:
        return next((i for i in self.intents if i.id == intent_id), None)


def builtin_skills() -> list[SkillDefinition]:
    """Built-in app skill definitions (fresh copies on every call)."""
    return [
        SkillDefinition(
            id="github", name="GitHub",
            description="GitHub issues and pull requests",
            server="github", aliases=["github", "git hub"],
            risk_tier=RiskTier.MEDIUM,
            intents=[
                SkillIntent(
                    id="list_issues", description="List open GitHub issues",
                    tool="list_issues",
                    keywords=["issues", "issue list", "open issues",
                              "issues dikhao", "issues batao"],
                    arg_template={"owner": "{owner}", "repo": "{repo}",
                                  "state": "open"}),
                SkillIntent(
                    id="list_pull_requests",
                    description="List open GitHub pull requests",
                    tool="list_pull_requests",
                    keywords=["pull requests", "pull request", "prs",
                              "pr list", "pr dikhao", "prs dikhao"],
                    arg_template={"owner": "{owner}", "repo": "{repo}",
                                  "state": "open"}),
                SkillIntent(
                    id="create_issue", description="Create a GitHub issue",
                    tool="create_issue", risk_tier=RiskTier.MEDIUM,
                    keywords=["create issue", "new issue", "issue banao",
                              "issue bana", "issue create", "bug report karo"],
                    arg_template={"owner": "{owner}", "repo": "{repo}",
                                  "title": "{title}", "body": "{body}"}),
            ]),
        SkillDefinition(
            id="gmail", name="Gmail",
            description="Search Gmail and draft emails",
            server="gmail", aliases=["gmail", "mail", "email", "inbox"],
            risk_tier=RiskTier.MEDIUM,
            intents=[
                SkillIntent(
                    id="search", description="Search Gmail messages",
                    tool="search_emails",
                    keywords=["search mail", "search email", "mail search",
                              "email search", "mail dhundho", "email dhundho",
                              "inbox me dhundho", "mail me dhundho"],
                    arg_template={"query": "{query}"}),
                SkillIntent(
                    id="draft", description="Draft an email in Gmail",
                    tool="create_draft", risk_tier=RiskTier.MEDIUM,
                    keywords=["draft email", "draft mail", "email draft",
                              "mail draft", "draft banao", "email likho",
                              "mail likho"],
                    arg_template={"to": "{to}", "subject": "{title}",
                                  "body": "{body}"}),
            ]),
        SkillDefinition(
            id="calendar", name="Google Calendar",
            description="List and create Google Calendar events",
            server="google-calendar",
            aliases=["calendar", "google calendar", "schedule"],
            risk_tier=RiskTier.MEDIUM,
            intents=[
                SkillIntent(
                    id="list_events", description="List upcoming events",
                    tool="list_events",
                    keywords=["events", "event list", "calendar events",
                              "events dikhao", "aaj ke events",
                              "kal ke events", "schedule dikhao",
                              "meetings dikhao"],
                    arg_template={"timeMin": "{date}"}),
                SkillIntent(
                    id="create_event", description="Create a calendar event",
                    tool="create_event", risk_tier=RiskTier.MEDIUM,
                    keywords=["create event", "new event", "event banao",
                              "event bana", "meeting schedule karo",
                              "meeting banao", "reminder lagao"],
                    arg_template={"summary": "{title}", "start": "{date}",
                                  "description": "{body}"}),
            ]),
        SkillDefinition(
            id="notion", name="Notion",
            description="Search Notion and create pages",
            server="notion", aliases=["notion"],
            risk_tier=RiskTier.MEDIUM,
            intents=[
                SkillIntent(
                    id="search", description="Search Notion pages",
                    tool="search",
                    keywords=["notion search", "notion me dhundho",
                              "notion me search", "pages dhundho"],
                    arg_template={"query": "{query}"}),
                SkillIntent(
                    id="create_page", description="Create a Notion page",
                    tool="create_page", risk_tier=RiskTier.MEDIUM,
                    keywords=["create page", "new page", "page banao",
                              "page bana", "notion page banao",
                              "note banao notion"],
                    arg_template={"title": "{title}", "content": "{body}"}),
            ]),
    ]


def get_skill(skill_id: str,
              skills: Optional[Sequence[SkillDefinition]] = None
              ) -> Optional[SkillDefinition]:
    pool = skills if skills is not None else builtin_skills()
    return next((s for s in pool if s.id == skill_id), None)


# ---------------------------------------------------------------------------
# Argument extraction
# ---------------------------------------------------------------------------

_QUOTED_RE = re.compile(r"[\"'“”‘’]([^\"'“”‘’]+)[\"'“”‘’]")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
_REPO_RE = re.compile(r"\b([\w.-]+)/([\w.-]+)\b")
_DATE_WORDS = ("today", "tomorrow", "aaj", "kal", "parso", "monday",
               "tuesday", "wednesday", "thursday", "friday", "saturday",
               "sunday")


def _clean_query(text: str, intent: SkillIntent, skill: SkillDefinition) -> str:
    cleaned = f" {text.lower()} "
    for phrase in sorted([*intent.keywords, *skill.aliases],
                         key=len, reverse=True):
        cleaned = cleaned.replace(f" {phrase} ", " ")
    cleaned = re.sub(r"\b(please|zara|bhai|karo|kar|do|me|mein|par|pe|"
                     r"search|dhundho|dikhao|batao|for|ke liye)\b", " ", cleaned)
    return " ".join(cleaned.split()).strip(" .?!")


def extract_arguments(skill: SkillDefinition, intent: SkillIntent, text: str,
                      provided: Optional[Mapping[str, Any]] = None
                      ) -> dict[str, Any]:
    """Fill an intent's argument template from the user's text.

    Placeholders (``{query}``, ``{title}``, ``{owner}``/``{repo}``,
    ``{to}``, ``{date}``, ``{body}``) are filled from quoted text, email
    addresses, ``owner/repo`` mentions and date words; anything the caller
    passes in *provided* wins.  Unfilled placeholders are dropped rather
    than sent to the server literally.
    """
    provided = dict(provided or {})
    quoted = _QUOTED_RE.search(text or "")
    email = _EMAIL_RE.search(text or "")
    repo = _REPO_RE.search(text or "")
    lowered = (text or "").lower()
    date = next((w for w in _DATE_WORDS
                 if re.search(rf"\b{w}\b", lowered)), "")
    query = _clean_query(text or "", intent, skill)
    values: dict[str, Any] = {
        "query": query,
        "title": quoted.group(1).strip() if quoted else query,
        "body": "",
        "to": email.group(0) if email else "",
        "owner": repo.group(1) if repo else "",
        "repo": repo.group(2) if repo else "",
        "date": date,
        "name": query,
    }
    values.update({k: v for k, v in provided.items() if v not in (None, "")})

    args: dict[str, Any] = {}
    for key, template in intent.arg_template.items():
        if isinstance(template, str):
            filled = template
            for placeholder in re.findall(r"\{(\w+)\}", template):
                filled = filled.replace("{" + placeholder + "}",
                                        str(values.get(placeholder, "")))
            if filled.strip():
                args[key] = filled
        else:
            args[key] = template
    for key, value in provided.items():
        if value not in (None, ""):
            args[key] = value
    return args


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

@dataclass
class SkillMatch:
    skill: SkillDefinition
    intent: SkillIntent
    confidence: float
    text: str
    arguments: dict[str, Any] = field(default_factory=dict)

    @property
    def skill_id(self) -> str:
        return self.skill.id

    @property
    def intent_id(self) -> str:
        return self.intent.id

    @property
    def tool_name(self) -> str:
        return self.intent.tool

    @property
    def risk_tier(self) -> RiskTier:
        return self.intent.risk_tier


class SkillRouter:
    """Matches user text to a skill + intent (English + Hinglish keywords)."""

    def __init__(self, skills: Optional[Sequence[SkillDefinition]] = None,
                 min_confidence: float = 0.3) -> None:
        self.skills = list(skills) if skills is not None else builtin_skills()
        self.min_confidence = float(min_confidence)

    def _score(self, skill: SkillDefinition, intent: SkillIntent,
               norm: str, tokens: set[str]) -> float:
        score = 0.0
        padded = f" {norm} "
        for keyword in intent.keywords:
            kw = keyword.lower()
            if f" {kw} " in padded or norm.startswith(kw + " ") or norm == kw:
                # Longer, more specific phrases count for more.
                score = max(score, 0.55 + 0.1 * min(len(kw.split()), 3))
            else:
                kw_tokens = set(kw.split())
                if kw_tokens and kw_tokens <= tokens:
                    score = max(score, 0.45)
        alias_hit = any(f" {alias} " in padded for alias in skill.aliases)
        # "gmail me invoice search karo" / "notion me notes dhundho": the app
        # alias plus a search verb identifies the search intent even when no
        # exact keyword phrase is contiguous.
        if alias_hit and intent.id == "search" and tokens & {
                "search", "dhundho", "find", "khojo"}:
            score = max(score, 0.7)
        if alias_hit and score > 0:
            score += 0.2
        elif alias_hit:
            score = 0.25  # app mentioned but intent unclear
        return min(score, 1.0)

    def match_all(self, text: str) -> list[SkillMatch]:
        norm = " ".join(re.sub(r"[^a-z0-9@./ ]+", " ",
                               (text or "").lower()).split())
        tokens = set(norm.split())
        matches: list[SkillMatch] = []
        for skill in self.skills:
            for intent in skill.intents:
                confidence = self._score(skill, intent, norm, tokens)
                if confidence >= self.min_confidence:
                    matches.append(SkillMatch(
                        skill=skill, intent=intent, confidence=confidence,
                        text=text,
                        arguments=extract_arguments(skill, intent, text)))
        return sorted(matches, key=lambda m: m.confidence, reverse=True)

    def match(self, text: str) -> Optional[SkillMatch]:
        matches = self.match_all(text)
        return matches[0] if matches else None


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

@dataclass
class SkillResult:
    ok: bool
    skill_id: str
    intent_id: str
    tool_name: str
    result: Any = None
    error: str = ""
    decision: str = ""

    @property
    def text(self) -> str:
        text_fn = getattr(self.result, "text", None)
        return text_fn() if callable(text_fn) else ""


ConfirmMatch = Callable[[SkillMatch, Mapping[str, Any]], bool]


def execute_skill(
    match: SkillMatch,
    client: Any,
    arguments: Optional[Mapping[str, Any]] = None,
    policy: PolicyLike = None,
    confirm: Optional[ConfirmMatch] = None,
) -> SkillResult:
    """Run *match* through *client* (anything with ``call_tool``).

    The policy check happens here first: denied calls never reach the
    client, confirm-tier calls ask *confirm*.  The default policy allows
    read intents and confirms write intents when a confirm callback is
    present, otherwise denies them.  Pass an explicit *policy* to override.
    Note the client may enforce its own policy too — configure it to allow
    the tool once this layer has approved (see :class:`SkillExecutor`).
    """
    args = dict(match.arguments)
    args.update({k: v for k, v in (arguments or {}).items()
                 if v not in (None, "")})
    if policy is None:
        if match.risk_tier is RiskTier.LOW:
            policy = ToolCallPolicy(allow=[match.tool_name])
        elif confirm is not None:
            policy = ToolCallPolicy(confirm=[match.tool_name])
        else:
            policy = ToolCallPolicy()  # write-like tools denied by default
    decision = _decide(policy, match.tool_name, args)
    base = dict(skill_id=match.skill_id, intent_id=match.intent_id,
                tool_name=match.tool_name, decision=decision.value)
    if decision is PolicyDecision.DENY:
        return SkillResult(ok=False, error=f"policy denied {match.tool_name}",
                           **base)
    if decision is PolicyDecision.CONFIRM:
        if confirm is None or not confirm(match, args):
            return SkillResult(
                ok=False, error=f"confirmation declined for {match.tool_name}",
                **base)
    try:
        result = client.call_tool(match.tool_name, args)
    except (McpPolicyDenied, McpConfirmationRequired) as exc:
        return SkillResult(ok=False, error=str(exc),
                           **{**base, "decision": PolicyDecision.DENY.value})
    except Exception as exc:  # transport/RPC errors surface as a result
        return SkillResult(ok=False, error=f"{type(exc).__name__}: {exc}",
                           **base)
    is_error = bool(getattr(result, "is_error", False))
    return SkillResult(ok=not is_error, result=result,
                       error=result.text() if is_error else "", **base)


class SkillExecutor:
    """Routes text to skills and executes them via per-server MCP clients.

    Provide either *clients* (server name -> client) or *client_factory*,
    called as ``factory(server_name, policy)`` (falling back to
    ``factory(server_name)``) so real clients can be built with a policy
    that matches the decision this layer already made.
    """

    def __init__(
        self,
        router: Optional[SkillRouter] = None,
        clients: Optional[Mapping[str, Any]] = None,
        client_factory: Optional[Callable[..., Any]] = None,
        policy: PolicyLike = None,
        confirm: Optional[ConfirmMatch] = None,
    ) -> None:
        self.router = router or SkillRouter()
        self.clients = dict(clients or {})
        self.client_factory = client_factory
        self.policy = policy
        self.confirm = confirm

    def _client_for(self, match: SkillMatch) -> Any:
        server = match.skill.server
        if server in self.clients:
            return self.clients[server]
        if self.client_factory is None:
            raise KeyError(f"no MCP client configured for server {server!r}")
        # This layer already gated the call (policy + confirmation), so the
        # client it builds may run any of the skill's tools; caching the
        # client per server then stays correct across intents.
        allow_policy = ToolCallPolicy(
            allow=list(match.skill.tool_mapping.values()))
        try:
            client = self.client_factory(server, allow_policy)
        except TypeError:
            client = self.client_factory(server)
        self.clients[server] = client
        return client

    def execute_match(self, match: SkillMatch,
                      arguments: Optional[Mapping[str, Any]] = None
                      ) -> SkillResult:
        try:
            client = self._client_for(match)
        except Exception as exc:
            return SkillResult(ok=False, skill_id=match.skill_id,
                               intent_id=match.intent_id,
                               tool_name=match.tool_name,
                               error=f"{type(exc).__name__}: {exc}")
        return execute_skill(match, client, arguments=arguments,
                             policy=self.policy, confirm=self.confirm)

    def execute_text(self, text: str,
                     arguments: Optional[Mapping[str, Any]] = None
                     ) -> Optional[SkillResult]:
        """Route *text* and execute it; ``None`` when nothing matches."""
        match = self.router.match(text)
        if match is None:
            return None
        return self.execute_match(match, arguments=arguments)
