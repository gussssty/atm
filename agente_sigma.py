"""
agente_sigma.py — Descarga el estado de terminales desde SIGMA Red Link
usando requests HTTP (sin Selenium/Chrome).
Flujo: Login POST → obtener ViewState JSF → GET vistaPorTerminal →
       POST exportar Excel → procesar archivo
"""

import os, io, json, time, re
import requests
import pandas as pd
from datetime import datetime, timezone, timedelta

SIGMA_USER     = os.environ.get('SIGMA_USER', '')
SIGMA_PASSWORD = os.environ.get('SIGMA_PASSWORD', '')

BASE_URL    = 'https://sigma.redlink.com.ar'
URL_LOGIN   = f'{BASE_URL}/portal/pages/login_.xhtml'
URL_PORTAL  = f'{BASE_URL}/portal/pages/home.xhtml'
URL_MONITOR = f'{BASE_URL}/monitorhw/pages/vistaPorTerminal.xhtml'

ESTADO_CONFIG = {
    'OK':                {'color':'#43A047','icono':'✓', 'label':'Operativo'},
    'ADVERTENCIA':       {'color':'#43A047','icono':'⚠', 'label':'Advertencia'},
    'INSUMOS':           {'color':'#43A047','icono':'📦','label':'Sin insumos'},
    'NO PAGA':           {'color':'#E53935','icono':'💸','label':'No dispensa'},
    'NO DISPENSA':       {'color':'#E53935','icono':'💸','label':'No dispensa'},
    'DEPOSITO':          {'color':'#43A047','icono':'🏦','label':'Falla depósito'},
    'FUERA DE SERVICIO': {'color':'#E53935','icono':'✗', 'label':'Fuera de servicio'},
    'SIN DATOS':         {'color':'#90A4AE','icono':'?', 'label':'Sin datos'},
}
DIAS = ['Lunes','Martes','Miércoles','Jueves','Viernes','Sábado','Domingo']

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    'Accept-Language': 'es-AR,es;q=0.9,en;q=0.8',
    'Accept-Encoding': 'gzip, deflate, br',
    'Connection': 'keep-alive',
}


def extraer_viewstate(html):
    """Extrae javax.faces.ViewState del HTML de una página JSF."""
    patterns = [
        r'name="javax\.faces\.ViewState"[^>]*value="([^"]+)"',
        r'value="([^"]+)"[^>]*name="javax\.faces\.ViewState"',
        r'javax\.faces\.ViewState["\s]*:["\s]*"([^"]+)"',
    ]
    for p in patterns:
        m = re.search(p, html)
        if m:
            return m.group(1)
    return None


def extraer_form_id(html):
    """Extrae el id del primer form JSF."""
    m = re.search(r'<form[^>]+id="([^"]+)"', html)
    return m.group(1) if m else 'form'


class ForzarHTTPS(requests.adapters.HTTPAdapter):
    """Fuerza HTTPS en todos los redirects aunque el servidor devuelva HTTP."""
    def send(self, request, **kwargs):
        request.url = request.url.replace('http://', 'https://')
        return super().send(request, **kwargs)


def crear_sesion():
    s = requests.Session()
    s.headers.update(HEADERS)
    s.verify = True
    # Forzar HTTPS en todos los requests (evita redirects a HTTP port 80)
    adapter = ForzarHTTPS()
    s.mount('http://', adapter)
    s.mount('https://', adapter)
    return s


