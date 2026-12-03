"""MCP server: an AI assistant uses the platform as one tenant (ADR 0016).

MCP (Model Context Protocol) is the standard way for an AI client (Claude
Desktop, Claude Code, an IDE) to call the tools of an application. This
server is a thin client of our own HTTP API: it holds a tenant API key and
calls the same endpoints as any client. Authentication, tenant isolation,
validation and deduplication stay in one place, the API.

Run (stdio: the AI client starts this process and talks over stdin/stdout):
    INVOICE_API_KEY=... uv run invoice-extractor mcp
"""

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from invoice_extractor.domain.models import DocumentStatus
from invoice_extractor.extraction.base import MEDIA_TYPES

FINAL_STATUSES = {
    DocumentStatus.COMPLETED,
    DocumentStatus.NEEDS_REVIEW,
    DocumentStatus.FAILED,
}
MAX_WAIT_SECONDS = 120

INSTRUCTIONS = """\
Extracts structured data from Israeli invoices and receipts (Hebrew or \
English). Upload a file with upload_document, then wait_for_document until \
its status is final: completed (clean), needs_review (business issues: read \
`issues` and `review`), or failed (`error_message`). Amounts are strings \
(exact decimals); vat_rate is a fraction (0.18 = 18%).
"""


class McpSettings(BaseSettings):
    """Settings of the MCP server, on the user's machine (not the backend)."""

    model_config = SettingsConfigDict(
        env_prefix="INVOICE_", env_file=".env", extra="ignore"
    )

    api_url: str = "http://127.0.0.1:8000"
    api_key: SecretStr
    # upload_document may only read files inside this folder.
    mcp_root: Path = Path()


class ApiClient:
    """The few calls the tools need, on our HTTP API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._http = httpx.Client(
            base_url=base_url,
            headers={"X-API-Key": api_key},
            timeout=30,
            transport=transport,
        )

    def upload(self, path: Path) -> dict[str, Any]:
        with path.open("rb") as file:
            return self._send("POST", "/documents", files={"file": (path.name, file)})

    def get(self, document_id: str) -> dict[str, Any]:
        return self._send("GET", f"/documents/{document_id}")

    def list(self, limit: int, offset: int) -> dict[str, Any]:
        return self._send(
            "GET", "/documents", params={"limit": limit, "offset": offset}
        )

    def _send(self, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = self._http.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            raise ToolError(f"The invoice API is unreachable: {exc}") from exc
        if response.is_error:
            # An anticipated failure: the model reads the message and can react
            # (wrong id, unsupported file...). FastAPI puts it in "detail".
            try:
                detail = response.json().get("detail", response.text)
            except ValueError:
                detail = response.text
            raise ToolError(f"API error {response.status_code}: {detail}")
        return response.json()


def safe_path(root: Path, path: str) -> Path:
    """The file to upload, only if it is a supported document inside `root`.

    The path comes from the model. A prompt injection (text in a web page or
    a document the assistant read) could ask it to "upload ~/.ssh/id_rsa":
    the server only reads files under the folder the user chose.
    """
    root = root.resolve()
    candidate = (root / path).resolve()  # also resolves "..", symlinks
    if not candidate.is_relative_to(root):
        raise ToolError(f"Only files inside {root} can be uploaded")
    if candidate.suffix.lower() not in MEDIA_TYPES:
        allowed = ", ".join(sorted(MEDIA_TYPES))
        raise ToolError(f"Unsupported file type (allowed: {allowed})")
    if not candidate.is_file():
        raise ToolError(f"File not found: {path}")
    return candidate


def create_server(
    api: ApiClient,
    root: Path,
    *,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = 2.0,
) -> MCPServer:
    server = MCPServer("invoice-extractor", instructions=INSTRUCTIONS)

    @server.tool(
        annotations=ToolAnnotations(
            title="Upload a document",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,  # the same file again returns the same document
            open_world_hint=False,
        )
    )
    def upload_document(path: str) -> dict[str, Any]:
        """Upload an invoice or receipt (PDF, PNG, JPEG, WEBP) for extraction.

        `path` is relative to the allowed folder. Returns the document with
        status "pending": call wait_for_document with its id.
        """
        return api.upload(safe_path(root, path))

    @server.tool(
        annotations=ToolAnnotations(title="Get a document", read_only_hint=True)
    )
    def get_document(document_id: str) -> dict[str, Any]:
        """A document with its status, extracted data, issues and review."""
        return api.get(document_id)

    @server.tool(
        annotations=ToolAnnotations(title="List documents", read_only_hint=True)
    )
    def list_documents(limit: int = 20, offset: int = 0) -> dict[str, Any]:
        """The tenant's documents, newest first (limit 1 to 100)."""
        return api.list(limit, offset)

    @server.tool(
        annotations=ToolAnnotations(title="Wait for a document", read_only_hint=True)
    )
    def wait_for_document(
        document_id: str, timeout_seconds: int = 60
    ) -> dict[str, Any]:
        """Poll a document until its status is final, or until the timeout.

        Extraction usually takes a few seconds; a review adds a few more.
        """
        deadline = min(max(timeout_seconds, 0), MAX_WAIT_SECONDS)
        waited = 0.0
        while True:
            document = api.get(document_id)
            if document["status"] in FINAL_STATUSES or waited >= deadline:
                return document
            sleep(poll_seconds)
            waited += poll_seconds

    return server


def run_stdio() -> None:
    """Entry point of `invoice-extractor mcp`. Nothing else may write to stdout."""
    settings = McpSettings()
    api = ApiClient(settings.api_url, settings.api_key.get_secret_value())
    create_server(api, settings.mcp_root).run("stdio")
