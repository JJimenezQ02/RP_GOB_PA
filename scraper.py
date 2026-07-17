"""Scraper del Registro Publico de Panama (Busqueda de Folios).

Automatiza el portal Blazor Server con Playwright siguiendo la estrategia
documentada en requisitos/PlanScraping.md. El unico paso manual es la
resolucion del reCAPTCHA al iniciar sesion.

Uso:
    python scraper.py                       (usa la lista FOLIOS_A_BUSCAR)
    python scraper.py --folios 44,45,102    (sobrescribe la lista)
    python scraper.py --archivo-folios folios.txt
"""

import argparse
import json
import logging
import os
import re
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv
from playwright.sync_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
    expect,
    sync_playwright,
)

URL_PORTAL = "https://www.rp.gob.pa/"

# Lista de folios (ID) a buscar. Editar aqui los valores a iterar.
# Puede sobrescribirse puntualmente con --folios o --archivo-folios.
FOLIOS_A_BUSCAR = ["11", "67"]
SELECTOR_FILAS = "table.dxbs-table tbody tr:not(.dxbs-filter-row)"
SELECTOR_CONTENIDO_PESTANA = "div.ventana-con-tab-control > div.tabestado"

# Columnas segun la seccion 8 del plan. El mapeo real se lee de los
# encabezados de la tabla; este orden solo se usa como respaldo.
ORDEN_RESPALDO = [
    "ID", "FOLIO", "MODULO", "CODIGO_UBICACION",
    "MUNICIPIO", "PROPIETARIOS", "ESTADO_FOLIO_REAL", "EDIFICIO",
]

ENCABEZADOS_ESPERADOS = {
    "id": "ID",
    "folio": "FOLIO",
    "modulo": "MODULO",
    "codigo ubicacion": "CODIGO_UBICACION",
    "municipio": "MUNICIPIO",
    "propietarios": "PROPIETARIOS",
    "estado folio real": "ESTADO_FOLIO_REAL",
    "edificio": "EDIFICIO",
}

# Solo se explora la pestaña "Datos Generales"; las demás ya no se extraen.
PESTANA_DATOS_GENERALES = "Datos Generales"

# Mapeo etiqueta del <dt> (normalizada) -> campo del JSON/CSV de salida.
# La normalización elimina acentos, dos puntos y espacios sobrantes.
MAPEO_DATOS_GENERALES = {
    "fecha de inscripcion": "FECHA_INSCRIPCION",
    "propietario": "PROPIETARIOS",
    "domicilio": "DOMICILIO",
    "uso del suelo": "USO_DE_SUELO",
    "otro tipo": "OTRO_TIPO",
    "descripcion": "DESCRIPCION",
    "por edificio": "POR_EDIFICIO",
    "% de proindiviso": "PORC_PROINDIVISO",
    "cedula catastral": "CEDULA_CATASTRAL",
    "valor": "VALOR",
    "valor del terreno": "VALOR_TERRENO",
    "valor de mejoras": "VALOR_MEJORAS",
    "valor del traspaso": "VALOR_TRASPASO",
    "numero de plano": "NUMERO_PLANO",
    "fecha de construccion": "FECHA_CONSTRUCCION",
    "fecha de ocupacion": "FECHA_OCUPACION",
    "lote": "LOTE",
    "superficie inicial": "SUPERFICIE_INICIAL",
    "superficie / resto libre": "SUPERFICIE_RESTO_LIBRE",
    "colindancias": "COLINDANCIAS",
}

# Campos provenientes de Datos Generales, en el orden deseado del CSV.
CAMPOS_DATOS_GENERALES = [
    "FECHA_INSCRIPCION", "DOMICILIO", "USO_DE_SUELO", "OTRO_TIPO",
    "DESCRIPCION", "POR_EDIFICIO", "PORC_PROINDIVISO", "CEDULA_CATASTRAL",
    "VALOR", "VALOR_TERRENO", "VALOR_MEJORAS", "VALOR_TRASPASO",
    "NUMERO_PLANO", "FECHA_CONSTRUCCION", "FECHA_OCUPACION", "LOTE",
    "SUPERFICIE_INICIAL", "SUPERFICIE_RESTO_LIBRE", "COLINDANCIAS",
]