def login(sesion):
    print('🔐 Iniciando sesión en SIGMA...')

    # 1. GET login para obtener cookies iniciales
    # El login real está en /portal/pages/login_.xhtml
    try:
        r = sesion.get(URL_LOGIN, timeout=30)
        r.raise_for_status()
        print(f'  GET login: {r.status_code} ({len(r.text)} chars)')
    except Exception as e:
        print(f'  ✗ Error GET login: {e}')
        return False

    # Guardar HTML para diagnóstico
    with open('sigma_login_get.html', 'w', encoding='utf-8') as f:
        f.write(r.text)

    # Campos exactos del formulario JSF/PrimeFaces de SIGMA:
    # form id="j_idt8", action="/portal/pages/login_.xhtml"
    # usuario: j_idt8:myLogin:username
    # password: j_idt8:myLogin:password
    # botón:    j_idt8:myLogin:loginButton  (PrimeFaces CommandButton con AJAX)
    # ViewState: stateless
    FORM_ID  = 'j_idt8'
    BTN_ID   = 'j_idt8:myLogin:loginButton'
    USER_FLD = 'j_idt8:myLogin:username'
    PASS_FLD = 'j_idt8:myLogin:password'

    # PrimeFaces ab() hace un POST parcial AJAX con estos campos
    post_data = {
        FORM_ID:                         FORM_ID,
        'javax.faces.partial.ajax':      'true',
        'javax.faces.source':            BTN_ID,
        'javax.faces.partial.execute':   FORM_ID,
        'javax.faces.partial.render':    f'{FORM_ID}:myLogin:pnlLogin',
        BTN_ID:                          BTN_ID,
        USER_FLD:                        SIGMA_USER,
        PASS_FLD:                        SIGMA_PASSWORD,
        'javax.faces.ViewState':         'stateless',
    }

    sesion.headers.update({
        'Content-Type':   'application/x-www-form-urlencoded',
        'Referer':        URL_LOGIN,
        'Origin':         BASE_URL,
        'X-Requested-With': 'XMLHttpRequest',
        'Faces-Request':  'partial/ajax',
    })

    print(f'  POST login AJAX → {URL_LOGIN}')
    try:
        r2 = sesion.post(URL_LOGIN, data=post_data, timeout=30, allow_redirects=True)
        print(f'  Respuesta: {r2.status_code} ({len(r2.text)} chars)')
        print(f'  URL final: {r2.url}')
    except Exception as e:
        print(f'  ✗ Error POST login: {e}')
        return False

    with open('sigma_login_post.html', 'w', encoding='utf-8') as f:
        f.write(r2.text)

    cookies = dict(sesion.cookies)
    print(f'  Cookies: {list(cookies.keys())}')
    # Mostrar primeros 500 chars de la respuesta para diagnóstico
    print(f'  Body (500c): {r2.text[:500].strip()}')

    # Limpiar headers AJAX para requests siguientes
    sesion.headers.pop('X-Requested-With', None)
    sesion.headers.pop('Faces-Request', None)
    sesion.headers.update({'Accept': 'text/html,application/xhtml+xml,*/*'})

    # Verificar error explícito de credenciales
    resp_lower = r2.text.lower()
    if any(x in resp_lower for x in ['incorrecto', 'invalido', 'invalid', 'wrong', 'incorrect']):
        print('  ✗ Credenciales incorrectas (ver sigma_login_post.html)')
        return False

    # Login exitoso si la respuesta ya es el portal (título PORTAL o home.xhtml)
    if 'portal' in r2.text.lower()[:2000] and 'home.xhtml' in r2.text:
        print('  ✓ Login OK — portal cargado directamente')
        return True

    # Login exitoso si no estamos en login
    if 'login' not in r2.url.lower():
        print('  ✓ Login OK')
        return True

    # Intentar redirect XML de PrimeFaces (varios formatos posibles)
    # <partial-response><redirect url="..."/></partial-response>
    # <redirect url='...'/>
    m_redirect = re.search(
        r'<redirect[^>]+url=["\']([^"\']+)["\']',
        r2.text, re.I
    )
    if m_redirect:
        redirect_url = m_redirect.group(1).replace('http://', 'https://')
        if not redirect_url.startswith('http'):
            redirect_url = BASE_URL + redirect_url
        print(f'  Redirect PrimeFaces → {redirect_url}')
        r3 = sesion.get(redirect_url, timeout=30, allow_redirects=True)
        print(f'  GET redirect: {r3.status_code} → {r3.url}')
        if 'login' not in r3.url.lower():
            print('  ✓ Login OK')
            return True

    # Verificar navegando al portal directamente
    r_portal = sesion.get(URL_PORTAL, timeout=30, allow_redirects=True)
    print(f'  GET portal: {r_portal.status_code} → {r_portal.url}')
    if 'login' not in r_portal.url.lower():
        print('  ✓ Login OK — portal accesible')
        return True

    print('  ✗ Login falló (ver sigma_login_post.html)')
    return False


