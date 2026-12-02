"""Offline-testable source ingestion; no import-time workers or network effects."""
from .provider import GarminSourceAdapter, MeteredSession
from .normalizer import NORMALIZER_VERSION, normalize_archive, normalize_messages
from .worker import IngestionWorker, SourcePolicy

__all__ = ["GarminSourceAdapter", "MeteredSession", "NORMALIZER_VERSION", "normalize_archive", "normalize_messages", "IngestionWorker", "SourcePolicy"]
