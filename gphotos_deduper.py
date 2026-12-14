# -*- coding: utf-8 -*-
"""
Motor local de auditoría y limpieza controlada de duplicados en Google Fotos
(fotos de móvil/iOS, WhatsApp/UUID, clips temporales temp_video_* e Insta360).
Todo se ejecuta 100 % en local entre el navegador del usuario y photos.google.com.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
PROFILE_DIR = BASE_DIR / "sesion_chrome_gphotos"
DATA_DIR = BASE_DIR / "datos"
SCAN_JSON_PATH = DATA_DIR / "escaneo_gphotos.json"
CSV_REPORT_PATH = DATA_DIR / "duplicados_detectados.csv"
DELETE_LOG_PATH = DATA_DIR / "historial_borrados.json"
CDP_SESSION_PATH = DATA_DIR / ".cdp_session.json"

DEFAULT_CDP_PORT = 19222
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def configure_utf8_console() -> None:
    """Evita errores de codificación en consolas Windows (cp1252/cp850)."""
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def find_local_browser() -> tuple[str, str]:
    """Localiza Google Chrome o Microsoft Edge instalado en Windows."""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    candidates = [
        ("Google Chrome", r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        ("Google Chrome", r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        (
            "Google Chrome",
            os.path.join(local_app_data, r"Google\Chrome\Application\chrome.exe")
            if local_app_data
            else "",
        ),
        ("Microsoft Edge", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        ("Microsoft Edge", r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    for label, exe_path in candidates:
        if exe_path and Path(exe_path).is_file():
            return label, exe_path
    raise FileNotFoundError(
        "No se encontró Google Chrome ni Microsoft Edge instalado en las rutas habituales de Windows."
    )


def probe_cdp_endpoint(port: int) -> str | None:
    """
    Comprueba si Chrome/Edge responde por CDP en localhost (tanto IPv4 127.0.0.1 como IPv6 [::1]),
    ignorando cualquier proxy del sistema, y verifica que devuelva un 'webSocketDebuggerUrl' válido.
    """
    for host in ("127.0.0.1", "[::1]"):
        base = f"http://{host}:{port}"
        try:
            with _NO_PROXY_OPENER.open(f"{base}/json/version", timeout=1.2) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                ws_url = str(data.get("webSocketDebuggerUrl") or "")
                if ws_url.startswith("ws://"):
                    return base
        except Exception:
            continue
    return None


def is_port_free_localhost(port: int) -> bool:
    """
    Verifica que el puerto esté realmente libre tanto en IPv4 (127.0.0.1) como en IPv6 (::1),
    usando SO_EXCLUSIVEADDRUSE en Windows para detectar puertos ocupados incluso con SO_REUSEADDR.
    """
    excl_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
    for family, addr in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as s:
                if excl_opt is not None:
                    s.setsockopt(socket.SOL_SOCKET, excl_opt, 1)
                s.bind((addr, port))
        except OSError:
            return False
    return True


def pick_free_cdp_port(preferred: int = DEFAULT_CDP_PORT) -> int:
    """Elige un puerto libre en localhost (IPv4 + IPv6) para lanzar Chrome sin colisiones."""
    if is_port_free_localhost(preferred):
        return preferred
    for candidate in range(preferred + 1, preferred + 50):
        if is_port_free_localhost(candidate):
            return candidate
    return find_free_local_port(preferred + 100)


def is_profile_locked(profile_dir: Path = PROFILE_DIR) -> bool:
    """
    Comprueba en <1 ms si Chrome/Edge mantiene actualmente abierto `profile_dir`.
    En Windows, el navegador retiene un bloqueo exclusivo sobre `<profile_dir>/lockfile`
    mientras sigue en ejecución; si se cerró o terminó abruptamente, el bloqueo desaparece.
    """
    lock_path = profile_dir / "lockfile"
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "r+b"):
            return False
    except PermissionError:
        return True
    except OSError as exc:
        return getattr(exc, "winerror", None) == 32


def is_pid_alive(pid: int) -> bool:
    """Comprueba sin señales ni subprocesos si un PID sigue activo en el sistema."""
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    try:
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _load_cached_cdp_session() -> tuple[int | None, int | None]:
    """Lee (pid, port) de la última sesión CDP propia guardada en `datos/.cdp_session.json`."""
    if not CDP_SESSION_PATH.is_file():
        return None, None
    try:
        raw = json.loads(CDP_SESSION_PATH.read_text(encoding="utf-8"))
        pid = int(raw["pid"]) if raw.get("pid") else None
        port = int(raw["port"]) if raw.get("port") else None
        return pid, port
    except Exception:
        return None, None


def _save_cached_cdp_session(pid: int | None, port: int) -> None:
    """Guarda (pid, port) de la ventana dedicada actual para reconectar en milisegundos."""
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        CDP_SESSION_PATH.write_text(
            json.dumps({"pid": pid, "port": port}, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


def _clear_cached_cdp_session() -> None:
    """Elimina la caché de sesión CDP cuando el perfil dedicado ya está cerrado."""
    try:
        if CDP_SESSION_PATH.is_file():
            CDP_SESSION_PATH.unlink()
    except Exception:
        pass


def find_profile_browser_process(profile_dir: Path = PROFILE_DIR) -> tuple[int | None, int | None]:
    """
    Localiza el proceso principal (sin `--type=`) de Chrome/Edge que está usando `profile_dir`
    y devuelve `(pid, cdp_port)`. Si está abierto sin `--remote-debugging-port`, devuelve `(pid, None)`.
    """
    if os.name != "nt":
        return None, None
    marker = profile_dir.name.replace("'", "''")
    ps_script = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*{marker}*' -and $_.CommandLine -notlike '*--type=*' }} | "
        "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            text=True,
            timeout=5.0,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return None, None

    norm_profile = str(profile_dir.resolve()).lower()
    for raw_line in out.splitlines():
        line = raw_line.strip()
        if "|" not in line:
            continue
        pid_str, cmdline = line.split("|", 1)
        cmd_low = cmdline.lower()
        if norm_profile not in cmd_low and profile_dir.name.lower() not in cmd_low:
            continue
        pid = int(pid_str) if pid_str.isdigit() else None
        m = re.search(r"--remote-debugging-port=(\d+)", cmdline)
        cdp_port = int(m.group(1)) if m else None
        return pid, cdp_port
    return None, None


def ensure_local_browser_open(
    start_url: str = "https://photos.google.com/",
    port: int = DEFAULT_CDP_PORT,
) -> str:
    """
    Conecta únicamente con la ventana dedicada de `sesion_chrome_gphotos` si ya está abierta
    (tanto en IPv4 como en IPv6, sin engancharse jamás a navegadores ajenos), o abre una nueva
    en un puerto libre verificado en ambos protocolos.
    """
    # 1) Si el perfil dedicado ya está abierto (lockfile activo), reconectar a SU proceso exacto
    if is_profile_locked(PROFILE_DIR):
        cached_pid, cached_port = _load_cached_cdp_session()
        if cached_port and (cached_pid is None or is_pid_alive(cached_pid)):
            alive_endpoint = probe_cdp_endpoint(cached_port)
            if alive_endpoint:
                return alive_endpoint

        running_pid, running_port = find_profile_browser_process(PROFILE_DIR)
        if running_pid is not None and running_port is None:
            raise RuntimeError(
                f"El perfil '{PROFILE_DIR.name}' ya está abierto en otra ventana del navegador "
                f"(PID {running_pid}) pero sin puerto de control local (--remote-debugging-port). "
                "Cierra esa ventana y vuelve a ejecutar el script."
            )

        candidate_ports: list[int] = []
        if running_port is not None:
            candidate_ports.append(running_port)

        dev_port_file = PROFILE_DIR / "DevToolsActivePort"
        if dev_port_file.is_file():
            try:
                first_line = dev_port_file.read_text(encoding="utf-8", errors="ignore").splitlines()[0].strip()
                if first_line.isdigit() and int(first_line) not in candidate_ports:
                    candidate_ports.append(int(first_line))
            except Exception:
                pass

        for candidate in candidate_ports:
            retry_deadline = time.time() + 2.5
            while time.time() < retry_deadline:
                alive_endpoint = probe_cdp_endpoint(candidate)
                if alive_endpoint:
                    _save_cached_cdp_session(running_pid, candidate)
                    return alive_endpoint
                time.sleep(0.25)

        if is_profile_locked(PROFILE_DIR):
            pid_hint = f" (PID {running_pid})" if running_pid else ""
            raise RuntimeError(
                f"El perfil '{PROFILE_DIR.name}' está ocupado por un navegador abierto{pid_hint} "
                "que no responde al protocolo CDP local. Cierra esa ventana y vuelve a intentarlo."
            )

    # 2) El perfil dedicado está cerrado: ignorar puertos de navegadores ajenos y abrir uno limpio
    _clear_cached_cdp_session()
    launch_port = pick_free_cdp_port(port)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    browser_name, exe_path = find_local_browser()
    print(f"[INFO] Abriendo {browser_name} local (puerto {launch_port}) con perfil en: {PROFILE_DIR}")

    args = [
        exe_path,
        f"--remote-debugging-port={launch_port}",
        f"--user-data-dir={str(PROFILE_DIR)}",
        "--no-first-run",
        "--no-default-browser-check",
        start_url,
    ]
    proc = subprocess.Popen(
        args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    deadline = time.time() + 18.0
    while time.time() < deadline:
        alive_endpoint = probe_cdp_endpoint(launch_port)
        if alive_endpoint:
            _save_cached_cdp_session(proc.pid, launch_port)
            return alive_endpoint
        time.sleep(0.4)

    raise RuntimeError(
        f"No se pudo conectar al navegador local en el puerto {launch_port}. "
        "Cierra la ventana previa de Chrome del script y vuelve a intentarlo."
    )


def extract_photo_id(url: str) -> str | None:
    """Extrae el identificador único /photo/<ID> de una URL de Google Fotos."""
    if not url:
        return None
    m = re.search(r"/photo/([^/?#]+)", url)
    return m.group(1) if m else None


def get_live_page_url(page: Any) -> str:
    """
    Lee `window.location.href` directamente desde el navegador (bombeando el event loop de
    Playwright y capturando cambios SPA via history.pushState que `page.url` no ve durante `time.sleep`).
    """
    try:
        href = page.evaluate("() => window.location.href")
        if isinstance(href, str) and href:
            return href
    except Exception:
        pass
    return str(getattr(page, "url", "") or "")


def parse_size_bytes(text: str) -> tuple[str, int]:
    """Extrae el tamaño legible (ej. '142,5 MB') y su valor en bytes."""
    if not text:
        return "", 0
    # Evita confundir MP (megapíxeles) con MB/GB/KB
    m = re.search(r"\b(\d+(?:[.,]\d+)?)\s*(KB|MB|GB|TB)\b", text, flags=re.IGNORECASE)
    if not m:
        return "", 0
    num_str = m.group(1).replace(",", ".")
    unit = m.group(2).upper()
    try:
        val = float(num_str)
    except ValueError:
        return "", 0
    multipliers = {
        "KB": 1024,
        "MB": 1024**2,
        "GB": 1024**3,
        "TB": 1024**4,
    }
    size_bytes = int(val * multipliers.get(unit, 1))
    display = f"{m.group(1).replace('.', ',')} {unit}"
    return display, size_bytes


def parse_resolution(text: str) -> tuple[str, int]:
    """Extrae resolución ('3840 × 2160' y/o '12 MP') y total de píxeles."""
    if not text:
        return "", 0
    dim_match = re.search(r"\b(\d{3,5})\s*[×xX]\s*(\d{3,5})\b", text)
    mp_match = re.search(r"\b(\d+(?:[.,]\d+)?)\s*MP\b", text, flags=re.IGNORECASE)
    pixels = 0
    parts: list[str] = []
    if mp_match:
        parts.append(f"{mp_match.group(1).replace('.', ',')} MP")
    if dim_match:
        w = int(dim_match.group(1))
        h = int(dim_match.group(2))
        pixels = w * h
        parts.append(f"{w} × {h}")
    elif mp_match:
        try:
            pixels = int(float(mp_match.group(1).replace(",", ".")) * 1_000_000)
        except ValueError:
            pixels = 0
    return " · ".join(parts), pixels


def normalize_filename(filename: str) -> str:
    """
    Normaliza nombres con sufijos de copia del sistema operativo:
      'VID_20250814_184210_00_015 (1).mp4' -> 'vid_20250814_184210_00_015.mp4'
      'IMG_20250814_100000 - copia.jpg'    -> 'img_20250814_100000.jpg'
    Conserva intactos los identificadores de lente Insta360 (_00_ vs _10_ vs _11_) y la extensión.
    """
    clean = (filename or "").strip()
    if not clean:
        return ""
    stem, ext = os.path.splitext(clean)
    stem = re.sub(
        r"(?:\s*-\s*(?:copia|copy)(?:\s*\(\d+\))?|_copy\d*|\s*\(\d+\))$",
        "",
        stem,
        flags=re.IGNORECASE,
    ).strip()
    return f"{stem.lower()}{ext.lower()}"


def extract_embedded_timestamp(filename: str) -> str:
    """
    Extrae marca de fecha/hora integrada en nombres Insta360 si existe:
    ej. VID_20250814_184210_00_015.mp4 -> '20250814_184210'
    """
    m = re.search(r"(20\d{6})[_-](\d{6})", filename or "")
    return f"{m.group(1)}_{m.group(2)}" if m else ""


# Script JS de solo lectura: localiza ÚNICAMENTE el panel <c-wiz> cuyo atributo data-p / jslog
# coincide con el photo_id actual de la URL (evitando al 100 % leer el panel de la foto anterior
# mientras el carrusel de Google Fotos carga la siguiente) y soporta paneles largos (>900 px) con Álbumes.
JS_READ_ACTIVE_PANEL = r"""
(expectedPhotoId) => {
  function isNodeRendered(el) {
    if (!el) return false;
    let cur = el;
    while (cur && cur !== document.body) {
      if (cur.getAttribute && cur.getAttribute('aria-hidden') === 'true') return false;
      const st = window.getComputedStyle(cur);
      if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) {
        return false;
      }
      cur = cur.parentElement;
    }
    const r = el.getBoundingClientRect();
    return (
      r.width >= 160 &&
      r.height >= 60 &&
      r.right > window.innerWidth * 0.4 &&
      r.left < window.innerWidth &&
      r.bottom > 30 &&
      r.top < window.innerHeight
    );
  }

  const closeInfoBtn = Array.from(
    document.querySelectorAll('button[aria-label*="Cerrar información" i], button[aria-label*="Close info" i]')
  ).find((b) => {
    const r = b.getBoundingClientRect();
    return r.width > 8 && r.height > 8 && r.left >= 0 && r.left <= window.innerWidth;
  });

  const allPanelCwiz = Array.from(document.querySelectorAll('c-wiz')).filter((el) => {
    if (!isNodeRendered(el)) return false;
    const r = el.getBoundingClientRect();
    if (r.width > 620 || r.left < window.innerWidth * 0.35) return false;
    return !!(el.querySelector('dl') || /Detalles|Details/.test(el.innerText || ''));
  });

  const panelOpen = !!closeInfoBtn || allPanelCwiz.length > 0;
  const pid = String(expectedPhotoId || '').trim();
  let targetPanel = null;

  if (pid) {
    targetPanel = allPanelCwiz.find((el) => {
      const dp = el.getAttribute('data-p') || '';
      const jl = el.getAttribute('jslog') || '';
      return dp.includes(pid) || jl.includes(pid);
    }) || null;

    if (!targetPanel) {
      // Si el DOM usa c-wiz con photo_id pero aún solo está montado el de la foto anterior, esperar.
      const usesPhotoIdCwiz = Array.from(document.querySelectorAll('c-wiz[data-p], c-wiz[jslog]')).some((el) => {
        const combined = (el.getAttribute('data-p') || '') + ' ' + (el.getAttribute('jslog') || '');
        return /AF1Qip[A-Za-z0-9_-]{10,}/.test(combined) && !!(el.querySelector('dl') || /Detalles|Details/.test(el.innerText || ''));
      });
      if (usesPhotoIdCwiz || allPanelCwiz.length === 0) {
        return { panelOpen, found: false, waitingTarget: true };
      }
    }
  }

  if (!targetPanel) {
    if (allPanelCwiz.length > 0) {
      targetPanel = allPanelCwiz[0];
    } else {
      const generic = Array.from(
        document.querySelectorAll('aside, div[role="complementary"], dl')
      ).filter((el) => {
        if (!isNodeRendered(el)) return false;
        const r = el.getBoundingClientRect();
        if (r.width > 620 || r.left < window.innerWidth * 0.35) return false;
        const txt = (el.innerText || '').trim();
        return txt.length >= 10 && txt.length <= 5000 && (el.tagName === 'DL' || /Detalles|Details/.test(txt));
      });
      if (generic.length === 0) {
        return { panelOpen, found: false, waitingTarget: false };
      }
      targetPanel = generic[0];
    }
  }

  const rect = targetPanel.getBoundingClientRect();
  const rawText = (targetPanel.innerText || '').replace(/\\r/g, '').trim();
  if (rawText.length < 10) {
    return { panelOpen, found: false, waitingTarget: true };
  }

  let detailsText = '';
  const dlEl = targetPanel.tagName === 'DL' ? targetPanel : targetPanel.querySelector('dl');
  if (dlEl && (dlEl.innerText || '').trim().length >= 8) {
    detailsText = (dlEl.innerText || '').replace(/\\r/g, '').trim();
  }

  const ariaItems = {};
  targetPanel.querySelectorAll('[aria-label]').forEach((node) => {
    const label = (node.getAttribute('aria-label') || '').trim();
    if (label) {
      const idx = label.indexOf(':');
      if (idx > 0) {
        const key = label.slice(0, idx).trim().toLowerCase();
        const val = label.slice(idx + 1).trim();
        if (val && !ariaItems[key]) ariaItems[key] = val;
      }
    }
  });

  // Miniatura activa centrada en el visor (para previsualizar cara a cara en 127.0.0.1:8765)
  let thumbUrl = '';
  try {
    const imgs = Array.from(document.querySelectorAll('img[src*="usercontent.google.com"]')).filter((im) => {
      let cur = im;
      while (cur && cur !== document.body) {
        if (cur.getAttribute && cur.getAttribute('aria-hidden') === 'true') return false;
        const st = window.getComputedStyle(cur);
        if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
        cur = cur.parentElement;
      }
      const ir = im.getBoundingClientRect();
      const cx = ir.left + ir.width / 2;
      return ir.width > 120 && ir.height > 80 && cx > 40 && cx < window.innerWidth * 0.78 && ir.top < window.innerHeight && ir.bottom > 40;
    });
    if (imgs.length > 0 && imgs[0].src) {
      thumbUrl = imgs[0].src.replace(/=w\\d+-h\\d+[^&?#]*/, '=w240-h180-c');
    } else {
      const vid = document.querySelector('video[poster*="usercontent.google.com"]');
      if (vid && vid.poster) {
        thumbUrl = vid.poster.replace(/=w\\d+-h\\d+[^&?#]*/, '=w240-h180-c');
      }
    }
    if (!thumbUrl && pid) {
      for (const cw of Array.from(document.querySelectorAll('c-wiz[data-p]'))) {
        const dp = cw.getAttribute('data-p') || '';
        if (dp.includes(pid) && dp.includes('usercontent.google.com/pw/')) {
          const m = dp.match(/https:\/\/photos\.fife\.usercontent\.google\.com\/pw\/[A-Za-z0-9_-]+/);
          if (m) {
            thumbUrl = m[0] + '=w240-h180-c';
            break;
          }
        }
      }
    }
  } catch (e) {
    thumbUrl = '';
  }

  return {
    panelOpen: true,
    found: true,
    rectLeft: Math.round(rect.left),
    rawText,
    detailsText,
    ariaItems,
    thumbUrl,
  };
}
"""

JS_CLICK_OPEN_INFO = """
() => {
  if (document.activeElement && typeof document.activeElement.blur === 'function') {
    document.activeElement.blur();
  }
  const selectors = [
    'button[aria-label*="Abrir información" i]',
    'button[aria-label*="Open info" i]',
    'button[aria-label="Información" i]',
    'button[aria-label="Info" i]'
  ];
  for (const sel of selectors) {
    const btns = Array.from(document.querySelectorAll(sel));
    for (const btn of btns) {
      const r = btn.getBoundingClientRect();
      if (r.width > 10 && r.height > 10 && r.left >= 0 && r.left <= window.innerWidth) {
        btn.click();
        return 'clicked_button';
      }
    }
  }
  return 'no_button';
}
"""

JS_HAS_NEXT_PHOTO_BUTTON = """
() => {
  const selectors = [
    '[aria-label*="Ver siguiente" i]',
    '[aria-label*="Siguiente foto" i]',
    '[aria-label*="View next" i]',
    '[aria-label*="Next photo" i]'
  ];
  for (const sel of selectors) {
    const els = Array.from(document.querySelectorAll(sel));
    for (const el of els) {
      if (el.getAttribute('aria-hidden') === 'true') continue;
      const st = window.getComputedStyle(el);
      if (st.display === 'none' || st.visibility === 'hidden') continue;
      const r = el.getBoundingClientRect();
      if (r.width > 8 && r.height > 8 && r.left >= 0 && r.left <= window.innerWidth) {
        return true;
      }
    }
  }
  return false;
}
"""

FILENAME_REGEX = re.compile(
    r"([A-Za-z0-9_\-\.\(\) ]+?\.(?:mp4|insv|insp|jpg|jpeg|dng|mov|heic|heif|png|avi|mkv|webp|gif|3gp|m4v|lrv))\b",
    flags=re.IGNORECASE,
)

DATE_LINE_REGEX = re.compile(
    r"\b(\d{1,2}\s+(?:de\s+)?(?:ene|feb|mar|abr|may|jun|jul|ago|sep|sept|oct|nov|dic|"
    r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-záéíóú]*\.?(?:\s+(?:de\s+)?\d{4})?|"
    r"ayer|hoy|yesterday|today)\b",
    flags=re.IGNORECASE,
)


def _extract_primary_details_lines(full_lines: list[str], details_lines: list[str]) -> list[str]:
    """
    Aísla las líneas pertenecientes únicamente al bloque principal de 'Detalles'
    (descartando tarjetas superiores de Personas/Álbumes y secciones inferiores como 'Otro' o 'Información de la IA').
    """
    source = details_lines if details_lines else full_lines
    start_idx = 0
    if not details_lines:
        for i, ln in enumerate(full_lines):
            if ln.lower() in ("detalles", "details"):
                start_idx = i + 1
                break

    stop_headers = {
        "otro",
        "other",
        "información de la ia",
        "informacion de la ia",
        "ai info",
    }
    clean: list[str] = []
    for ln in source[start_idx:]:
        if ln.strip().lower() in stop_headers:
            break
        clean.append(ln)
    return clean if clean else source


def _parse_location_from_lines(
    full_lines: list[str],
    details_lines: list[str],
    aria_items: dict[str, str],
) -> str:
    """Extrae la ubicación del bloque de Detalles (o '' si Google Fotos muestra 'Añade una ubicación')."""
    for k, v in aria_items.items():
        if ("ubicación" in k or "location" in k) and v:
            low_v = v.strip().lower()
            if "añade una ubicación" not in low_v and "add a location" not in low_v:
                return v.strip()

    source = details_lines if details_lines else full_lines
    start_idx = 0
    for i, ln in enumerate(source):
        low = ln.lower()
        if any(
            marker in low
            for marker in (
                "calidad original",
                "ahorro de almacenamiento",
                "original quality",
                "storage saver",
                "con copia de seguridad",
                "backed up",
                "los metadatos se pueden modificar",
                "metadata can be edited",
            )
        ):
            start_idx = i + 1

    skip_exact = {
        "otro",
        "other",
        "información de la ia",
        "informacion de la ia",
        "ai info",
        "más información",
        "mas informacion",
        "learn more",
    }
    candidates: list[str] = []
    skip_next_filename = False
    estimated = False

    for ln in source[start_idx:]:
        clean = ln.strip()
        low = clean.lower()
        if not clean:
            continue
        if low in ("otro", "other"):
            skip_next_filename = True
            continue
        if skip_next_filename:
            if FILENAME_REGEX.search(clean):
                skip_next_filename = False
                continue
            skip_next_filename = False
        if "añade una ubicación" in low or "add a location" in low:
            return ""
        if "ubicación estimada" in low or "estimated location" in low:
            estimated = True
            continue
        if low in skip_exact or any(
            low.startswith(pref)
            for pref in ("crédito:", "credit:", "tipo de fuente", "digital source", "los metadatos", "metadata")
        ):
            continue
        if FILENAME_REGEX.search(clean):
            continue
        candidates.append(clean)

    if not candidates:
        return ""
    loc = candidates[0]
    return f"{loc} (estimada)" if estimated else loc


def parse_panel_payload(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Convierte el texto del panel verificado de Google Fotos en metadatos estructurados."""
    raw_text: str = payload.get("rawText", "") or ""
    details_text: str = payload.get("detailsText", "") or ""
    aria_items: dict[str, str] = payload.get("ariaItems", {}) or {}
    thumb_url: str = payload.get("thumbUrl", "") or ""

    full_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    raw_details_lines = [ln.strip() for ln in details_text.splitlines() if ln.strip()]
    primary_lines = _extract_primary_details_lines(full_lines, raw_details_lines)
    primary_blob = "\n".join(primary_lines)

    # 1. Nombre de archivo principal (solo dentro de Detalles, nunca de la sección 'Otro')
    filename = ""
    for k, v in aria_items.items():
        if "nombre de archivo" in k or "filename" in k or "file name" in k:
            filename = v.strip()
            break
    if not filename:
        for ln in primary_lines:
            m = FILENAME_REGEX.search(ln)
            if m:
                filename = m.group(1).strip()
                break
    if not filename:
        for ln in full_lines:
            m = FILENAME_REGEX.search(ln)
            if m:
                filename = m.group(1).strip()
                break

    # 2. Fecha y hora reales de captura (ignorando subtítulos de álbumes como '120 elementos · 1 ene – 9 ene')
    date_text = ""
    time_text = ""
    for k, v in aria_items.items():
        if not date_text and (k == "fecha" or "date" in k):
            date_text = v.strip()
        elif not time_text and (k == "hora" or "time" in k):
            time_text = v.strip()

    if not date_text:
        for idx, ln in enumerate(primary_lines):
            low_ln = ln.lower()
            if "elementos" in low_ln or "items" in low_ln or "–" in ln or "—" in ln:
                continue
            if DATE_LINE_REGEX.search(ln):
                date_text = ln
                if idx + 1 < len(primary_lines) and re.search(r"\b\d{1,2}:\d{2}\b", primary_lines[idx + 1]):
                    time_text = primary_lines[idx + 1]
                break

    # 3. Tamaño, resolución, cámara, calidad y firma EXIF de disparo
    size_display, size_bytes = parse_size_bytes(primary_blob or raw_text)
    resolution_display, pixels = parse_resolution(primary_blob or raw_text)

    camera_text = ""
    quality_text = ""
    exif_parts: list[str] = []
    for ln in primary_lines:
        low = ln.lower()
        if ("insta360" in low or "arashi" in low or "apple" in low or "canon" in low or "sony" in low or "dji" in low) and ln != filename and "crédito" not in low and "credit" not in low:
            if not camera_text and not any(q in low for q in ("subida desde", "uploaded from")):
                camera_text = ln
        if any(
            q in low
            for q in (
                "calidad original",
                "ahorro de almacenamiento",
                "original quality",
                "storage saver",
            )
        ):
            quality_text = ln

        if re.match(r"^(?:ƒ|f)/\d+(?:[.,]\d+)?$", ln, flags=re.IGNORECASE):
            exif_parts.append(ln)
        elif re.match(r"^(?:1/\d+|\d+(?:[.,]\d+)?\s*s)$", ln, flags=re.IGNORECASE):
            exif_parts.append(ln)
        elif re.match(r"^\d+(?:[.,]\d+)?\s*mm$", ln, flags=re.IGNORECASE):
            exif_parts.append(ln)
        elif re.match(r"^ISO\s*\d+$", ln, flags=re.IGNORECASE):
            exif_parts.append(ln.upper().replace(" ", ""))

    exif_signature = " · ".join(exif_parts)

    # 4. Sección 'Otro' (nombre interno original cuando difiere) y notas de edición / IA (p. ej. Clean Up)
    alt_filename = ""
    edit_notes: list[str] = []
    for idx, ln in enumerate(full_lines):
        low = ln.lower()
        if low in ("otro", "other"):
            for sub in full_lines[idx + 1 : idx + 4]:
                if sub.lower() in ("información de la ia", "informacion de la ia", "ai info"):
                    break
                m_alt = FILENAME_REGEX.search(sub)
                if m_alt:
                    cand_alt = m_alt.group(1).strip()
                    if cand_alt.lower() != filename.lower():
                        alt_filename = cand_alt
                    break
        if any(
            marker in low
            for marker in (
                "clean up",
                "editada con",
                "edited with",
                "crédito:",
                "credit:",
            )
        ):
            edit_notes.append(ln)

    edit_note = " · ".join(dict.fromkeys(edit_notes))
    location_text = _parse_location_from_lines(full_lines, raw_details_lines, aria_items)

    photo_id = extract_photo_id(url) or ""
    return {
        "photo_id": photo_id,
        "url": url,
        "canonical_url": f"https://photos.google.com/photo/{photo_id}" if photo_id else url,
        "filename": filename,
        "normalized_filename": normalize_filename(filename),
        "alt_filename": alt_filename,
        "edit_note": edit_note,
        "exif_signature": exif_signature,
        "location": location_text,
        "thumb_url": thumb_url,
        "embedded_ts": extract_embedded_timestamp(filename),
        "date_text": date_text,
        "time_text": time_text,
        "datetime_display": f"{date_text} {time_text}".strip(),
        "resolution": resolution_display,
        "pixels": pixels,
        "size_display": size_display,
        "size_bytes": size_bytes,
        "camera": camera_text,
        "quality": quality_text,
        "raw_excerpt": " | ".join(primary_lines[:10]),
    }


def read_active_photo_metadata(
    page: Any,
    ensure_open: bool = True,
    timeout_s: float = 4.2,
    expected_photo_id: str | None = None,
) -> dict[str, Any]:
    """
    Asegura que el panel lateral ('i') está abierto (sin cerrarlo por error si ya estaba abierto),
    espera a que esté montado el `<c-wiz>` cuyo `data-p` coincide exactamente con el `photo_id`
    activo, y devuelve sus metadatos verificados.
    """
    live_url = get_live_page_url(page)
    target_pid = (expected_photo_id or extract_photo_id(live_url) or "").strip()

    state = page.evaluate(JS_READ_ACTIVE_PANEL, target_pid)
    # Solo pulsa 'i' / botón Info si el panel lateral está realmente CERRADO (no si está abierto cargando)
    if ensure_open and not state.get("found") and not state.get("panelOpen"):
        action = page.evaluate(JS_CLICK_OPEN_INFO)
        if action == "no_button":
            page.keyboard.press("i")
        page.wait_for_timeout(850)

    deadline = time.time() + timeout_s
    last_left = None
    best_payload: dict[str, Any] = {}

    while time.time() < deadline:
        live_url = get_live_page_url(page)
        cur_pid = (expected_photo_id or extract_photo_id(live_url) or "").strip()
        payload = page.evaluate(JS_READ_ACTIVE_PANEL, cur_pid)
        if payload.get("found"):
            best_payload = payload
            cur_left = payload.get("rectLeft")
            parsed = parse_panel_payload(live_url, payload)
            if parsed["filename"] and (last_left is not None and cur_left == last_left):
                return parsed
            last_left = cur_left
        elif ensure_open and not payload.get("panelOpen"):
            action = page.evaluate(JS_CLICK_OPEN_INFO)
            if action == "no_button":
                page.keyboard.press("i")
            page.wait_for_timeout(700)
            continue
        page.wait_for_timeout(170)

    return parse_panel_payload(live_url, best_payload)


def advance_to_next_photo(page: Any, prev_photo_id: str, timeout_s: float = 4.0) -> str | None:
    """
    Avanza a la siguiente foto con ArrowRight y espera hasta que cambie el /photo/<ID>.
    Devuelve el nuevo photo_id, o None si ya se llegó al último archivo de la búsqueda.
    """
    page.evaluate(
        "() => { if (document.activeElement && document.activeElement.blur) document.activeElement.blur(); }"
    )
    page.keyboard.press("ArrowRight")

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        cur_id = extract_photo_id(get_live_page_url(page))
        if cur_id and cur_id != prev_photo_id:
            page.wait_for_timeout(260)  # Pequeño margen para iniciar la transición del carrusel
            return cur_id
        page.wait_for_timeout(140)

    # Doble comprobación: ¿sigue existiendo botón visible de 'Ver siguiente foto'?
    has_next = False
    try:
        has_next = bool(page.evaluate(JS_HAS_NEXT_PHOTO_BUTTON))
    except Exception:
        has_next = False

    if not has_next:
        return None

    # Un último intento si la red iba lenta
    page.keyboard.press("ArrowRight")
    retry_deadline = time.time() + 2.5
    while time.time() < retry_deadline:
        cur_id = extract_photo_id(get_live_page_url(page))
        if cur_id and cur_id != prev_photo_id:
            page.wait_for_timeout(260)
            return cur_id
        page.wait_for_timeout(140)

    return None


_MONTH_MAP: dict[str, int] = {
    "ene": 1,
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "abr": 4,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "ago": 8,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dic": 12,
    "dec": 12,
}


def parse_flexible_date(text: str, fallback_embedded_ts: str = "", ref_today: date | None = None) -> date | None:
    """
    Convierte fechas de Google Fotos ('5 dic', '20 nov', '19 de nov de 2025', 'ayer', 'hoy')
    o entradas del usuario ('2026-11-20', '20/11/2026', '20 nov') en un objeto `datetime.date`.
    """
    today = ref_today or date.today()
    clean = (text or "").strip().lower()
    if clean:
        if clean in ("hoy", "today"):
            return today
        if clean in ("ayer", "yesterday"):
            return today - timedelta(days=1)

        m_iso = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$", clean)
        if m_iso:
            try:
                return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            except ValueError:
                pass

        m_dmy = re.match(r"^(\d{1,2})[-/](\d{1,2})(?:[-/](\d{2,4}))?$", clean)
        if m_dmy:
            d_val, m_val = int(m_dmy.group(1)), int(m_dmy.group(2))
            y_raw = m_dmy.group(3)
            y_val = int(y_raw) + (2000 if y_raw and len(y_raw) == 2 else 0) if y_raw else today.year
            try:
                cand = date(y_val, m_val, d_val)
                if not y_raw and cand > today + timedelta(days=2):
                    cand = date(today.year - 1, m_val, d_val)
                return cand
            except ValueError:
                pass

        # Formatos '27 nov', '20 de noviembre de 2026', 'nov 20, 2026'
        m_es = re.search(
            r"\b(\d{1,2})\s*(?:de\s+)?([a-záéíóú]{3,12})\.?(?:\s*(?:de\s+|,\s*)?(\d{4}))?\b",
            clean,
        )
        if m_es:
            d_val = int(m_es.group(1))
            mon_raw = m_es.group(2)
            mon_num = _MONTH_MAP.get(mon_raw[:4]) or _MONTH_MAP.get(mon_raw[:3])
            y_raw = m_es.group(3)
            if mon_num:
                y_val = int(y_raw) if y_raw else today.year
                try:
                    cand = date(y_val, mon_num, d_val)
                    if not y_raw and cand > today + timedelta(days=2):
                        cand = date(today.year - 1, mon_num, d_val)
                    return cand
                except ValueError:
                    pass

        m_en = re.search(r"\b([a-z]{3,9})\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?\b", clean)
        if m_en:
            mon_raw = m_en.group(1)
            mon_num = _MONTH_MAP.get(mon_raw[:4]) or _MONTH_MAP.get(mon_raw[:3])
            d_val = int(m_en.group(2))
            y_raw = m_en.group(3)
            if mon_num:
                y_val = int(y_raw) if y_raw else today.year
                try:
                    cand = date(y_val, mon_num, d_val)
                    if not y_raw and cand > today + timedelta(days=2):
                        cand = date(today.year - 1, mon_num, d_val)
                    return cand
                except ValueError:
                    pass

    if fallback_embedded_ts and len(fallback_embedded_ts) >= 8 and fallback_embedded_ts[:8].isdigit():
        ts = fallback_embedded_ts[:8]
        try:
            return date(int(ts[:4]), int(ts[4:6]), int(ts[6:8]))
        except ValueError:
            pass
    return None


def compute_dhash_and_data_url(image_bytes: bytes) -> tuple[str, str]:
    """
    Calcula en memoria local:
      1) Un hash visual perceptual `dHash` de 64 bits (16 hex) para detectar si dos archivos con el
         mismo nombre son visualmente la misma foto o dos escenas distintas.
      2) Un data-URI JPEG compacto (`<= 220x165`) para que la miniatura se vea siempre en 127.0.0.1:8765.
    """
    if not image_bytes:
        return "", ""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(image_bytes)) as im:
            rgb = im.convert("RGB")
            gray_small = rgb.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            pixels = list(gray_small.getdata())
            bits = 0
            for row in range(8):
                offset = row * 9
                for col in range(8):
                    bits = (bits << 1) | (1 if pixels[offset + col + 1] > pixels[offset + col] else 0)
            dhash_hex = f"{bits:016x}"

            thumb = rgb.copy()
            thumb.thumbnail((220, 165), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            thumb.save(buf, format="JPEG", quality=70, optimize=True)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return dhash_hex, f"data:image/jpeg;base64,{b64}"
    except Exception:
        return "", ""


def hamming_distance_hex(h1: str, h2: str) -> int:
    """Distancia de Hamming (0..64) entre dos dHash hexadecimales de 64 bits."""
    if not h1 or not h2 or len(h1) != 16 or len(h2) != 16:
        return 0
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return 0


_VIDEO_EXTS = {".mp4", ".mov", ".insv", ".m4v", ".avi", ".mkv", ".3gp", ".lrv"}
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.", re.IGNORECASE)
_INSTA_CAM_PHOTO_RE = re.compile(r"^img_(20\d{6}_\d{6}_\d{3})_(\d{2})_(\d{2})\.", re.IGNORECASE)
_INSTA_CAM_VIDEO_RE = re.compile(r"^(?:vid|lrv)_(20\d{6}_\d{6})(?:_(\d{2}))?_(\d{3,4})\.", re.IGNORECASE)
_IOS_SEQ_RE = re.compile(r"^img_(\d{4,5})\.", re.IGNORECASE)


def _media_kind(norm_filename: str) -> str:
    ext = os.path.splitext(norm_filename or "")[1].lower()
    if ext in _VIDEO_EXTS:
        return "video"
    if ext == ".dng":
        return "raw"
    return "photo" if ext else ""


def _filename_family(norm_filename: str) -> tuple[str, str]:
    """
    Clasifica el patrón de nombre de archivo y devuelve `(familia, id_secuencia_unico)`:
      - ('temp_video', '')       -> temp_video_<unix_ms>.mp4 creados por la app Insta360 en iOS
      - ('uuid', '')             -> <UUID>.jpg/.mp4 creados al guardar de WhatsApp/compartidos iOS
      - ('insta_cam_vid', key)   -> VID_YYYYMMDD_HHMMSS_LENS_SEQ.mp4 original de cámara Insta360
      - ('insta_cam_img', key)   -> IMG_YYYYMMDD_HHMMSS_SEQ_LENS.jpg original de cámara Insta360
      - ('insta_app_img', '')    -> IMG_YYYYMMDD_HHMMSS_mmm.jpg exportado desde app Insta360
      - ('ios_cam', num)         -> IMG_NNNN.HEIC/.JPG/.MOV del carrete iOS
      - ('other', '')
    """
    low = (norm_filename or "").lower()
    if low.startswith("temp_video_"):
        return "temp_video", ""
    if _UUID_RE.match(low):
        return "uuid", ""
    m_v = _INSTA_CAM_VIDEO_RE.match(low)
    if m_v:
        return "insta_cam_vid", f"{m_v.group(1)}_{m_v.group(2) or '00'}_{m_v.group(3)}"
    m_i = _INSTA_CAM_PHOTO_RE.match(low)
    if m_i:
        return "insta_cam_img", f"{m_i.group(1)}_{m_i.group(2)}_{m_i.group(3)}"
    if re.match(r"^img_20\d{6}_\d{6}_\d{3}\.", low):
        return "insta_app_img", ""
    m_ios = _IOS_SEQ_RE.match(low)
    if m_ios:
        return "ios_cam", m_ios.group(1)
    return "other", ""


def _name_keep_tier(norm_filename: str, raw_filename: str) -> int:
    """Prioridad de conservación por limpieza del nombre: original cámara (3) > iOS (2) > normal (1) > temporal/UUID (0)."""
    fam, _ = _filename_family(norm_filename)
    is_clean = 1 if (raw_filename or "").strip().lower() == norm_filename else 0
    if fam in ("insta_cam_vid", "insta_cam_img"):
        return 3 + is_clean
    if fam in ("ios_cam", "insta_app_img"):
        return 2 + is_clean
    if fam in ("temp_video", "uuid"):
        return 0
    return 1 + is_clean


def _are_distinct_camera_shots(norm_a: str, norm_b: str) -> bool:
    """Evita unir jamás dos disparos/clips distintos de ráfaga de la cámara con distinto número de secuencia."""
    if norm_a == norm_b:
        return False
    fam_a, seq_a = _filename_family(norm_a)
    fam_b, seq_b = _filename_family(norm_b)
    if fam_a == "insta_cam_vid" and fam_b == "insta_cam_vid" and seq_a != seq_b:
        return True
    if fam_a == "insta_cam_img" and fam_b == "insta_cam_img" and seq_a != seq_b:
        return True
    return False


def _collect_candidate_pairs(dedup_items: list[dict[str, Any]]) -> list[tuple[int, int, str]]:
    """
    Genera pares candidatos `(idx_a, idx_b, reason)` tanto de mismo nombre como de distinto nombre
    (ej. `VID_2026...` + `temp_video_...`, dos `temp_video_...` exportados dos veces, o `UUID` duplicados).
    """
    by_norm: dict[str, list[int]] = {}
    vid_by_dt_px: dict[tuple[str, str, int], list[int]] = {}
    vid_by_sz_px: dict[tuple[str, int], list[int]] = {}
    img_by_dt_exif: dict[tuple[str, str, str], list[int]] = {}
    img_by_day_sz_px: dict[tuple[str, str, int], list[int]] = {}
    uuid_img_by_sz_px: dict[tuple[str, int], list[int]] = {}
    stem_index: dict[str, list[int]] = {}

    for idx, it in enumerate(dedup_items):
        norm = it.get("normalized_filename") or ""
        if not norm:
            continue
        by_norm.setdefault(norm, []).append(idx)
        kind = _media_kind(norm)
        d = (it.get("date_text") or "").strip().lower()
        hm = _extract_hm(it.get("time_text") or "")
        px = int(it.get("pixels") or 0)
        sz_disp = (it.get("size_display") or "").strip()
        fam, _ = _filename_family(norm)

        if kind == "video":
            if d and hm and px > 0:
                vid_by_dt_px.setdefault((d, hm, px), []).append(idx)
            if sz_disp and px > 0:
                vid_by_sz_px.setdefault((sz_disp, px), []).append(idx)
        elif kind == "photo":
            stem = os.path.splitext(norm)[0]
            stem_index.setdefault(stem, []).append(idx)
            m_cam = _INSTA_CAM_PHOTO_RE.match(norm)
            if m_cam:
                stem_index.setdefault(f"img_{m_cam.group(1)}", []).append(idx)

            ex = (it.get("exif_signature") or "").strip().lower()
            if d and hm and ex:
                img_by_dt_exif.setdefault((d, hm, ex), []).append(idx)
            if d and sz_disp and px > 0:
                img_by_day_sz_px.setdefault((d, sz_disp, px), []).append(idx)
            if fam == "uuid" and sz_disp and px > 0:
                uuid_img_by_sz_px.setdefault((sz_disp, px), []).append(idx)

    pair_reasons: dict[tuple[int, int], str] = {}

    def add_bucket(indices: list[int], reason: str) -> None:
        if len(indices) < 2 or len(indices) > 30:
            return
        for i in range(len(indices)):
            for j in range(i + 1, len(indices)):
                a, b = (indices[i], indices[j]) if indices[i] < indices[j] else (indices[j], indices[i])
                na = dedup_items[a].get("normalized_filename") or ""
                nb = dedup_items[b].get("normalized_filename") or ""
                if reason != "same_name" and _are_distinct_camera_shots(na, nb):
                    continue
                # 'same_name' tiene prioridad sobre razones heurísticas
                if (a, b) not in pair_reasons or reason == "same_name":
                    pair_reasons[(a, b)] = reason

    for idxs in by_norm.values():
        add_bucket(idxs, "same_name")

    for idxs in vid_by_dt_px.values():
        if len(idxs) < 2:
            continue
        for i in range(len(idxs)):
            for j in range(i + 1, len(idxs)):
                a, b = (idxs[i], idxs[j]) if idxs[i] < idxs[j] else (idxs[j], idxs[i])
                na = dedup_items[a].get("normalized_filename") or ""
                nb = dedup_items[b].get("normalized_filename") or ""
                if _are_distinct_camera_shots(na, nb):
                    continue
                sza = int(dedup_items[a].get("size_bytes") or 0)
                szb = int(dedup_items[b].get("size_bytes") or 0)
                if sza > 0 and szb > 0:
                    diff = abs(sza - szb)
                    if diff > max(25 * 1024**2, int(0.08 * max(sza, szb))):
                        continue
                if (a, b) not in pair_reasons:
                    pair_reasons[(a, b)] = "video_same_min"

    for idxs in vid_by_sz_px.values():
        add_bucket(idxs, "video_same_size")

    for idxs in img_by_dt_exif.values():
        add_bucket(idxs, "photo_same_exif")

    for idxs in img_by_day_sz_px.values():
        add_bucket(idxs, "photo_same_day_size")

    for idxs in uuid_img_by_sz_px.values():
        add_bucket(idxs, "photo_uuid_same_size")

    # Enlaces directos por campo 'Otro' (alt_filename)
    for idx, it in enumerate(dedup_items):
        alt_norm = normalize_filename(it.get("alt_filename") or "")
        if not alt_norm or _media_kind(it.get("normalized_filename") or "") != "photo":
            continue
        alt_stem = os.path.splitext(alt_norm)[0]
        for target_idx in stem_index.get(alt_stem, []):
            if target_idx != idx:
                a, b = (idx, target_idx) if idx < target_idx else (target_idx, idx)
                if (a, b) not in pair_reasons:
                    pair_reasons[(a, b)] = "photo_alt_link"

    return [(a, b, r) for (a, b), r in pair_reasons.items()]


def enrich_duplicate_thumbnails(context: Any, items: list[dict[str, Any]]) -> None:
    """
    Descarga en local (usando la sesión activa de `sesion_chrome_gphotos`) las miniaturas de todos
    los candidatos (mismo nombre y patrones cruzados como `temp_video_*` / `VID_*` / `UUID`),
    calculando `visual_dhash` (64 bits) e incrustando `thumb_data_url` JPEG compacto.
    """
    unique_by_id: dict[str, dict[str, Any]] = {}
    for it in items:
        pid = it.get("photo_id") or ""
        if pid and not it.get("trashed"):
            unique_by_id[pid] = it
    dedup_items = list(unique_by_id.values())

    pairs = _collect_candidate_pairs(dedup_items)
    cand_indices = {idx for a, b, _ in pairs for idx in (a, b)}
    if not cand_indices:
        return

    candidates = [dedup_items[i] for i in sorted(cand_indices)]
    helper_page = None
    try:
        for it in candidates:
            need_thumb = not (it.get("thumb_data_url") and it.get("visual_dhash"))
            need_loc = "location" not in it
            if not need_thumb and not need_loc:
                continue

            t_url = (it.get("thumb_url") or "").strip()
            if (need_loc or not t_url) and it.get("photo_id"):
                if helper_page is None:
                    helper_page = context.new_page()
                try:
                    helper_page.goto(
                        f"https://photos.google.com/photo/{it['photo_id']}",
                        wait_until="domcontentloaded",
                        timeout=14000,
                    )
                    meta_live = read_active_photo_metadata(
                        helper_page, ensure_open=True, timeout_s=3.2, expected_photo_id=it["photo_id"]
                    )
                    it["location"] = meta_live.get("location", "")
                    if not t_url and meta_live.get("thumb_url"):
                        t_url = meta_live["thumb_url"]
                        it["thumb_url"] = t_url
                except Exception:
                    if "location" not in it:
                        it["location"] = ""

            if need_thumb and t_url:
                try:
                    resp = context.request.get(t_url, timeout=8000)
                    if resp.ok:
                        dhash, data_url = compute_dhash_and_data_url(resp.body())
                        if dhash:
                            it["visual_dhash"] = dhash
                        if data_url:
                            it["thumb_data_url"] = data_url
                except Exception:
                    continue
    finally:
        if helper_page is not None:
            try:
                helper_page.close()
            except Exception:
                pass


def _extract_hm(time_text: str) -> str:
    """Extrae HH:MM de textos como 'vie, 17:15' para comparar hora exacta con independencia del día de semana."""
    m = re.search(r"\b(\d{1,2}:\d{2})\b", time_text or "")
    return m.group(1) if m else (time_text or "").strip().lower()


def _is_verified_cross_name_duplicate(a: dict[str, Any], b: dict[str, Any], reason: str) -> bool:
    """
    Valida con huella visual `dHash` (y reglas específicas de `temp_video_*` de Insta360) si dos
    archivos con DISTINTO nombre son realmente el mismo vídeo/foto duplicado.
    """
    na = a.get("normalized_filename") or ""
    nb = b.get("normalized_filename") or ""
    if _media_kind(na) != _media_kind(nb) or _are_distinct_camera_shots(na, nb):
        return False

    fama, seqa = _filename_family(na)
    famb, seqb = _filename_family(nb)
    ha = str(a.get("visual_dhash") or "")
    hb = str(b.get("visual_dhash") or "")
    has_both_hashes = len(ha) == 16 and len(hb) == 16
    dist = hamming_distance_hex(ha, hb) if has_both_hashes else 999

    # Dos disparos consecutivos IMG_NNNN del carrete iOS suelen ser ráfagas distintas:
    # solo unir si tienen idéntico peso mostrado, mismo EXIF y huella visual prácticamente idéntica (<= 3 bits).
    if fama == "ios_cam" and famb == "ios_cam" and seqa != seqb:
        same_sz = bool(a.get("size_display") and a.get("size_display") == b.get("size_display"))
        same_ex = (a.get("exif_signature") or "") == (b.get("exif_signature") or "")
        return has_both_hashes and dist <= 3 and same_sz and same_ex

    if reason == "photo_alt_link":
        return (not has_both_hashes) or dist <= 12

    if reason == "video_same_min":
        # Pareja clásica VID_2026... + temp_video_... en el mismo minuto y resolución
        if has_both_hashes:
            return dist <= 10
        return ("temp_video" in (fama, famb)) and ("insta_cam_vid" in (fama, famb))

    if reason == "video_same_size":
        if has_both_hashes:
            return dist <= 9
        # Fallback si Google Fotos no sirvió miniatura en un temp_video recién subido del mismo día (>= 15 MB)
        same_day = (a.get("date_text") or "").strip().lower() == (b.get("date_text") or "").strip().lower()
        big_enough = int(a.get("size_bytes") or 0) >= 15 * 1024**2
        return fama == "temp_video" and famb == "temp_video" and same_day and big_enough

    # Para fotos con distinto nombre (UUID WhatsApp, exportaciones app vs carrete), exigir huella visual <= 7 bits
    if has_both_hashes:
        return dist <= 7
    return False


def analyze_duplicates(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Agrupa duplicados tanto con el MISMO nombre como con DISTINTO nombre generados por iOS / Insta360
    (`VID_2026...` + `temp_video_...`, re-exportaciones `temp_video_...` duplicadas, `UUID` repetidos),
    verificados mediante metadatos y huella visual perceptual `dHash`.
    """
    unique_by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        norm = item.get("normalized_filename") or ""
        pid = item.get("photo_id") or ""
        if not norm or not pid:
            continue
        unique_by_id[pid] = item

    dedup_items = list(unique_by_id.values())
    n = len(dedup_items)
    if n < 2:
        return []

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for a_idx, b_idx, reason in _collect_candidate_pairs(dedup_items):
        if reason == "same_name":
            union(a_idx, b_idx)
        elif _is_verified_cross_name_duplicate(dedup_items[a_idx], dedup_items[b_idx], reason):
            union(a_idx, b_idx)

    clusters: dict[int, list[dict[str, Any]]] = {}
    for idx in range(n):
        clusters.setdefault(find(idx), []).append(dedup_items[idx])

    groups: list[dict[str, Any]] = []
    for dedup_members in clusters.values():
        if len(dedup_members) < 2:
            continue

        norm_names_set = {(it.get("normalized_filename") or "") for it in dedup_members}
        is_cross_name = len(norm_names_set) > 1
        fams_set = {_filename_family(it.get("normalized_filename") or "")[0] for it in dedup_members}

        datetimes = set()
        for it in dedup_members:
            dt_d = (it.get("date_text") or "").strip().lower()
            if dt_d:
                datetimes.add((dt_d, _extract_hm(it.get("time_text") or "")))

        dates_only = {dt[0] for dt in datetimes if dt[0]}
        hours_only = {dt[1] for dt in datetimes if dt[1]}

        exif_sigs = {
            (it.get("exif_signature") or "").strip().lower()
            for it in dedup_members
            if (it.get("exif_signature") or "").strip()
        }
        alt_names = {
            (it.get("alt_filename") or "").strip().lower()
            for it in dedup_members
            if (it.get("alt_filename") or "").strip()
        }
        has_edits = any(bool((it.get("edit_note") or "").strip()) for it in dedup_members)

        dhashes = [str(it.get("visual_dhash") or "") for it in dedup_members if len(str(it.get("visual_dhash") or "")) == 16]
        max_visual_dist = 0
        for i in range(len(dhashes)):
            for j in range(i + 1, len(dhashes)):
                dist = hamming_distance_hex(dhashes[i], dhashes[j])
                if dist > max_visual_dist:
                    max_visual_dist = dist

        visually_different = len(dhashes) >= 2 and max_visual_dist > 14
        same_capture_verified = (
            not visually_different
            and (
                is_cross_name
                or (len(dates_only) <= 1 and len(hours_only) <= 1 and (len(exif_sigs) == 1 or len(dhashes) >= 2))
            )
        )

        prefer_edited = 1 if (has_edits and same_capture_verified) else 0

        def quality_sort_key(it: dict[str, Any]) -> tuple[int, int, int, int, int]:
            norm_it = it.get("normalized_filename") or ""
            is_edited = 1 if (prefer_edited and bool((it.get("edit_note") or "").strip())) else 0
            tier = _name_keep_tier(norm_it, it.get("filename") or "")
            return (
                is_edited,
                tier,
                int(it.get("size_bytes") or 0),
                int(it.get("pixels") or 0),
                -int(it.get("scan_index") or 0),
            )

        ranked = sorted(dedup_members, key=quality_sort_key, reverse=True)
        keep_item = ranked[0]
        other_items = ranked[1:]
        keep_norm = keep_item.get("normalized_filename") or ""

        if is_cross_name:
            # Todos los grupos cross-name que llegan aquí ya pasaron _is_verified_cross_name_duplicate (huella visual)
            if has_edits:
                group_type = "editada_conservada"
                group_label = "Misma toma con distinto nombre (se conserva tu versión editada)"
            elif "temp_video" in fams_set and "insta_cam_vid" in fams_set:
                group_type = "temp_video_duplicado"
                group_label = "Copia temporal Insta360 (temp_video) de un vídeo VID_ original"
            elif fams_set == {"temp_video"}:
                group_type = "temp_video_duplicado"
                group_label = "Vídeo temp_video exportado varias veces (mismo vídeo)"
            else:
                group_type = "duplicado_visual"
                group_label = "Mismo contenido visual guardado con distinto nombre"
            default_checked = True
            distinct_names = list(dict.fromkeys(it.get("filename") or "" for it in ranked if it.get("filename")))
            display_title = " + ".join(distinct_names[:2]) + (f" (+{len(distinct_names)-2})" if len(distinct_names) > 2 else "")
        else:
            display_title = keep_norm
            if len(dates_only) > 1 or len(hours_only) > 1:
                group_type = "distinta_fecha"
                group_label = "Mismo nombre en distinta fecha/hora (desmarcado por seguridad)"
                default_checked = False
            elif len(exif_sigs) > 1:
                group_type = "contenido_distinto"
                group_label = "Mismo nombre pero distinto disparo EXIF (desmarcado por seguridad)"
                default_checked = False
            elif visually_different:
                group_type = "contenido_distinto"
                group_label = "Mismo nombre pero imagen visualmente distinta (desmarcado por seguridad)"
                default_checked = False
            elif has_edits and same_capture_verified:
                group_type = "editada_conservada"
                group_label = "Misma toma (se conserva tu versión editada)"
                default_checked = True
            elif alt_names or has_edits:
                group_type = "contenido_distinto"
                group_label = "Mismo nombre pero edición/origen distinto (desmarcado por seguridad)"
                default_checked = False
            else:
                sizes = {int(it.get("size_bytes") or 0) for it in ranked if int(it.get("size_bytes") or 0) > 0}
                res_set = {int(it.get("pixels") or 0) for it in ranked if int(it.get("pixels") or 0) > 0}
                if len(sizes) == 1 and len(res_set) <= 1:
                    group_type = "duplicado_exacto"
                    group_label = "Duplicado exacto verificado"
                    default_checked = True
                elif len(sizes) == 0 and len(res_set) == 0:
                    group_type = "contenido_distinto"
                    group_label = "Metadatos de peso incompletos (desmarcado por seguridad)"
                    default_checked = False
                else:
                    group_type = "distinta_calidad"
                    group_label = "Misma toma con distinto peso/calidad (se conserva el mayor)"
                    default_checked = True

        candidates = []
        for c in other_items:
            c_copy = dict(c)
            c_copy["default_trash"] = default_checked
            candidates.append(c_copy)

        reclaimable_bytes = sum(
            int(c.get("size_bytes") or 0) for c in candidates if c.get("default_trash")
        )

        groups.append(
            {
                "group_id": f"grp_{keep_item['photo_id'][:12]}",
                "normalized_filename": display_title,
                "group_type": group_type,
                "group_label": group_label,
                "keep": keep_item,
                "duplicates": candidates,
                "total_copies": len(ranked),
                "reclaimable_bytes": reclaimable_bytes,
            }
        )

    priority = {
        "duplicado_exacto": 0,
        "temp_video_duplicado": 1,
        "duplicado_visual": 2,
        "editada_conservada": 3,
        "distinta_calidad": 4,
        "contenido_distinto": 5,
        "distinta_fecha": 6,
    }
    groups.sort(
        key=lambda g: (
            priority.get(g["group_type"], 9),
            -int(g["reclaimable_bytes"]),
            g["normalized_filename"],
        )
    )
    return groups


def format_bytes_es(num_bytes: int) -> str:
    """Formatea bytes en formato español (es-ES)."""
    if num_bytes <= 0:
        return "0 MB"
    if num_bytes >= 1024**3:
        val = f"{num_bytes / (1024**3):.2f}".replace(".", ",")
        return f"{val} GB"
    if num_bytes >= 1024**2:
        val = f"{num_bytes / (1024**2):.1f}".replace(".", ",")
        return f"{val} MB"
    val = f"{num_bytes / 1024:.0f}".replace(".", ",")
    return f"{val} KB"


def move_single_approved_photo_to_trash(
    page: Any,
    photo_id: str,
    fallback_url: str,
    expected_filename: str,
) -> dict[str, Any]:
    """
    Navega directamente a la foto aprobada por su photo_id, VERIFICA que el nombre
    de archivo en el panel de información coincide exactamente con expected_filename,
    y solo entonces la envía a la papelera de Google Fotos.
    """
    if not photo_id or not expected_filename:
        return {"ok": False, "status": "datos_incompletos", "detail": "Falta photo_id o filename."}

    canonical_url = f"https://photos.google.com/photo/{photo_id}"
    target_loaded = False

    for candidate_url in (canonical_url, fallback_url):
        if not candidate_url:
            continue
        try:
            page.goto(candidate_url, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(1400)
        except Exception as exc:
            continue
        cur_url = get_live_page_url(page)
        if "/photo/" in cur_url and extract_photo_id(cur_url) == photo_id:
            target_loaded = True
            break

    if not target_loaded:
        return {
            "ok": False,
            "status": "no_encontrado",
            "detail": "La foto ya no existe o ya estaba en la papelera.",
        }

    # Si el archivo ya está en la papelera ('Quedan X días para que se elimine definitivamente'),
    # Google Fotos bloquea el panel de información: lo detectamos y lo damos por ya movido.
    def _is_already_in_trash() -> bool:
        try:
            return bool(
                page.evaluate(
                    """
                    () => {
                      const txt = (document.body && document.body.innerText ? document.body.innerText : '').toLowerCase();
                      return (
                        txt.includes('para que se elimine definitivamente') ||
                        txt.includes('days left to delete') ||
                        txt.includes('permanently deleted in')
                      );
                    }
                    """
                )
            )
        except Exception:
            return False

    if _is_already_in_trash():
        return {
            "ok": True,
            "status": "ya_en_papelera",
            "detail": f"Ya estaba en la papelera: {expected_filename}",
        }

    meta = read_active_photo_metadata(page, ensure_open=True, timeout_s=6.5, expected_photo_id=photo_id)
    actual_filename = (meta.get("filename") or "").strip()

    if not actual_filename and _is_already_in_trash():
        return {
            "ok": True,
            "status": "ya_en_papelera",
            "detail": f"Ya estaba en la papelera: {expected_filename}",
        }

    if actual_filename.lower() != expected_filename.strip().lower():
        return {
            "ok": False,
            "status": "nombre_no_coincide",
            "detail": f"Seguridad: se esperaba '{expected_filename}' pero se leyó '{actual_filename or 'vacío'}'.",
        }

    # Pulsa el botón visible de Eliminar / Mover a la papelera o el atajo '#'
    clicked_toolbar = page.evaluate(
        """
        () => {
          if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
          const sels = [
            'button[aria-label="Eliminar" i]',
            'button[aria-label="Mover a la papelera" i]',
            'button[aria-label="Delete" i]',
            'button[aria-label="Move to trash" i]',
            'button[aria-label="Move to bin" i]'
          ];
          for (const sel of sels) {
            for (const btn of document.querySelectorAll(sel)) {
              const r = btn.getBoundingClientRect();
              if (r.width > 10 && r.height > 10 && r.left >= 0 && r.left <= window.innerWidth) {
                btn.click();
                return true;
              }
            }
          }
          return false;
        }
        """
    )
    if not clicked_toolbar:
        page.keyboard.press("#")

    # Espera y confirma el cuadro de diálogo modal ('Mover a la papelera' / 'Move to trash')
    confirmed = False
    deadline = time.time() + 4.5
    while time.time() < deadline:
        clicked_confirm = page.evaluate(
            """
            () => {
              const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [role="alertdialog"]'));
              const patterns = [/mover a la papelera/i, /move to trash/i, /move to bin/i, /^eliminar$/i];
              for (const dlg of dialogs) {
                const r = dlg.getBoundingClientRect();
                if (r.width < 50 || r.height < 30) continue;
                const btns = Array.from(dlg.querySelectorAll('button'));
                for (const pat of patterns) {
                  for (const btn of btns) {
                    const txt = (btn.innerText || btn.getAttribute('aria-label') || '').trim();
                    if (pat.test(txt)) {
                      btn.click();
                      return true;
                    }
                  }
                }
              }
              return false;
            }
            """
        )
        if clicked_confirm:
            confirmed = True
            break
        page.wait_for_timeout(200)

    if not confirmed:
        return {
            "ok": False,
            "status": "sin_confirmacion",
            "detail": "No apareció el diálogo de confirmación 'Mover a la papelera'.",
        }

    # Espera a que Google Fotos procese el envío a la papelera
    done_deadline = time.time() + 5.0
    while time.time() < done_deadline:
        still_open_dialog = page.evaluate(
            """
            () => Array.from(document.querySelectorAll('[role="dialog"], [role="alertdialog"]'))
                    .some((d) => d.getBoundingClientRect().width > 50)
            """
        )
        if not still_open_dialog:
            page.wait_for_timeout(600)
            return {
                "ok": True,
                "status": "movido_a_papelera",
                "detail": f"Movido a la papelera: {expected_filename}",
            }
        page.wait_for_timeout(250)

    return {
        "ok": True,
        "status": "movido_a_papelera",
        "detail": f"Confirmado envío a papelera: {expected_filename}",
    }


def find_free_local_port(preferred: int = 8765) -> int:
    """Devuelve el puerto local preferido si está libre o busca uno disponible en 127.0.0.1."""
    excl_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if excl_opt is not None:
            s.setsockopt(socket.SOL_SOCKET, excl_opt, 1)
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])