# Orden final de columnas del CSV consolidado.
COLUMNAS_CSV = [
    "FOLIO", "MODULO", "CODIGO_UBICACION", "MUNICIPIO", "PROPIETARIOS",
    "ESTADO_FOLIO_REAL", "EDIFICIO", "FECHA_INSCRIPCION", "DOMICILIO",
    "USO_DE_SUELO", "OTRO_TIPO", "DESCRIPCION", "POR_EDIFICIO",
    "PORC_PROINDIVISO", "CEDULA_CATASTRAL", "VALOR", "VALOR_TERRENO",
    "VALOR_MEJORAS", "VALOR_TRASPASO", "NUMERO_PLANO", "FECHA_CONSTRUCCION",
    "FECHA_OCUPACION", "LOTE", "SUPERFICIE_INICIAL", "SUPERFICIE_RESTO_LIBRE",
    "COLINDANCIAS", "_folio_buscado", "_pagina", "_carpeta", "_estado",
]


class CircuitoPerdidoError(RuntimeError):
    """Blazor perdio el circuito SignalR; la sesion ya no es valida."""


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def configurar_logging(dir_salida: Path) -> None:
    formato = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    raiz = logging.getLogger()
    raiz.setLevel(logging.INFO)

    consola = logging.StreamHandler(sys.stdout)
    consola.setFormatter(formato)
    raiz.addHandler(consola)

    archivo = logging.FileHandler(dir_salida / "scraping.log", encoding="utf-8")
    archivo.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    raiz.addHandler(archivo)


def normalizar(texto: str) -> str:
    texto = unicodedata.normalize("NFD", texto)
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", texto).strip().lower()


def nombre_carpeta(registro: dict) -> str:
    partes = [registro.get(c, "") for c in ("ID", "FOLIO", "MODULO", "CODIGO_UBICACION", "MUNICIPIO")]
    nombre = "_".join(p for p in partes if p)
    nombre = re.sub(r'[\\/*?:"<>|]', "", nombre).strip().replace(" ", "_")
    # Windows limita las rutas a ~260 caracteres
    return nombre[:80] or f"registro_{datetime.now():%H%M%S%f}"


def captura_error(page, dir_salida: Path, nombre: str) -> None:
    dir_errores = dir_salida / "errores"
    dir_errores.mkdir(parents=True, exist_ok=True)
    ruta = dir_errores / f"{datetime.now():%Y%m%d_%H%M%S}_{nombre}.png"
    try:
        page.screenshot(path=str(ruta), full_page=True)
        logging.info("Captura de pantalla guardada en %s", ruta)
    except PlaywrightError:
        logging.warning("No se pudo tomar la captura de pantalla del error.")


def verificar_circuito(page) -> None:
    """Detecta el overlay de reconexion de Blazor Server (riesgo 2 del plan)."""
    try:
        if page.locator("#components-reconnect-modal").is_visible():
            raise CircuitoPerdidoError(
                "Blazor perdió el circuito (WebSocket caído). Hay que reiniciar "
                "el script y volver a iniciar sesión."
            )
    except PlaywrightError:
        pass


def esperar_cambio(locator, texto_antes: str, timeout_ms: int = 3000) -> None:
    """Espera a que el contenido de un locator cambie tras una accion.

    Si no cambia dentro del timeout no es fatal: el contenido puede ser
    legitimamente identico (p. ej. la pestana ya estaba activa).
    """
    try:
        expect(locator).not_to_have_text(texto_antes, timeout=timeout_ms)
    except AssertionError:
        pass


def cerrar_pestanas_extra(context, principal) -> None:
    for pagina in list(context.pages):
        if pagina is not principal:
            try:
                pagina.close()
            except PlaywrightError:
                pass


# ---------------------------------------------------------------------------
# Flujo del portal
# ---------------------------------------------------------------------------

def iniciar_sesion(page, email: str, password: str, timeout_captcha_s: int) -> None:
    logging.info("Navegando a %s ...", URL_PORTAL)
    page.goto(URL_PORTAL)

    page.get_by_role("textbox", name="Usuario/Email:").fill(email)
    page.locator("input[type='password']").fill(password)

    try:
        page.locator('iframe[name^="a-"]').content_frame.locator(
            "div.recaptcha-checkbox-border"
        ).click(timeout=10000)
    except PlaywrightError:
        logging.warning("No se pudo pulsar el checkbox del CAPTCHA; hazlo manualmente.")

    logging.info(
        ">>> ACCIÓN MANUAL: resuelve el CAPTCHA y pulsa 'Ingresar' "
        "(tienes %s segundos)...", timeout_captcha_s,
    )
    page.wait_for_selector("a.nav-link:has-text('Folios')", timeout=timeout_captcha_s * 1000)
    logging.info("Login exitoso detectado.")

    # --- PAUSA AGREGADA ---
    logging.info("Pausa de 2 segundos para estabilización del portal...")
    page.wait_for_timeout(2000)


