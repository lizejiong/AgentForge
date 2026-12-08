"""Normalize source documents while retaining references to the original text."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile

from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from agentforge.requirements.models import SourceBlock, SourceDocument

TEXT_EXTENSIONS = {".md", ".txt", ".yaml", ".yml", ".json", ".proto", ".sql", ".mmd", ".csv"}
ATTACHMENT_EXTENSIONS = {".png", ".jpg", ".jpeg", ".svg", ".vsdx"}


def read_source(source_id: str, name: str, content: bytes) -> SourceDocument:
    extension = Path(name).suffix.lower()
    blocks: list[SourceBlock] = []
    notes: list[str] = []

    def add(location: str, text: str) -> None:
        if text.strip():
            blocks.append(SourceBlock(ref=f"{source_id}#{location}", text=text.strip()))

    try:
        if extension in TEXT_EXTENSIONS:
            # Source line numbers stay stable even when the same document is split for review.
            lines = content.decode("utf-8-sig").splitlines()
            for start in range(0, len(lines), 40):
                section = lines[start : start + 40]
                add(f"L{start + 1}-L{start + len(section)}", "\n".join(section))
        elif extension == ".docx":
            document = Document(BytesIO(content))
            for index, item in enumerate(document.iter_inner_content(), start=1):
                if isinstance(item, Table):
                    add(
                        f"table{index}",
                        "\n".join(" | ".join(cell.text for cell in row.cells) for row in item.rows),
                    )
                else:
                    add(f"paragraph{index}", item.text)
            if any(relation.reltype.endswith("/image") for relation in document.part.rels.values()):
                notes.append("Word 中的内嵌图示请在需求说明中补充关键规则。")
        elif extension == ".pdf":
            for index, page in enumerate(PdfReader(BytesIO(content)).pages, start=1):
                text = page.extract_text()
                add(f"p{index}", text)
                if not text.strip() or page.images:
                    notes.append(f"第 {index} 页可能含未提取的图示或扫描文字。")
        elif extension in ATTACHMENT_EXTENSIONS:
            notes.append("附件已归档。请在需求说明中补充其中影响实现或验收的规则。")
        else:
            raise ValueError(f"Unsupported requirement document type: {extension or name}")
    except (UnicodeError, PdfReadError, BadZipFile, PackageNotFoundError, KeyError) as exc:
        raise ValueError(f"Cannot read requirement document {name}: {exc}") from exc
    return SourceDocument(
        source_id=source_id,
        name=name,
        sha256=sha256(content).hexdigest(),
        blocks=blocks,
        notes=notes,
    )


def render_blocks(blocks: list[SourceBlock]) -> str:
    return "\n\n".join(f"## {block.ref}\n\n{block.text}" for block in blocks)
