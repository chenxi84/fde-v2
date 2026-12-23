"""平台文档文本抽取工具（供应用读取制度/模板/交付物等附件正文）。

统一封装常见文本/Office/PDF 格式的纯文本抽取，供应用服务（如 AI 助手）复用：
- 文本类：txt / md / csv / tsv / json / xml / html / yaml / yml / log（UTF-8 优先，回落 GB18030）
- PDF：pdfplumber（扫描件/纯图片 PDF 可能抽不出文字，返回空文本）
- Word：python-docx（.docx；段落 + 表格）
- Excel：openpyxl（.xlsx）/ xlrd（.xls）

返回结构：``{"text": str, "char_count": int, "truncated": bool, "error": str | None}``。
解析失败不抛异常，改为在 ``error`` 中返回可读原因，由调用方决定降级或报错。
"""
from __future__ import annotations

from pathlib import Path

DEFAULT_MAX_CHARS = 40000

TEXT_SUFFIXES = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml",
    ".html", ".htm", ".yaml", ".yml", ".log", "",
}


def _decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5"):
        try:
            txt = data.decode(enc)
            if "�" not in txt:
                return txt
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_pdf(path: Path) -> str:
    import pdfplumber

    pages = []
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            pages.append(page.extract_text() or "")
    return "\n\n".join(p for p in pages if p.strip())


def _extract_docx(path: Path) -> str:
    import docx

    doc = docx.Document(str(path))
    parts = [p.text for p in doc.paragraphs if p.text and p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append("\t".join(cells))
    return "\n".join(parts)


def _extract_xlsx(path: Path, max_rows: int = 300) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(str(path), read_only=True, data_only=True)
    parts = []
    try:
        for ws in wb.worksheets:
            parts.append(f"## Sheet: {ws.title}")
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= max_rows:
                    parts.append("…（行数过多已截断）")
                    break
                vals = ["" if c is None else str(c) for c in row]
                if any(v.strip() for v in vals):
                    parts.append("\t".join(vals))
    finally:
        wb.close()
    return "\n".join(parts)


def _extract_xls(path: Path, max_rows: int = 300) -> str:
    import xlrd

    wb = xlrd.open_workbook(str(path))
    parts = []
    for sheet in wb.sheets():
        parts.append(f"## Sheet: {sheet.name}")
        for r in range(min(sheet.nrows, max_rows)):
            vals = []
            for c in range(sheet.ncols):
                v = sheet.cell_value(r, c)
                if isinstance(v, float) and v.is_integer():
                    v = int(v)
                vals.append(str(v))
            if any(v.strip() for v in vals):
                parts.append("\t".join(vals))
        if sheet.nrows > max_rows:
            parts.append("…（行数过多已截断）")
    return "\n".join(parts)


def extract_text(path, max_chars: int = DEFAULT_MAX_CHARS) -> dict:
    """抽取文档正文；失败返回 error 字段而不抛异常。"""
    p = Path(path)
    max_chars = int(max_chars or DEFAULT_MAX_CHARS)
    if not p.is_file():
        return {"text": "", "char_count": 0, "truncated": False, "error": f"文件不存在：{p.name}"}
    suffix = p.suffix.lower()
    try:
        if suffix in TEXT_SUFFIXES:
            text = _decode_bytes(p.read_bytes())
        elif suffix == ".pdf":
            text = _extract_pdf(p)
        elif suffix == ".docx":
            text = _extract_docx(p)
        elif suffix == ".xlsx":
            text = _extract_xlsx(p)
        elif suffix == ".xls":
            text = _extract_xls(p)
        elif suffix in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"):
            return {"text": "", "char_count": 0, "truncated": False,
                    "error": "图片/扫描件暂不支持文本抽取"}
        else:
            return {"text": "", "char_count": 0, "truncated": False,
                    "error": f"暂不支持的文件格式：{suffix or '（无扩展名）'}"}
    except Exception as e:  # noqa: BLE001 — 解析失败降级为可读错误
        return {"text": "", "char_count": 0, "truncated": False,
                "error": f"文档解析失败（{type(e).__name__}: {e}）"}
    total = len(text or "")
    return {
        "text": (text or "")[:max_chars],
        "char_count": total,
        "truncated": total > max_chars,
        "error": None,
    }