def mapear_columnas(page) -> tuple:
    """Construye el mapa campo -> indice de celda leyendo los encabezados.

    Evita depender de indices fijos, que se rompen si el portal agrega o
    reordena columnas.
    """
    try:
        encabezados = page.locator("table.dxbs-table th").all_inner_texts()
    except PlaywrightError:
        encabezados = []

    indices = {}
    indice_ver = None
    for i, encabezado in enumerate(encabezados):
        clave = normalizar(encabezado)
        if clave == "ver" and indice_ver is None:
            indice_ver = i
            continue
        campo = ENCABEZADOS_ESPERADOS.get(clave)
        if campo and campo not in indices:
            indices[campo] = i

    if len(indices) >= 4:
        logging.info("Columnas detectadas por encabezado: %s (VER en %s)", indices, indice_ver)
        return indices, indice_ver

    logging.warning(
        "No se pudieron interpretar los encabezados %s; usando el orden documentado.",
        encabezados,
    )
    return {campo: i for i, campo in enumerate(ORDEN_RESPALDO)}, None


def extraer_registro(celdas, indices: dict) -> dict:
    total = celdas.count()
    return {
        campo: (celdas.nth(indice).inner_text().strip() if indice < total else "")
        for campo, indice in indices.items()
    }


def normalizar_etiqueta(texto: str) -> str:
    """Normaliza una etiqueta <dt> para buscarla en MAPEO_DATOS_GENERALES."""
    return normalizar(texto).rstrip(":").strip()


def limpiar_propietarios(valor: str) -> str:
    """Quita los sufijos '(Propiedad)/(Usufructo)/...' de cada propietario.

    'GOBIERNO NACIONAL (Propiedad),JOSE PRADO BONOLI (Propiedad)' ->
    'GOBIERNO NACIONAL, JOSE PRADO BONOLI'
    """
    nombres = []
    for parte in valor.split(","):
        nombre = re.sub(r"\s*\([^)]*\)", "", parte).strip()
        if nombre:
            nombres.append(nombre)
    return ", ".join(nombres)


def parsear_datos_generales(contenido) -> dict:
    """Lee los pares <dt>/<dd> de la pestaña Datos Generales.

    Devuelve un dict con los campos de CAMPOS_DATOS_GENERALES (+ PROPIETARIOS).
    Los valores vacíos quedan como None.
    """
    datos = {}
    etiquetas = contenido.locator("dl dt")
    valores = contenido.locator("dl dd")
    total = min(etiquetas.count(), valores.count())

    for i in range(total):
        clave = normalizar_etiqueta(etiquetas.nth(i).inner_text())
        campo = MAPEO_DATOS_GENERALES.get(clave)
        if not campo:
            continue
        valor = re.sub(r"\s+", " ", valores.nth(i).inner_text()).strip()
        if campo == "PROPIETARIOS":
            valor = limpiar_propietarios(valor)
        datos[campo] = valor or None

    return datos


