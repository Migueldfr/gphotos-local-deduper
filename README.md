# Google Photos Local Deduper (100 % Local)

Herramienta **100 % local** en Python para auditar, comparar visualmente y mover a la papelera de Google Fotos tus fotos y vídeos duplicados (sin APIs externas, sin cuotas y sin que tus fotos salgan de tu PC).

Detecta tanto duplicados con el **mismo nombre** como duplicados ocultos con **distinto nombre** (copias temporales `temp_video_*` de Insta360 frente a sus `VID_*` originales, exportaciones repetidas, archivos `UUID` guardados varias veces desde WhatsApp/iOS, o versiones editadas con *Clean Up* de iOS).

![Demostración del escáner y panel de revisión 100 % local](./assets/demo.gif)

---

## Requisitos

- Python 3.10+
- Google Chrome o Microsoft Edge instalado en el equipo
- Dependencias Python:

```bash
pip install -r requirements.txt
```

*(Si no usas Chrome/Edge del sistema, instala Chromium con `playwright install chromium`)*.

---

## Cómo usarla (2 pasos, 100 % local)

En Windows puedes hacer doble clic en **`EJECUTAR_LIMPIEZA.bat`** o ejecutar en terminal:

### Paso 1 — Escaneo en modo solo lectura (`1_escanear.py`)

```bash
python 1_escanear.py
```

También admite parámetros directos por CLI (útil para acotar fechas):

```bash
python 1_escanear.py --all --since 2026-11-20
```

- Abre tu **Google Chrome / Edge oficial** con un perfil local dedicado en `./sesion_chrome_gphotos` (para iniciar sesión con normalidad en Google sin bloqueos).
- Recorre tu biblioteca o búsqueda **sin borrar ni modificar nada**, vinculando cada lectura estrictamente al panel `<c-wiz>` del `/photo/<ID>` activo para no arrastrar metadatos de la foto anterior.
- Extrae nombre de archivo, fecha/hora, resolución, peso, EXIF de disparo, ubicación (si existe), notas de edición y descarga en local una miniatura para calcular su huella visual perceptual (**`dHash` de 64 bits**).

### Paso 2 — Revisión visual en bloque y envío a papelera (`2_revisar_y_borrar.py`)

Al terminar el escaneo se abre automáticamente un panel web local en **`http://127.0.0.1:8765`** (o ejecútalo directamente con `python 2_revisar_y_borrar.py`):

- **`🛡️ CONSERVAR`:** prioriza automáticamente el original de cámara (`VID_*` / `IMG_*`), tu versión editada (si es la misma toma verificada) o la copia de mayor peso/resolución.
- **Comparación visual (`dHash`):** agrupa duplicados reales incluso si tienen distinto nombre (`temp_video_*`, `UUID`, `(1)`, `- copia`) y desmarca por seguridad colisiones de fecha/hora, distinto EXIF o imágenes visualmente distintas.
- **Control total:** puedes ver las miniaturas cara a cara, pulsar **`Conservar esta`**, **`Conservar todas`** o exportar todo a **CSV/Excel**.
- **Borrado seguro:** al pulsar **«Mover seleccionados a la Papelera»**, abre cada enlace aprobado, **verifica que el nombre del archivo coincide exactamente** (y detecta si ya estaba en la papelera) antes de enviarlo a `https://photos.google.com/trash` (donde permanece recuperable 60 días).

---

## Pruebas locales (sintéticas, sin sesión real)

```bash
python tests/test_deduper.py
```

---

## Nota de mantenimiento y privacidad

- **Privacidad:** todo ocurre localmente entre tu navegador (`127.0.0.1`) y `photos.google.com`. Las carpetas `datos/` y `sesion_chrome_gphotos/` están excluidas en `.gitignore`.
- **Dependencia de la web:** al interactuar con la interfaz web de Google Fotos, futuros cambios en el DOM de `photos.google.com` pueden requerir ajustar los selectores en `gphotos_deduper.py`.