def obtener_monitor(sesion):
    """Navega a vistaPorTerminal siguiendo redirects manualmente para evitar loops."""
    print('📋 Navegando a Monitor de Hardware...')

    try:
        # Paso 1: ir al portal home para establecer la sesión de portal
        sesion.headers.update({'Referer': URL_LOGIN})
        r_home = sesion.get(URL_PORTAL, timeout=30, allow_redirects=True)
        print(f'  GET home: {r_home.status_code} → {r_home.url}')

        # Paso 2: navegar a vistaPorTerminal con Referer del portal
        sesion.headers.update({'Referer': URL_PORTAL})
        r = sesion.get(URL_MONITOR, timeout=30, allow_redirects=False)
        print(f'  GET monitor (no-redir): {r.status_code} → {r.headers.get("Location","(sin redirect)")}')

        # Seguir redirects manualmente (máx 10)
        for _ in range(10):
            if r.status_code not in (301, 302, 303, 307, 308):
                break
            loc = r.headers.get('Location', '')
            if not loc:
                break
            loc = loc.replace('http://', 'https://')
            if not loc.startswith('http'):
                loc = BASE_URL + loc
            print(f'  → Redirect {r.status_code} a {loc}')
            sesion.headers.update({'Referer': r.url if hasattr(r, 'url') else URL_MONITOR})
            r = sesion.get(loc, timeout=30, allow_redirects=False)
            print(f'    Status: {r.status_code}')

        # Seguir un último allow_redirects=True para llegar a la página final
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get('Location', URL_MONITOR).replace('http://', 'https://')
            if not loc.startswith('http'):
                loc = BASE_URL + loc
            r = sesion.get(loc, timeout=30, allow_redirects=True)

        print(f'  URL final monitor: {r.url}')

        if 'login' in r.url.lower():
            print('  ✗ Redirigió al login — sesión inválida')
            return None

        return r

    except Exception as e:
        print(f'  ✗ Error navegando a monitor: {e}')
        return None


URL_PROCESANDO = f'{BASE_URL}/monitorhw/pages/procesando.xhtml'


def descargar_excel(sesion):
    """Descarga el Excel desde vistaPorTerminal via procesando.xhtml."""
    r_monitor = obtener_monitor(sesion)
    if not r_monitor:
        return None

    html = r_monitor.text
    print(f'  Página monitor: {len(html)} chars')

    with open('sigma_monitor_debug.html', 'w', encoding='utf-8') as f:
        f.write(html)
    print('  Debug guardado: sigma_monitor_debug.html')

    viewstate = extraer_viewstate(html)
    form_id   = extraer_form_id(html)
    print(f'  ViewState monitor: {"OK" if viewstate else "NO ENCONTRADO"}')

    # Buscar ID del botón DESCARGAR/Excel
    btn_export = None
    for p in [
        r'id="([^"]*[Ee]xport[Xx]ls[^"]*)"',
        r'id="([^"]*[Dd]escargar[^"]*)"',
        r'id="([^"]*[Ee]xcel[^"]*)"',
        r'name="([^"]*[Ee]xport[Xx]ls[^"]*)"',
    ]:
        m = re.search(p, html)
        if m:
            btn_export = m.group(1)
            print(f'  Botón export: {btn_export}')
            break

    if not btn_export:
        print('  ⚠ Usando ID conocido: form:buttonExportXlsTerm')
        btn_export = 'form:buttonExportXlsTerm'

    # PASO 1: POST al monitor para disparar la descarga
    # SIGMA redirige a procesando.xhtml y desde ahí descarga el archivo
    post_data = {
        'javax.faces.partial.ajax': 'false',
        'javax.faces.ViewState': viewstate or 'stateless',
        form_id: form_id,
        btn_export: btn_export,
        'javax.faces.source': btn_export,
    }

    sesion.headers.update({
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': URL_MONITOR,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
    })

    print('  PASO 1: POST al monitor (disparo descarga)...')
    try:
        r1 = sesion.post(URL_MONITOR, data=post_data, timeout=60, allow_redirects=True)
        url_post = r1.url
        print(f'  Respuesta: {r1.status_code} → {url_post}')
    except Exception as e:
        print(f'  ✗ Error POST monitor: {e}')
        return None

    # PASO 2: GET a procesando.xhtml para obtener el archivo
    # Puede que el POST ya haya redirigido ahí, o hay que ir explícitamente
    print('  PASO 2: GET procesando.xhtml para obtener el Excel...')
    sesion.headers.update({
        'Accept': 'application/vnd.ms-excel,application/octet-stream,*/*',
        'Referer': URL_MONITOR,
    })

    try:
        r2 = sesion.get(URL_PROCESANDO, timeout=60)
        content_type = r2.headers.get('Content-Type', '')
        content_disp = r2.headers.get('Content-Disposition', '')
        contenido = r2.content
        print(f'  procesando.xhtml: {r2.status_code} | {content_type} | {len(contenido)//1024}KB')

        # Si ya vino el archivo en el POST (algunos JSF lo hacen)
        if len(r1.content) > 5000 and b'<html' not in r1.content[:50]:
            print('  ✓ Archivo ya vino en el POST')
            contenido = r1.content
            content_disp = r1.headers.get('Content-Disposition', '')
        elif len(contenido) < 500:
            print(f'  Respuesta pequeña en procesando — intentando alternativo...')
            return _descargar_alternativo(sesion, html, viewstate, form_id)
        elif b'<!DOCTYPE' in contenido[:30] or b'<html' in contenido[:30]:
            # Es HTML de procesando — puede tener un link/iframe al archivo
            print('  procesando.xhtml devolvió HTML — buscando link de descarga...')
            link_dl = re.search(r'href=["\']([^"\']*(?:download|descarg|export|xls)[^"\']*)["\']',
                                r2.text, re.I)
            if link_dl:
                dl_url = link_dl.group(1)
                if not dl_url.startswith('http'):
                    dl_url = BASE_URL + dl_url
                print(f'  Link descarga: {dl_url}')
                r3 = sesion.get(dl_url, timeout=60)
                contenido = r3.content
                content_disp = r3.headers.get('Content-Disposition', '')
                print(f'  Archivo final: {r3.status_code} | {len(contenido)//1024}KB')
            else:
                print('  Link no encontrado — intentando alternativo...')
                return _descargar_alternativo(sesion, html, viewstate, form_id)

    except Exception as e:
        print(f'  ✗ Error GET procesando: {e}')
        return None

    if len(contenido) < 500:
        print(f'  ✗ Archivo muy pequeño: {contenido[:200]}')
        return None

    nombre = 'SGMA-HW-Terminales.xls'
    m = re.search(r'filename[^;=\n]*=[\'"]*([^\'";\n]+)', content_disp)
    if m: nombre = m.group(1).strip()

    print(f'  ✓ Archivo: {nombre} ({len(contenido)//1024}KB)')
    return contenido, nombre