def extraer_modal(page) -> dict:
    """Abre la pestaña Datos Generales, la parsea y devuelve sus campos.

    Ya no se guardan archivos HTML en disco; solo se extrae la información.
    Devuelve un dict de campos (posiblemente vacío si el modal no cargó).
    """
    # 1. Espera a que el contenedor del modal aparezca
    page.wait_for_selector("div.blazored-modal", state="visible", timeout=30000)

    # 2. ESPERA CRÍTICA: Esperar a que el servidor Blazor envíe los botones por WebSocket
    try:
        page.wait_for_selector("div.blazored-modal-content div.btn-group button", state="visible", timeout=30000)
        page.wait_for_timeout(500)  # Pausa de estabilización de la red (medio segundo)
    except PlaywrightTimeoutError:
        logging.warning("  - El contenido del modal no cargó a tiempo.")
        page.locator("button.blazored-modal-close").click()
        page.locator("div.blazored-modal").wait_for(state="hidden", timeout=25000)
        return {}

    contenido = page.locator(SELECTOR_CONTENIDO_PESTANA)

    boton = page.locator("div.blazored-modal-content div.btn-group button").filter(
        has_text=PESTANA_DATOS_GENERALES
    )
    if boton.count() == 0 or not boton.first.is_visible():
        logging.warning("  - Pestaña '%s' no encontrada.", PESTANA_DATOS_GENERALES)
        datos = {}
    else:
        texto_antes = contenido.inner_text() if contenido.count() else ""
        boton.first.click()
        esperar_cambio(contenido, texto_antes)
        datos = parsear_datos_generales(contenido)
        logging.info("  - Datos Generales extraídos (%s campos).", len(datos))

    # Cerrar el modal y esperar a que desaparezca por completo
    page.locator("button.blazored-modal-close").click()
    page.locator("div.blazored-modal").wait_for(state="hidden", timeout=25000)
    return datos


def cerrar_modal_huerfano(page) -> None:
    """Tras un error, intenta dejar la pagina en un estado usable."""
    try:
        if page.locator("div.blazored-modal").is_visible():
            page.locator("button.blazored-modal-close").click()
            page.locator("div.blazored-modal").wait_for(state="hidden", timeout=25000)
    except PlaywrightError:
        pass


def pagina_siguiente(page, timeout_ms: int) -> bool:
    """Avanza a la pagina siguiente de la tabla si existe.

    El paginador de DevExpress muestra numeros de pagina ("1 2 ..."): se
    clica el elemento inmediatamente posterior al activo. Se mantienen los
    selectores con aria-label como respaldo.
    """
    candidatos = [
        "ul.pagination li.active + li a",
        "ul.pagination li.active + li button",
        ".dxbs-pager .active + * a",
        "button[aria-label='Next page']",
        "button[aria-label='Página siguiente']",
    ]
    for selector in candidatos:
        boton = page.locator(selector).first
        try:
            if not boton.is_visible() or not boton.is_enabled():
                continue
            if "disabled" in (boton.get_attribute("class") or ""):
                continue
            primera_fila = page.locator(SELECTOR_FILAS).first
            texto_antes = primera_fila.inner_text()
            boton.click()
            esperar_cambio(primera_fila, texto_antes, timeout_ms)
            return True
        except PlaywrightError:
            continue
    return False


