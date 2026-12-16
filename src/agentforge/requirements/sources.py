"""Ingest requirement text documents and multimodal images."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from agentforge.requirements.models import SourceDocument

TEXT_MEDIA_TYPES = {
    ".md": "text/markdown",
    ".txt": "text/plain",
    ".yaml": "application/yaml",
    ".yml": "application/yaml",
    ".json": "application/json",
    ".proto": "text/plain",
    ".sql": "text/plain",
    ".mmd": "text/plain",
}

IMAGE_MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}

DOCUMENT_MEDIA_TYPES = {
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
}


def image_filename(source: SourceDocument) -> str:
    """Return a clean, deterministic filename for exporting an image source."""
    ext = Path(source.name).suffix.lower()
    if ext not in IMAGE_MEDIA_TYPES:
        ext = ".png"
    return f"{source.source_id}{ext}"


def read_source(source_id: str, name: str, content: bytes) -> SourceDocument:
    extension = Path(name).suffix.lower()
    notes: list[str] = []
    text = ""
    kind = "text"
    media_type = "text/plain"

    try:
        if extension in TEXT_MEDIA_TYPES:
            text = content.decode("utf-8-sig").strip()
            media_type = TEXT_MEDIA_TYPES[extension]
        elif extension == ".docx":
            media_type = DOCUMENT_MEDIA_TYPES[extension]
            document = Document(BytesIO(content))
            parts: list[str] = []
            for item in document.iter_inner_content():
                if isinstance(item, Table):
                    table_text = "\n".join(
                        " | ".join(cell.text.strip() for cell in row.cells) for row in item.rows
                    ).strip()
                    if table_text:
                        parts.append(table_text)
                else:
                    paragraph_text = item.text.strip()
                    if paragraph_text:
                        parts.append(paragraph_text)
            text = "\n\n".join(parts)
            if any(relation.reltype.endswith("/image") for relation in document.part.rels.values()):
                notes.append("Word 文档内含嵌入图片，若涉及页面或流程细节请直接粘贴截图附件。")
        elif extension == ".pdf":
            media_type = DOCUMENT_MEDIA_TYPES[extension]
            pages: list[str] = []
            for index, page in enumerate(PdfReader(BytesIO(content)).pages, start=1):
                extracted = (page.extract_text() or "").strip()
                if extracted:
                    pages.append(f"<!-- p{index} -->\n{extracted}")
                if not extracted or page.images:
                    notes.append(f"PDF 第 {index} 页可能含未提取的图示或扫描内容，必要时可直接粘贴截图。")
            text = "\n\n".join(pages)
        elif extension in IMAGE_MEDIA_TYPES:
            kind = "image"
            media_type = IMAGE_MEDIA_TYPES[extension]
        else:
            raise ValueError(
                f"不支持的资料格式：{extension or name}（支持 Markdown/文本/Word/PDF/接口定义及 PNG/JPG/WebP 截图）"
            )
    except (UnicodeError, PdfReadError, BadZipFile, PackageNotFoundError, KeyError) as exc:
        raise ValueError(f"无法读取需求资料 {name}: {exc}") from exc

    return SourceDocument(
        source_id=source_id,
        name=name,
        kind=kind,
        media_type=media_type,
        sha256=sha256(content).hexdigest(),
        content=text,
        notes=notes,
    )


def store_feedback_attachments(
    root: Path,
    images: list[tuple[str, bytes]] | tuple[tuple[str, bytes], ...],
) -> list[dict]:
    """Persist feedback screenshot bytes under root/sources by SHA-256 and return attachment dicts."""
    from agentforge.kernel.store import new_id

    attachments: list[dict] = []
    if not images:
        return attachments
    raw_dir = root / "sources"
    raw_dir.mkdir(parents=True, exist_ok=True)
    for idx, (filename, data) in enumerate(images, start=1):
        if not data:
            continue
        ext = Path(filename or "screenshot.png").suffix.lower()
        if ext not in IMAGE_MEDIA_TYPES:
            raise ValueError(
                f"不支持的截图格式：{ext or filename}（仅支持 PNG/JPG/WebP 截图）"
            )
        digest = sha256(data).hexdigest()
        target = raw_dir / digest
        if not target.is_file():
            target.write_bytes(data)
        attachments.append(
            {
                "attachment_id": new_id("att"),
                "name": filename or f"integration-{idx}{ext}",
                "media_type": IMAGE_MEDIA_TYPES[ext],
                "sha256": digest,
            }
        )
    return attachments