def _descargar_alternativo(sesion, html_monitor, viewstate, form_id):
    """Método alternativo: recopilar todos los campos hidden y probar IDs del botón."""
    print('  [Alt] Recopilando todos los campos hidden...')

    # Todos los inputs hidden
    hidden = {}
    for m in re.finditer(
        r'<input[^>]+type=["\']hidden["\'][^>]*name="([^"]+)"[^>]*value="([^"]*)"',
        html_monitor, re.I
    ):
        hidden[m.group(1)] = m.group(2)
    for m in re.finditer(
        r'<input[^>]+name="([^"]+)"[^>]*type=["\']hidden["\'][^>]*value="([^"]*)"',
        html_monitor, re.I
    ):
        hidden[m.group(1)] = m.group(2)
    print(f'  [Alt] Hidden fields: {list(hidden.keys())}')

    # Candidatos a botón export
    btn_ids = re.findall(r'id="([^"]*(?:[Ee]xport|[Dd]escargar|[Ee]xcel)[^"]*)"', html_monitor)
    btn_ids = btn_ids or ['form:buttonExportXlsTerm', 'j_idt_exportXls']
    print(f'  [Alt] Candidatos botón: {btn_ids}')

    for btn_id in btn_ids:
        post_data = dict(hidden)
        post_data[btn_id] = btn_id
        if 'javax.faces.ViewState' not in post_data:
            post_data['javax.faces.ViewState'] = viewstate or 'stateless'

        try:
            r = sesion.post(URL_MONITOR, data=post_data, timeout=60)
            contenido = r.content
            ct = r.headers.get('Content-Type', '')
            print(f'  [Alt] {btn_id}: {r.status_code} | {ct} | {len(contenido)//1024}KB')

            if len(contenido) > 500 and b'<html' not in contenido[:50]:
                nombre = 'sigma_export_alt.xls'
                m = re.search(r'filename[^;=\n]*=[\'"]*([^\'";\n]+)',
                              r.headers.get('Content-Disposition', ''))
                if m: nombre = m.group(1).strip()
                print(f'  [Alt] ✓ Descargado: {nombre}')
                return contenido, nombre
        except Exception as e:
            print(f'  [Alt] Error {btn_id}: {e}')

    print('  [Alt] ✗ No se pudo descargar')
    return None


