# -*- coding: utf-8 -*-
"""Pruebas unitarias y de interfaz con datos 100 % sintéticos (sin sesión real ni datos/)."""

from __future__ import annotations

import importlib.util
import io
import json
import py_compile
import sys
import tempfile
import threading
from datetime import date
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for fname in ("gphotos_deduper.py", "1_escanear.py", "2_revisar_y_borrar.py"):
    py_compile.compile(str(ROOT / fname), doraise=True)

import gphotos_deduper as g  # noqa: E402


def test_parse_panel_and_location() -> None:
    raw = "\n".join(
        [
            "Añadir una descripción",
            "Álbumes",
            "Viaje ficticio",
            "999 elementos  ·  1 ene – 9 ene",
            "Detalles",
            "3 ene",
            "vie, 17:15",
            "GMT+01:00",
            "Arashi Vision Insta360 Ace Pro 2",
            "ƒ/2,6",
            "1/497",
            "3,54 mm",
            "ISO100",
            "IMG_20990103_171500_001.jpg",
            "50,3 MP",
            "8192 × 6144",
            "Subida desde un dispositivo iOS",
            "Con copia de seguridad (6,2 MB)",
            "Calidad original. Más información",
            "Otro",
            "IMG_20990103_170000_999.jpg",
            "Información de la IA",
            "Crédito: Apple Photos Clean Up",
            "Tipo de fuente digital: Editada con IA generativa",
            "Los metadatos se pueden modificar. Más información",
            "Madrid, España",
            "Ubicación estimada -",
            "Más información",
        ]
    )
    dl = "\n".join(raw.split("\n")[5:])
    meta = g.parse_panel_payload(
        "https://photos.google.com/photo/AF1QipFAKE000000000001",
        {"rawText": raw, "detailsText": dl, "thumbUrl": "https://example.com/a=w240-h180-c"},
    )
    assert meta["filename"] == "IMG_20990103_171500_001.jpg"
    assert meta["date_text"] == "3 ene" and meta["time_text"] == "vie, 17:15"
    assert meta["size_display"] == "6,2 MB"
    assert meta["exif_signature"] == "ƒ/2,6 · 1/497 · 3,54 mm · ISO100"
    assert meta["alt_filename"] == "IMG_20990103_170000_999.jpg"
    assert "Clean Up" in meta["edit_note"]
    assert meta["location"] == "Madrid, España (estimada)"


def test_flexible_date() -> None:
    ref = date(2026, 12, 14)
    assert g.parse_flexible_date("2026-11-20", ref_today=ref) == date(2026, 11, 20)
    assert g.parse_flexible_date("20/11/2026", ref_today=ref) == date(2026, 11, 20)
    assert g.parse_flexible_date("20 nov", ref_today=ref) == date(2026, 11, 20)
    assert g.parse_flexible_date("ayer", ref_today=ref) == date(2026, 12, 13)


