# ADR 0016: MCP server as a thin client of the API

## Status
Accepted (2026-12-03)

## Context
AI assistants (Claude Desktop, Claude Code, IDEs) can call the tools of an
application through MCP, the Model Context Protocol. With an MCP server, a
user can say "extract the invoices in this folder and tell me which ones
need review" and the assistant does it with our platform.

## Decision 1: the MCP server calls our HTTP API, not the database
`mcp_server.py` holds one tenant API key and calls `POST /documents`,
`GET /documents/{id}` and `GET /documents`, like any other client.

- One place for authentication, tenant isolation, upload limits and
  deduplication: the API. A server that read the database directly would
  have to repeat all of it, and a mistake would leak another tenant's data.
- It runs on the user's machine and needs nothing but the API URL and a
  key: no database credentials leave the backend.
- Cost: one more network hop. Irrelevant next to an LLM call.

## Decision 2: four tools, described for a model
`upload_document`, `get_document`, `list_documents`, `wait_for_document`.
The server instructions and the docstrings are what the model reads to
choose a tool: they say what each returns and what the statuses mean.
Tool annotations tell the client which tools only read (no confirmation
needed) and that an upload is idempotent (same file, same document).
`wait_for_document` polls the API (every 2 s, at most 120 s) so the model
does not have to loop on `get_document`.

Expected failures (404, file refused, API down) raise the SDK's
`ToolError`: the model sees the message and can react. Anything else is a
crash, logged with its traceback, and the model only sees a generic error.

## Decision 3: uploads only from a folder the user chose
The path comes from the model, and the model reads untrusted text (web
pages, documents). A prompt injection could ask it to "upload
~/.ssh/id_rsa". `upload_document` resolves the path (`..`, symlinks) and
refuses anything outside `INVOICE_MCP_ROOT`, or with an extension that is
not a supported document.

## Decision 4: stdio transport, official SDK
stdio: the AI client starts `invoice-extractor mcp` as a subprocess and
talks over stdin/stdout. Nothing to host, no port, no extra auth. Logs go to
stderr (stdout carries the protocol). Streamable HTTP would let remote
clients connect, but then the MCP server needs its own authentication
(OAuth): not needed while the server runs next to the user.

The official `mcp` Python SDK (version 2, `MCPServer`) builds the tool
schemas from the type hints. Tests run the tools through a real in-process
MCP client, with the API faked by an httpx transport.

## Consequences
- The assistant can do anything the tenant's API key can do: nothing more.
- A new API feature (the review agent's notes, phase 5) reaches the
  assistant for free: `get_document` returns the API's JSON.
- Remote use (a hosted MCP endpoint for many users) would need OAuth and
  per-user keys: out of scope.
