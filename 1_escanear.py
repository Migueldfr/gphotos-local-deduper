# -*- coding: utf-8 -*-
"""
Paso 1: Escaneo 100 % SOLO LECTURA de tu biblioteca o búsqueda en Google Fotos.
- No borra ni modifica ningún archivo.
- Evita lecturas arrastradas vinculando cada lectura al photo_id único (/photo/<ID>).
- Lee únicamente el panel lateral verificado y descarga miniaturas en local para comparar por dHash.
- Al terminar, abre automáticamente el panel local (http://127.0.0.1:8765) para revisar y borrar en lote.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import time
import urllib.parse
from datetime import date, datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

from gphotos_deduper import (
    CSV_REPORT_PATH,
    DATA_DIR,
    DEFAULT_CDP_PORT,
    SCAN_JSON_PATH,
    advance_to_next_photo,
    analyze_duplicates,
    configure_utf8_console,
    enrich_duplicate_thumbnails,
    ensure_local_browser_open,
    extract_photo_id,
    format_bytes_es,
    get_live_page_url,
    parse_flexible_date,
    read_active_photo_metadata,
)


def load_review_module() -> Any:
    """Importa 2_revisar_y_borrar.py por ruta para abrir el panel al acabar el escaneo."""
    mod_path = Path(__file__).resolve().parent / "2_revisar_y_borrar.py"
    spec = importlib.util.spec_from_file_location("revisar_y_borrar", mod_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"No se pudo cargar {mod_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def find_gphotos_page(browser: Any, search_url: str) -> Any:
    """Busca la pestaña activa de Google Fotos (priorizando una que ya tenga /photo/ abierto)."""
    if not browser.contexts:
        raise RuntimeError("No hay ningún contexto abierto en el navegador local.")
    context = browser.contexts[0]

    photo_pages = []
    gphotos_pages = []
    for pg in context.pages:
        u = get_live_page_url(pg)
        if "photos.google.com" in u and "/photo/" in u:
            photo_pages.append(pg)
        elif "photos.google.com" in u or "accounts.google.com" in u:
            gphotos_pages.append(pg)

    if photo_pages:
        return photo_pages[-1]

    if gphotos_pages:
        return gphotos_pages[-1]

    page = context.pages[0] if context.pages else context.new_page()
    page.goto(search_url)
    return page


def try_open_first_search_result(page: Any, is_all_photos: bool = False) -> bool:
    """Si el usuario sigue en la cuadrícula, abre la primera foto/vídeo de la vista actual."""
    cur_url = get_live_page_url(page)
    if extract_photo_id(cur_url):
        if not (is_all_photos and "/search/" in cur_url):
            return True
    try:
        clicked = page.evaluate(
            """
            (onlyMainTimeline) => {
              const links = Array.from(document.querySelectorAll('a[href*="/photo/"], a[href*="photo/"]'));
              for (const a of links) {
                const href = a.getAttribute('href') || '';
                if (onlyMainTimeline && (href.includes('search/') || href.includes('album/') || href.includes('memory/'))) {
                  continue;
                }
                const r = a.getBoundingClientRect();
                if (r.width > 30 && r.height > 30) {
                  a.scrollIntoView({ block: 'center' });
                  a.click();
                  return true;
                }
              }
              return false;
            }
            """,
            is_all_photos,
        )
        if clicked:
            deadline = time.time() + 6.0
            while time.time() < deadline:
                u = get_live_page_url(page)
                if extract_photo_id(u) and not (is_all_photos and "/search/" in u):
                    page.wait_for_timeout(750)
                    return True
                page.wait_for_timeout(180)
    except Exception:
        pass
    u_final = get_live_page_url(page)
    return bool(extract_photo_id(u_final) and not (is_all_photos and "/search/" in u_final))


def save_scan_results(
    items: list[dict[str, Any]],
    search_query: str,
    reached_end: bool,
    since_date_str: str = "",
) -> None:
    """Guarda el inventario escaneado en JSON local."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "scan_version": 2,
        "scan_date": datetime.now().strftime("%d/%m/%Y %H:%M"),
        "search_query": search_query,
        "since_date": since_date_str,
        "reached_end": reached_end,
        "total_scanned": len(items),
        "items": items,
    }
    SCAN_JSON_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def parse_cli_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Escáner local de duplicados en Google Fotos")
    parser.add_argument("--all", action="store_true", help="Escanear TODAS las fotos de la cronología principal")
    parser.add_argument("--query", type=str, default=None, help="Término a buscar (vacío = todas las fotos)")
    parser.add_argument("--since", type=str, default=None, help="Fecha límite hacia atrás (ej. 2026-11-20 o '20 nov')")
    parser.add_argument("--limit", type=int, default=None, help="Máximo de archivos a escanear (0 = todos)")
    parser.add_argument("--quiet", action="store_true", help="Modo privado: no imprimir nombres ni IDs en consola")
    parser.add_argument("--no-server", action="store_true", help="No bloquear levantando un servidor HTTP al terminar")
    return parser.parse_args()