def procesar_fila(page, context, fila, indices, indice_ver, folio, pagina_actual, dir_salida, resultados):
    celdas = fila.locator("td")
    registro = extraer_registro(celdas, indices)
    registro["_folio_buscado"] = folio
    registro["_pagina"] = pagina_actual

    carpeta = nombre_carpeta(registro)
    registro["_carpeta"] = carpeta
    dir_registro = dir_salida / carpeta
    marcador = dir_registro / "completado.flag"
    # Caché interna: solo sirve para reconstruir el CSV al relanzar sin
    # volver a scrapear. No es un entregable.
    ruta_cache = dir_registro / "registro.json"

    if marcador.exists():
        logging.info("  %s ya extraído previamente; se omite.", carpeta)
        if ruta_cache.exists():
            try:
                registro = json.loads(ruta_cache.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                logging.warning("  No se pudo leer la caché de %s.", carpeta)
        registro["_estado"] = "omitido"
        resultados.append(registro)
        return

    dir_registro.mkdir(parents=True, exist_ok=True)
    logging.info("  Explorando detalles: %s", carpeta)

    # --- INICIO DEL SISTEMA DE REINTENTOS ---
    max_intentos = 3

    for intento in range(1, max_intentos + 1):
        try:
            verificar_circuito(page)

            # Detectar el botón "VER"
            if indice_ver is not None and indice_ver < celdas.count():
                celda_ver = celdas.nth(indice_ver)
            else:
                celda_ver = celdas.last

            icono = celda_ver.locator("a, button, span, i").first
            (icono if icono.count() > 0 else celda_ver).click()

            # Extraer y parsear la pestaña Datos Generales
            datos = extraer_modal(page)
            # Los campos del html tienen prioridad (p. ej. PROPIETARIOS limpio)
            for campo in CAMPOS_DATOS_GENERALES:
                registro.setdefault(campo, None)
            registro.update(datos)

            cerrar_pestanas_extra(context, page)

            # Marcamos éxito y salimos del bucle de reintentos
            registro["_estado"] = "ok"
            ruta_cache.write_text(
                json.dumps(registro, ensure_ascii=False, indent=4), encoding="utf-8"
            )
            marcador.write_text(datetime.now().isoformat(), encoding="utf-8")
            resultados.append(registro)
            break

        except PlaywrightTimeoutError as error:
            logging.warning("  -> Intento %s/%s falló por Timeout al abrir/leer detalles.", intento, max_intentos)
            
            # Limpiar estado cerrando modales que hayan quedado a medio abrir
            cerrar_modal_huerfano(page)
            
            if intento < max_intentos:
                logging.info("  -> Aplicando pausa de 3 segundos antes del próximo intento...")
                page.wait_for_timeout(3000)
            else:
                # Si fallaron los 3 intentos, lo anotamos en el resultado principal como error
                logging.error("  -> Abandonando el registro %s tras %s intentos.", carpeta, max_intentos)
                registro["_estado"] = "error"
                registro["_motivo_error"] = "Timeout tras 3 intentos"
                resultados.append(registro)
                
                # Relanzamos el error para que la función padre (procesar_folio) 
                # tome la captura de pantalla y lo guarde en fallos.csv, 
                # SIN detener la ejecución del programa.
                raise error


def procesar_folio(page, context, folio, dir_salida, resultados, fallos, args):
    verificar_circuito(page)
    logging.info("=== Folio %s ===", folio)

    page.get_by_role("link", name="Folios").click()

    # El panel "Filtros de Búsqueda" se colapsa despues de cada busqueda;
    # si el select no esta visible, reabrirlo antes de rellenar.
    selector_tipo = page.get_by_label("Tipo de Búsqueda:")
    try:
        selector_tipo.wait_for(state="visible", timeout=5000)
    except PlaywrightTimeoutError:
        page.get_by_text("Filtros de Búsqueda").first.click()
        selector_tipo.wait_for(state="visible", timeout=10000)

    selector_tipo.select_option("Inmuebles")
    page.get_by_role("spinbutton", name="Número de Folio:").fill(str(folio))
    page.get_by_role("button", name="Buscar").click()
    # --- PAUSA AGREGADA ---
    logging.info("Búsqueda lanzada. Esperando 2 segundos...")
    page.wait_for_timeout(2000)

    try:
        page.wait_for_selector(SELECTOR_FILAS, state="visible", timeout=args.timeout_tabla * 1000)
    except PlaywrightTimeoutError:
        logging.warning("Folio %s: la tabla no apareció (¿sin resultados?).", folio)
        captura_error(page, dir_salida, f"folio_{folio}_sin_tabla")
        fallos.append({"folio": folio, "pagina": "", "fila": "", "motivo": "la tabla no apareció"})
        return

    indices, indice_ver = mapear_columnas(page)
    pagina_actual = 1

    while True:
        logging.info("Folio %s, página %s...", folio, pagina_actual)
        filas = page.locator(SELECTOR_FILAS).filter(has_not=page.locator("th"))
        total_filas = filas.count()

        for i in range(total_filas):
            try:
                verificar_circuito(page)
                procesar_fila(
                    page, context, filas.nth(i), indices, indice_ver,
                    folio, pagina_actual, dir_salida, resultados,
                )
            except CircuitoPerdidoError:
                raise
            except Exception as error:
                logging.error(
                    "Fila %s/%s del folio %s falló: %s", i + 1, total_filas, folio, error
                )
                captura_error(page, dir_salida, f"folio_{folio}_p{pagina_actual}_fila{i + 1}")
                fallos.append({
                    "folio": folio,
                    "pagina": pagina_actual,
                    "fila": i + 1,
                    "motivo": str(error)[:300],
                })
                cerrar_modal_huerfano(page)

        if pagina_siguiente(page, args.timeout_tabla * 1000):
            pagina_actual += 1
        else:
            logging.info("Folio %s: fin de los resultados (%s página(s)).", folio, pagina_actual)
            break


# ---------------------------------------------------------------------------
# Entrada / salida
# ---------------------------------------------------------------------------

def obtener_folios(args) -> list:
    if args.folios:
        return [f.strip() for f in args.folios.split(",") if f.strip()]
    if args.archivo_folios:
        lineas = Path(args.archivo_folios).read_text(encoding="utf-8").splitlines()
        return [
            linea.split(",")[0].strip()
            for linea in lineas
            if linea.strip() and not linea.lstrip().startswith("#")
        ]
    return [str(f).strip() for f in FOLIOS_A_BUSCAR if str(f).strip()]


def _clave_folio(valor) -> tuple:
    """Ordena por número de folio; los no numéricos van al final."""
    texto = str(valor or "")
    return (0, int(texto)) if texto.isdigit() else (1, texto)


def guardar_resumen(resultados: list, fallos: list, dir_salida: Path) -> None:
    if resultados:
        df = pd.DataFrame(resultados)

        # Garantiza todas las columnas esperadas y su orden; conserva las
        # extra (p. ej. _motivo_error) al final.
        for columna in COLUMNAS_CSV:
            if columna not in df.columns:
                df[columna] = None
        extra = [c for c in df.columns if c not in COLUMNAS_CSV]
        df = df[COLUMNAS_CSV + extra]

        # Ordena por número de folio.
        df = df.sort_values(by="FOLIO", key=lambda s: s.map(_clave_folio)).reset_index(drop=True)

        ruta = dir_salida / "dataset_folios.csv"
        df.to_csv(ruta, index=False, encoding="utf-8-sig")
        logging.info("Dataset de %s registros guardado en %s", len(df), ruta)
    if fallos:
        ruta = dir_salida / "fallos.csv"
        pd.DataFrame(fallos).to_csv(ruta, index=False, encoding="utf-8-sig")
        logging.warning("%s fallos registrados en %s (reintenta relanzando el script)", len(fallos), ruta)


def parsear_argumentos():
    parser = argparse.ArgumentParser(description="Scraper de folios del Registro Público de Panamá")
    parser.add_argument("--folios", help="Lista separada por comas, p. ej. 44,45,102")
    parser.add_argument("--archivo-folios", help="Archivo de texto/CSV con un folio por línea")
    parser.add_argument("--salida", default="registros_extraidos", help="Directorio de salida")
    parser.add_argument("--timeout-captcha", type=int, default=300,
                        help="Segundos de espera para resolver el CAPTCHA manualmente (defecto 300)")
    parser.add_argument("--timeout-tabla", type=int, default=20,
                        help="Segundos de espera para que cargue la tabla de resultados (defecto 20)")
    return parser.parse_args()


def main() -> int:
    load_dotenv()
    args = parsear_argumentos()

    email = os.getenv("EMAIL")
    password = os.getenv("PASSWORD")
    if not email or not password:
        print("ERROR: define EMAIL y PASSWORD en el archivo .env", file=sys.stderr)
        return 1

    folios = obtener_folios(args)
    if not folios:
        print(
            "ERROR: la lista FOLIOS_A_BUSCAR está vacía (o indica folios con --folios / --archivo-folios)",
            file=sys.stderr,
        )
        return 1

    dir_salida = Path(args.salida)
    dir_salida.mkdir(parents=True, exist_ok=True)
    configurar_logging(dir_salida)
    logging.info("Folios a procesar (%s): %s", len(folios), ", ".join(folios))

    resultados, fallos = [], []
    codigo_salida = 0

    with sync_playwright() as p:
        # headless=False es obligatorio para la resolucion manual del CAPTCHA
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        try:
            iniciar_sesion(page, email, password, args.timeout_captcha)

            for folio in folios:
                try:
                    procesar_folio(page, context, folio, dir_salida, resultados, fallos, args)
                except CircuitoPerdidoError:
                    raise
                except Exception as error:
                    logging.error("El folio %s falló por completo: %s", folio, error)
                    captura_error(page, dir_salida, f"folio_{folio}_fatal")
                    fallos.append({"folio": folio, "pagina": "", "fila": "", "motivo": str(error)[:300]})

        except CircuitoPerdidoError as error:
            logging.error("%s", error)
            codigo_salida = 2
        except PlaywrightTimeoutError:
            logging.error("Tiempo de espera agotado durante el login. Relanza el script.")
            codigo_salida = 2
        finally:
            guardar_resumen(resultados, fallos, dir_salida)
            browser.close()

    logging.info("Proceso terminado: %s registros, %s fallos.", len(resultados), len(fallos))
    return codigo_salida


if __name__ == "__main__":
    sys.exit(main())
