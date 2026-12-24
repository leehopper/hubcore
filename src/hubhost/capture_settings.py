"""Settings shared by host capture adapters."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from hubcore.settings import Settings, SettingsError
from hubhost.extractor import ExtractionTools


def adapter_table(extra: dict[str, object], name: str) -> Mapping[str, object]:
    table = extra.get(name, {})
    if not isinstance(table, dict):
        raise SettingsError(f"[{name}]: expected a table")
    return table


def adapter_path(table: Mapping[str, object], field: str, section: str, *, required: bool = False) -> Path | None:
    value = table.get(field)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip() or not (path := Path(value).expanduser()).is_absolute():
        raise SettingsError(f"[{section}] {field}: expected an absolute path")
    return path


def read_capture_bin_dir(settings: Settings) -> str | None:
    """Return the configured capture tool directory, or None to use PATH."""
    bin_dir = adapter_path(adapter_table(settings.extra, "capture"), "bin_dir", "capture")
    return str(bin_dir) if bin_dir is not None else None


def read_extraction_tools(settings: Settings) -> ExtractionTools:
    extract = adapter_table(settings.extra, "extract")
    python = adapter_path(extract, "renderer_python", "extract")
    browsers = adapter_path(extract, "browsers", "extract")
    return ExtractionTools(
        pdftotext=adapter_path(extract, "pdftotext", "extract"),
        textutil=adapter_path(extract, "textutil", "extract"),
        renderer_python=python if browsers is not None else None,
        browsers_dir=browsers,
        mermaid_dir=adapter_path(extract, "mermaid", "extract"),
    )
