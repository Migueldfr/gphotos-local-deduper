# -*- coding: utf-8 -*-
"""
Paso 2: Panel visual 100 % local (http://127.0.0.1:8765) para revisar duplicados en bloque
y mover automáticamente a la papelera de Google Fotos solo los archivos aprobados.
"""

from __future__ import annotations

import csv
import json
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright

from gphotos_deduper import (
    CSV_REPORT_PATH,
    DATA_DIR,
    DEFAULT_CDP_PORT,
    DELETE_LOG_PATH,
    SCAN_JSON_PATH,
    analyze_duplicates,
    configure_utf8_console,
    ensure_local_browser_open,
    find_free_local_port,
    move_single_approved_photo_to_trash,
)

JOB_LOCK = threading.Lock()
JOB_STATE: dict[str, Any] = {
    "running": False,
    "stop_requested": False,
    "total": 0,
    "completed": 0,
    "succeeded": 0,
    "failed": 0,
    "current_filename": "",
    "results": {},  # photo_id -> {ok, status, detail}
    "error": "",
    "finished_at": "",
}


def load_scan_payload() -> dict[str, Any]:
    """Carga el último escaneo guardado y recalcula los grupos de duplicados activos."""
    if not SCAN_JSON_PATH.is_file():
        return {
            "has_scan": False,
            "scan_date": "",
            "search_query": "Todas las fotos",
            "total_scanned": 0,
            "reached_end": False,
            "unidentified_count": 0,
            "groups": [],
        }

    raw = json.loads(SCAN_JSON_PATH.read_text(encoding="utf-8"))
    all_items: list[dict[str, Any]] = raw.get("items", [])
    active_items = [it for it in all_items if not it.get("trashed")]
    unidentified = sum(1 for it in active_items if not it.get("filename"))
    groups = analyze_duplicates(active_items)

    return {
        "has_scan": True,
        "legacy_scan": int(raw.get("scan_version") or 1) < 2,
        "scan_date": raw.get("scan_date", ""),
        "search_query": raw.get("search_query", "Todas las fotos"),
        "total_scanned": len(all_items),
        "active_items_count": len(active_items),
        "trashed_previously_count": len(all_items) - len(active_items),
        "reached_end": bool(raw.get("reached_end", False)),
        "unidentified_count": unidentified,
        "groups": groups,
    }


def mark_item_trashed_in_storage(photo_id: str, filename: str, detail: str) -> None:
    """Marca un photo_id como enviado a la papelera en el JSON local y guarda auditoría."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if SCAN_JSON_PATH.is_file():
        try:
            data = json.loads(SCAN_JSON_PATH.read_text(encoding="utf-8"))
            for it in data.get("items", []):
                if it.get("photo_id") == photo_id:
                    it["trashed"] = True
                    it["trashed_at"] = datetime.now().isoformat(timespec="seconds")
            SCAN_JSON_PATH.write_text(
                json.dumps(data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    history: list[dict[str, Any]] = []
    if DELETE_LOG_PATH.is_file():
        try:
            history = json.loads(DELETE_LOG_PATH.read_text(encoding="utf-8"))
        except Exception:
            history = []

    history.append(
        {
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "photo_id": photo_id,
            "filename": filename,
            "canonical_url": f"https://photos.google.com/photo/{photo_id}",
            "detail": detail,
        }
    )
    DELETE_LOG_PATH.write_text(
        json.dumps(history, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def export_duplicates_csv(groups: list[dict[str, Any]]) -> None:
    """Exporta un CSV compatible con Excel en español (UTF-8 con BOM y separador ';')."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with CSV_REPORT_PATH.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(
            [
                "Grupo",
                "Tipo",
                "Accion_Sugerida",
                "Nombre_Archivo",
                "Fecha_Hora",
                "Resolucion",
                "Tamano",
                "Calidad_Camara",
                "EXIF",
                "Ubicacion",
                "Otro_Nombre",
                "Edicion",
                "Enlace_Google_Fotos",
            ]
        )
        for grp in groups:
            keep = grp["keep"]
            writer.writerow(
                [
                    grp["normalized_filename"],
                    grp["group_label"],
                    "CONSERVAR",
                    keep.get("filename", ""),
                    keep.get("datetime_display", ""),
                    keep.get("resolution", ""),
                    keep.get("size_display", ""),
                    f"{keep.get('camera', '')} {keep.get('quality', '')}".strip(),
                    keep.get("exif_signature", ""),
                    keep.get("location", ""),
                    keep.get("alt_filename", ""),
                    keep.get("edit_note", ""),
                    keep.get("canonical_url", ""),
                ]
            )
            for dup in grp["duplicates"]:
                sugerencia = "MOVER A PAPELERA" if dup.get("default_trash") else "REVISAR A MANO"
                writer.writerow(
                    [
                        grp["normalized_filename"],
                        grp["group_label"],
                        sugerencia,
                        dup.get("filename", ""),
                        dup.get("datetime_display", ""),
                        dup.get("resolution", ""),
                        dup.get("size_display", ""),
                        f"{dup.get('camera', '')} {dup.get('quality', '')}".strip(),
                        dup.get("exif_signature", ""),
                        dup.get("location", ""),
                        dup.get("alt_filename", ""),
                        dup.get("edit_note", ""),
                        dup.get("canonical_url", ""),
                    ]
                )