def procesar_excel(resultado):
    contenido, nombre = resultado
    print(f'  Procesando: {nombre}')
    data = io.BytesIO(contenido)

    df = None

    # Diagnóstico: mostrar primeros bytes reales
    print(f'  Primeros bytes (hex): {contenido[:20].hex()}')
    print(f'  Primeros chars: {contenido[:80]}')

    # El archivo puede tener HTML de procesando.xhtml pegado antes del XML del Excel.
    # Estructura real: <?xml...?><!DOCTYPE html>...<?xml...?><Workbook...>
    # Hay que encontrar el <?xml que precede al Workbook, no el primero.
    contenido_limpio = contenido

    # Buscar el Workbook directamente (es el XML de Excel real)
    idx_wb = contenido_limpio.find(b'<Workbook')
    if idx_wb > 0:
        # Retroceder para incluir la declaración XML que está antes del Workbook
        trozo_antes = contenido_limpio[:idx_wb]
        idx_xml_antes = trozo_antes.rfind(b'<?xml')
        if idx_xml_antes >= 0:
            contenido_limpio = contenido_limpio[idx_xml_antes:]
            print(f'  Saltando {idx_xml_antes} bytes — usando XML del Workbook')
        else:
            contenido_limpio = contenido_limpio[idx_wb:]
            print(f'  Saltando al Workbook directamente')
    elif contenido_limpio.startswith(b'\xef\xbb\xbf'):
        contenido_limpio = contenido_limpio[3:]  # UTF-8 BOM

    # Detectar si es XML (SpreadsheetML de Excel 2003 / SIGMA)
    es_xml = contenido_limpio[:200].lstrip().startswith(b'<?xml') or b'Workbook' in contenido_limpio[:500]

    if es_xml:
        print('  Formato: XML SpreadsheetML')
        try:
            from lxml import etree
            root = etree.fromstring(contenido_limpio)
            ns = {'ss': 'urn:schemas-microsoft-com:office:spreadsheet'}
            # Buscar la hoja correcta (primera hoja con datos)
            sheets = root.findall('.//ss:Worksheet', ns)
            if not sheets:
                # sin namespace
                ns = {}
                sheets = root.findall('.//{urn:schemas-microsoft-com:office:spreadsheet}Worksheet')
            filas_data = []
            encabezado = None
            hoja_ok = None
            for sheet in sheets:
                rows = sheet.findall('.//{urn:schemas-microsoft-com:office:spreadsheet}Row')
                if len(rows) > 5:
                    hoja_ok = rows
                    break
            if hoja_ok:
                for i, row in enumerate(hoja_ok):
                    cells = row.findall('{urn:schemas-microsoft-com:office:spreadsheet}Cell')
                    vals = []
                    for cell in cells:
                        data_el = cell.find('{urn:schemas-microsoft-com:office:spreadsheet}Data')
                        vals.append(data_el.text if data_el is not None else '')
                    if i == 0:
                        encabezado = vals
                    else:
                        filas_data.append(vals)
                if encabezado and filas_data:
                    df = pd.DataFrame(filas_data, columns=encabezado)
                    print(f'  XML OK: {len(df)} filas')
        except Exception as e:
            print(f'  XML parse error: {e}')

    if df is None and (b'<' in contenido[:10] or b'html' in contenido[:20].lower()):
        print('  Formato: HTML tabla')
        try:
            import warnings
            from bs4 import XMLParsedAsHTMLWarning
            warnings.filterwarnings('ignore', category=XMLParsedAsHTMLWarning)
            tablas = pd.read_html(io.BytesIO(contenido), encoding='latin1')
            for t in tablas:
                cols = [str(c).lower() for c in t.columns]
                if any('terminal' in c or 'nro' in c for c in cols):
                    df = t; break
            if df is None and tablas: df = tablas[0]
        except Exception as e:
            print(f'  HTML parse error: {e}')

    if df is None:
        for engine in ['xlrd', 'openpyxl']:
            try:
                data.seek(0)
                df = pd.read_excel(data, header=0, engine=engine)
                print(f'  Formato: Excel ({engine})')
                break
            except Exception as e:
                print(f'  {engine} falló: {e}')

    if df is None:
        raise ValueError('No se pudo parsear el archivo')

    df.columns = [str(c).strip() for c in df.columns]
    print(f'  {len(df)} filas | Cols: {list(df.columns)[:8]}')

    estado_atms = {}
    col_terminal = next((c for c in df.columns if 'terminal' in c.lower() or 'nro' in c.lower()), df.columns[0])
    col_estado   = next((c for c in df.columns if 'estado' in c.lower() and 'fisic' in c.lower()), None)
    if not col_estado:
        col_estado = next((c for c in df.columns if 'estado' in c.lower()), None)
    col_falla    = next((c for c in df.columns if 'falla' in c.lower() and 'principal' in c.lower()), None)
    if not col_falla:
        col_falla = next((c for c in df.columns if 'falla' in c.lower()), None)
    col_fecha    = next((c for c in df.columns if 'fecha' in c.lower() and 'fisic' in c.lower()), None)
    if not col_fecha:
        col_fecha = next((c for c in df.columns if 'fecha' in c.lower() and 'falla' in c.lower()), None)
    col_conect   = next((c for c in df.columns if 'conectiv' in c.lower()), None)
    col_carga    = next((c for c in df.columns if 'carga' in c.lower()), None)

    print(f'  Columnas: terminal={col_terminal} | estado={col_estado} | falla={col_falla}')

    for _, row in df.iterrows():
        terminal = str(row[col_terminal]).strip().lstrip('0')
        if not terminal or not terminal.isdigit(): continue
        try: atm_id = int(terminal)
        except: continue

        estado_raw  = str(row[col_estado] if col_estado else '').strip().upper()
        falla       = str(row[col_falla]  if col_falla  else '').strip()
        fecha       = str(row[col_fecha]  if col_fecha  else '').strip()
        cfg         = ESTADO_CONFIG.get(estado_raw, ESTADO_CONFIG['SIN DATOS'])
        falla_corta = falla.split(' - ')[-1].strip() if ' - ' in falla else falla
        falla_cat   = falla.split(' - ')[0].strip()  if ' - ' in falla else ''

        estado_atms[atm_id] = {
            'estado': estado_raw, 'label': cfg['label'], 'color': cfg['color'],
            'icono': cfg['icono'], 'falla': falla, 'falla_corta': falla_corta,
            'falla_cat': falla_cat,
            'fecha':    fecha[:16] if len(fecha) >= 16 else fecha,
            'conectiv': str(row[col_conect] if col_conect else '').strip(),
            'carga':    str(row[col_carga]  if col_carga  else '').strip(),
        }
    return estado_atms


