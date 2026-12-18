# Spanreed for AI agents (MCP)

Spanreed is an MCP server: an AI agent such as Claude Code, Claude Desktop
or one of your own can connect to it and work with your workflows. It can
read them and their runs, start them, make new ones, change them, turn them
on and off, and delete them.

| | |
| --- | --- |
| Address | `https://<your Spanreed>/app/mcp` (the page shows yours) |
| Transport | Streamable HTTP |
| Sign-in | OAuth (the app sends you to Spanreed to allow it), or an access token sent as `Authorization: Bearer <token>` |

## Connecting Claude, or another app that takes a connector

An app that has "connectors" signs in by itself (OAuth). It needs only the
address.

1. In Claude, open **Settings → Connectors**, add a custom connector, and
   give it the address `https://<your Spanreed>/app/mcp`. Leave the OAuth
   client id and secret empty: the app registers itself.
2. Press **Connect**. The app sends you to Spanreed. If you are not logged
   in there, log in (with Google, or a login link); you are brought back.
3. Spanreed asks whether the app may connect as you. Press **Allow**.

<img src="images/web-ui-oauth-consent-phone.png" alt="Spanreed asks whether Claude may connect" width="390">

The page shows what the app calls itself, which any app can choose, and the
site you are sent to if you allow it, which it cannot. Allow an app only if
you started this from it.

What you allowed is listed under **Settings → Account**, with
**Disconnect**, which makes the app's access stop at once. An app that
connects again replaces its earlier connection. One that stays away for 90
days has to be allowed again.

![Connected apps and tokens in Settings → Account](images/web-ui-account-agents-desktop.png)

## Connecting an agent with a token

For an agent that takes a header and not a sign-in: Claude Code, a script,
an agent of your own.

1. In the web UI, open **Settings → Account**. Under **AI agents (MCP)**,
   give the token a name (the agent it is for) and press **Create token**.
2. Copy the token. It is shown this once: Spanreed keeps a digest of it, not
   the token.
3. Give the agent the address and the token. In Claude Code:

   ```bash
   claude mcp add --transport http spanreed https://<your Spanreed>/app/mcp --header "Authorization: Bearer <token>"
   ```

   Any other agent: an MCP server of the kind "HTTP" (or "Streamable HTTP")
   at the address, with the header `Authorization: Bearer <token>`.

A token that was just made, on a phone:

<img src="images/web-ui-account-agents-made-phone.png" alt="A new token, shown once, with the command for Claude Code" width="390">

**Revoke** makes a token stop working at once. Make one token per agent, so
that one can be revoked without the others. A user has at most 20.

## What an agent is allowed

A token or a connection stands for you. Whoever holds it can do everything below with your
workflows, and nothing with anyone else's. A workflow can do whatever its
blocks can (send you messages, write to your vault, close tasks), and an
agent can write a workflow and run it. So connect only an agent you would
let do those things, and revoke or disconnect it when it no longer needs to.

Neither signs in to the web UI, and being signed in to the web UI does not
let a page call the MCP server: the server takes the header only.

## The tools

| Tool | What it does |
| --- | --- |
| `list_workflows` | Your workflows: id, name, whether each is on, its trigger, how the last run went |
| `get_workflow` | One workflow as JSON, with what keeps it from running |
| `list_blocks` | The blocks a workflow can be made of. `query` narrows them |
| `describe_blocks` | Blocks in full: inputs, defaults, outputs |
| `list_recipes`, `get_recipe` | The workflows that ship with Spanreed, as examples or to add |
| `list_runs`, `get_run` | The last runs of a workflow, and one with what each step received and gave |
| `create_workflow` | Add a workflow from its JSON, or from a recipe. It starts **off** |
| `update_workflow` | Replace the name, trigger and steps of a workflow. It stays as on as it was and keeps its history |
| `set_workflow_enabled` | Turn a workflow on or off |
| `delete_workflow` | Delete a workflow and its history |
| `run_workflow` | Start a workflow, as **Run now** does, with values for the inputs it declares and answers to what its trigger asks, and wait up to a minute for how it ended |

