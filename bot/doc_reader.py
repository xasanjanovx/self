"""Чтение документов (PDF, Excel, Word, CSV, текст) и веб-страниц для агента JES."""
from __future__ import annotations

import csv
import html
import io
import ipaddress
import logging
import re
import socket
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

MAX_PDF_BYTES = 15 * 1024 * 1024
MAX_DOC_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 18_000
MAX_URL_BYTES = 2 * 1024 * 1024

_TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".json", ".yaml", ".yml", ".xml",
    ".log", ".ini", ".cfg", ".py", ".js", ".ts", ".sql", ".env",
}
_HTML_EXTS = {".html", ".htm"}
_MARKITDOWN_EXTS = {".pptx", ".pptm", ".epub", ".rtf"}
_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
_MD_CONVERTER: Any = None


def _markitdown_convert(raw: bytes, ext: str) -> str:
    """Конвертировать документ в чистый Markdown через Microsoft MarkItDown (таблицы, заголовки, списки)."""
    global _MD_CONVERTER
    try:
        from markitdown import MarkItDown  # type: ignore

        if _MD_CONVERTER is None:
            _MD_CONVERTER = MarkItDown()
        res = _MD_CONVERTER.convert_stream(io.BytesIO(raw), file_extension=ext)
        text = str(getattr(res, "text_content", "") or "").strip()
        return text[:MAX_TEXT_CHARS]
    except Exception:
        logger.debug("markitdown convert failed for %s", ext, exc_info=True)
        return ""


@dataclass
class ParsedDocument:
    kind: str  # "pdf" | "spreadsheet" | "docx" | "text" | "image" | "unsupported"
    filename: str
    text: str = ""
    inline_blob: tuple[bytes, str] | None = None  # (bytes, mime_type) для прямой передачи в Gemini
    summary_hint: str = ""


