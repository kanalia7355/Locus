import base64
import io
import os
import sys
import zipfile
from pathlib import Path

import app.sandbox
import pytest
from app import formats
from app.formats import DocumentFormat
from app.main import create_app
from app.scanner import CLEAN
from app.service import Service, unsupported_extension
from fastapi.testclient import TestClient

ORIGIN = {"Origin": "http://127.0.0.1:5174"}


def login(client: TestClient, username: str = "alice", number: str = "02") -> None:
    response = client.post(
        "/api/auth/login",
        json={"username": username, "password": f"Temporary-password-{number}!"},
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text
    response = client.post(
        "/api/auth/password",
        json={
            "current_password": f"Temporary-password-{number}!",
            "new_password": "Changed-password-long-01!",
        },
        headers=ORIGIN,
    )
    assert response.status_code == 200, response.text


def client_for(service: Service) -> TestClient:
    return TestClient(
        create_app(service=service, start_worker=False),
        base_url="http://127.0.0.1",
        client=("127.0.0.1", 50000),
    )


def format_row(extension: str, max_bytes: int = 10485760) -> DocumentFormat:
    """A single accepted-format table row, for adding or removing synthetic ones."""
    return DocumentFormat(
        extension=extension, kind="text", max_bytes=max_bytes, extractor="plaintext"
    )


DEFAULT_ACCEPTED = [
    "txt",
    "md",
    "csv",
    "json",
    "yaml",
    "yml",
    "xml",
    "html",
    "htm",
    "toml",
    "ini",
    "tsv",
    "rst",
    "log",
    "py",
    "js",
    "ts",
    "tsx",
    "jsx",
    "java",
    "c",
    "h",
    "cpp",
    "hpp",
    "cs",
    "go",
    "rb",
    "php",
    "swift",
    "kt",
    "rs",
    "sh",
    "sql",
    "css",
    "scss",
    "docx",
    "xlsx",
    "pptx",
    "pdf",
    "png",
    "jpg",
    "jpeg",
    "gif",
    "webp",
]


def test_default_table_accepts_the_shipped_text_and_code_formats() -> None:
    """The shipped table keeps the original formats and adds the text/code and OOXML sets."""
    assert formats.accepted_format_names() == DEFAULT_ACCEPTED
    assert formats.accepted_extensions() == frozenset("." + name for name in DEFAULT_ACCEPTED)
    assert formats.max_content_bytes() == 10485760
    for name in ("sample.txt", "sample.md", "sample.csv", "sample.pdf"):
        assert unsupported_extension(name) is False
    assert unsupported_extension("sample.exe") is True


def test_default_formats_api_lists_the_shipped_table(service: Service) -> None:
    """The formats API serves the same default table the write paths enforce."""
    client = client_for(service)
    login(client)
    response = client.get("/api/formats", headers=ORIGIN)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["accepted_extensions"] == DEFAULT_ACCEPTED
    assert body["max_file_bytes"] == 10485760
    assert [row["extension"] for row in body["formats"]] == ["." + n for n in DEFAULT_ACCEPTED]
    by_ext = {row["extension"]: row for row in body["formats"]}
    for ext in (".txt", ".md", ".csv", ".json", ".yaml"):
        assert by_ext[ext]["max_bytes"] == 10485760
    for ext in (".docx", ".xlsx", ".pptx", ".pdf"):
        assert by_ext[ext]["kind"] == "document"
        assert by_ext[ext]["max_bytes"] == 10485760
    assert by_ext[".pdf"]["extractor"] == "pdf_text"
    for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        assert by_ext[ext]["kind"] == "image"
        assert by_ext[ext]["max_bytes"] == 10485760
        assert by_ext[ext]["extractor"] == "image_ocr"
    assert {row["extractor"] for row in body["formats"]} <= {
        "plaintext",
        "json_text",
        "yaml_text",
        "xml_text",
        "html_text",
        "toml_text",
        "ini_text",
        "docx_text",
        "xlsx_text",
        "pptx_text",
        "pdf_text",
        "image_ocr",
    }
    anonymous = client_for(service)
    assert anonymous.get("/api/formats").status_code == 401


def test_a_single_added_table_row_opens_upload_inventory_and_formats_together(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding one table row must move all three format-aware paths at once."""
    monkeypatch.setattr(
        formats,
        "SUPPORTED_FORMATS",
        [
            format_row(".txt"),
            format_row(".md"),
            format_row(".csv"),
            format_row(".pdf"),
        ],
    )
    client = client_for(service)
    login(client)
    uploaded = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "sample.pdf",
            "content": "synthetic pdf sample",
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert uploaded.status_code == 201, uploaded.text
    inventoried = client.post(
        "/api/inventory",
        json={"project_id": "project-a", "candidates": [{"name": "sample.pdf", "size": 100}]},
        headers=ORIGIN,
    )
    assert inventoried.status_code == 200, inventoried.text
    assert inventoried.json()["inventory"] == [{"name": "sample.pdf", "status": "accepted"}]
    catalogued = client.get("/api/formats", headers=ORIGIN)
    assert catalogued.status_code == 200, catalogued.text
    assert catalogued.json()["accepted_extensions"] == ["txt", "md", "csv", "pdf"]


def test_removing_a_table_row_refuses_upload_inventory_and_formats_together(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removing one table row must move all three format-aware paths at once."""
    monkeypatch.setattr(
        formats,
        "SUPPORTED_FORMATS",
        [format_row(".txt"), format_row(".md")],
    )
    client = client_for(service)
    login(client)
    refused = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "sample.csv",
            "content": "synthetic csv sample",
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert refused.status_code == 422, refused.text
    inventoried = client.post(
        "/api/inventory",
        json={"project_id": "project-a", "candidates": [{"name": "sample.csv", "size": 100}]},
        headers=ORIGIN,
    )
    assert inventoried.json()["inventory"] == [
        {"name": "sample.csv", "status": "unsupported_format"}
    ]
    catalogued = client.get("/api/formats", headers=ORIGIN)
    assert catalogued.status_code == 200, catalogued.text
    assert catalogued.json()["accepted_extensions"] == ["txt", "md"]


def test_per_format_max_bytes_apply_to_upload_and_inventory(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The per-format byte bound is enforced by both the write and the report path."""
    monkeypatch.setattr(
        formats,
        "SUPPORTED_FORMATS",
        [format_row(".log", max_bytes=10)],
    )
    client = client_for(service)
    login(client)
    refused = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "sample.log",
            "content": "0123456789A",
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert refused.status_code == 422, refused.text
    inventoried = client.post(
        "/api/inventory",
        json={"project_id": "project-a", "candidates": [{"name": "sample.log", "size": 11}]},
        headers=ORIGIN,
    )
    assert inventoried.json()["inventory"] == [{"name": "sample.log", "status": "too_large"}]
    catalogued = client.get("/api/formats", headers=ORIGIN)
    assert catalogued.json()["max_file_bytes"] == 10


class _CleanScanner:
    def scan(self, content: str):
        return CLEAN


def _build_docx(paragraphs: list[str]) -> bytes:
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        + "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
        + "</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


def _build_xlsx(sheets: list[tuple[str, list[list[str]]]]) -> bytes:
    workbook_sheets = []
    rels = []
    sheet_files: dict[str, str] = {}
    for idx, (name, rows) in enumerate(sheets, start=1):
        rid = f"rId{idx}"
        target = f"worksheets/sheet{idx}.xml"
        workbook_sheets.append(
            f'<sheet name="{name}" sheetId="{idx}" '
            f'r:id="{rid}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/>'
        )
        rels.append(
            f'<Relationship Id="{rid}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="{target}"/>'
        )
        sheet_rows = []
        for r_idx, row in enumerate(rows, start=1):
            cells = []
            for c_idx, value in enumerate(row, start=1):
                col = chr(ord("A") + c_idx - 1)
                ref = f"{col}{r_idx}"
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>')
            sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
        sheet_files[f"xl/{target}"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{''.join(sheet_rows)}</sheetData></worksheet>"
        )

    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{''.join(workbook_sheets)}</sheets></workbook>"
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rels)
        + "</Relationships>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        for path, xml in sheet_files.items():
            zf.writestr(path, xml)
    return buf.getvalue()


def _build_pptx(slides: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        for idx, texts in enumerate(slides, start=1):
            paras = "".join(f"<a:p><a:r><a:t>{t}</a:t></a:r></a:p>" for t in texts)
            slide_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                f"<p:cSld><p:spTree>{paras}</p:spTree></p:cSld></p:sld>"
            )
            zf.writestr(f"ppt/slides/slide{idx}.xml", slide_xml)
    return buf.getvalue()


def _build_pdf(pages: list[str]) -> bytes:
    """Build a small text-bearing PDF dynamically (no committed binary fixture)."""
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    for text in pages:
        page = writer.add_blank_page(width=300, height=300)
        content = f"BT /F1 12 Tf 50 250 Td ({text}) Tj ET".encode("latin-1")
        stream = DecodedStreamObject()
        stream.set_data(content)
        stream_ref = writer._add_object(stream)
        font = DictionaryObject()
        font[NameObject("/Type")] = NameObject("/Font")
        font[NameObject("/Subtype")] = NameObject("/Type1")
        font[NameObject("/BaseFont")] = NameObject("/Helvetica")
        font_ref = writer._add_object(font)
        resources = DictionaryObject()
        fonts = DictionaryObject()
        fonts[NameObject("/F1")] = font_ref
        resources[NameObject("/Font")] = fonts
        page[NameObject("/Resources")] = resources
        page[NameObject("/Contents")] = stream_ref
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _build_image(fmt: str, *, text_hint: str = "ocr-text") -> bytes:
    """Build a tiny valid image dynamically (no committed binary fixture).

    The pixels encode no text; OCR result is controlled by the tesseract stub.
    """
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (64, 32), color=(255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.rectangle((2, 2, 60, 30), outline=(0, 0, 0))
    draw.text((6, 10), text_hint[:6], fill=(0, 0, 0))
    buf = io.BytesIO()
    save_format = {"jpg": "JPEG", "jpeg": "JPEG"}.get(fmt.lower(), fmt.upper())
    if save_format == "JPEG":
        image = image.convert("RGB")
        image.save(buf, format=save_format)
    elif save_format == "GIF":
        image.save(buf, format=save_format)
    elif save_format == "WEBP":
        image.save(buf, format=save_format)
    else:
        image.save(buf, format=save_format)
    return buf.getvalue()


def _install_fake_tesseract(tmp_path: Path, *, output_text: str = "hello ocr") -> Path:
    """Create a deterministic tesseract stub and return its directory.

    The stub understands pytesseract's invocation pattern:
    `tesseract <input> <outputbase> ...` and writes `<outputbase>.txt`.
    It also supports `tesseract --version`.
    """
    bin_dir = tmp_path / "fake-tesseract"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "tesseract_stub.py"
    script.write_text(
        (
            "import pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == '--version':\n"
            "    print('tesseract 5.0.0 stub')\n"
            "    raise SystemExit(0)\n"
            "out_base = None\n"
            "if len(args) >= 2:\n"
            "    out_base = args[1]\n"
            "text = " + repr(output_text) + "\n"
            "if out_base == 'stdout':\n"
            "    sys.stdout.write(text)\n"
            "else:\n"
            "    # pytesseract may pass output base without extension or may expect .txt\n"
            "    p = pathlib.Path(out_base)\n"
            "    # write both forms defensively\n"
            "    p.write_text(text, encoding='utf-8')\n"
            "    p2 = pathlib.Path(str(out_base) + '.txt')\n"
            "    p2.write_text(text, encoding='utf-8')\n"
            "raise SystemExit(0)\n"
        ),
        encoding="utf-8",
    )
    cmd = bin_dir / "tesseract.cmd"
    cmd.write_text(f'@echo off\r\n"{Path(sys.executable)}" "{script}" %*\r\n', encoding="utf-8")
    # Also provide a POSIX-style shim name for completeness.
    sh = bin_dir / "tesseract"
    sh.write_text(f'#!/bin/sh\n"{Path(sys.executable)}" "{script}" "$@"\n', encoding="utf-8")
    return bin_dir


def _sample_content(extractor: str, extension: str = "") -> tuple[str, str]:
    samples = {
        "plaintext": ("plain text sample", "plain text sample"),
        "json_text": (
            '{"name":"alpha","items":[1,2],"nested":{"ok":true}}',
            'name: "alpha"\nitems[0]: 1\nitems[1]: 2\nnested.ok: true',
        ),
        "yaml_text": (
            "name: alpha\nitems:\n  - 1\n  - 2\nnested:\n  ok: true\n",
            'name: "alpha"\nitems[0]: 1\nitems[1]: 2\nnested.ok: true',
        ),
        "xml_text": (
            "<root><name>alpha</name><item>1</item><item>2</item></root>",
            "alpha\n1\n2",
        ),
        "html_text": (
            "<html><body><h1>alpha</h1><p>item 1</p></body></html>",
            "alpha\nitem 1",
        ),
        "toml_text": ('name = "alpha"\nvalue = 1\n', 'name: "alpha"\nvalue: 1'),
        "ini_text": (
            "[section]\nname = alpha\nvalue = 1\n",
            "[section]\nname = alpha\nvalue = 1",
        ),
        "docx_text": (
            base64.b64encode(_build_docx(["alpha", "beta"])).decode("ascii"),
            "alpha\nbeta",
        ),
        "xlsx_text": (
            base64.b64encode(_build_xlsx([("Sheet1", [["alpha", "beta"]])])).decode("ascii"),
            "[Sheet1]\nalpha\tbeta",
        ),
        "pptx_text": (
            base64.b64encode(_build_pptx([["alpha", "beta"]])).decode("ascii"),
            "[slide 1]\nalpha\nbeta",
        ),
        "pdf_text": (
            base64.b64encode(_build_pdf(["alpha", "beta"])).decode("ascii"),
            "[page 1]\nalpha\n\n[page 2]\nbeta",
        ),
    }
    if extractor == "image_ocr":
        fmt = extension.lstrip(".") or "png"
        return (
            base64.b64encode(_build_image(fmt, text_hint="hello ocr")).decode("ascii"),
            "hello ocr",
        )
    return samples[extractor]


def test_every_supported_extension_is_accepted_uploaded_and_extracted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC1: every extension in the table is accepted, uploadable, and extractable."""
    # Image OCR uses a deterministic local tesseract stub (no OS tesseract required).
    tesseract_dir = _install_fake_tesseract(tmp_path, output_text="hello ocr")
    monkeypatch.setenv("PATH", str(tesseract_dir) + os.pathsep + os.environ.get("PATH", ""))

    service = Service(tmp_path / "ac1.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    catalog = client.get("/api/formats", headers=ORIGIN)
    assert catalog.status_code == 200, catalog.text
    accepted = set(catalog.json()["accepted_extensions"])

    for row in formats.SUPPORTED_FORMATS:
        ext = row.extension
        name = f"sample{ext}"
        assert ext.lstrip(".") in accepted, name
        content, expected = _sample_content(row.extractor, ext)
        uploaded = client.post(
            "/api/documents",
            json={
                "project_id": "project-a",
                "name": name,
                "content": content,
                "kind": "personal",
            },
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        doc_id = uploaded.json()["id"]
        assert service.process_next() is True, name
        stored = client.get(f"/api/documents/{doc_id}", headers=ORIGIN)
        assert stored.status_code == 200, f"{name}: {stored.text}"
        body = stored.json()
        assert body["status"] == "ready", f"{name}: {body}"
        with service.db() as db:
            row_db = db.execute("SELECT content FROM documents WHERE id=?", (doc_id,)).fetchone()
            assert row_db is not None
            extracted = str(row_db["content"])
            assert extracted == expected, f"{name}: {extracted!r} != {expected!r}"
            chunks = db.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
            ).fetchone()
            assert chunks is not None and int(chunks["c"]) >= 1, f"{name}: no chunks"
    service.close()


def test_xml_html_do_not_leak_tags_into_extracted_body(tmp_path: Path) -> None:
    """AC2: XML/HTML/HTM extraction returns text only, with no tags."""
    service = Service(tmp_path / "ac2.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    cases = {
        "sample.xml": "<root><secret>alpha</secret><item>beta</item></root>",
        "sample.html": "<html><body><h1>alpha</h1><p>beta</p></body></html>",
        "sample.htm": "<html><body><div>alpha</div><span>beta</span></body></html>",
    }
    for name, content in cases.items():
        uploaded = client.post(
            "/api/documents",
            json={"project_id": "project-a", "name": name, "content": content, "kind": "personal"},
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        doc_id = uploaded.json()["id"]
        assert service.process_next() is True, name
        with service.db() as db:
            row_db = db.execute(
                "SELECT content, status FROM documents WHERE id=?", (doc_id,)
            ).fetchone()
            assert row_db is not None
            assert row_db["status"] == "ready", f"{name}: {dict(row_db)}"
            extracted = str(row_db["content"])
            assert "alpha" in extracted
            assert "beta" in extracted
            for tag in (
                "<root",
                "<secret",
                "<item",
                "<html",
                "<body",
                "<h1",
                "<p",
                "<div",
                "<span",
                "</",
            ):
                assert tag not in extracted, f"{name}: tag leaked: {tag!r} in {extracted!r}"
    service.close()


def test_xml_external_entity_and_yaml_unsafe_load_fail_safely(tmp_path: Path) -> None:
    """AC3: dangerous XML/YAML payloads fail safely, not by executing/expanding."""
    service = Service(tmp_path / "ac3.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    # (a) External entity - defusedxml must not read external resources.
    xxe = (
        "<?xml version='1.0'?>"
        "<!DOCTYPE root [<!ENTITY ext SYSTEM 'file:///etc/passwd'>]>"
        "<root>&ext;</root>"
    )
    uploaded_xxe = client.post(
        "/api/documents",
        json={"project_id": "project-a", "name": "xxe.xml", "content": xxe, "kind": "personal"},
        headers=ORIGIN,
    )
    assert uploaded_xxe.status_code == 201, uploaded_xxe.text
    xxe_id = uploaded_xxe.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row_db = db.execute(
            "SELECT status, reason, content, failure_code FROM documents WHERE id=?", (xxe_id,)
        ).fetchone()
        assert row_db is not None
        # Safe failure or ignore: must not read external entity, must not index it.
        assert row_db["status"] in {"quarantined", "failed"}, dict(row_db)
        assert (
            str(row_db["failure_code"]).startswith("extraction_")
            or row_db["status"] == "quarantined"
        )
        chunks = db.execute("SELECT text FROM chunks WHERE document_id=?", (xxe_id,)).fetchall()
        assert chunks == []

    # (b) Arbitrary object YAML - yaml.safe_load must not construct objects.
    unsafe_yaml = "!!python/object/apply:os.system ['echo pwned']\n"
    uploaded_yaml = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "unsafe.yaml",
            "content": unsafe_yaml,
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert uploaded_yaml.status_code == 201, uploaded_yaml.text
    yaml_id = uploaded_yaml.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row_db = db.execute(
            "SELECT status, reason, content, failure_code FROM documents WHERE id=?", (yaml_id,)
        ).fetchone()
        assert row_db is not None
        assert row_db["status"] in {"quarantined", "failed"}, dict(row_db)
        assert (
            str(row_db["failure_code"]).startswith("extraction_")
            or row_db["status"] == "quarantined"
        )
        chunks = db.execute("SELECT text FROM chunks WHERE document_id=?", (yaml_id,)).fetchall()
        assert chunks == []

    service.close()


def test_extractors_use_defusedxml_and_safe_load_and_live_in_sandbox() -> None:
    """AC3/AC5: extractor sources show defusedxml + yaml.safe_load and live in sandbox."""
    xml_src = app.sandbox.EXTRACTOR_SOURCE["xml_text"]
    yaml_src = app.sandbox.EXTRACTOR_SOURCE["yaml_text"]
    assert "defusedxml" in xml_src
    assert "xml.etree.ElementTree" not in xml_src.replace("defusedxml.ElementTree", "")
    assert "yaml.safe_load" in yaml_src
    assert "yaml.load(" not in yaml_src.replace("yaml.safe_load(", "")

    for name in ["json_text", "yaml_text", "xml_text", "html_text", "toml_text", "ini_text"]:
        assert name in app.sandbox.EXTRACTOR_SOURCE
        src = app.sandbox.EXTRACTOR_SOURCE[name]
        assert "sys.stdin" in src
        assert "json.dumps" in src

    # AC5: main process must not import parser modules used by these extractors.
    import backend.app.formats as formats_mod
    import backend.app.service as service_mod

    for mod in (formats_mod, service_mod, app.sandbox):
        mod_vars = vars(mod)
        assert "defusedxml" not in mod_vars
        assert "yaml" not in mod_vars
        assert "tomllib" not in mod_vars
        assert "ElementTree" not in mod_vars


def test_plaintext_csv_md_behavior_unchanged(tmp_path: Path) -> None:
    """AC7: original .txt/.md/.csv behavior remains unchanged."""
    service = Service(tmp_path / "ac7.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)
    for name, content in [
        ("sample.txt", "plain text"),
        ("sample.md", "# title\n\nbody"),
        ("sample.csv", "a,b\n1,2\n"),
    ]:
        uploaded = client.post(
            "/api/documents",
            json={"project_id": "project-a", "name": name, "content": content, "kind": "personal"},
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        doc_id = uploaded.json()["id"]
        assert service.process_next() is True
        with service.db() as db:
            row_db = db.execute(
                "SELECT status, content FROM documents WHERE id=?", (doc_id,)
            ).fetchone()
            assert row_db is not None
            assert row_db["status"] == "ready", name
            assert str(row_db["content"]) == content, name
    service.close()


def test_empty_structured_containers_fail_safely(tmp_path: Path) -> None:
    """Empty JSON/YAML/TOML containers have no extractable text and must fail safely."""
    service = Service(tmp_path / "ac-empty.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    cases = [
        ("empty.json", "{}"),
        ("empty-array.json", "[]"),
        ("empty.yaml", "{}\n"),
        ("empty-array.yaml", "[]\n"),
        ("empty.toml", "# empty\n"),
    ]
    for name, content in cases:
        uploaded = client.post(
            "/api/documents",
            json={"project_id": "project-a", "name": name, "content": content, "kind": "personal"},
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        doc_id = uploaded.json()["id"]
        assert service.process_next() is True, name
        with service.db() as db:
            row_db = db.execute(
                "SELECT status, reason, failure_code, content FROM documents WHERE id=?",
                (doc_id,),
            ).fetchone()
            assert row_db is not None
            assert row_db["status"] in {"quarantined", "failed"}, f"{name}: {dict(row_db)}"
            assert (
                str(row_db["failure_code"]).startswith("extraction_")
                or row_db["status"] == "quarantined"
            ), f"{name}: {dict(row_db)}"
            chunks = db.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
            ).fetchone()
            assert chunks is not None and int(chunks["c"]) == 0, f"{name}: indexed empty container"
    service.close()


def test_header_only_ini_fails_safely(tmp_path: Path) -> None:
    """AC1/AC2: INI with no key-value pairs has no extractable text and must fail safely."""
    service = Service(tmp_path / "ac-ini-empty.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    cases = [
        ("header-only.ini", "[section]\n"),
        ("keys-absent.ini", "[a]\n[b]\n"),
    ]
    for name, content in cases:
        uploaded = client.post(
            "/api/documents",
            json={"project_id": "project-a", "name": name, "content": content, "kind": "personal"},
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        doc_id = uploaded.json()["id"]
        assert service.process_next() is True, name
        with service.db() as db:
            row_db = db.execute(
                "SELECT status, reason, failure_code, content FROM documents WHERE id=?",
                (doc_id,),
            ).fetchone()
            assert row_db is not None
            assert row_db["status"] in {"quarantined", "failed"}, f"{name}: {dict(row_db)}"
            assert (
                str(row_db["failure_code"]).startswith("extraction_")
                or row_db["status"] == "quarantined"
            ), f"{name}: {dict(row_db)}"
            chunks = db.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
            ).fetchone()
            assert chunks is not None and int(chunks["c"]) == 0, f"{name}: indexed empty container"
    service.close()


def test_keyed_ini_still_extracts(tmp_path: Path) -> None:
    """AC3: INI with key-value pairs remains readable after the empty-body guard."""
    service = Service(tmp_path / "ac-ini-keys.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    uploaded = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "keyed.ini",
            "content": "[s]\nk = v\n",
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert uploaded.status_code == 201, uploaded.text
    doc_id = uploaded.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row_db = db.execute(
            "SELECT status, content FROM documents WHERE id=?", (doc_id,)
        ).fetchone()
        assert row_db is not None
        assert row_db["status"] == "ready", dict(row_db)
        extracted = str(row_db["content"])
        assert "k" in extracted
        assert "v" in extracted
        chunks = db.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
        ).fetchone()
        assert chunks is not None and int(chunks["c"]) >= 1
    service.close()


def test_ooxml_office_formats_are_accepted_uploaded_and_extracted(tmp_path: Path) -> None:
    """AC1: .docx/.xlsx/.pptx are accepted by /api/formats, upload, and extraction."""
    service = Service(tmp_path / "ooxml.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    catalog = client.get("/api/formats", headers=ORIGIN)
    assert catalog.status_code == 200, catalog.text
    accepted = set(catalog.json()["accepted_extensions"])
    assert {"docx", "xlsx", "pptx"} <= accepted

    cases = [
        (
            "sample.docx",
            base64.b64encode(_build_docx(["hello docx"])).decode("ascii"),
            "hello docx",
        ),
        (
            "sample.xlsx",
            base64.b64encode(_build_xlsx([("S1", [["a", "b"]])])).decode("ascii"),
            "[S1]\na\tb",
        ),
        (
            "sample.pptx",
            base64.b64encode(_build_pptx([["slide text"]])).decode("ascii"),
            "[slide 1]\nslide text",
        ),
    ]
    for name, content, expected in cases:
        uploaded = client.post(
            "/api/documents",
            json={"project_id": "project-a", "name": name, "content": content, "kind": "personal"},
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        doc_id = uploaded.json()["id"]
        assert service.process_next() is True, name
        with service.db() as db:
            row_db = db.execute(
                "SELECT status, content, failure_code, reason FROM documents WHERE id=?",
                (doc_id,),
            ).fetchone()
            assert row_db is not None
            assert row_db["status"] == "ready", f"{name}: {dict(row_db)}"
            assert str(row_db["content"]) == expected, f"{name}: {row_db['content']!r}"
    service.close()


def test_xlsx_sheet_names_and_pptx_slide_numbers_appear(tmp_path: Path) -> None:
    """AC2: xlsx body includes sheet names; pptx includes slide numbers; multi items."""
    service = Service(tmp_path / "ooxml-multi.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    xlsx_bytes = _build_xlsx(
        [
            ("売上", [["Jan", "100"]]),
            ("経費", [["Feb", "200"], ["Mar", "300"]]),
        ]
    )
    pptx_bytes = _build_pptx([["First slide"], ["Second slide"], ["Third slide"]])

    uploads = [
        ("multi.xlsx", base64.b64encode(xlsx_bytes).decode("ascii")),
        ("multi.pptx", base64.b64encode(pptx_bytes).decode("ascii")),
    ]
    ids: dict[str, str] = {}
    for name, content in uploads:
        resp = client.post(
            "/api/documents",
            json={"project_id": "project-a", "name": name, "content": content, "kind": "personal"},
            headers=ORIGIN,
        )
        assert resp.status_code == 201, resp.text
        ids[name] = resp.json()["id"]
        assert service.process_next() is True

    with service.db() as db:
        xlsx_row = db.execute(
            "SELECT status, content FROM documents WHERE id=?", (ids["multi.xlsx"],)
        ).fetchone()
        pptx_row = db.execute(
            "SELECT status, content FROM documents WHERE id=?", (ids["multi.pptx"],)
        ).fetchone()
    assert xlsx_row is not None and xlsx_row["status"] == "ready", dict(xlsx_row or {})
    assert pptx_row is not None and pptx_row["status"] == "ready", dict(pptx_row or {})
    xlsx_body = str(xlsx_row["content"])
    pptx_body = str(pptx_row["content"])
    assert "[売上]" in xlsx_body
    assert "[経費]" in xlsx_body
    assert "Jan" in xlsx_body and "Feb" in xlsx_body and "Mar" in xlsx_body
    assert "[slide 1]" in pptx_body
    assert "[slide 2]" in pptx_body
    assert "[slide 3]" in pptx_body
    assert "First slide" in pptx_body and "Third slide" in pptx_body
    service.close()


def test_xlsx_shared_strings_are_resolved(tmp_path: Path) -> None:
    """AC2/coverage: xlsx sharedStrings cell values are resolved into extracted text."""
    service = Service(tmp_path / "ooxml-ss.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    # Build xlsx with sharedStrings.xml and t="s" cell references.
    strings = ["共有A", "共有B"]
    sst = "".join(f"<si><t>{v}</t></si>" for v in strings)
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"{sst}</sst>"
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c></row>'
        "</sheetData></worksheet>"
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="共有シート" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        zf.writestr("xl/sharedStrings.xml", sst_xml)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
    payload = base64.b64encode(buf.getvalue()).decode("ascii")

    resp = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "shared.xlsx",
            "content": payload,
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert resp.status_code == 201, resp.text
    doc_id = resp.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row_db = db.execute(
            "SELECT status, content FROM documents WHERE id=?", (doc_id,)
        ).fetchone()
        assert row_db is not None and row_db["status"] == "ready", dict(row_db or {})
        body = str(row_db["content"])
        assert "[共有シート]" in body
        assert "共有A" in body
        assert "共有B" in body
    service.close()


def test_ooxml_zip_bomb_fails_safely(tmp_path: Path) -> None:
    """AC3: oversized OOXML (well-formed XML) fails safely with a reason, no process death."""
    service = Service(tmp_path / "ooxml-bomb.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    # Build a well-formed OOXML zip whose document.xml uncompressed size exceeds the
    # extractor's guard limit. This distinguishes size-guard behavior from XML parse failure.
    over_limit = app.sandbox.OOXML_MAX_UNCOMPRESSED_BYTES + 1024
    big_text = "A" * over_limit
    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{big_text}</w:t></w:r></w:p></w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", document_xml)
    bomb = base64.b64encode(buf.getvalue()).decode("ascii")

    resp = client.post(
        "/api/documents",
        json={"project_id": "project-a", "name": "bomb.docx", "content": bomb, "kind": "personal"},
        headers=ORIGIN,
    )
    assert resp.status_code == 201, resp.text
    doc_id = resp.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row_db = db.execute(
            "SELECT status, reason, failure_code, content FROM documents WHERE id=?",
            (doc_id,),
        ).fetchone()
        assert row_db is not None
        assert row_db["status"] in {"quarantined", "failed"}, dict(row_db)
        assert (
            str(row_db["failure_code"]).startswith("extraction_")
            or row_db["status"] == "quarantined"
        )
        chunks = db.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
        ).fetchone()
        assert chunks is not None and int(chunks["c"]) == 0
    service.close()


def test_ooxml_xxe_does_not_read_external(tmp_path: Path) -> None:
    """AC4: defusedxml is used; external entity in document.xml is not read."""
    service = Service(tmp_path / "ooxml-xxe.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    xxe_xml = (
        '<?xml version="1.0"?>'
        '<!DOCTYPE w:document [<!ENTITY ext SYSTEM "file:///etc/passwd">]>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>&ext;</w:t></w:r></w:p></w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", xxe_xml)
    payload = base64.b64encode(buf.getvalue()).decode("ascii")

    resp = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "xxe.docx",
            "content": payload,
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert resp.status_code == 201, resp.text
    doc_id = resp.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row_db = db.execute(
            "SELECT status, reason, failure_code, content FROM documents WHERE id=?",
            (doc_id,),
        ).fetchone()
        assert row_db is not None
        assert row_db["status"] in {"quarantined", "failed"}, dict(row_db)
        extracted = str(row_db["content"] or "")
        assert "root:" not in extracted.lower()
        chunks = db.execute("SELECT text FROM chunks WHERE document_id=?", (doc_id,)).fetchall()
        assert all("root:" not in str(c["text"]).lower() for c in chunks)
    service.close()


def test_ooxml_extractors_are_in_sandbox_and_use_defusedxml() -> None:
    """AC4/AC6: new extractors live in EXTRACTOR_SOURCE and use defusedxml + stdin.buffer."""
    for name in ["docx_text", "xlsx_text", "pptx_text"]:
        assert name in app.sandbox.EXTRACTOR_SOURCE
        src = app.sandbox.EXTRACTOR_SOURCE[name]
        assert "defusedxml" in src
        assert "xml.etree.ElementTree" not in src.replace("defusedxml.ElementTree", "")
        assert "sys.stdin.buffer.read()" in src
        assert "zipfile" in src or "open_zip" in src
    assert app.sandbox.OOXML_MAX_UNCOMPRESSED_BYTES == 32 * 1024 * 1024
    assert app.sandbox.OOXML_MAX_MEMBERS == 512


def test_pdf_text_layer_extracts_all_pages_with_page_markers(tmp_path: Path) -> None:
    """AC1: multi-page text PDF yields all page text with page markers."""
    service = Service(tmp_path / "pdf-pages.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    payload = base64.b64encode(_build_pdf(["first page text", "second page text"])).decode("ascii")
    uploaded = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "report.pdf",
            "content": payload,
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert uploaded.status_code == 201, uploaded.text
    doc_id = uploaded.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row = db.execute(
            "SELECT status, content, failure_code FROM documents WHERE id=?", (doc_id,)
        ).fetchone()
        assert row is not None
        assert row["status"] == "ready", dict(row)
        body = str(row["content"])
        assert "[page 1]" in body
        assert "[page 2]" in body
        assert "first page text" in body
        assert "second page text" in body
        assert body.index("[page 1]") < body.index("first page text") < body.index("[page 2]")
        chunks = db.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
        ).fetchone()
        assert chunks is not None and int(chunks["c"]) >= 1
    service.close()


def test_pdf_without_extractable_text_is_quarantined_not_ready(tmp_path: Path) -> None:
    """AC2: image-only/blank PDF with no text layer is not treated as ready."""
    service = Service(tmp_path / "pdf-empty.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)  # no text content
    buf = io.BytesIO()
    writer.write(buf)
    payload = base64.b64encode(buf.getvalue()).decode("ascii")

    uploaded = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "scan.pdf",
            "content": payload,
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert uploaded.status_code == 201, uploaded.text
    doc_id = uploaded.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row = db.execute(
            "SELECT status, reason, failure_code, content FROM documents WHERE id=?",
            (doc_id,),
        ).fetchone()
        assert row is not None
        assert row["status"] in {"quarantined", "failed"}, dict(row)
        assert str(row["failure_code"]).startswith("extraction_") or row["status"] == "quarantined"
        chunks = db.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
        ).fetchone()
        assert chunks is not None and int(chunks["c"]) == 0
    service.close()


def test_pdf_corrupted_and_encrypted_fail_safely(tmp_path: Path) -> None:
    """AC3: corrupted/encrypted PDFs fail safely and are quarantined, not crashing."""
    service = Service(tmp_path / "pdf-bad.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    from pypdf import PdfWriter

    # Encrypted PDF (password-protected) built dynamically.
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("secret-password")
    enc_buf = io.BytesIO()
    writer.write(enc_buf)
    encrypted_payload = base64.b64encode(enc_buf.getvalue()).decode("ascii")

    cases = [
        (
            "broken.pdf",
            base64.b64encode(b"%PDF-1.4\n%garbage-not-a-real-pdf").decode("ascii"),
        ),
        ("encrypted.pdf", encrypted_payload),
    ]
    for name, payload in cases:
        uploaded = client.post(
            "/api/documents",
            json={
                "project_id": "project-a",
                "name": name,
                "content": payload,
                "kind": "personal",
            },
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        doc_id = uploaded.json()["id"]
        assert service.process_next() is True, name
        with service.db() as db:
            row = db.execute(
                "SELECT status, reason, failure_code, content FROM documents WHERE id=?",
                (doc_id,),
            ).fetchone()
            assert row is not None
            assert row["status"] in {"quarantined", "failed"}, f"{name}: {dict(row)}"
            assert (
                str(row["failure_code"]).startswith("extraction_") or row["status"] == "quarantined"
            ), f"{name}: {dict(row)}"
            assert str(row["reason"] or ""), f"{name}: missing reason"
            chunks = db.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
            ).fetchone()
            assert chunks is not None and int(chunks["c"]) == 0, f"{name}: indexed bad pdf"
    service.close()


def test_pdf_extractor_source_uses_pypdf_in_sandbox_only() -> None:
    """AC4: pdf extractor is declared in sandbox source and uses pypdf in child process."""
    assert "pdf_text" in app.sandbox.EXTRACTOR_SOURCE
    src = app.sandbox.EXTRACTOR_SOURCE["pdf_text"]
    assert "pypdf" in src
    assert "sys.stdin.buffer.read()" in src
    assert "json.dumps" in src

    import backend.app.formats as formats_mod
    import backend.app.service as service_mod

    for mod in (formats_mod, service_mod, app.sandbox):
        mod_vars = vars(mod)
        assert "pypdf" not in mod_vars
        assert "PdfReader" not in mod_vars


def test_image_formats_are_registered_with_10mib_and_image_ocr() -> None:
    """AC1: 5 image extensions are accepted with kind=image, max_bytes=10MiB, image_ocr."""
    expected = [".png", ".jpg", ".jpeg", ".gif", ".webp"]
    rows = {row.extension: row for row in formats.SUPPORTED_FORMATS}
    for ext in expected:
        assert ext in rows, ext
        row = rows[ext]
        assert row.kind == "image"
        assert row.max_bytes == 10485760
        assert row.extractor == "image_ocr"
    # Acceptance and over-limit refusal are decided from the same table rows.
    for ext in expected:
        accepted = formats.format_for(f"sample{ext}")
        assert accepted is not None
        assert accepted.max_bytes == 10485760
        assert accepted.max_bytes < 10485761


def test_image_ocr_fails_closed_when_tesseract_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC2: missing tesseract binary yields explicit tesseract_not_installed failure (no skip)."""
    # Force "tesseract not found" deterministically: empty PATH and no explicit cmd.
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("LOCUS_TESSERACT_CMD", raising=False)

    service = Service(tmp_path / "ocr-missing.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    png_bytes = _build_image("png", text_hint="hi")
    uploaded = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "photo.png",
            "content": base64.b64encode(png_bytes).decode("ascii"),
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert uploaded.status_code == 201, uploaded.text
    doc_id = uploaded.json()["id"]
    assert service.process_next() is True

    with service.db() as db:
        row = db.execute(
            "SELECT status, reason, failure_code, content FROM documents WHERE id=?",
            (doc_id,),
        ).fetchone()
        assert row is not None
        assert row["status"] in {"quarantined", "failed"}, dict(row)
        assert row["status"] != "ready"
        reason = str(row["reason"] or "")
        code = str(row["failure_code"] or "")
        assert "tesseract_not_installed" in reason or "tesseract_not_installed" in code
        assert "tesseract" in reason.lower()
        # Must not silently become empty-body ready content.
        assert str(row["content"] or "") != "hello ocr"
        chunks = db.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
        ).fetchone()
        assert chunks is not None and int(chunks["c"]) == 0
    service.close()


def test_image_ocr_extracts_text_for_all_image_formats_and_rejects_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3: 5 image formats extract via deterministic tesseract stub; empty OCR is quarantined."""
    tesseract_dir = _install_fake_tesseract(tmp_path, output_text="hello ocr")
    monkeypatch.setenv("PATH", str(tesseract_dir) + os.pathsep + os.environ.get("PATH", ""))

    service = Service(tmp_path / "ocr-ok.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    # (a) Text returned -> ready, searchable/citable.
    ready_ids: list[str] = []
    for ext in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        name = f"ocr{ext}"
        payload = base64.b64encode(_build_image(ext.lstrip("."), text_hint="img")).decode("ascii")
        uploaded = client.post(
            "/api/documents",
            json={"project_id": "project-a", "name": name, "content": payload, "kind": "personal"},
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        ready_ids.append(uploaded.json()["id"])
        assert service.process_next() is True, name

    with service.db() as db:
        for doc_id in ready_ids:
            row = db.execute(
                "SELECT status, content, name, failure_code FROM documents WHERE id=?",
                (doc_id,),
            ).fetchone()
            assert row is not None
            assert row["status"] == "ready", dict(row)
            assert str(row["content"]).strip() == "hello ocr"
            chunks = db.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
            ).fetchone()
            assert chunks is not None and int(chunks["c"]) >= 1

    # Search/citation path: answer must reference an indexed chunk from an image doc.
    conv = client.post("/api/conversations", json={"project_id": "project-a"}, headers=ORIGIN)
    assert conv.status_code == 201, conv.text
    conversation_id = conv.json()["id"]
    asked = client.post(
        f"/api/conversations/{conversation_id}/messages",
        json={"text": "hello", "scope": "personal", "attachment_ids": []},
        headers=ORIGIN,
    )
    assert asked.status_code == 200, asked.text
    answer = asked.json()
    assert answer["citations"], answer
    cited_ids = {c["document_id"] for c in answer["citations"]}
    assert cited_ids & set(ready_ids)

    # (b) Whitespace-only OCR output -> fail/quarantine (not ready).
    empty_dir = _install_fake_tesseract(tmp_path / "empty", output_text="   \n\t  ")
    monkeypatch.setenv("PATH", str(empty_dir) + os.pathsep + os.environ.get("PATH", ""))
    blank = client.post(
        "/api/documents",
        json={
            "project_id": "project-a",
            "name": "blank.png",
            "content": base64.b64encode(_build_image("png", text_hint="x")).decode("ascii"),
            "kind": "personal",
        },
        headers=ORIGIN,
    )
    assert blank.status_code == 201, blank.text
    blank_id = blank.json()["id"]
    assert service.process_next() is True
    with service.db() as db:
        row = db.execute(
            "SELECT status, failure_code, reason FROM documents WHERE id=?",
            (blank_id,),
        ).fetchone()
        assert row is not None
        assert row["status"] in {"quarantined", "failed"}, dict(row)
        assert row["status"] != "ready"
        chunks = db.execute(
            "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (blank_id,)
        ).fetchone()
        assert chunks is not None and int(chunks["c"]) == 0
    service.close()


def test_broken_or_disguised_images_fail_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC4: non-image bytes with image extension fail safely (quarantined), no crash."""
    tesseract_dir = _install_fake_tesseract(tmp_path, output_text="should not be used")
    monkeypatch.setenv("PATH", str(tesseract_dir) + os.pathsep + os.environ.get("PATH", ""))

    service = Service(tmp_path / "ocr-bad.sqlite3", scanner=_CleanScanner())
    service.provision("alice", "Temporary-password-02!")
    service.create_project("org-a", "project-a", "研究プロジェクト")
    service.assign("alice", "project-a", "researcher")
    client = client_for(service)
    login(client)

    bad_payload = base64.b64encode(b"this is not an image at all").decode("ascii")
    for ext in (".png", ".jpg", ".gif"):
        name = f"fake{ext}"
        uploaded = client.post(
            "/api/documents",
            json={
                "project_id": "project-a",
                "name": name,
                "content": bad_payload,
                "kind": "personal",
            },
            headers=ORIGIN,
        )
        assert uploaded.status_code == 201, f"{name}: {uploaded.text}"
        doc_id = uploaded.json()["id"]
        assert service.process_next() is True, name
        with service.db() as db:
            row = db.execute(
                "SELECT status, reason, failure_code, content FROM documents WHERE id=?",
                (doc_id,),
            ).fetchone()
            assert row is not None
            assert row["status"] in {"quarantined", "failed"}, f"{name}: {dict(row)}"
            assert str(row["reason"] or ""), f"{name}: missing reason"
            chunks = db.execute(
                "SELECT COUNT(*) AS c FROM chunks WHERE document_id=?", (doc_id,)
            ).fetchone()
            assert chunks is not None and int(chunks["c"]) == 0
    service.close()