def main() -> None:
    configure_utf8_console()
    args = parse_cli_args()
    non_interactive = args.all or (args.query is not None) or (args.since is not None) or (args.limit is not None)

    print("=" * 70)
    print("  AUDITOR LOCAL DE DUPLICADOS EN GOOGLE FOTOS (SOLO LECTURA)")
    print("  100 % local en tu PC · Este paso NO borra ningún archivo")
    print("=" * 70)

    if non_interactive:
        raw_query = "" if args.all else (args.query or "").strip()
        raw_since = (args.since or "").strip()
        max_items = int(args.limit) if args.limit is not None else 0
    else:
        raw_query = input(
            "\nTérmino a buscar en Google Fotos [Enter = TODAS las fotos | ej. Insta360, VID_]: "
        ).strip()
        if raw_query.lower() in ("todas", "todo", "all", "*"):
            raw_query = ""
        raw_since = input(
            "Revisar hacia atrás hasta la fecha [Enter = sin fecha límite | ej. 20/11/2026 o 20 nov]: "
        ).strip()
        raw_limit = input(
            "Máximo de archivos a escanear [Enter = 0 (todos hasta la fecha/final) | ej. 500]: "
        ).strip()
        if raw_limit.isdigit():
            max_items = int(raw_limit)
        else:
            max_items = 0

    is_all_photos = not bool(raw_query)
    since_date: date | None = parse_flexible_date(raw_since) if raw_since else None
    since_label = since_date.strftime("%d/%m/%Y") if since_date else ""

    if is_all_photos:
        search_label = f"Todas las fotos (desde {since_label})" if since_label else "Todas las fotos"
        target_url = "https://photos.google.com/"
    else:
        search_label = f"{raw_query} (desde {since_label})" if since_label else raw_query
        target_url = f"https://photos.google.com/search/{urllib.parse.quote(raw_query)}"

    endpoint = ensure_local_browser_open(start_url=target_url, port=DEFAULT_CDP_PORT)

    items: list[dict[str, Any]] = []
    seen_photo_ids: set[str] = set()
    seen_norm_names: set[str] = set()
    reached_end = False
    consecutive_before_since = 0

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(endpoint)
        page = find_gphotos_page(browser, target_url)
        cur_url = get_live_page_url(page)

        if non_interactive:
            # En ejecución automática reseteamos a la vista objetivo para empezar desde el archivo #1 más reciente
            page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            for _ in range(25):
                has_grid = page.evaluate(
                    "() => document.querySelectorAll('a[href*=\"/photo/\"], a[href*=\"photo/\"]').length > 0"
                )
                if has_grid:
                    break
                page.wait_for_timeout(350)
            page.evaluate("() => window.scrollTo(0, 0)")
            page.wait_for_timeout(400)
            if not try_open_first_search_result(page, is_all_photos=is_all_photos):
                raise RuntimeError(
                    "No se encontró ninguna foto visible en la cuadrícula de Google Fotos (comprueba que la sesión esté iniciada)."
                )
        else:
            if is_all_photos and ("/search/" in cur_url or "/trash" in cur_url or "photos.google.com" not in cur_url):
                page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            elif not is_all_photos and ("photos.google.com" not in cur_url and "accounts.google.com" not in cur_url):
                page.goto(target_url, wait_until="domcontentloaded", timeout=25000)

            vista_desc = "tu biblioteca principal ('Todas las fotos')" if is_all_photos else f"la búsqueda '{raw_query}'"
            print("\nPasos en la ventana de Chrome:")
            print("  1) Inicia sesión en tu cuenta de Google (solo la primera vez).")
            print(f"  2) Comprueba que estás viendo {vista_desc} (puedes pulsar clic en la PRIMERA foto o dejar que la abra).")
            input("  3) Pulsa ENTER aquí para comenzar el escaneo en modo solo lectura... ")

            page = find_gphotos_page(browser, target_url)
            while not try_open_first_search_result(page, is_all_photos=is_all_photos):
                input(
                    "\n[AVISO] Aún no veo ninguna foto abierta a pantalla completa (/photo/...).\n"
                    "Haz clic sobre la primera foto o vídeo en Chrome y vuelve a pulsar ENTER... "
                )
                page = find_gphotos_page(browser, target_url)

        if since_label:
            print(f"\n[INFO] Escaneando desde hoy hacia atrás hasta el {since_label} (inclusive)...\n")
        else:
            print("\n[INFO] Escaneando archivos (pulsa Ctrl+C en cualquier momento para parar)...\n")

        try:
            while max_items == 0 or len(items) < max_items:
                cur_id = extract_photo_id(get_live_page_url(page))
                if not cur_id:
                    print("[FIN] Saliste del visor a pantalla completa. Finalizando escaneo.")
                    break

                if cur_id in seen_photo_ids:
                    reached_end = True
                    print("[FIN] Se detectó un archivo ya visitado (final de resultados).")
                    break

                seen_photo_ids.add(cur_id)
                meta = read_active_photo_metadata(
                    page, ensure_open=True, timeout_s=4.2, expected_photo_id=cur_id
                )

                # Comprobación de fecha límite (--since)
                item_date = parse_flexible_date(
                    meta.get("date_text", ""),
                    fallback_embedded_ts=meta.get("embedded_ts", ""),
                )
                if since_date is not None and item_date is not None:
                    if item_date < since_date:
                        consecutive_before_since += 1
                        if consecutive_before_since >= 6:
                            reached_end = True
                            print(f"\n[FIN] Alcanzada la fecha límite ({since_label}). Deteniendo escaneo.")
                            break
                        next_id = advance_to_next_photo(page, prev_photo_id=cur_id, timeout_s=4.0)
                        if not next_id or next_id in seen_photo_ids:
                            reached_end = True
                            break
                        continue
                    else:
                        consecutive_before_since = 0

                meta["scan_index"] = len(items) + 1
                items.append(meta)

                idx = meta["scan_index"]
                fname = meta.get("filename") or ""
                norm = meta.get("normalized_filename") or ""
                dt = meta.get("datetime_display") or "sin fecha"
                sz = meta.get("size_display") or "-"

                is_dup_seen = bool(fname and norm in seen_norm_names)
                if fname and not is_dup_seen:
                    seen_norm_names.add(norm)

                if args.quiet:
                    if idx % 25 == 0:
                        print(f"[Progreso] {idx} archivos escaneados dentro del rango...")
                else:
                    if not fname:
                        print(f"[{idx}] [SIN NOMBRE] ID={cur_id[:14]}... ({dt})")
                    elif is_dup_seen:
                        print(f"[{idx}] [REPETIDO DETECTADO] {fname} | {dt} | {sz}")
                    else:
                        print(f"[{idx}] [OK] {fname} | {dt} | {sz}")

                if len(items) % 25 == 0:
                    save_scan_results(
                        items,
                        search_query=search_label,
                        reached_end=False,
                        since_date_str=since_label,
                    )

                if max_items > 0 and len(items) >= max_items:
                    break

                next_id = advance_to_next_photo(page, prev_photo_id=cur_id, timeout_s=4.0)
                if not next_id or next_id in seen_photo_ids:
                    reached_end = True
                    print("\n[FIN] Se alcanzó el último archivo de la vista.")
                    break
        except KeyboardInterrupt:
            print("\n[AVISO] Escaneo interrumpido por el usuario. Guardando progreso parcial...")

        if items and browser.contexts:
            print("[INFO] Descargando en local las miniaturas de los candidatos duplicados para comparación visual...")
            enrich_duplicate_thumbnails(browser.contexts[0], items)

    save_scan_results(
        items,
        search_query=search_label,
        reached_end=reached_end,
        since_date_str=since_label,
    )
    groups = analyze_duplicates(items)
    review_mod = load_review_module()
    review_mod.export_duplicates_csv(groups)

    preselected_count = sum(
        1 for g in groups for d in g["duplicates"] if d.get("default_trash")
    )
    reclaim_bytes = sum(int(g.get("reclaimable_bytes") or 0) for g in groups)

    print("\n" + "-" * 70)
    print(f"  Ámbito escaneado:                 {search_label}")
    print(f"  Archivos escaneados en rango:     {len(items)}")
    print(f"  Grupos con nombres repetidos:     {len(groups)}")
    print(f"  Duplicados premarcados a borrar:  {preselected_count} ({format_bytes_es(reclaim_bytes)})")
    print(f"  Inventario guardado en:           {SCAN_JSON_PATH}")
    print(f"  Informe Excel/CSV guardado en:    {CSV_REPORT_PATH}")
    print("-" * 70)

    if not args.no_server:
        print("\nAbriendo ahora el panel visual local para revisar y borrar en bloque...")
        review_mod.start_review_server(open_browser=True)


if __name__ == "__main__":
    main()
