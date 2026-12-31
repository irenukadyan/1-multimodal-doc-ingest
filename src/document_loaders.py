"""Multi-format document loader registry (PDF, DOCX, images, TXT/MD/CSV/JSON/HTML).

Combines the original repo's memory-safe PDF triage, 300-DPI inline chart cropping,
and cross-page table stitching with zero-extra-dependency DOCX/HTML/CSV/image loaders
and pluggable OCR fallback.
"""
from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

from src.ocr_providers import OcrBlock, OcrError, OcrProvider, _detect_image_mime
from src.quality_gate import QualityAssessment, assess_text

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
TEXT_EXTENSIONS = {".txt", ".md"}
CSV_EXTENSIONS = {".csv", ".tsv"}
HTML_EXTENSIONS = {".html", ".htm"}


@dataclass
class LoadedDocument:
    markdown: str
    route: str
    pages: int = 1
    ocr_blocks: list[OcrBlock] = field(default_factory=list)
    ocr_engine: str | None = None
    ocr_mean_confidence: float | None = None
    annotation_engine: str | None = None
    annotation_count: int = 0
    quality: QualityAssessment | None = None
    assets: list[str] = field(default_factory=list)
    page_map: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


class _HTMLTextExtractor(HTMLParser):
    _SKIP_TAGS = {"script", "style", "noscript"}
    _BLOCK_TAGS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif t in self._BLOCK_TAGS and self._skip_depth == 0:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t in self._BLOCK_TAGS and self._skip_depth == 0:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        raw = "".join(self._parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _is_pipe_table_line(line: str) -> bool:
    s = line.strip()
    return s.startswith("|") and s.endswith("|")


def _is_layout_table_line(line: str) -> bool:
    s = line.strip()
    return bool(re.search(r"\S+\s{3,}\S+", s))


def _is_table_line(line: str) -> bool:
    return _is_pipe_table_line(line) or _is_layout_table_line(line)


def stitch_cross_page_tables(page_blocks: list[str]) -> str:
    """Merge tables split across page boundaries and strip repeated headers."""
    if not page_blocks:
        return ""
    stitched = page_blocks[0]
    for next_page in page_blocks[1:]:
        prev_lines = [l for l in stitched.splitlines() if l.strip()]
        next_lines = [l for l in next_page.splitlines() if l.strip()]

        same_table_kind = (
            prev_lines
            and next_lines
            and (
                (_is_pipe_table_line(prev_lines[-1]) and _is_pipe_table_line(next_lines[0]))
                or (_is_layout_table_line(prev_lines[-1]) and _is_layout_table_line(next_lines[0]))
            )
        )
        if same_table_kind:
            prev_header = prev_lines[0].strip()
            for idx in range(len(prev_lines) - 1, -1, -1):
                if not _is_table_line(prev_lines[idx]):
                    prev_header = prev_lines[idx + 1].strip()
                    break
            cleaned_next = next_page.splitlines()
            while cleaned_next and not cleaned_next[0].strip():
                cleaned_next.pop(0)
            if cleaned_next and cleaned_next[0].strip() == prev_header:
                cleaned_next.pop(0)
                if cleaned_next and re.match(r"^\|?[\s\-:|]+\|?$", cleaned_next[0].strip()):
                    cleaned_next.pop(0)
            stitched = stitched.rstrip() + "\n" + "\n".join(cleaned_next)
        else:
            stitched = stitched.rstrip() + "\n\n---\n\n" + next_page.lstrip()
    return stitched


def _safe_dpi(width_pts: float, height_pts: float, target_dpi: int, max_pixels: int) -> int:
    """Cap render DPI so giant PDF pages cannot OOM worker memory."""
    if width_pts <= 0 or height_pts <= 0:
        return min(target_dpi, 150)
    est_pixels = (width_pts / 72.0 * target_dpi) * (height_pts / 72.0 * target_dpi)
    if est_pixels <= max_pixels:
        return target_dpi
    scale = (max_pixels / est_pixels) ** 0.5
    return max(72, int(target_dpi * scale))


def _csv_to_markdown(text: str, delimiter: str = ",") -> str:
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [r for r in reader if any(cell.strip() for cell in r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    padded = [r + [""] * (width - len(r)) for r in rows]
    esc = lambda c: c.replace("|", "\\|").replace("\n", " ").strip()
    lines = ["| " + " | ".join(esc(c) for c in padded[0]) + " |"]
    lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
    for row in padded[1:]:
        lines.append("| " + " | ".join(esc(c) for c in row) + " |")
    return "\n".join(lines)


def _render_docx_paragraph(elem: ET.Element, ns: dict[str, str]) -> str:
    texts = [t.text or "" for t in elem.findall(".//w:t", ns)]
    line = "".join(texts).strip()
    if not line:
        return ""
    pstyle = elem.find("./w:pPr/w:pStyle", ns)
    if pstyle is not None:
        style_val = pstyle.attrib.get(f"{{{ns['w']}}}val", "").lower()
        m = re.match(r"heading(\d)", style_val)
        if m:
            level = min(int(m.group(1)), 6)
            return f"{'#' * level} {line}"
    return line


def _render_docx_table(elem: ET.Element, ns: dict[str, str]) -> str:
    rows: list[list[str]] = []
    for tr in elem.findall("./w:tr", ns):
        cells: list[str] = []
        for tc in tr.findall("./w:tc", ns):
            cell_txt = " ".join(
                "".join(t.text or "" for t in p.findall(".//w:t", ns)).strip()
                for p in tc.findall("./w:p", ns)
            ).strip()
            cells.append(cell_txt.replace("|", "\\|"))
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    padded = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(padded[0]) + " |", "| " + " | ".join("---" for _ in range(width)) + " |"]
    for row in padded[1:]:
        out.append("| " + " | ".join(row) + " |")
    return "\n".join(out)


class MultiFormatLoader:
    """Extracts reading-order Markdown, visual assets, and page provenance across formats."""

    def __init__(
        self,
        cfg: dict | None = None,
        ocr_provider: OcrProvider | None = None,
        annotation_provider: OcrProvider | None = None,
        visuals_dir: Path | None = None,
    ):
        ext_cfg = (cfg or {}).get("extraction", {})
        guard_cfg = (cfg or {}).get("guardrails", {})
        self.min_chars_per_page = int(ext_cfg.get("min_chars_per_page", 200))
        self.max_garbled_ratio = float(ext_cfg.get("max_garbled_ratio", 0.05))
        self.native_min_chars = int(ext_cfg.get("native_text_min_chars", 50))
        self.visual_min_px = int(ext_cfg.get("visual_min_px", 100))
        self.vlm_dpi = int(ext_cfg.get("vlm_dpi", 300))
        self.max_render_pixels = int(ext_cfg.get("max_render_pixels", 16_000_000))
        self.cleanup_scan_images = bool(ext_cfg.get("cleanup_scan_images", False))
        self.extract_pdf_visuals = bool(ext_cfg.get("extract_pdf_visuals", True))
        self.max_pages = int(guard_cfg.get("max_pages", 50))
        self.ocr_provider = ocr_provider
        self.annotation_provider = annotation_provider
        self.visuals_dir = Path(visuals_dir) if visuals_dir else None

    def load(self, data: bytes, filename: str, extension: str | None = None) -> LoadedDocument:
        ext = (extension or Path(filename).suffix).lower()
        stem = re.sub(r"[^A-Za-z0-9._\-]", "_", Path(filename).stem)[:64] or "doc"

        if ext == ".pdf":
            return self._load_pdf(data, stem)
        if ext == ".docx":
            return self._load_docx(data, stem)
        if ext in IMAGE_EXTENSIONS:
            return self._load_image(data, ext, stem)
        if ext in TEXT_EXTENSIONS:
            return self._load_text(data)
        if ext in CSV_EXTENSIONS:
            return self._load_csv(data, "\t" if ext == ".tsv" else ",")
        if ext == ".json":
            return self._load_json(data)
        if ext in HTML_EXTENSIONS:
            return self._load_html(data)
        return LoadedDocument(
            markdown="",
            route="UNSUPPORTED_FORMAT",
            error=f"UNSUPPORTED_FORMAT:{ext or 'none'}",
        )

    def _run_ocr(self, img_bytes: bytes, content_type: str) -> tuple[str, list[OcrBlock], str | None, float | None, str | None]:
        if self.ocr_provider is None:
            return "", [], None, None, "OCR_UNAVAILABLE"
        try:
            res = self.ocr_provider.extract(img_bytes, content_type=content_type)
            return res.text, res.blocks, res.engine, res.mean_confidence(), None
        except OcrError as exc:
            return "", [], None, None, f"OCR_ERROR:{exc}"

    def _run_annotation(self, img_bytes: bytes, content_type: str) -> tuple[str, list[OcrBlock], str | None, float | None, str | None, bool]:
        """Annotate embedded charts, diagrams, or visuals via dedicated VLM (fallback to OCR).

        Returns (text, blocks, engine, mean_conf, err, used_vlm_annotator).
        """
        if self.annotation_provider is not None:
            try:
                res = self.annotation_provider.extract(img_bytes, content_type=content_type)
                return res.text, res.blocks, res.engine, res.mean_confidence(), None, True
            except OcrError as exc:
                if self.ocr_provider is None:
                    return "", [], None, None, f"ANNOTATION_ERROR:{exc}", False
        if self.ocr_provider is None:
            return "", [], None, None, "OCR_UNAVAILABLE", False
        txt, blks, eng, mc, err = self._run_ocr(img_bytes, content_type)
        return txt, blks, eng, mc, err, False

    def _save_visual(self, filename: str, content: bytes) -> str | None:
        if not self.visuals_dir:
            return None
        self.visuals_dir.mkdir(parents=True, exist_ok=True)
        out = self.visuals_dir / filename
        out.write_bytes(content)
        return str(out)

    def _load_text(self, data: bytes) -> LoadedDocument:
        text = _decode_text(data)
        qa = assess_text(
            text,
            pages=1,
            min_chars_per_page=self.min_chars_per_page,
            max_garbled_ratio=self.max_garbled_ratio,
        )
        return LoadedDocument(
            markdown=text,
            route="TEXT",
            pages=1,
            quality=qa,
            page_map=[{"page": 1, "route": "TEXT", "chars": len(text.strip())}],
        )

    def _load_csv(self, data: bytes, delimiter: str) -> LoadedDocument:
        md = _csv_to_markdown(_decode_text(data), delimiter=delimiter)
        return LoadedDocument(
            markdown=md,
            route="TEXT_TABLE",
            pages=1,
            quality=assess_text(md, pages=1, min_chars_per_page=10, min_words=1),
            page_map=[{"page": 1, "route": "TEXT_TABLE", "chars": len(md)}],
        )

    def _load_json(self, data: bytes) -> LoadedDocument:
        raw = _decode_text(data)
        try:
            obj = json.loads(raw)
            md = "```json\n" + json.dumps(obj, indent=2, ensure_ascii=False) + "\n```"
        except json.JSONDecodeError as exc:
            return LoadedDocument(markdown="", route="CORRUPT_JSON", error=f"CORRUPT_JSON:{exc}")
        return LoadedDocument(
            markdown=md,
            route="TEXT_JSON",
            pages=1,
            quality=assess_text(md, pages=1, min_chars_per_page=10, min_words=1),
            page_map=[{"page": 1, "route": "TEXT_JSON", "chars": len(md)}],
        )

    def _load_html(self, data: bytes) -> LoadedDocument:
        parser = _HTMLTextExtractor()
        parser.feed(_decode_text(data))
        text = parser.get_text()
        qa = assess_text(
            text,
            pages=1,
            min_chars_per_page=self.min_chars_per_page,
            max_garbled_ratio=self.max_garbled_ratio,
        )
        return LoadedDocument(
            markdown=text,
            route="TEXT_HTML",
            pages=1,
            quality=qa,
            page_map=[{"page": 1, "route": "TEXT_HTML", "chars": len(text)}],
        )

    def _load_image(self, data: bytes, ext: str, stem: str) -> LoadedDocument:
        mime = _detect_image_mime(data, default=f"image/{ext.lstrip('.') or 'png'}")
        saved = self._save_visual(f"{stem}{ext}", data)
        assets = [saved] if saved else []
        text, blocks, engine, mean_conf, err = self._run_ocr(data, mime)
        if err == "OCR_UNAVAILABLE":
            return LoadedDocument(
                markdown="",
                route="OCR_UNAVAILABLE",
                pages=1,
                assets=assets,
                warnings=["OCR_UNAVAILABLE"],
                page_map=[{"page": 1, "route": "OCR_UNAVAILABLE", "chars": 0}],
            )
        if err:
            return LoadedDocument(
                markdown="",
                route="OCR_ERROR",
                pages=1,
                assets=assets,
                error=err,
            )
        return LoadedDocument(
            markdown=text,
            route="OCR_IMAGE",
            pages=1,
            ocr_blocks=blocks,
            ocr_engine=engine,
            ocr_mean_confidence=mean_conf,
            quality=assess_text(text, pages=1, min_chars_per_page=10, min_words=1),
            assets=assets,
            page_map=[{"page": 1, "route": "OCR_IMAGE", "chars": len(text.strip())}],
        )

    def _load_docx(self, data: bytes, stem: str) -> LoadedDocument:
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        blocks_out: list[str] = []
        assets: list[str] = []
        ocr_blocks: list[OcrBlock] = []
        warnings: list[str] = []
        routes = {"DOCX_XML"}
        ocr_engine: str | None = None
        ocr_confs: list[float] = []
        annotation_engine: str | None = None
        annotation_count = 0

        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                if "word/document.xml" not in zf.namelist():
                    return LoadedDocument(markdown="", route="CORRUPT_DOCX", error="CORRUPT_DOCX:missing word/document.xml")
                root = ET.fromstring(zf.read("word/document.xml"))
                body = root.find("./w:body", ns)
                if body is not None:
                    for child in body:
                        tag = child.tag.rsplit("}", 1)[-1]
                        if tag == "p":
                            line = _render_docx_paragraph(child, ns)
                            if line:
                                blocks_out.append(line)
                        elif tag == "tbl":
                            tbl = _render_docx_table(child, ns)
                            if tbl:
                                blocks_out.append(tbl)

                # Extract embedded media images and run OCR if configured.
                media_names = sorted(
                    n for n in zf.namelist()
                    if n.startswith("word/media/") and Path(n).suffix.lower() in IMAGE_EXTENSIONS
                )
                for idx, mname in enumerate(media_names):
                    img_bytes = zf.read(mname)
                    ext = Path(mname).suffix.lower()
                    saved = self._save_visual(f"{stem}_img{idx}{ext}", img_bytes)
                    if saved:
                        assets.append(saved)
                    if self.annotation_provider is not None or self.ocr_provider is not None:
                        mime = _detect_image_mime(img_bytes)
                        v_txt, v_blocks, eng, mc, err, used_vlm = self._run_annotation(img_bytes, mime)
                        if not err and v_txt.strip():
                            routes.add("VLM_ANNOTATED_IMAGE" if used_vlm else "OCR_EMBEDDED_IMAGE")
                            if used_vlm:
                                annotation_engine = eng
                                annotation_count += 1
                            else:
                                ocr_blocks.extend(v_blocks)
                                ocr_engine = eng
                                if mc is not None:
                                    ocr_confs.append(mc)
                            blocks_out.append(
                                f"<!-- VISUAL_ANNOTATION_START (DOCX media {idx}) -->\n{v_txt}\n<!-- VISUAL_ANNOTATION_END -->"
                            )
                        elif err:
                            warnings.append(err)
                    else:
                        warnings.append(f"DOCX_IMAGE_SKIPPED_NO_OCR:{Path(mname).name}")
        except (zipfile.BadZipFile, ET.ParseError, KeyError) as exc:
            return LoadedDocument(markdown="", route="CORRUPT_DOCX", error=f"CORRUPT_DOCX:{exc}")

        md = "\n\n".join(blocks_out)
        mean_conf = round(sum(ocr_confs) / len(ocr_confs), 4) if ocr_confs else None
        return LoadedDocument(
            markdown=md,
            route="+".join(sorted(routes)),
            pages=1,
            ocr_blocks=ocr_blocks,
            ocr_engine=ocr_engine,
            ocr_mean_confidence=mean_conf,
            annotation_engine=annotation_engine,
            annotation_count=annotation_count,
            quality=assess_text(md, pages=1, min_chars_per_page=self.native_min_chars, min_words=5),
            assets=assets,
            warnings=warnings,
            page_map=[{"page": 1, "route": "+".join(sorted(routes)), "chars": len(md.strip())}],
        )

    def _is_readable_page_text(self, text: str) -> bool:
        non_space = re.sub(r"\s+", "", text)
        if len(non_space) < self.native_min_chars:
            return False
        qa = assess_text(
            text,
            pages=1,
            min_chars_per_page=self.native_min_chars,
            max_garbled_ratio=self.max_garbled_ratio,
            min_words=5,
        )
        if "GARBLED_TEXT_LAYER" in qa.reasons:
            return False
        alnum = len(re.findall(r"[A-Za-z0-9]", non_space))
        return (alnum / len(non_space)) >= 0.60

    def _load_pdf(self, data: bytes, stem: str) -> LoadedDocument:
        try:
            import pdfplumber
        except ImportError:
            return LoadedDocument(
                markdown="",
                route="DEPENDENCY_MISSING",
                error="pdfplumber is not installed",
            )

        page_blocks: list[str] = []
        page_map: list[dict] = []
        assets: list[str] = []
        ocr_blocks: list[OcrBlock] = []
        warnings: list[str] = []
        routes: set[str] = set()
        ocr_engine: str | None = None
        ocr_confs: list[float] = []
        annotation_engine: str | None = None
        annotation_count = 0

        try:
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                if not pdf.pages:
                    return LoadedDocument(markdown="", route="EMPTY_PDF", error="EMPTY_PDF")
                if len(pdf.pages) > self.max_pages:
                    return LoadedDocument(
                        markdown="",
                        route="EXCEEDED_MAX_PAGES",
                        pages=len(pdf.pages),
                        error=f"EXCEEDED_MAX_PAGES ({len(pdf.pages)} > {self.max_pages})",
                    )

                total_pages = len(pdf.pages)
                for p_idx, page in enumerate(pdf.pages, 1):
                    native = (page.extract_text(layout=True, x_tolerance=2) or "").strip()
                    if self._is_readable_page_text(native):
                        routes.add("DIGITAL_LAYOUT")
                        valid_imgs = (
                            sorted(
                                [
                                    img
                                    for img in page.images
                                    if img.get("width", 0) >= self.visual_min_px
                                    and img.get("height", 0) >= self.visual_min_px
                                ],
                                key=lambda i: i["top"],
                            )
                            if self.extract_pdf_visuals
                            else []
                        )
                        if not valid_imgs:
                            page_blocks.append(native)
                            page_map.append({"page": p_idx, "route": "DIGITAL_LAYOUT", "chars": len(native)})
                        else:
                            parts: list[str] = []
                            cursor_y = 0.0
                            for v_idx, img in enumerate(valid_imgs):
                                img_top = max(cursor_y, float(img["top"]))
                                img_bottom = min(float(page.height), float(img["bottom"]))
                                if img_top > cursor_y + 5:
                                    above = (
                                        page.crop((0, cursor_y, page.width, img_top))
                                        .extract_text(layout=True, x_tolerance=2)
                                        or ""
                                    ).strip()
                                    if above:
                                        parts.append(above)

                                bbox = (
                                    max(0.0, float(img["x0"])),
                                    img_top,
                                    min(float(page.width), float(img["x1"])),
                                    img_bottom,
                                )
                                crop_w = bbox[2] - bbox[0]
                                crop_h = bbox[3] - bbox[1]
                                crop_dpi = _safe_dpi(crop_w, crop_h, self.vlm_dpi, self.max_render_pixels)
                                buf = io.BytesIO()
                                page.crop(bbox).to_image(resolution=crop_dpi).save(buf, format="PNG")
                                crop_bytes = buf.getvalue()
                                saved = self._save_visual(f"{stem}_p{p_idx}_v{v_idx}.png", crop_bytes)
                                if saved:
                                    assets.append(saved)

                                if self.annotation_provider is not None or self.ocr_provider is not None:
                                    v_txt, v_blocks, eng, mc, err, used_vlm = self._run_annotation(crop_bytes, "image/png")
                                    if not err and v_txt.strip():
                                        routes.add("VLM_ANNOTATED_VISUAL" if used_vlm else "OCR_CROPPED_VISUAL")
                                        if used_vlm:
                                            annotation_engine = eng
                                            annotation_count += 1
                                        else:
                                            ocr_blocks.extend(v_blocks)
                                            ocr_engine = eng
                                            if mc is not None:
                                                ocr_confs.append(mc)
                                        parts.append(
                                            f"<!-- VISUAL_ANNOTATION_START (Page {p_idx}) -->\n{v_txt}\n<!-- VISUAL_ANNOTATION_END -->"
                                        )
                                    elif err:
                                        warnings.append(err)
                                else:
                                    parts.append(f"<!-- VISUAL_ASSET_SAVED (Page {p_idx}): {saved or 'inline'} -->")
                                cursor_y = img_bottom

                            if cursor_y < float(page.height) - 5:
                                below = (
                                    page.crop((0, cursor_y, page.width, page.height))
                                    .extract_text(layout=True, x_tolerance=2)
                                    or ""
                                ).strip()
                                if below:
                                    parts.append(below)

                            page_md = "\n\n".join(parts)
                            page_blocks.append(page_md)
                            page_map.append({"page": p_idx, "route": "DIGITAL_LAYOUT+VISUAL", "chars": len(page_md)})
                    else:
                        if self.ocr_provider is None:
                            routes.add("OCR_UNAVAILABLE")
                            warnings.append(f"OCR_UNAVAILABLE_PAGE_{p_idx}")
                            page_blocks.append(native)
                            page_map.append({"page": p_idx, "route": "OCR_UNAVAILABLE", "chars": len(native)})
                        else:
                            scan_dpi = _safe_dpi(
                                float(page.width), float(page.height), self.vlm_dpi, self.max_render_pixels
                            )
                            buf = io.BytesIO()
                            page.to_image(resolution=scan_dpi).save(buf, format="PNG")
                            scan_bytes = buf.getvalue()
                            saved = None
                            if not self.cleanup_scan_images:
                                saved = self._save_visual(f"{stem}_p{p_idx}_scan.png", scan_bytes)
                                if saved:
                                    assets.append(saved)
                            s_txt, s_blocks, eng, mc, err = self._run_ocr(scan_bytes, "image/png")
                            if err:
                                routes.add("OCR_ERROR")
                                warnings.append(err)
                                page_blocks.append(native)
                                page_map.append({"page": p_idx, "route": "OCR_ERROR", "chars": len(native)})
                            else:
                                routes.add("OCR_SCANNED_PAGE")
                                for b in s_blocks:
                                    b.page = p_idx
                                ocr_blocks.extend(s_blocks)
                                ocr_engine = eng
                                if mc is not None:
                                    ocr_confs.append(mc)
                                page_blocks.append(s_txt)
                                page_map.append({"page": p_idx, "route": "OCR_SCANNED_PAGE", "chars": len(s_txt.strip())})

                    page.flush_cache()
        except Exception as exc:
            return LoadedDocument(
                markdown="",
                route="CORRUPT_PDF_ERROR",
                error=f"CORRUPT_PDF_ERROR:{exc}",
            )

        stitched = stitch_cross_page_tables(page_blocks)
        mean_conf = round(sum(ocr_confs) / len(ocr_confs), 4) if ocr_confs else None
        qa = assess_text(
            stitched,
            pages=total_pages,
            min_chars_per_page=self.min_chars_per_page,
            max_garbled_ratio=self.max_garbled_ratio,
        )
        return LoadedDocument(
            markdown=stitched,
            route="+".join(sorted(routes)) if routes else "EMPTY_PDF",
            pages=total_pages,
            ocr_blocks=ocr_blocks,
            ocr_engine=ocr_engine,
            ocr_mean_confidence=mean_conf,
            annotation_engine=annotation_engine,
            annotation_count=annotation_count,
            quality=qa,
            assets=assets,
            page_map=page_map,
            warnings=warnings,
        )
