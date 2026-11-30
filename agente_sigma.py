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
        btn_export = 'form:buttonExportXlsTerm'

    # El botón es un <a href="..."> no un form submit — buscar su href directamente
    # Patrones: href con procesando o exportXls o buttonExport
    href_excel = None
    for pat in [
        r'id="' + re.escape(btn_export) + r'"[^>]*href=["\']([^"\']+)["\']',
        r'href=["\']([^"\']+)["\'][^>]*id="' + re.escape(btn_export) + r'"',
        r'id="' + re.escape(btn_export) + r'".*?href=["\']([^"\']+)["\']',
        r'href=["\']([^"\']*procesando[^"\']*)["\']',
        r'href=["\']([^"\']*export[^"\']*)["\']',
    ]:
        m = re.search(pat, html, re.I | re.S)
        if m:
            href_excel = m.group(1)
            print(f'  href botón: {href_excel}')
            break

    # El botón usa mojarra.jsfcljs → POST form con campo btn_export
    # Recopilar todos los hidden inputs del form para el POST completo
    hidden = {}
    for m in re.finditer(
        r'<input[^>]+type=["\']hidden["\'][^>]*name="([^"]+)"[^>]*value="([^"]*)"',
        html, re.I
    ):
        hidden[m.group(1)] = m.group(2)
    for m in re.finditer(
        r'<input[^>]+name="([^"]+)"[^>]*type=["\']hidden["\'][^>]*value="([^"]*)"',
        html, re.I
    ):
        hidden[m.group(1)] = m.group(2)
    print(f'  Hidden fields: {list(hidden.keys())}')

    post_data = dict(hidden)
    post_data[form_id] = form_id
    post_data[btn_export] = btn_export
    post_data['javax.faces.ViewState'] = viewstate or post_data.get('javax.faces.ViewState', 'stateless')

    sesion.headers.update({
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': URL_MONITOR,
        'Accept': 'application/vnd.ms-excel,application/octet-stream,text/html,*/*',
    })

    print('  POST form con buttonExportXlsTerm...')
    try:
        r1 = sesion.post(URL_MONITOR, data=post_data, timeout=60, allow_redirects=True)
        ct1 = r1.headers.get('Content-Type', '')
        cd1 = r1.headers.get('Content-Disposition', '')
        print(f'  POST resp: {r1.status_code} | CT:{ct1} | CD:{cd1} | {len(r1.content)//1024}KB')
        print(f'  POST inicio: {r1.content[:80]}')
    except Exception as e:
        print(f'  ✗ Error POST: {e}')
        return None

    # Si el POST ya devolvió el archivo Excel
    es_excel_post = ('excel' in ct1.lower() or 'octet' in ct1.lower() or
                     'attachment' in cd1.lower() or
                     (len(r1.content) > 10000 and b'<html' not in r1.content[:20] and b'<?xml' not in r1.content[:10]))
    if es_excel_post:
        print('  ✓ Excel vino en el POST')
        contenido = r1.content
        content_disp = cd1
    else:
        # GET a procesando.xhtml — puede redirigir directamente al archivo
        print('  GET procesando.xhtml (esperando redirect al archivo)...')
        sesion.headers.update({
            'Accept': 'application/vnd.ms-excel,application/octet-stream,*/*',
            'Referer': URL_MONITOR,
        })
        try:
            r2 = sesion.get(URL_PROCESANDO, timeout=60, allow_redirects=False)
            print(f'  procesando: {r2.status_code} | CT:{r2.headers.get("Content-Type","")} | loc:{r2.headers.get("Location","")}')

            # Si redirige al archivo
            if r2.status_code in (301, 302, 303, 307, 308):
                loc = r2.headers.get('Location', '').replace('http://', 'https://')
                if not loc.startswith('http'):
                    loc = BASE_URL + loc
                print(f'  → Redirect a: {loc}')
                r3 = sesion.get(loc, timeout=60, allow_redirects=True)
                ct3 = r3.headers.get('Content-Type', '')
                print(f'  Archivo: {r3.status_code} | CT:{ct3} | {len(r3.content)//1024}KB')
                contenido = r3.content
                content_disp = r3.headers.get('Content-Disposition', '')
            else:
                # Seguir con allow_redirects=True
                r2b = sesion.get(URL_PROCESANDO, timeout=60, allow_redirects=True)
                contenido = r2b.content
                content_disp = r2b.headers.get('Content-Disposition', '')
                print(f'  procesando final: {r2b.status_code} | CT:{r2b.headers.get("Content-Type","")} | {len(contenido)//1024}KB')
                print(f'  Inicio: {contenido[:120]}')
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
    print(f'  Primeros chars: {contenido[:120]}')

    # Intento 1: lxml parser HTML (robusto con XML malformado)
    try:
        from lxml import etree
        parser = etree.HTMLParser(encoding='utf-8')
        root = etree.fromstring(contenido, parser)
        tablas = root.findall('.//table')
        print(f'  lxml HTML: {len(tablas)} tablas encontradas')
        for tabla in tablas:
            filas = tabla.findall('.//tr')
            if len(filas) < 3:
                continue
            encabezado = [td.text_content().strip() if hasattr(td, 'text_content') else (td.text or '')
                          for td in filas[0].findall('./th') or filas[0].findall('./td')]
            if not any('terminal' in h.lower() or 'nro' in h.lower() for h in encabezado):
                # probar segunda fila como encabezado
                encabezado = [td.text_content().strip() if hasattr(td, 'text_content') else (td.text or '')
                              for td in filas[1].findall('./th') or filas[1].findall('./td')]
                filas = filas[2:]
            else:
                filas = filas[1:]
            if encabezado and filas:
                rows_data = []
                for fila in filas:
                    celdas = fila.findall('./td')
                    if celdas:
                        rows_data.append([td.text_content().strip() if hasattr(td, 'text_content') else (td.text or '')
                                          for td in celdas])
                if rows_data:
                    df = pd.DataFrame(rows_data, columns=encabezado[:len(rows_data[0])] if encabezado else None)
                    print(f'  lxml HTML OK: {len(df)} filas')
                    break
    except Exception as e:
        print(f'  lxml HTML error: {e}')

    # Intento 2: pd.read_html con lxml (sin beautifulsoup)
    if df is None:
        try:
            import warnings
            warnings.filterwarnings('ignore')
            tablas = pd.read_html(io.BytesIO(contenido), encoding='utf-8', flavor='lxml')
            print(f'  pd.read_html lxml: {len(tablas)} tablas')
            for t in tablas:
                cols = [str(c).lower() for c in t.columns]
                if any('terminal' in c or 'nro' in c for c in cols):
                    df = t; break
            if df is None and tablas:
                df = tablas[0]
            if df is not None:
                print(f'  pd.read_html OK: {len(df)} filas')
        except Exception as e:
            print(f'  pd.read_html lxml error: {e}')

    # Intento 3: Excel binario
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
