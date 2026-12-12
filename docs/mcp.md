# Spanreed for AI agents (MCP)

Spanreed is an MCP server: an AI agent such as Claude Code, Claude Desktop
or one of your own can connect to it and work with your workflows. It can
read them and their runs, start them, make new ones, change them, turn them
on and off, and delete them.

| | |
| --- | --- |
| Address | `https://<your Spanreed>/app/mcp` (the page shows yours) |
| Transport | Streamable HTTP |
| Sign-in | an access token, sent as `Authorization: Bearer <token>` |

## Connecting an agent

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

![The tokens in Settings → Account](images/web-ui-account-agents-desktop.png)

A token that was just made, on a phone:

<img src="images/web-ui-account-agents-made-phone.png" alt="A new token, shown once, with the command for Claude Code" width="390">

**Revoke** makes a token stop working at once. Make one token per agent, so
that one can be revoked without the others. A user has at most 20.

## What a token allows

A token stands for you. Whoever holds it can do everything below with your
workflows, and nothing with anyone else's. A workflow can do whatever its
blocks can (send you messages, write to your vault, close tasks), and an
agent can write a workflow and run it. So give a token only to an agent you
would let do those things, and revoke it when the agent no longer needs it.

A token does not sign in to the web UI, and being signed in to the web UI
does not let a page call the MCP server: the server takes the header only.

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
| `run_workflow` | Start a workflow, as **Run now** does, and wait up to a minute for how it ended |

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

## The protocol

The server keeps nothing between two requests. An agent sends a JSON-RPC
message in a `POST` and gets the answer as JSON; there is no session and no
stream, so `GET` and `DELETE` are answered with 405. It speaks the protocol
versions 2025-06-18, 2025-03-26 and 2024-11-05, and has tools only (no
resources or prompts). A tool that could not do what it was asked answers
with `isError` and a text for the agent.

The code is in `src/spanreed/web/mcp.py` (the protocol),
`src/spanreed/workflows/agent_tools.py` (the tools) and
`src/spanreed/web/agent_tokens.py` (the tokens).
