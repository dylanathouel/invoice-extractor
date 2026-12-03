"""The FastAPI application.

Run it locally:  uv run fastapi dev src/invoice_extractor/api/app.py
Interactive docs: http://127.0.0.1:8000/docs
"""

from fastapi import FastAPI

from invoice_extractor.api.routes import router


def create_app() -> FastAPI:
    """Build a new app. A factory, so each test can get a fresh app."""
    app = FastAPI(
        title="invoice-extractor",
        summary="Structured data extraction for Israeli invoices and receipts",
        version="0.1.0",
    )
    app.include_router(router)
    return app


app = create_app()