def test_dhash_and_cross_name_grouping() -> None:
    im1 = Image.new("RGB", (400, 300), (20, 40, 120))
    ImageDraw.Draw(im1).rectangle([50, 50, 350, 250], fill=(240, 200, 50))
    b1 = io.BytesIO()
    im1.save(b1, format="JPEG")
    h1, du1 = g.compute_dhash_and_data_url(b1.getvalue())

    im2 = Image.new("RGB", (400, 300), (230, 230, 230))
    ImageDraw.Draw(im2).ellipse([10, 180, 140, 290], fill=(10, 10, 10))
    b2 = io.BytesIO()
    im2.save(b2, format="JPEG")
    h2, _ = g.compute_dhash_and_data_url(b2.getvalue())

    assert du1.startswith("data:image/jpeg;base64,")
    assert g.hamming_distance_hex(h1, h2) > 14

    items = [
        {
            "photo_id": "VID_ORIG",
            "filename": "VID_20261130_133030_047_02_13.mp4",
            "normalized_filename": "vid_20261130_133030_047_02_13.mp4",
            "date_text": "30 nov",
            "time_text": "lun, 7:30",
            "size_bytes": 155_000_000,
            "size_display": "147,8 MB",
            "pixels": 4085760,
            "visual_dhash": h1,
            "scan_index": 1,
        },
        {
            "photo_id": "TEMP_COPY",
            "filename": "temp_video_1797099645095.mp4",
            "normalized_filename": "temp_video_1797099645095.mp4",
            "date_text": "30 nov",
            "time_text": "lun, 7:30",
            "size_bytes": 150_500_000,
            "size_display": "143,5 MB",
            "pixels": 4085760,
            "visual_dhash": h1,
            "scan_index": 2,
        },
        {
            "photo_id": "ED_RAW",
            "filename": "IMG_20261127_180932_634.jpg",
            "normalized_filename": "img_20261127_180932_634.jpg",
            "date_text": "27 nov",
            "time_text": "vie, 17:15",
            "size_bytes": 7_400_000,
            "pixels": 50331648,
            "exif_signature": "ƒ/2,6 · 1/497 · ISO100",
            "visual_dhash": h1,
            "scan_index": 3,
        },
        {
            "photo_id": "ED_CLEANUP",
            "filename": "IMG_20261127_180932_634.jpg",
            "normalized_filename": "img_20261127_180932_634.jpg",
            "date_text": "27 nov",
            "time_text": "vie, 17:15",
            "size_bytes": 6_200_000,
            "pixels": 50331648,
            "exif_signature": "ƒ/2,6 · 1/497 · ISO100",
            "edit_note": "Crédito: Apple Photos Clean Up",
            "visual_dhash": h1,
            "scan_index": 4,
        },
    ]
    groups = g.analyze_duplicates(items)
    assert len(groups) == 2
    by_keep = {gr["keep"]["photo_id"]: gr for gr in groups}
    assert "VID_ORIG" in by_keep
    assert by_keep["VID_ORIG"]["duplicates"][0]["photo_id"] == "TEMP_COPY"
    assert "ED_CLEANUP" in by_keep
    assert by_keep["ED_CLEANUP"]["duplicates"][0]["photo_id"] == "ED_RAW"


def test_panel_ui_and_js_selector() -> None:
    spec = importlib.util.spec_from_file_location("revisar", ROOT / "2_revisar_y_borrar.py")
    rev = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(rev)

    tmp = Path(tempfile.mkdtemp())
    rev.SCAN_JSON_PATH = tmp / "escaneo.json"
    rev.CSV_REPORT_PATH = tmp / "informe.csv"
    rev.SCAN_JSON_PATH.write_text(
        json.dumps(
            {
                "scan_version": 2,
                "scan_date": "01/01/2099 10:00",
                "search_query": "Prueba",
                "reached_end": True,
                "items": [
                    {
                        "photo_id": "P1",
                        "filename": "A.jpg",
                        "normalized_filename": "a.jpg",
                        "date_text": "1 ene",
                        "time_text": "10:00",
                        "size_bytes": 5_000_000,
                        "size_display": "4,8 MB",
                        "pixels": 12_000_000,
                        "location": "Madrid, España",
                        "scan_index": 1,
                    },
                    {
                        "photo_id": "P2",
                        "filename": "A.jpg",
                        "normalized_filename": "a.jpg",
                        "date_text": "1 ene",
                        "time_text": "10:00",
                        "size_bytes": 5_000_000,
                        "size_display": "4,8 MB",
                        "pixels": 12_000_000,
                        "location": "",
                        "scan_index": 2,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    port = g.find_free_local_port(18777)
    srv = ThreadingHTTPServer(("127.0.0.1", port), rev.LocalReviewHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    errors: list[str] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 1200, "height": 720})
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{port}/")
            page.wait_for_selector(".group-card")

            row0_id = page.locator(".item-row").nth(0).get_attribute("id")
            page.locator(".item-row").nth(1).get_by_role("button", name="Conservar esta").click()
            assert page.locator(".item-row").nth(0).get_attribute("id") == row0_id
            assert "is-selected-trash" in (page.locator(".item-row").nth(0).get_attribute("class") or "")

            page.locator(".group-card").first.get_by_role("button", name="Conservar todas").click()
            assert page.locator("input[type='checkbox']:checked").count() == 0

            csv_resp = page.request.get(f"http://127.0.0.1:{port}/api/csv")
            assert csv_resp.ok
            assert "Ubicacion" in csv_resp.body().decode("utf-8-sig").splitlines()[0]
            browser.close()
    finally:
        srv.shutdown()

    assert not errors, errors


if __name__ == "__main__":
    test_parse_panel_and_location()
    test_flexible_date()
    test_dhash_and_cross_name_grouping()
    test_panel_ui_and_js_selector()
    print("[OK] All synthetic tests passed")
