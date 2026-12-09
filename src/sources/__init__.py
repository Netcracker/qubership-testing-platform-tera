"""Адаптеры получения данных из внешних источников."""

from src.sources.adapters import (
    HttpSourceAdapter,
    LocalSourceAdapter,
    RetrievedSource,
    SourceAdapter,
    SourceAdapterError,
    SourceAdapterRegistry,
    UnsupportedSourceError,
)

__all__ = [
    "HttpSourceAdapter",
    "LocalSourceAdapter",
    "RetrievedSource",
    "SourceAdapter",
    "SourceAdapterError",
    "SourceAdapterRegistry",
    "UnsupportedSourceError",
]