A workflow goes to and from an agent in the form of
[a workflow as JSON](workflows.md#a-workflow-as-json), the same as **Export**
gives. One that could not run (a block that does not exist, an input that
refers to a step that comes later) is refused with what is wrong, so the
agent can fix it and try again.

`run_workflow` starts what **Run now** can start: a workflow with a command,
one that other workflows call, or one on a schedule. What the workflow asks
goes to you, on Telegram or the web UI, and not to the agent. If the run is
not over when the wait ends, the agent is told so and can look at
`list_runs` later.

An agent can hand a run values, but only the ones that the workflow
[declares as its inputs](workflows.md#inputs-of-a-run): `run_workflow` takes
`inputs`, a value for each declared name, and `list_workflows` and
`get_workflow` show what a workflow declares. Anything else is refused
before the run starts: a name that is not declared, a required input that
is missing, a value of the wrong type, or one outside the allowed values.
You are not asked for what an agent left out. A workflow that declares no
inputs takes none, so it runs exactly as it is written. This is what lets a
change to your notes go through a workflow made for that one change: the
agent picks among what the workflow offers, and cannot write anything else.

Some triggers ask a question before a run by hand, such as which days a
Withings sync covers. `list_workflows` and `get_workflow` show these as
`asks`: each question's name, its choices or that it takes a text, and the
answers it is asked after. `run_workflow` takes `answers`, an answer for each
question that is asked, and then asks you nothing:
`{"days": "One date", "date": "2026-05-09"}` replays one past day. Answers
that do not fit are refused before the run starts. Without `answers`, the
questions go to you as before.

A workflow can [give back a value](workflows.md#give-back-a-value) with the
block `core.return`. `run_workflow` then answers with it as `result`, and
`list_runs` shows each run's `result`. A run that gave back nothing has
`result: null`.

For a workflow that starts [from its web address](workflows.md#a-device-runs-a-workflow)
(`core.webhook`), `get_workflow` shows `webhook`: the address, and
`has_token`, whether a token is set. It never shows the token, and an agent
cannot make or revoke one: that is done on the workflow's page. An agent can
still start such a workflow with `run_workflow`, as **Run now** does.

A step can have `"if_fails": "go on"`, so the run
[goes on when that step fails](workflows.md#go-on-if-a-step-fails), with its
outputs `failed` and `error`.

## The protocol

The server keeps nothing between two requests. An agent sends a JSON-RPC
message in a `POST` and gets the answer as JSON; there is no session and no
stream, so `GET` and `DELETE` are answered with 405. It speaks the protocol
versions 2025-06-18, 2025-03-26 and 2024-11-05, and has tools only (no
resources or prompts). A tool that could not do what it was asked answers
with `isError` and a text for the agent.

### Sign-in by the app (OAuth)

This is OAuth 2.1 as the MCP specification asks for it. An app finds all of
it from the address of the server:

| Step | Where |
| --- | --- |
| A request without a token is answered 401, with `WWW-Authenticate: Bearer resource_metadata="…"` | `/app/mcp` |
| Which authorization server gives tokens for the server (RFC 9728) | `/.well-known/oauth-protected-resource/app/mcp` |
| The addresses below (RFC 8414) | `/.well-known/oauth-authorization-server` |
| The app registers itself (RFC 7591) and gets a client id | `POST /app/oauth/register` |
| The user allows it; the app gets a code | `/app/oauth/authorize` |
| The app trades the code, or a refresh token, for tokens | `POST /app/oauth/token` |

- PKCE with `S256` is required. A code lasts five minutes and works once.
- An access token lasts an hour. A refresh token lasts 90 days and is used
  once: each use gives a new one, and makes the old tokens stop working.
- A redirect address is `https`, or `http` on `localhost`, and has to be
  one the app registered, exactly.
- A client has no secret (`none`) unless it asks for one
  (`client_secret_post`, `client_secret_basic`).
- Anyone can register a client. A client can do nothing until a user allows
  it, and one that no user allows is forgotten after 90 days.
- Codes, tokens and client secrets are stored as SHA-256 digests.

Spanreed has to be reachable at the root of its host for this: the two
`/.well-known` addresses are not below `/app`.

The code is in `src/spanreed/web/mcp.py` (the protocol),
`src/spanreed/workflows/agent_tools.py` (the tools),
`src/spanreed/web/agent_tokens.py` (the tokens), and
`src/spanreed/web/oauth.py` with `src/spanreed/web/oauth_routes.py` (OAuth).
