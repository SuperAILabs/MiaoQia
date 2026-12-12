"""miaoqia.sdk：信息领域包的扩展接口（docs/03-architecture/04-extensibility.md 第 3.1 节）。

解析器只能读取规范化文档；产出的每个字段都必须经由 ExtractionContext 取得证据引用，
从而满足“每个解析字段都可回到原文”。
"""
from .document import Document, Span
from .extraction import ExtractionContext, ExtractionResult, Extractor, verify_quote_span, verify_quote_span_lenient
from .normalize import (
    DOCX_MEDIA_TYPE,
    DOCX_PIPELINE,
    MAX_ATTACHMENT_BYTES,
    MAX_PDF_PAGES,
    PDF_MEDIA_TYPE,
    PDF_PIPELINE,
    XLSX_MEDIA_TYPE,
    XLSX_PIPELINE,
    decode_html_bytes,
    detect_document_format,
    docx_to_document,
    html_to_document,
    parse_docx_to_document,
    parse_pdf_to_document,
    parse_xlsx_to_document,
    pdf_text_to_document,
    pdf_to_document,
    plain_text_to_document,
    xlsx_to_document,
)
from .regions import find_buyer_region_span, find_region_span, find_source_area_region_span, find_title_region_span, resolve_region

__all__ = [
    "Document",
    "Span",
    "ExtractionContext",
    "ExtractionResult",
    "Extractor",
    "verify_quote_span",
    "verify_quote_span_lenient",
    "DOCX_MEDIA_TYPE",
    "DOCX_PIPELINE",
    "MAX_ATTACHMENT_BYTES",
    "MAX_PDF_PAGES",
    "PDF_MEDIA_TYPE",
    "PDF_PIPELINE",
    "XLSX_MEDIA_TYPE",
    "XLSX_PIPELINE",
    "decode_html_bytes",
    "detect_document_format",
    "docx_to_document",
    "html_to_document",
    "parse_docx_to_document",
    "parse_pdf_to_document",
    "parse_xlsx_to_document",
    "pdf_text_to_document",
    "pdf_to_document",
    "plain_text_to_document",
    "xlsx_to_document",
    "resolve_region",
    "find_region_span",
    "find_title_region_span",
    "find_buyer_region_span",
    "find_source_area_region_span",
]
