"""MCP server: tools tested in-process with an MCP client, API faked with httpx."""

import json
import sys
import uuid

import httpx
import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from invoice_extractor import cli, mcp_server
from invoice_extractor.mcp_server import ApiClient, create_server, safe_path

DOC_ID = str(uuid.UUID(int=7))


class FakeApi:
    """httpx transport answering like our API; records the requests."""

    def __init__(self, statuses=("completed",)):
        self.requests: list[httpx.Request] = []
        self.statuses = list(statuses)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.headers.get("X-API-Key") != "secret":
            return httpx.Response(401, json={"detail": "Invalid API key"})
        if request.method == "POST" and path == "/documents":
            return httpx.Response(202, json={"id": DOC_ID, "status": "pending"})
        if path == f"/documents/{DOC_ID}":
            status = (
                self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            )
            return httpx.Response(200, json={"id": DOC_ID, "status": status})
        if path == "/documents":
            return httpx.Response(200, json={"items": [], "limit": 5, "offset": 0})
        if path == "/documents/boom":
            return httpx.Response(500, text="Internal Server Error")
        return httpx.Response(404, json={"detail": "Document not found"})


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "invoices"
    folder.mkdir()
    (folder / "invoice.png").write_bytes(b"png")
    (folder / "notes.txt").write_text("not a document")
    (tmp_path / "secret.png").write_bytes(b"outside")
    return folder


def make_server(root, fake, key="secret"):
    api = ApiClient("http://api", key, transport=httpx.MockTransport(fake))
    sleeps = []
    server = create_server(api, root, sleep=sleeps.append, poll_seconds=2)
    return server, sleeps


async def call(server, name, **arguments):
    async with Client(server) as client:
        return await client.call_tool(name, arguments)


def payload(result):
    """The JSON a tool returned (structured output, else its text)."""
    if result.structured_content is not None:
        return result.structured_content
    return json.loads(result.content[0].text)


# --- safe_path -------------------------------------------------------------------


def test_safe_path_accepts_a_document_in_the_root(root):
    assert safe_path(root, "invoice.png") == (root / "invoice.png").resolve()


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("../secret.png", "Only files inside"),  # path traversal
        ("/etc/passwd", "Only files inside"),  # absolute path
        ("notes.txt", "Unsupported file type"),
        ("missing.png", "File not found"),
    ],
)
def test_safe_path_refuses(root, path, message):
    with pytest.raises(ToolError, match=message):
        safe_path(root, path)


# --- Tools, through a real MCP client --------------------------------------------


@pytest.mark.anyio
async def test_tools_are_listed_with_annotations(root):
    server, _ = make_server(root, FakeApi())

    async with Client(server) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    assert set(tools) == {
        "upload_document",
        "get_document",
        "list_documents",
        "wait_for_document",
    }
    assert tools["get_document"].annotations.read_only_hint is True
    assert tools["upload_document"].annotations.idempotent_hint is True


@pytest.mark.anyio
async def test_upload_sends_the_file_with_the_api_key(root):
    fake = FakeApi()
    server, _ = make_server(root, fake)

    result = await call(server, "upload_document", path="invoice.png")

    assert not result.is_error
    assert payload(result) == {"id": DOC_ID, "status": "pending"}
    [request] = fake.requests
    assert request.headers["X-API-Key"] == "secret"
    assert b'filename="invoice.png"' in request.read()


@pytest.mark.anyio
async def test_upload_outside_the_root_is_an_error_for_the_model(root):
    fake = FakeApi()
    server, _ = make_server(root, fake)

    result = await call(server, "upload_document", path="../secret.png")

    assert result.is_error
    assert "Only files inside" in result.content[0].text
    assert fake.requests == []  # nothing was sent


@pytest.mark.anyio
async def test_get_and_list(root):
    server, _ = make_server(root, FakeApi())

    assert (
        payload(await call(server, "get_document", document_id=DOC_ID))["id"] == DOC_ID
    )
    listed = payload(await call(server, "list_documents", limit=5))
    assert listed["limit"] == 5


@pytest.mark.anyio
async def test_api_errors_reach_the_model(root):
    server, _ = make_server(root, FakeApi())

    not_found = await call(server, "get_document", document_id="nope")
    crash = await call(server, "get_document", document_id="boom")

    assert not_found.is_error
    assert "API error 404: Document not found" in not_found.content[0].text
    assert "API error 500: Internal Server Error" in crash.content[0].text


@pytest.mark.anyio
async def test_wrong_api_key(root):
    server, _ = make_server(root, FakeApi(), key="wrong")

    result = await call(server, "list_documents")

    assert "401: Invalid API key" in result.content[0].text


@pytest.mark.anyio
async def test_unreachable_api(root):
    def down(request):
        raise httpx.ConnectError("connection refused")

    server, _ = make_server(root, down)

    result = await call(server, "list_documents")

    assert "unreachable" in result.content[0].text


@pytest.mark.anyio
async def test_wait_polls_until_a_final_status(root):
    server, sleeps = make_server(
        root, FakeApi(["pending", "processing", "needs_review"])
    )

    result = await call(server, "wait_for_document", document_id=DOC_ID)

    assert payload(result)["status"] == "needs_review"
    assert sleeps == [2, 2]


@pytest.mark.anyio
async def test_wait_gives_up_at_the_timeout(root):
    server, sleeps = make_server(root, FakeApi(["processing"]))

    result = await call(
        server, "wait_for_document", document_id=DOC_ID, timeout_seconds=5
    )

    assert payload(result)["status"] == "processing"
    assert sleeps == [2, 2, 2]  # 6 s >= 5 s: returns the current state


# --- Command ---------------------------------------------------------------------


def test_mcp_command_runs_the_stdio_server(monkeypatch, tmp_path):
    ran = []
    monkeypatch.setenv("INVOICE_API_KEY", "secret")
    monkeypatch.setenv("INVOICE_MCP_ROOT", str(tmp_path))
    monkeypatch.setattr(
        mcp_server.MCPServer, "run", lambda self, transport: ran.append(transport)
    )
    monkeypatch.setattr(sys, "argv", ["invoice-extractor", "mcp"])

    with pytest.raises(SystemExit) as exc_info:
        cli.main()

    assert exc_info.value.code == 0
    assert ran == ["stdio"]
