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
URL_LOGIN   = f'{BASE_URL}/monitorhw/pages/login.xhtml'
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


def crear_sesion():
    s = requests.Session()
    s.headers.update(HEADERS)
    s.verify = True
    return s


def login(sesion):
    print('🔐 Iniciando sesión en SIGMA...')

    # 1. GET login para obtener ViewState y cookies iniciales
    try:
        r = sesion.get(URL_LOGIN, timeout=30)
        r.raise_for_status()
        print(f'  GET login: {r.status_code} ({len(r.text)} chars)')
    except Exception as e:
        print(f'  ✗ Error GET login: {e}')
        return False

    viewstate = extraer_viewstate(r.text)
    form_id   = extraer_form_id(r.text)
    print(f'  ViewState: {"OK" if viewstate else "NO ENCONTRADO"}')
    print(f'  Form ID: {form_id}')

    if not viewstate:
        with open('sigma_login_debug.html', 'w', encoding='utf-8') as f:
            f.write(r.text)
        print('  Debug guardado: sigma_login_debug.html')

    # Detectar nombres de campos de usuario/contraseña en el HTML
    user_field = 'j_username'
    pass_field = 'j_password'
    m_user = re.search(r'name="([^"]*(?:user|usuario|login)[^"]*)"', r.text, re.I)
    m_pass = re.search(r'name="([^"]*(?:pass|password|clave|contrase)[^"]*)"', r.text, re.I)
    if m_user: user_field = m_user.group(1)
    if m_pass: pass_field = m_pass.group(1)
    print(f'  Campos: usuario="{user_field}", password="{pass_field}"')

    # Detectar botón submit
    btn_name = btn_value = None
    m_btn = re.search(r'<input[^>]+type=["\']submit["\'][^>]*name="([^"]+)"[^>]*value="([^"]*)"', r.text, re.I)
    if not m_btn:
        m_btn = re.search(r'name="([^"]+)"[^>]*value="([^"]*)"[^>]*type=["\']submit["\']', r.text, re.I)
    if m_btn:
        btn_name  = m_btn.group(1)
        btn_value = m_btn.group(2)
        print(f'  Botón submit: {btn_name}="{btn_value}"')

    post_data = {
        user_field: SIGMA_USER,
        pass_field: SIGMA_PASSWORD,
        'javax.faces.ViewState': viewstate or 'stateless',
        form_id: form_id,
    }
    if btn_name:
        post_data[btn_name] = btn_value or ''

    sesion.headers.update({
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': URL_LOGIN,
        'Origin': BASE_URL,
    })

    try:
        r2 = sesion.post(URL_LOGIN, data=post_data, timeout=30, allow_redirects=True)
        url_final = r2.url
        print(f'  POST login: {r2.status_code} → {url_final}')
    except Exception as e:
        print(f'  ✗ Error POST login: {e}')
        return False

    if 'login' in url_final.lower() and r2.status_code == 200:
        src = r2.text.lower()
        if any(x in src for x in ['incorrecto','invalido','invalid','error','wrong','incorrect']):
            print('  ✗ Credenciales incorrectas')
            with open('sigma_login_error.html', 'w', encoding='utf-8') as f:
                f.write(r2.text)
            return False
        print('  ⚠ Sigue en login — intentando navegar igual...')

    print('  ✓ Login completado')
    return True


def obtener_monitor(sesion):
    """Navega a vistaPorTerminal, pasando por el portal si es necesario."""
    print('📋 Navegando a Monitor de Hardware...')

    try:
        r = sesion.get(URL_MONITOR, timeout=30)
        url_final = r.url
        print(f'  GET monitor: {r.status_code} → {url_final}')

        if 'portal' in url_final.lower() or 'home' in url_final.lower():
            print('  Portal detectado — buscando link Monitor Hardware...')
            links = re.findall(r'href=["\']([^"\']*monitorhw[^"\']*)["\']', r.text, re.I)
            if not links:
                links = re.findall(r'href=["\']([^"\']*vistaPorTerminal[^"\']*)["\']', r.text, re.I)
            if links:
                hw_url = links[0]
                if not hw_url.startswith('http'):
                    hw_url = BASE_URL + hw_url
                print(f'  Link encontrado: {hw_url}')
                r = sesion.get(hw_url, timeout=30)
                print(f'  GET hardware: {r.status_code} → {r.url}')
            else:
                print('  Link no encontrado, navegando directo...')
                sesion.headers.update({'Referer': URL_PORTAL})
                r = sesion.get(URL_MONITOR, timeout=30)

        if 'login' in r.url.lower():
            print('  ✗ Redirigió al login — sesión inválida')
            return None

        return r

    except Exception as e:
        print(f'  ✗ Error navegando a monitor: {e}')
        return None


def descargar_excel(sesion):
    """Descarga el Excel desde vistaPorTerminal."""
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

    # POST JSF para disparar la descarga
    post_data = {
        'javax.faces.partial.ajax': 'false',
        'javax.faces.ViewState': viewstate or 'stateless',
        form_id: form_id,
        btn_export: btn_export,
    }

    sesion.headers.update({
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': URL_MONITOR,
        'Accept': 'application/vnd.ms-excel,application/octet-stream,*/*',
    })

    print('  Enviando POST para descargar Excel...')
    try:
        r_dl = sesion.post(URL_MONITOR, data=post_data, timeout=60)
        content_type = r_dl.headers.get('Content-Type', '')
        content_disp = r_dl.headers.get('Content-Disposition', '')
        contenido = r_dl.content
        print(f'  Respuesta: {r_dl.status_code} | {content_type} | {len(contenido)//1024}KB')

        if len(contenido) < 500:
            print(f'  ✗ Respuesta muy pequeña: {contenido[:300]}')
            return None

        # Si es HTML, intentar método alternativo
        if b'<!DOCTYPE' in contenido[:30] or b'<html' in contenido[:30]:
            print('  Respuesta es HTML — intentando método alternativo...')
            return _descargar_alternativo(sesion, html, viewstate, form_id)

        nombre = 'sigma_export.xls'
        m = re.search(r'filename[^;=\n]*=[\'"]*([^\'";\n]+)', content_disp)
        if m: nombre = m.group(1).strip()

        print(f'  ✓ Archivo: {nombre} ({len(contenido)//1024}KB)')
        return contenido, nombre

    except Exception as e:
        print(f'  ✗ Error descargando: {e}')
        return None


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
    if b'<' in contenido[:10] or b'html' in contenido[:20].lower():
        print('  Formato: HTML')
        try:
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