def _decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1251", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_docx(raw: bytes) -> str:
    """Извлечь текст и таблицы из .docx без сторонних зависимостей (стандартный zipfile + XML)."""
    lines: list[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if "word/document.xml" not in zf.namelist():
            return ""
        root = ET.fromstring(zf.read("word/document.xml"))
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    for elem in root.iter():
        if elem.tag == f"{ns}p":
            chunks = [t.text for t in elem.iter(f"{ns}t") if t.text]
            text = "".join(chunks).strip()
            if text:
                lines.append(text)
    return "\n".join(lines)[:MAX_TEXT_CHARS]


def _parse_xlsx(raw: bytes) -> str:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    parts: list[str] = []
    total = 0
    try:
        for name in wb.sheetnames[:8]:
            ws = wb[name]
            rows_txt: list[str] = []
            for idx, row in enumerate(ws.iter_rows(values_only=True)):
                if idx >= 250:
                    rows_txt.append("… (строки обрезаны)")
                    break
                cells = [str(c).strip() if c is not None else "" for c in row[:20]]
                if any(cells):
                    rows_txt.append(" | ".join(cells))
            if rows_txt:
                block = f"=== Лист: {name} ===\n" + "\n".join(rows_txt)
                parts.append(block)
                total += len(block)
                if total >= MAX_TEXT_CHARS:
                    break
    finally:
        wb.close()
    return "\n\n".join(parts)[:MAX_TEXT_CHARS]


def _parse_csv(raw: bytes) -> str:
    text = _decode_text(raw)
    reader = csv.reader(io.StringIO(text))
    lines: list[str] = []
    for idx, row in enumerate(reader):
        if idx >= 300:
            lines.append("… (строки обрезаны)")
            break
        clean = [c.strip() for c in row[:20]]
        if any(clean):
            lines.append(" | ".join(clean))
    return "\n".join(lines)[:MAX_TEXT_CHARS]


def parse_document(raw: bytes, filename: str, mime_type: str = "") -> ParsedDocument:
    """Разобрать документ, присланный в Telegram, в формат, понятный Gemini."""
    name = (filename or "file").strip()
    ext = Path(name).suffix.lower()
    mime = (mime_type or "").lower()

    if ext == ".pdf" or mime == "application/pdf":
        if len(raw) > MAX_PDF_BYTES:
            return ParsedDocument("unsupported", name, summary_hint="PDF больше 15 МБ — пришли файл поменьше.")
        return ParsedDocument(
            kind="pdf",
            filename=name,
            inline_blob=(raw, "application/pdf"),
            summary_hint=f"PDF-файл «{name}» ({len(raw) // 1024} КБ)",
        )

    if ext in _IMAGE_EXTS or mime.startswith("image/"):
        img_mime = mime if mime.startswith("image/") else ("image/png" if ext == ".png" else "image/jpeg")
        return ParsedDocument(
            kind="image",
            filename=name,
            inline_blob=(raw, img_mime),
            summary_hint=f"Изображение «{name}»",
        )

    if len(raw) > MAX_DOC_BYTES:
        return ParsedDocument("unsupported", name, summary_hint="Файл больше 10 МБ — слишком большой для разбора.")

    if ext in {".xlsx", ".xlsm"} or "spreadsheetml" in mime:
        try:
            text = _parse_xlsx(raw)
            return ParsedDocument("spreadsheet", name, text=text, summary_hint=f"Excel «{name}»")
        except Exception as exc:
            logger.warning("xlsx parse failed (%s): %s", name, exc)
            return ParsedDocument("unsupported", name, summary_hint=f"Не удалось прочитать Excel: {exc}")

    if ext in {".csv", ".tsv"} or mime in {"text/csv", "text/tab-separated-values"}:
        return ParsedDocument("spreadsheet", name, text=_parse_csv(raw), summary_hint=f"Таблица «{name}»")

    if ext == ".docx" or "wordprocessingml" in mime:
        try:
            text = _markitdown_convert(raw, ".docx") or _parse_docx(raw)
            return ParsedDocument("docx", name, text=text, summary_hint=f"Документ Word «{name}»")
        except Exception as exc:
            logger.warning("docx parse failed (%s): %s", name, exc)
            return ParsedDocument("unsupported", name, summary_hint=f"Не удалось прочитать Word: {exc}")

    if ext in _MARKITDOWN_EXTS or "presentationml" in mime or "epub" in mime:
        use_ext = ext or (".pptx" if "presentationml" in mime else ".epub")
        text = _markitdown_convert(raw, use_ext)
        if text:
            kind_name = "pptx" if use_ext.startswith(".ppt") else use_ext.lstrip(".")
            return ParsedDocument(kind_name, name, text=text, summary_hint=f"Документ «{name}»")
        return ParsedDocument("unsupported", name, summary_hint=f"Не удалось прочитать файл «{name}».")

    if ext in _HTML_EXTS or mime == "text/html":
        title, text = extract_html_text(_decode_text(raw), max_chars=MAX_TEXT_CHARS)
        full = f"# {title}\n\n{text}".strip() if title and not text.startswith("#") else text
        return ParsedDocument("html", name, text=full[:MAX_TEXT_CHARS], summary_hint=f"HTML-документ «{name}»")

    if ext in _TEXT_EXTS or mime.startswith("text/") or mime == "application/json":
        text = _decode_text(raw)[:MAX_TEXT_CHARS]
        return ParsedDocument("text", name, text=text, summary_hint=f"Текстовый файл «{name}»")

    return ParsedDocument("unsupported", name, summary_hint=f"Формат «{ext or mime or 'неизвестный'}» пока не поддерживается.")


# ------------------------------------------------------------------ SSRF-safe URL reader
def _is_safe_host(hostname: str) -> bool:
    host = (hostname or "").strip().lower().rstrip(".")
    if not host or host in {"localhost", "metadata.google.internal"} or host.endswith(".local"):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip_str = info[4][0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            return False
    return True


_STRIP_BLOCKS = re.compile(r"<(script|style|noscript|svg|nav|footer|header|iframe)\b[^>]*>.*?</\1>", re.I | re.S)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.I | re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def extract_html_text(raw_html: str, *, url: str = "", max_chars: int = 12_000) -> tuple[str, str]:
    """Извлечь основной контент HTML без баннеров, меню и футеров (trafilatura → Markdown, резерв — regex)."""
    m = _TITLE_RE.search(raw_html or "")
    title = re.sub(r"\s+", " ", html.unescape(m.group(1))).strip() if m else ""
    try:
        import trafilatura  # type: ignore

        extracted = trafilatura.extract(
            raw_html or "",
            url=url or None,
            include_tables=True,
            include_comments=False,
            output_format="markdown",
            favor_precision=False,
        )
        if not title:
            meta = trafilatura.extract_metadata(raw_html or "", default_url=url or None)
            if meta and getattr(meta, "title", None):
                title = str(meta.title).strip()
        if extracted and len(extracted.strip()) >= 40:
            return title[:200], extracted.strip()[:max_chars]
    except Exception:
        logger.debug("trafilatura extract failed — falling back to regex", exc_info=True)

    body = _STRIP_BLOCKS.sub(" ", raw_html or "")
    body = re.sub(r"</?(?:p|div|br|li|h[1-6]|tr|section|article)\b[^>]*>", "\n", body, flags=re.I)
    body = _TAG_RE.sub(" ", body)
    body = html.unescape(body)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in body.splitlines()]
    clean = "\n".join(ln for ln in lines if ln)
    return title[:200], clean[:max_chars]


async def fetch_url_text(url: str, *, max_chars: int = 12_000) -> dict[str, Any]:
    """Безопасно скачать и извлечь текст веб-страницы (с защитой от SSRF)."""
    raw_url = (url or "").strip()
    if not raw_url.startswith(("http://", "https://")):
        raw_url = "https://" + raw_url
    parsed = urlparse(raw_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return {"error": "некорректная ссылка"}
    if not _is_safe_host(parsed.hostname):
        return {"error": "ссылка ведёт на внутренний или небезопасный адрес"}

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; FLOWAssistant/1.0; +https://t.me/flowuzrobot)",
        "Accept": "text/html,application/xhtml+xml,text/plain,application/json;q=0.9,*/*;q=0.5",
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(18.0, connect=8.0), follow_redirects=True, max_redirects=5) as client:
            resp = await client.get(raw_url, headers=headers)
            final_host = urlparse(str(resp.url)).hostname or ""
            if not _is_safe_host(final_host):
                return {"error": "редирект на внутренний адрес запрещён"}
            if resp.status_code >= 400:
                return {"error": f"сайт вернул HTTP {resp.status_code}"}
            content = resp.content[:MAX_URL_BYTES]
            ctype = (resp.headers.get("content-type") or "").lower()
    except Exception as exc:
        return {"error": f"не удалось открыть страницу: {type(exc).__name__}"}

    text_raw = _decode_text(content)
    if "html" in ctype or "<html" in text_raw[:500].lower():
        title, text = extract_html_text(text_raw, url=str(resp.url), max_chars=max_chars)
    else:
        title, text = "", text_raw[:max_chars]
    if not text.strip():
        return {"error": "на странице нет читаемого текста (возможно, требуется JS или авторизация)"}
    return {"url": str(resp.url), "title": title, "text": text}


__all__ = ["ParsedDocument", "parse_document", "extract_html_text", "fetch_url_text"]