def batch_trash_worker(approved_items: list[dict[str, Any]], cdp_port: int = DEFAULT_CDP_PORT) -> None:
    """Hilo local que mueve a la papelera los duplicados aprobados verificando antes su nombre."""
    try:
        endpoint = ensure_local_browser_open(
            start_url="https://photos.google.com/",
            port=cdp_port,
        )
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(endpoint)
            if not browser.contexts:
                raise RuntimeError("No se encontró contexto activo en Chrome.")
            context = browser.contexts[0]

            # Usa una pestaña dedicada para no perder el estado si había otra abierta
            work_page = context.new_page()
            try:
                for item in approved_items:
                    with JOB_LOCK:
                        if JOB_STATE["stop_requested"]:
                            break
                        JOB_STATE["current_filename"] = item.get("filename", "")

                    pid = (item.get("photo_id") or "").strip()
                    url = (item.get("url") or "").strip()
                    fname = (item.get("filename") or "").strip()

                    res = move_single_approved_photo_to_trash(
                        page=work_page,
                        photo_id=pid,
                        fallback_url=url,
                        expected_filename=fname,
                    )

                    if res.get("ok"):
                        mark_item_trashed_in_storage(pid, fname, res.get("detail", ""))

                    with JOB_LOCK:
                        JOB_STATE["results"][pid] = res
                        JOB_STATE["completed"] += 1
                        if res.get("ok"):
                            JOB_STATE["succeeded"] += 1
                        else:
                            JOB_STATE["failed"] += 1

                    time.sleep(0.6)
            finally:
                try:
                    work_page.close()
                except Exception:
                    pass
    except Exception as exc:
        with JOB_LOCK:
            JOB_STATE["error"] = str(exc)
    finally:
        with JOB_LOCK:
            JOB_STATE["running"] = False
            JOB_STATE["current_filename"] = ""
            JOB_STATE["finished_at"] = datetime.now().strftime("%H:%M:%S")


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Revisión Local de Duplicados — Google Fotos</title>
  <style>
    :root {
      --bg: #f4f6f9;
      --surface: #ffffff;
      --surface-alt: #f8fafc;
      --border: #dce2ec;
      --text: #0f172a;
      --text-muted: #475569;
      --primary: #1d4ed8;
      --primary-hover: #1e40af;
      --danger: #dc2626;
      --danger-hover: #b91c1c;
      --danger-soft: #fef2f2;
      --keep-bg: #ecfdf5;
      --keep-border: #10b981;
      --keep-text: #065f46;
      --warn-bg: #fffbeb;
      --warn-border: #f59e0b;
      --warn-text: #92400e;
      --badge-exact-bg: #dbeafe;
      --badge-exact-text: #1e40af;
      --badge-qual-bg: #e0e7ff;
      --badge-qual-text: #3730a3;
      --shadow: 0 1px 3px rgba(15, 23, 42, 0.08);
    }

    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0b1120;
        --surface: #131c2e;
        --surface-alt: #19243a;
        --border: #28354f;
        --text: #f1f5f9;
        --text-muted: #94a3b8;
        --primary: #3b82f6;
        --primary-hover: #2563eb;
        --danger: #ef4444;
        --danger-hover: #dc2626;
        --danger-soft: rgba(239, 68, 68, 0.12);
        --keep-bg: rgba(16, 185, 129, 0.14);
        --keep-border: #10b981;
        --keep-text: #6ee7b7;
        --warn-bg: rgba(245, 158, 11, 0.15);
        --warn-border: #f59e0b;
        --warn-text: #fcd34d;
        --badge-exact-bg: rgba(59, 130, 246, 0.2);
        --badge-exact-text: #93c5fd;
        --badge-qual-bg: rgba(99, 102, 241, 0.22);
        --badge-qual-text: #c7d2fe;
        --shadow: 0 2px 8px rgba(0, 0, 0, 0.35);
      }
    }

    * { box-sizing: border-box; }

    body {
      margin: 0;
      padding-bottom: 100px;
      font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      background: var(--bg, #f4f6f9);
      color: var(--text, #0f172a);
      font-variant-numeric: tabular-nums;
      line-height: 1.45;
    }

    .app-container {
      max-width: 1120px;
      margin: 0 auto;
      padding: 24px 18px;
    }

    .top-header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      margin-bottom: 18px;
    }

    .top-header h1 {
      margin: 0 0 4px 0;
      font-size: 1.45rem;
    }

    .privacy-pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 0.83rem;
      font-weight: 600;
      background: var(--keep-bg, #ecfdf5);
      color: var(--keep-text, #065f46);
      border: 1px solid var(--keep-border, #10b981);
    }

    .stats-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 12px;
      margin-bottom: 18px;
    }

    .stat-card {
      background: var(--surface, #ffffff);
      border: 1px solid var(--border, #dce2ec);
      border-radius: 10px;
      padding: 14px 16px;
      box-shadow: var(--shadow);
    }

    .stat-label {
      font-size: 0.82rem;
      color: var(--text-muted, #475569);
      margin-bottom: 4px;
    }

    .stat-value {
      font-size: 1.5rem;
      font-weight: 700;
    }

    .toolbar {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      background: var(--surface, #ffffff);
      border: 1px solid var(--border, #dce2ec);
      border-radius: 10px;
      padding: 12px 14px;
      margin-bottom: 18px;
      box-shadow: var(--shadow);
    }

    .toolbar input[type="search"] {
      flex: 1 1 220px;
      padding: 8px 12px;
      border-radius: 7px;
      border: 1px solid var(--border, #dce2ec);
      background: var(--surface-alt, #f8fafc);
      color: var(--text, #0f172a);
      font-size: 0.92rem;
    }

    button, .btn-link {
      cursor: pointer;
      border-radius: 7px;
      border: 1px solid var(--border, #dce2ec);
      background: var(--surface-alt, #f8fafc);
      color: var(--text, #0f172a);
      padding: 8px 13px;
      font-size: 0.88rem;
      font-weight: 600;
      text-decoration: none;
      transition: background 0.15s, border-color 0.15s;
    }

    button:hover, .btn-link:hover {
      border-color: var(--primary, #1d4ed8);
    }

    button.btn-danger {
      background: var(--danger, #dc2626);
      border-color: var(--danger, #dc2626);
      color: #ffffff;
      padding: 10px 18px;
      font-size: 0.95rem;
    }

    button.btn-danger:hover:not(:disabled) {
      background: var(--danger-hover, #b91c1c);
    }

    button:disabled {
      opacity: 0.5;
      cursor: not-allowed;
    }

    .group-card {
      background: var(--surface, #ffffff);
      border: 1px solid var(--border, #dce2ec);
      border-radius: 11px;
      margin-bottom: 14px;
      overflow: hidden;
      box-shadow: var(--shadow);
    }

    .group-header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      padding: 11px 16px;
      background: var(--surface-alt, #f8fafc);
      border-bottom: 1px solid var(--border, #dce2ec);
    }

    .group-title {
      font-weight: 700;
      font-size: 0.96rem;
      word-break: break-all;
    }

    .badge {
      display: inline-block;
      padding: 3px 9px;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
    }

    .badge-exact {
      background: var(--badge-exact-bg, #dbeafe);
      color: var(--badge-exact-text, #1e40af);
    }

    .badge-quality {
      background: var(--badge-qual-bg, #e0e7ff);
      color: var(--badge-qual-text, #3730a3);
    }

    .badge-edited {
      background: var(--keep-bg, #ecfdf5);
      color: var(--keep-text, #065f46);
      border: 1px solid var(--keep-border, #10b981);
    }

    .badge-warn {
      background: var(--warn-bg, #fffbeb);
      color: var(--warn-text, #92400e);
      border: 1px solid var(--warn-border, #f59e0b);
    }

    .thumb-cell {
      width: 120px;
      height: 90px;
      border-radius: 7px;
      overflow: hidden;
      background: var(--surface-alt, #f8fafc);
      border: 1px solid var(--border, #dce2ec);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 0.72rem;
      color: var(--text-muted, #475569);
      text-align: center;
    }

    .thumb-cell img {
      width: 100%;
      height: 100%;
      object-fit: cover;
      display: block;
    }

    .legacy-banner {
      background: var(--warn-bg, #fffbeb);
      color: var(--warn-text, #92400e);
      border: 1px solid var(--warn-border, #f59e0b);
      border-radius: 10px;
      padding: 12px 16px;
      margin-bottom: 18px;
      font-weight: 600;
      display: none;
    }

    .item-row {
      display: grid;
      grid-template-columns: 170px 120px 1fr auto;
      gap: 12px;
      align-items: center;
      padding: 12px 16px;
      border-bottom: 1px solid var(--border, #dce2ec);
    }

    .item-row:last-child {
      border-bottom: none;
    }

    .item-row.is-keep {
      background: var(--keep-bg, #ecfdf5);
    }

    .item-row.is-selected-trash {
      background: var(--danger-soft, #fef2f2);
    }

    .role-cell {
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .keep-tag {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 4px 10px;
      border-radius: 6px;
      font-size: 0.8rem;
      font-weight: 700;
      background: var(--keep-bg, #ecfdf5);
      color: var(--keep-text, #065f46);
      border: 1px solid var(--keep-border, #10b981);
    }

    .trash-label {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      cursor: pointer;
      font-weight: 600;
      font-size: 0.88rem;
    }

    .trash-label input[type="checkbox"] {
      width: 18px;
      height: 18px;
      cursor: pointer;
      accent-color: var(--danger, #dc2626);
    }

    .meta-main {
      font-weight: 600;
      font-size: 0.93rem;
      margin-bottom: 2px;
      word-break: break-all;
    }

    .meta-sub {
      font-size: 0.83rem;
      color: var(--text-muted, #475569);
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
    }

    .row-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }

    .btn-small {
      padding: 5px 10px;
      font-size: 0.8rem;
    }

    .sticky-footer {
      position: fixed;
      bottom: 0;
      left: 0;
      right: 0;
      background: var(--surface, #ffffff);
      border-top: 2px solid var(--border, #dce2ec);
      padding: 14px 20px;
      box-shadow: 0 -4px 14px rgba(15, 23, 42, 0.08);
      z-index: 50;
    }

    .footer-inner {
      max-width: 1120px;
      margin: 0 auto;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
    }

    .progress-banner {
      background: var(--surface, #ffffff);
      border: 2px solid var(--primary, #1d4ed8);
      border-radius: 10px;
      padding: 14px 16px;
      margin-bottom: 18px;
      display: none;
    }

    .progress-bar-track {
      width: 100%;
      height: 10px;
      background: var(--border, #dce2ec);
      border-radius: 999px;
      overflow: hidden;
      margin-top: 8px;
    }

    .progress-bar-fill {
      height: 100%;
      background: var(--primary, #1d4ed8);
      width: 0%;
      transition: width 0.25s;
    }

    .empty-box {
      background: var(--surface, #ffffff);
      border: 1px solid var(--border, #dce2ec);
      border-radius: 12px;
      padding: 36px 24px;
      text-align: center;
    }

    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(15, 23, 42, 0.55);
      display: none;
      align-items: center;
      justify-content: center;
      z-index: 100;
      padding: 16px;
    }

    .modal-card {
      background: var(--surface, #ffffff);
      border: 1px solid var(--border, #dce2ec);
      border-radius: 12px;
      max-width: 500px;
      width: 100%;
      padding: 22px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.28);
    }

    .modal-card h3 { margin-top: 0; }

    .modal-actions {
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      margin-top: 18px;
    }

    @media (max-width: 720px) {
      .item-row {
        grid-template-columns: 1fr;
      }
    }
  </style>
</head>
<body>
  <div class="app-container">
    <div class="top-header">
      <div>
        <h1>Revisión de Duplicados en Google Fotos</h1>
        <div id="scanSubtitle" style="color: var(--text-muted); font-size: 0.9rem;">
          Cargando datos locales...
        </div>
      </div>
      <div class="privacy-pill">
        🔒 100 % Local (127.0.0.1) · Ningún dato pasa por IA
      </div>
    </div>

    <div id="legacyBanner" class="legacy-banner">
      ⚠️ Este escaneo se hizo con la versión antigua del lector, que podía mezclar el nombre de una foto con la siguiente.
      No borres nada con estos datos: vuelve a ejecutar <code>1_escanear.py</code> para generar un escaneo nuevo.
    </div>

    <div id="progressBanner" class="progress-banner">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:10px;">
        <div id="progressText" style="font-weight:600;">Moviendo duplicados aprobados a la papelera...</div>
        <button id="btnStopJob" class="btn-small" onclick="requestStopJob()">⏹ Detener</button>
      </div>
      <div class="progress-bar-track">
        <div id="progressFill" class="progress-bar-fill"></div>
      </div>
    </div>

    <div class="stats-grid">
      <div class="stat-card">
        <div class="stat-label">Archivos escaneados</div>
        <div class="stat-value" id="statScanned">0</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Grupos con repetidos</div>
        <div class="stat-value" id="statGroups">0</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Marcados para papelera</div>
        <div class="stat-value" id="statSelected" style="color: var(--danger);">0</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Espacio estimado a liberar</div>
        <div class="stat-value" id="statBytes">0 MB</div>
      </div>
    </div>

    <div class="toolbar">
      <button onclick="applyPreset('recommended')">☑ Marcar duplicados recomendados</button>
      <button onclick="applyPreset('exact_only')">☑ Solo 100 % idénticos</button>
      <button onclick="applyPreset('none')">☐ Desmarcar todos</button>
      <a class="btn-link" href="/api/csv" target="_blank">📄 Descargar CSV (Excel)</a>
      <input type="search" id="filterInput" placeholder="Filtrar por nombre o fecha..." oninput="renderGroups()" />
    </div>

    <div id="groupsContainer"></div>
  </div>

  <div class="sticky-footer">
    <div class="footer-inner">
      <div>
        <strong id="footerSummary">0 archivos seleccionados</strong>
        <div style="font-size:0.82rem; color:var(--text-muted);">
          Cada archivo se verifica por nombre antes de enviarse a la papelera (recuperables 60 días en Google Fotos).
        </div>
      </div>
      <div style="display:flex; gap:10px; align-items:center;">
        <a class="btn-link" href="https://photos.google.com/trash" target="_blank" rel="noopener">Abrir Papelera ↗</a>
        <button id="btnRunTrash" class="btn-danger" onclick="openConfirmModal()" disabled>
          🗑️ Mover seleccionados a la Papelera
        </button>
      </div>
    </div>
  </div>

  <div id="confirmModal" class="modal-backdrop">
    <div class="modal-card">
      <h3>Confirmar envío automático a la papelera</h3>
      <p id="confirmModalBody"></p>
      <p style="font-size:0.86rem; color:var(--text-muted);">
        • No tienes que borrarlos uno por uno: el navegador local irá automáticamente a cada enlace aprobado.<br/>
        • Si el nombre de archivo en Google Fotos no coincide exactamente, lo saltará por seguridad.<br/>
        • Permanecerán 60 días en <code>photos.google.com/trash</code> antes del borrado definitivo.
      </p>
      <div class="modal-actions">
        <button onclick="closeConfirmModal()">Cancelar</button>
        <button class="btn-danger" onclick="startBatchTrash()">Sí, mover a la papelera ahora</button>
      </div>
    </div>
  </div>

  <script>
    const numFmt1 = new Intl.NumberFormat('es-ES', { minimumFractionDigits: 1, maximumFractionDigits: 1 });
    const numFmt2 = new Intl.NumberFormat('es-ES', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const intFmt = new Intl.NumberFormat('es-ES');

    let scanPayload = null;
    // groupState[groupId] = { keepId: string, selectedIds: Set<string>, allItems: Array }
    let groupState = {};
    let jobResults = {};
    let pollTimer = null;

    function formatBytesEs(bytes) {
      if (!bytes || bytes <= 0) return '0 MB';
      if (bytes >= 1073741824) return numFmt2.format(bytes / 1073741824) + ' GB';
      if (bytes >= 1048576) return numFmt1.format(bytes / 1048576) + ' MB';
      return intFmt.format(Math.round(bytes / 1024)) + ' KB';
    }

    function escapeHtml(str) {
      return String(str || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;');
    }

    async function loadData() {
      const resp = await fetch('/api/data');
      scanPayload = await resp.json();
      groupState = {};

      for (const grp of (scanPayload.groups || [])) {
        const allItems = [grp.keep, ...grp.duplicates];
        const selected = new Set();
        for (const dup of grp.duplicates) {
          if (dup.default_trash) selected.add(dup.photo_id);
        }
        groupState[grp.group_id] = {
          group: grp,
          keepId: grp.keep.photo_id,
          selectedIds: selected,
          allItems: allItems
        };
      }
      updateHeaderInfo();
      renderGroups();
      checkRunningJob();
    }

    function updateHeaderInfo() {
      const sub = document.getElementById('scanSubtitle');
      if (!scanPayload || !scanPayload.has_scan) {
        sub.textContent = 'Todavía no hay ningún escaneo guardado. Ejecuta primero 1_escanear.py';
        return;
      }
      const finTxt = scanPayload.reached_end ? 'Fin de lista alcanzado' : 'Límite parcial alcanzado';
      const prevTrashed = scanPayload.trashed_previously_count
        ? ` · ${intFmt.format(scanPayload.trashed_previously_count)} ya movidos antes a papelera`
        : '';
      sub.textContent = `Búsqueda: "${scanPayload.search_query}" · Escaneado: ${scanPayload.scan_date} · ${finTxt}${prevTrashed}`;
      document.getElementById('legacyBanner').style.display = scanPayload.legacy_scan ? 'block' : 'none';
    }

    function isAutoSelectableGroup(gType) {
      return (
        gType === 'duplicado_exacto' ||
        gType === 'distinta_calidad' ||
        gType === 'editada_conservada' ||
        gType === 'temp_video_duplicado' ||
        gType === 'duplicado_visual'
      );
    }

    function applyPreset(mode) {
      for (const gid of Object.keys(groupState)) {
        const st = groupState[gid];
        st.selectedIds.clear();
        if (mode === 'none') continue;
        const gType = st.group.group_type;
        const shouldSelect =
          (mode === 'recommended' && isAutoSelectableGroup(gType)) ||
          (mode === 'exact_only' && (gType === 'duplicado_exacto' || gType === 'temp_video_duplicado'));
        if (shouldSelect) {
          for (const it of st.allItems) {
            if (it.photo_id !== st.keepId && !(jobResults[it.photo_id] && jobResults[it.photo_id].ok)) {
              st.selectedIds.add(it.photo_id);
            }
          }
        }
      }
      renderGroups();
    }

    function clearGroupSelection(groupId) {
      const st = groupState[groupId];
      if (!st) return;
      st.selectedIds.clear();
      renderGroups();
    }

    function setKeepItem(groupId, newKeepId) {
      const st = groupState[groupId];
      if (!st) return;
      const prevKeepId = st.keepId;
      st.keepId = newKeepId;
      st.selectedIds.delete(newKeepId);
      // Al pulsar manualmente 'Conservar esta', marca automáticamente las demás copias activas para papelera
      if (prevKeepId && prevKeepId !== newKeepId) {
        for (const it of st.allItems) {
          if (it.photo_id !== newKeepId && !(jobResults[it.photo_id] && jobResults[it.photo_id].ok)) {
            st.selectedIds.add(it.photo_id);
          }
        }
      }
      renderGroups();
    }

    function toggleTrashItem(groupId, photoId, checked) {
      const st = groupState[groupId];
      if (!st || photoId === st.keepId) return;
      if (checked) st.selectedIds.add(photoId);
      else st.selectedIds.delete(photoId);
      updateCounters();
      const rowEl = document.getElementById('row_' + photoId);
      if (rowEl) {
        rowEl.classList.toggle('is-selected-trash', checked);
      }
    }

    function getSelectedItemsList() {
      const list = [];
      for (const gid of Object.keys(groupState)) {
        const st = groupState[gid];
        for (const it of st.allItems) {
          if (it.photo_id !== st.keepId && st.selectedIds.has(it.photo_id)) {
            if (!(jobResults[it.photo_id] && jobResults[it.photo_id].ok)) {
              list.push(it);
            }
          }
        }
      }
      return list;
    }

    function updateCounters() {
      const totalScanned = scanPayload ? scanPayload.total_scanned : 0;
      const totalGroups = scanPayload && scanPayload.groups ? scanPayload.groups.length : 0;
      const selectedList = getSelectedItemsList();
      const totalBytes = selectedList.reduce((acc, it) => acc + (it.size_bytes || 0), 0);

      document.getElementById('statScanned').textContent = intFmt.format(totalScanned);
      document.getElementById('statGroups').textContent = intFmt.format(totalGroups);
      document.getElementById('statSelected').textContent = intFmt.format(selectedList.length);
      document.getElementById('statBytes').textContent = formatBytesEs(totalBytes);

      document.getElementById('footerSummary').textContent =
        `${intFmt.format(selectedList.length)} archivos seleccionados (${formatBytesEs(totalBytes)})`;

      const btn = document.getElementById('btnRunTrash');
      btn.disabled = selectedList.length === 0;
    }

    function renderGroups() {
      const container = document.getElementById('groupsContainer');
      updateCounters();

      if (!scanPayload || !scanPayload.has_scan) {
        container.innerHTML = `
          <div class="empty-box">
            <h2>No hay datos de escaneo todavía</h2>
            <p>Ejecuta primero <code>python 1_escanear.py</code> (o haz doble clic en <code>EJECUTAR_LIMPIEZA.bat</code>) para escanear tu biblioteca de Google Fotos en modo solo lectura.</p>
          </div>`;
        return;
      }

      const groups = scanPayload.groups || [];
      if (groups.length === 0) {
        container.innerHTML = `
          <div class="empty-box">
            <h2>🎉 ¡No quedan duplicados pendientes!</h2>
            <p>Se revisaron ${intFmt.format(scanPayload.total_scanned)} archivos y no se detectaron nombres repetidos activos.</p>
          </div>`;
        return;
      }

      const query = (document.getElementById('filterInput').value || '').trim().toLowerCase();
      const htmlParts = [];

      for (const grp of groups) {
        const st = groupState[grp.group_id];
        if (query) {
          const matchesQuery = st.allItems.some((it) =>
            (it.filename || '').toLowerCase().includes(query) ||
            (it.datetime_display || '').toLowerCase().includes(query) ||
            (it.location || '').toLowerCase().includes(query)
          );
          if (!matchesQuery) continue;
        }

        let badgeClass = 'badge-exact';
        if (grp.group_type === 'distinta_calidad' || grp.group_type === 'duplicado_visual') badgeClass = 'badge-quality';
        else if (grp.group_type === 'temp_video_duplicado') badgeClass = 'badge-exact';
        else if (grp.group_type === 'editada_conservada') badgeClass = 'badge-edited';
        else if (grp.group_type === 'distinta_fecha' || grp.group_type === 'contenido_distinto') badgeClass = 'badge-warn';

        // Mantener orden estable de filas para que al pulsar 'Conservar esta' no salte de posición
        const orderedItems = st.allItems;

        const rowsHtml = orderedItems.map((it) => {
          const isKeep = it.photo_id === st.keepId;
          const resInfo = jobResults[it.photo_id];
          const isTrashedOk = resInfo && resInfo.ok;
          const isChecked = !isKeep && !isTrashedOk && st.selectedIds.has(it.photo_id);

          let roleHtml = '';
          if (isKeep) {
            roleHtml = `<span class="keep-tag">🛡️ CONSERVAR</span>`;
          } else if (isTrashedOk) {
            roleHtml = `<span class="badge badge-exact">🗑️ En papelera</span>`;
          } else {
            roleHtml = `
              <label class="trash-label">
                <input type="checkbox" ${isChecked ? 'checked' : ''}
                  onchange="toggleTrashItem('${escapeHtml(grp.group_id)}', '${escapeHtml(it.photo_id)}', this.checked)" />
                Mover a papelera
              </label>`;
          }

          let statusNote = '';
          if (resInfo) {
            const color = resInfo.ok ? 'var(--keep-text)' : 'var(--danger)';
            statusNote = `<div style="font-size:0.8rem; font-weight:600; color:${color}; margin-top:3px;">
              ${escapeHtml(resInfo.detail)}
            </div>`;
          }

          const metaBits = [];
          if (it.datetime_display) metaBits.push(`📅 ${escapeHtml(it.datetime_display)}`);
          if (it.size_display) metaBits.push(`💾 ${escapeHtml(it.size_display)}`);
          if (it.resolution) metaBits.push(`📐 ${escapeHtml(it.resolution)}`);
          if (it.camera) metaBits.push(`📷 ${escapeHtml(it.camera)}`);
          if (it.quality) metaBits.push(`☁️ ${escapeHtml(it.quality)}`);
          if (it.exif_signature) metaBits.push(`⚙️ ${escapeHtml(it.exif_signature)}`);
          if (it.location) metaBits.push(`📍 ${escapeHtml(it.location)}`);
          else metaBits.push(`📍 Sin ubicación`);

          const warnBits = [];
          if (it.alt_filename) warnBits.push(`Otro nombre interno: ${escapeHtml(it.alt_filename)}`);
          if (it.edit_note) warnBits.push(`Edición: ${escapeHtml(it.edit_note)}`);
          const warnColor = isKeep && it.edit_note ? 'var(--keep-text)' : 'var(--warn-text)';
          const warnIcon = isKeep && it.edit_note ? '✨' : '⚠️';
          const warnHtml = warnBits.length
            ? `<div style="font-size:0.8rem; font-weight:600; color:${warnColor}; margin-top:3px;">${warnIcon} ${warnBits.join(' · ')}</div>`
            : '';

          const imgSrc = it.thumb_data_url || it.thumb_url || '';
          const photoLink = escapeHtml(it.canonical_url || it.url);
          const thumbHtml = imgSrc
            ? `<a href="${photoLink}" target="_blank" rel="noopener" style="display:block; width:100%; height:100%;" title="Abrir en Google Fotos">
                 <img src="${escapeHtml(imgSrc)}" alt="Vista previa" loading="lazy" referrerpolicy="no-referrer"
                      onerror="this.parentElement.parentElement.textContent='Vista previa no disponible'" />
               </a>`
            : 'Sin vista previa';

          const swapBtn = (!isKeep && !isTrashedOk)
            ? `<button class="btn-small" onclick="setKeepItem('${escapeHtml(grp.group_id)}', '${escapeHtml(it.photo_id)}')">Conservar esta</button>`
            : '';

          return `
            <div id="row_${escapeHtml(it.photo_id)}" class="item-row ${isKeep ? 'is-keep' : ''} ${isChecked ? 'is-selected-trash' : ''}">
              <div class="role-cell">${roleHtml}</div>
              <div class="thumb-cell">${thumbHtml}</div>
              <div>
                <div class="meta-main">${escapeHtml(it.filename)}</div>
                <div class="meta-sub">${metaBits.join('<span>·</span>') || 'Sin detalles adicionales'}</div>
                ${warnHtml}
                ${statusNote}
              </div>
              <div class="row-actions">
                ${swapBtn}
                <a class="btn-link btn-small" href="${escapeHtml(it.canonical_url || it.url)}" target="_blank" rel="noopener">
                  Ver foto ↗
                </a>
              </div>
            </div>`;
        }).join('');

        htmlParts.push(`
          <div class="group-card">
            <div class="group-header">
              <div class="group-title">${escapeHtml(grp.normalized_filename)} (${intFmt.format(grp.total_copies)} copias)</div>
              <div style="display:flex; align-items:center; gap:8px; flex-wrap:wrap;">
                <button class="btn-small" onclick="clearGroupSelection('${escapeHtml(grp.group_id)}')">Conservar todas</button>
                <span class="badge ${badgeClass}">${escapeHtml(grp.group_label)}</span>
              </div>
            </div>
            ${rowsHtml}
          </div>`);
      }

      container.innerHTML = htmlParts.join('') || `<div class="empty-box"><p>Ningún grupo coincide con el filtro actual.</p></div>`;
    }

    function openConfirmModal() {
      const selected = getSelectedItemsList();
      if (selected.length === 0) return;
      const totalBytes = selected.reduce((acc, it) => acc + (it.size_bytes || 0), 0);
      document.getElementById('confirmModalBody').innerHTML =
        `Vas a mover automáticamente <strong>${intFmt.format(selected.length)} archivos duplicados</strong> (${formatBytesEs(totalBytes)}) a la papelera de Google Fotos.`;
      document.getElementById('confirmModal').style.display = 'flex';
    }

    function closeConfirmModal() {
      document.getElementById('confirmModal').style.display = 'none';
    }

    async function startBatchTrash() {
      closeConfirmModal();
      const selected = getSelectedItemsList();
      if (selected.length === 0) return;

      document.getElementById('btnRunTrash').disabled = true;
      const resp = await fetch('/api/trash-batch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ items: selected })
      });
      const out = await resp.json();
      if (!resp.ok) {
        alert(out.error || 'No se pudo iniciar el proceso.');
        updateCounters();
        return;
      }
      startPollingJob();
    }

    async function requestStopJob() {
      await fetch('/api/trash-stop', { method: 'POST' });
      document.getElementById('btnStopJob').disabled = true;
    }

    async function checkRunningJob() {
      const resp = await fetch('/api/trash-progress');
      const st = await resp.json();
      if (st.running) startPollingJob();
    }

    function startPollingJob() {
      document.getElementById('progressBanner').style.display = 'block';
      document.getElementById('btnStopJob').disabled = false;
      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(async () => {
        const resp = await fetch('/api/trash-progress');
        const st = await resp.json();
        jobResults = st.results || {};

        const pct = st.total > 0 ? Math.round((st.completed / st.total) * 100) : 0;
        document.getElementById('progressFill').style.width = pct + '%';

        if (st.running) {
          document.getElementById('progressText').textContent =
            `Procesando ${st.completed} de ${st.total} (${pct} %) — ${st.current_filename || '...'}`;
          renderGroups();
        } else {
          clearInterval(pollTimer);
          pollTimer = null;
          document.getElementById('btnStopJob').style.display = 'none';
          const errPart = st.error ? ` · Error: ${st.error}` : '';
          document.getElementById('progressText').textContent =
            `Proceso finalizado (${st.finished_at}): ${st.succeeded} movidos a la papelera, ${st.failed} saltados/avisos${errPart}.`;
          await loadData();
        }
      }, 650);
    }

    loadData();
  </script>
</body>
</html>
"""


class LocalReviewHandler(BaseHTTPRequestHandler):
    """Servidor HTTP local vinculado estrictamente a 127.0.0.1."""

    def log_message(self, fmt: str, *args: Any) -> None:
        # Silencia logs repetitivos de polling en consola
        if "/api/trash-progress" in (self.path or ""):
            return
        super().log_message(fmt, *args)

    def _send_json(self, payload: dict[str, Any], code: int = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return

        if parsed.path == "/api/data":
            payload = load_scan_payload()
            self._send_json(payload)
            return

        if parsed.path == "/api/trash-progress":
            with JOB_LOCK:
                snapshot = dict(JOB_STATE)
                snapshot["results"] = dict(JOB_STATE["results"])
            self._send_json(snapshot)
            return

        if parsed.path == "/api/csv":
            payload = load_scan_payload()
            export_duplicates_csv(payload.get("groups", []))
            raw_bytes = CSV_REPORT_PATH.read_bytes() if CSV_REPORT_PATH.is_file() else b""
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header(
                "Content-Disposition", 'attachment; filename="duplicados_gphotos.csv"'
            )
            self.send_header("Content-Length", str(len(raw_bytes)))
            self.end_headers()
            self.wfile.write(raw_bytes)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/trash-stop":
            with JOB_LOCK:
                JOB_STATE["stop_requested"] = True
            self._send_json({"ok": True})
            return

        if parsed.path == "/api/trash-batch":
            content_len = int(self.headers.get("Content-Length", "0") or "0")
            raw_body = self.rfile.read(content_len) if content_len > 0 else b"{}"
            try:
                req = json.loads(raw_body.decode("utf-8"))
            except Exception:
                self._send_json({"error": "JSON inválido"}, code=HTTPStatus.BAD_REQUEST)
                return

            items = req.get("items", [])
            if not isinstance(items, list) or not items:
                self._send_json(
                    {"error": "No hay archivos seleccionados."},
                    code=HTTPStatus.BAD_REQUEST,
                )
                return

            with JOB_LOCK:
                if JOB_STATE["running"]:
                    self._send_json(
                        {"error": "Ya hay un proceso de limpieza en curso."},
                        code=HTTPStatus.CONFLICT,
                    )
                    return
                JOB_STATE.update(
                    {
                        "running": True,
                        "stop_requested": False,
                        "total": len(items),
                        "completed": 0,
                        "succeeded": 0,
                        "failed": 0,
                        "current_filename": "",
                        "results": {},
                        "error": "",
                        "finished_at": "",
                    }
                )

            worker = threading.Thread(
                target=batch_trash_worker,
                args=(items,),
                daemon=True,
            )
            worker.start()
            self._send_json({"ok": True, "started": len(items)})
            return

        self.send_error(HTTPStatus.NOT_FOUND)


def start_review_server(preferred_port: int = 8765, open_browser: bool = True) -> None:
    """Arranca el panel visual local en http://127.0.0.1:<port>."""
    configure_utf8_console()
    payload = load_scan_payload()
    if payload.get("has_scan"):
        export_duplicates_csv(payload.get("groups", []))

    port = find_free_local_port(preferred_port)
    url = f"http://127.0.0.1:{port}"
    server = ThreadingHTTPServer(("127.0.0.1", port), LocalReviewHandler)

    print("\n" + "=" * 68)
    print(f"  PANEL LOCAL DE REVISIÓN ABIERTO EN: {url}")
    print("  (100 % local en tu PC · Pulsa Ctrl+C aquí cuando termines)")
    print("=" * 68 + "\n")

    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[INFO] Panel local cerrado.")
    finally:
        server.server_close()


if __name__ == "__main__":
    no_open = "--no-open" in sys.argv
    start_review_server(open_browser=not no_open)