def generar_json(estado_atms, ruta='estado_atms.json'):
    ARG = timezone(timedelta(hours=-3))
    ahora_dt = datetime.now(ARG)
    ahora    = f"{DIAS[ahora_dt.weekday()]} {ahora_dt.strftime('%d/%m/%Y %H:%M')}hs"
    resumen  = {}
    for cfg in ESTADO_CONFIG.values():
        count = sum(1 for v in estado_atms.values() if v['label'] == cfg['label'])
        if count: resumen[cfg['label']] = count
    output = {'actualizado': ahora, 'total': len(estado_atms),
              'resumen': resumen, 'atms': {str(k): v for k,v in estado_atms.items()}}
    with open(ruta, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f'\n✓ {ruta} — {ahora}')
    iconos = {'Operativo':'✓','Advertencia':'⚠','Sin insumos':'📦',
              'No dispensa':'💸','Falla depósito':'🏦','Fuera de servicio':'✗'}
    for label, count in sorted(resumen.items(), key=lambda x: -x[1]):
        print(f'  {iconos.get(label,"•")} {label:<22} {count}')


def main():
    sep = '=' * 56
    print(f'\n{sep}')
    print(f'  AGENTE SIGMA — ATMs BPN')
    print(f'  {datetime.now(timezone(timedelta(hours=-3))).strftime("%d/%m/%Y %H:%M:%S")} (ARG)')
    print(f'{sep}\n')

    if not SIGMA_USER or not SIGMA_PASSWORD:
        print('✗ Configurá SIGMA_USER y SIGMA_PASSWORD en GitHub Secrets.')
        exit(1)

    sesion = crear_sesion()
    if not login(sesion):
        exit(1)

    resultado = descargar_excel(sesion)
    if not resultado:
        print('✗ No se pudo descargar el Excel de SIGMA.')
        exit(1)

    print('\n⚙️  Procesando archivo...')
    estado_atms = procesar_excel(resultado)
    if not estado_atms:
        print('✗ Sin datos válidos.')
        exit(1)

    generar_json(estado_atms)
    print(f'\n{sep}')
    print('  ✅  COMPLETADO')
    print(f'{sep}\n')


if __name__ == '__main__':
    main()
