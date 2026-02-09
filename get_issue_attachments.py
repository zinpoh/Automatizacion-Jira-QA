import os
import sys
import asyncio
import json
from pathlib import Path
from datetime import datetime, timedelta
import httpx # Reemplazo moderno y asíncrono de 'requests'
from requests.auth import HTTPBasicAuth # Se mantiene para la autenticación básica


# =========================================================================
# IMPORTACIÓN DE SERVICIOS
# =========================================================================
try:
    from services.process_doc import ProcessDOC
    from services.email import enviar_email
    from services.upload_attachment_to_jira import upload_attachment_to_jira
    from services.iachat import send_chat
except ImportError as e:
    print(f"ERROR CRÍTICO de importación: {e}. Verifique la estructura de carpetas de 'services'.")
    sys.exit(1)

# =========================================================================

# --- CONFIGURACIÓN DE ENTORNO ---
JIRA_URL = os.getenv('URL_JIRA')
JIRA_USER = os.getenv('USER_JIRA')
JIRA_TOKEN = os.getenv('JIRA_TOKEN')
ISSUE_KEY = os.getenv('ISSUE_KEY')
TARGET_DIR = os.getenv('TARGET_DIR')

# --- ENDPOINT DE BUSQUEDA DE ADJUNTOS ---
ATTACHMENT_ENDPOINT = f"{JIRA_URL}/rest/api/3/issue/{ISSUE_KEY}?fields=attachment"

# --- VARIABLES XRAY ---
XRAY_ID = os.getenv('XRAY_ID')
XRAY_CLIENT = os.getenv('XRAY_CLIENT')
XRAY_URL_AUTH = os.getenv('XRAY_URL_AUTH')
XRAY_URL_GRAPHQL = os.getenv('XRAY_URL_GRAPHQL')

attachments = []




# --- AUXILIARES XRAY ---
async def obtener_xray_token():
    payload = {"client_id": os.getenv('XRAY_ID'), "client_secret": os.getenv('XRAY_CLIENT')}
    async with httpx.AsyncClient() as client:
        resp = await client.post(XRAY_URL_AUTH, json=payload)
        return resp.text.replace('"', '')
    
async def inyectar_pasos_xray(test_id, pasos_ia, token):
    # Usamos updateTestSteps que es la mutación estándar para Xray Cloud
    query = """
    mutation($id: String!, $steps: [TestStepUpdateInput]!) {
        updateTestSteps(issueId: $id, steps: $steps) { 
            id 
        }
    }
    """
    # Agregamos una limpieza rápida (.replace('\n', ' ')) a cada campo
    formatted_steps = []
    for s in pasos_ia:
        if isinstance(s, dict):
            # Limpieza extrema de strings para evitar errores de parseo
            action = str(s.get("accion") or s.get("action") or "").strip()
            data = str(s.get("datos") or s.get("data") or "").strip()
            result = str(s.get("resultado") or s.get("result") or "").strip()
            
            if action: # Solo agregamos pasos que tengan contenido
                formatted_steps.append({
                    "action": action,
                    "data": data,
                    "result": result
                })

    if not formatted_steps:
        return
    
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(XRAY_URL_GRAPHQL, 
                json={"query": query, "variables": {"id": str(test_id), "steps": formatted_steps}}, 
                headers=headers,
                timeout=30.0
            )
            
            # Si Xray devuelve errores dentro del JSON (200 OK con errores internos)
            resp_json = resp.json()
            if "errors" in resp_json:
                print(f"      ⚠️ Xray GraphQL Error en {test_id}: {resp_json['errors'][0]['message']}")
            elif resp.status_code != 200:
                print(f"      ⚠️ Error HTTP Xray {resp.status_code}: {resp.text}")
    except Exception as e:
        print(f"      ⚠️ Fallo crítico inyectando pasos: {e}")

async def crear_y_vincular_test_plan_xray(parent_key: str, subtask_key: str):
    """
    1. Crea un Test Plan (Xray) con fechas (hoy a 3 meses).
    2. Lo vincula a la subtarea mediante 'relates to'.
    """
    url_issue = f"{JIRA_URL}/rest/api/3/issue"
    url_link = f"{JIRA_URL}/rest/api/3/issueLink"
    auth = (JIRA_USER, JIRA_TOKEN)
    headers = {"Accept": "application/json", "Content-Type": "application/json"}

    # --- PASO 4: CÁLCULO DE FECHAS (Estándar 3 meses) ---
    fecha_inicio = datetime.now().strftime("%Y-%m-%d")
    fecha_fin = (datetime.now() + timedelta(days=90)).strftime("%Y-%m-%d")

    # --- PASO 3 y 5: CREAR EL TEST PLAN ---
    # Nota: El 'name' del issuetype debe ser el que usa tu instancia de Xray (ej: 'Test Plan')
    test_plan_payload = {
        "fields": {
            "project": {"key": parent_key.split('-')[0]},
            "summary": f"Test Plan Proyecto: {parent_key}",
            "description": {
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"text": "Generado automáticamente por el flujo de QA.", "type": "text"}]
                    }
                ]
            },
            "issuetype": {"name": "Test Plan"}, 
            "duedate": fecha_fin, # Fecha de vencimiento
            # Si tu Jira usa campos personalizados para 'Start date', usa su ID (ej: customfield_10015)
            # "customfield_XXXXX": fecha_inicio 
        }
    }

    try:
        async with httpx.AsyncClient(auth=auth) as client:
            # 1. Crear el Test Plan
            response = await client.post(url_issue, json=test_plan_payload, headers=headers)
            if response.status_code != 201:
                print(f"   [Error Xray] No se pudo crear Test Plan: {response.text}")
                return None
            
            tp_id = response.json().get("id") 
            tp_key = response.json().get("key")
            print(f"   -> [Xray] Test Plan creado: {tp_key} (Vence: {fecha_fin})")

            # --- PASO 7 y 8: VINCULAR (Relates to / Relacionado con) ---
            link_payload = {
                "type": {"name": "Relates"}, # O el nombre exacto de tu relación 'relates to'
                "inwardIssue": {"key": tp_key},
                "outwardIssue": {"key": subtask_key}
            }
            
            link_resp = await client.post(url_link, json=link_payload, headers=headers)
            if link_resp.status_code == 201:
                print(f"   -> [Jira] Vinculado exitosamente: {tp_id} <-> {subtask_key}")
            else:
                print(f"   [Error Link] No se pudo vincular: {link_resp.text}")

            return tp_key

    except Exception as e:
        print(f"   [Error] Falló el flujo de creación de Test Plan: {e}")
        return None

# --- FUNCION FORMATO CORREO ---
def generar_descripcion_correo(issue_key, resultados_procesamiento):
    url_padre = f"{os.getenv('URL_JIRA')}/browse/{issue_key}"
    
    # Extraemos los nombres de archivos y los enlaces a Test Plans
    lista_archivos = "\n".join([f"- {res['archivo']}" for res in resultados_procesamiento])
    enlaces_tp = "\n".join([f"- Ver Test Plan: {res['tp_url']}" for res in resultados_procesamiento if res['tp_url']])
    
    cuerpo = f"""
Hola,

Se ha completado el procesamiento de QA para el ticket {issue_key}.

**Resumen de lo realizado:**
1. Descarga de adjuntos y creación de carpetas.
2. Generación automática de artefactos en Xray.
3. Creación de subtareas de diseño y ejecución.

**Acceso Directo a Test Plans Generados:**
{enlaces_tp if enlaces_tp else "No se generaron Test Plans vinculables."}

**Documentación de referencia:**
{lista_archivos}

**Ticket Principal:**
{url_padre}

---
Mensaje automático - Sistema de Automatización
"""
    return cuerpo

# --- FUNCION CREAR SUBTASK ESTRUCTURA CARPETAS ---
def crear_subtarea_jira(parent_key, titulo):
    """
    Crea una subtarea real en Jira vinculada al ticket padre.
    """
    url = f"{JIRA_URL}/rest/api/3/issue"
    auth = (JIRA_USER, JIRA_TOKEN)
    headers = {
        "Accept": "application/json", 
        "Content-Type": "application/json"
    }
    
    project_key = parent_key.split('-')[0]

    # PAYLOAD DEFINITIVO PARA SUBTAREAS
    payload = {
        "fields": {
            "project": {"key": parent_key.split('-')[0]},
            "parent": {"key": parent_key},
            "summary": titulo,
            "issuetype": {"name": "Subtask"} # El nombre mágico que descubrimos
        }
    }

    try:
        with httpx.Client(auth=auth) as client:
            response = client.post(url, json=payload, headers=headers)
            if response.status_code == 201:
                subtask_key = response.json().get("key") # Capturamos la KEY de la subtarea
                print(f"   [Jira] Subtarea creada: {titulo} ({subtask_key})")
                return subtask_key # Retornamos la key
            else:
                print(f"[Jira] Error {response.status_code}: {response.text}")
                return None
    except Exception as e:
        print(f"   [Jira] Error de conexión: {e}")
        return None

# --- FUNCIONES ASÍNCRONAS ---
async def fetch_jira_attachments_metadata(client: httpx.AsyncClient) -> list:
    """Conecta a la API de Jira y obtiene los metadatos de los adjuntos."""
    global attachments # Para mantener la compatibilidad con la función de correo

    if not all([JIRA_URL, JIRA_USER, JIRA_TOKEN, ISSUE_KEY, TARGET_DIR]):
        print("ERROR CRÍTICO: Faltan credenciales o la ruta dinámica (TARGET_DIR) no se exportó.")
        sys.exit(1)
        
    print(f"2. Obteniendo adjuntos para: {ISSUE_KEY}")
    
    try:
        response = await client.get(ATTACHMENT_ENDPOINT, timeout=30.0)
        response.raise_for_status() 
        issue_data = response.json()
        attachments = issue_data.get('fields', {}).get('attachment', []) # Asignamos al global
        return attachments
    except httpx.RequestError as e:
        print(f"ERROR al conectar con la API de Jira: {e}")
        sys.exit(1)

async def download_single_attachment(client: httpx.AsyncClient, attachment: dict, target_dir: str) -> bool:
    filename = attachment['filename']
    content_url = attachment['content']
    filepath = Path(target_dir) / filename

    # --- FILTRO DE ARCHIVOS ---
    if "hu" not in filename.lower():
        print(f"   -> Omitiendo '{filename}': No contiene el prefijo 'hu'.")
        return False
    # ---------------------------
    
    print(f"   -> Iniciando descarga: {filename}")
    
    try:
        # [MODIFICACIÓN CLAVE]: Usamos client.get() en lugar de client.stream().
        # Esto permite que httpx gestione automáticamente la redirección 303,
        # y la respuesta final (file_response) será la que contenga el archivo real (código 200).
        file_response = await client.get(content_url, follow_redirects=True, timeout=None)
        
        # Ahora, raise_for_status() se ejecuta en la respuesta 200 OK final, o falla solo si es 4xx/5xx.
        file_response.raise_for_status()
        
        # [MODIFICACIÓN CLAVE]: Guardamos todo el contenido de una vez (file_response.content).
        filepath.parent.mkdir(parents=True, exist_ok=True)
        with open(filepath, 'wb') as f:
            f.write(file_response.content)
            
        print(f"   -> Guardado OK: {filepath.name}")
        return True
        
    except httpx.RequestError as e:
        print(f"ERROR al descargar '{filename}': {e}")
        return False

def generate_folder_structure(base_path: Path, filename: str) -> Path:
    """
    Crea la estructura de carpetas requerida y el archivo Test Plan.
    Retorna la ruta del archivo Test Plan generado.
    """
    
    # Limpiamos el nombre para crear una carpeta contenedora limpia
    folder_name = filename.rsplit('.', 1)[0] # Quita la extension
    root_hu_path = base_path / folder_name

    # Definimos 3 carpetas solicitadas
    folders = [
        "Estrategias de pruebas",
        "Analisis y diseño de las pruebas",
        "Ejecucion de pruebas"
    ]

    # 1. Crea directorios
    for folder in folders:
        (root_hu_path / folder).mkdir(parents=True, exist_ok=True)

    return root_hu_path / "Estrategias de pruebas"

# --- PROCESAMIENTO ---
async def process_single_file(filepath: Path) -> dict | None:
    if 'hu' not in filepath.name.lower(): return None
    
    hu_name = filepath.stem
    print(f"\n--- Procesando HU: {hu_name} ---")
    tp_key = None
    tp_id = 11141
    lista_de_ids_creados = []

    try:
        # 1. Crear carpetas locales
        generate_folder_structure(filepath.parent, filepath.name)

        # 2. Creación de subtareas y Xray
        print(f"   -> Creando subtareas en Jira...")
        subtareas = ["Estrategia de Pruebas", "Analisis y diseño de pruebas", "Ejecucion de pruebas"]
        
        for titulo in subtareas:
            sub_key = await asyncio.to_thread(crear_subtarea_jira, ISSUE_KEY, titulo)
            if sub_key and titulo == "Estrategia de Pruebas":
                # CAMBIO AQUÍ: Capturamos los dos valores por separado
                tp_key = await crear_y_vincular_test_plan_xray(ISSUE_KEY, sub_key)

        # ---------------------------------------------------------------------
        # 3. INTELIGENCIA: Crear los 6 Tests dentro del Test Plan (tp_key)
        # ---------------------------------------------------------------------
        if tp_key:
            print(f"   -> Generando la estructura basica para el Plan {tp_key}...")
            
            # ¡CAMBIO CLAVE AQUÍ! 
            # Ya no necesitas extraer doc_text ni armar el prompt.
            # Solo pasas la ruta y el ticket, iachat hace el resto y devuelve un STR.
            ai_response_str = await asyncio.to_thread(send_chat, str(filepath), ISSUE_KEY)
            
            if not ai_response_str:
                print("   [Error] La IA no devolvió respuesta.")
                return None

            try:
                # Convertimos el STR que devuelve iachat en un DICT (JSON)
                data = json.loads(ai_response_str)
                
                token_xray = await obtener_xray_token()
                auth = HTTPBasicAuth(JIRA_USER, JIRA_TOKEN)

                # =========================================================================
                # 1. EXTRACCIÓN Y LIMPIEZA QUIRÚRGICA (EL CAMINO AL ÉXITO)
                # =========================================================================
                # 1. Definir variables de respaldo para que siempre existan
                titulo_limpio = "Punto de Prueba"
                payload_test = {}
                
                for test_item in data.get('tests', []):            
                    # Aseguramos que el item sea un diccionario para evitar el error 'titulo'
                    if not isinstance(test_item, dict):
                        print(f"      ⚠️ Saltando item inválido (no es un objeto): {test_item}")
                        continue

                    # Recuperamos valores con nombres alternativos por si la IA varía el idioma
                    titulo_raw = test_item.get('titulo') or test_item.get('title') or "Punto de Prueba"
                    desc_raw = test_item.get('descripcion') or test_item.get('description') or "Sin descripción"
                    pasos_ia = test_item.get('pasos') if isinstance(test_item.get('pasos'), list) else []

                    # LIMPIEZA DE TÍTULO: Jira falla (400) si hay saltos de línea (\n) en el summary
                    titulo_limpio = str(titulo_raw).replace('\n', ' ').replace('\r', ' ').strip()
                    summary_final = f"{titulo_limpio} | {hu_name}"[:250] # Límite de seguridad 255 chars

                    

                    # TRADUCTOR TEXTO A ADF: Garantizamos que la descripción sea un objeto válido
                    def limpiar_para_adf(dato):
                        if isinstance(dato, str):
                            # Eliminamos caracteres de control que rompen el JSON de Jira
                            return dato.replace('\n', ' ').replace('\r', ' ').strip()
                        if isinstance(dato, dict):
                            # Si la IA mandó un objeto, intentamos sacar el texto plano para reconstruirlo nosotros
                            content = dato.get('content', [{}])
                            if content and isinstance(content[0], dict):
                                inner_content = content[0].get('content', [{}])
                                if inner_content:
                                    return str(inner_content[0].get('text', 'Formato recuperado'))
                        return "Contenido no procesable"

                    texto_seguro = limpiar_para_adf(desc_raw)

                    # Construcción manual del ADF (Esto Jira lo acepta siempre)
                    descripcion_adf = {
                        "type": "doc",
                        "version": 1,
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [{"text": texto_seguro, "type": "text"}]
                            }
                        ]
                    }

                    # =========================================================================
                    # 2. PAYLOAD Y ENVÍO (PROTEGIDO)
                    # =========================================================================
                    payload_test = {
                        "fields": {
                            "project": {"key": ISSUE_KEY.split('-')[0]},
                            "summary": summary_final,
                            "description": descripcion_adf,
                            "issuetype": {"name": "Test"}
                        }
                    }
                    
                    try:
                        async with httpx.AsyncClient(auth=auth) as client:
                            resp = await client.post(f"{JIRA_URL}/rest/api/3/issue", json=payload_test)
            
                            if resp.status_code == 201:
                                res_json = resp.json()
                                test_key = res_json.get("key")
                                test_id = res_json.get("id")
                                # A. Inyectamos pasos como siempre
                                await inyectar_pasos_xray(test_id, pasos_ia, token_xray)
                    
                                # B. ¡PASO CLAVE!: Guardamos el ID en nuestra lista
                                lista_de_ids_creados.append(test_id)
                                
                                #await vincular_test_a_plan(tp_id, test_id, token_xray)
                                print(f"      ✅ {titulo_limpio} -> Creado y vinculado ({test_key}).")
                                
                            else:
                                # Aquí verás exactamente por qué Jira rechaza la petición si llega a pasar
                                print(f"      ❌ Error Jira ({resp.status_code}): {resp.text}")
                    except Exception as e:
                        print(f"      ❌ Falló la comunicación para {titulo_limpio}: {e}")

                
            except json.JSONDecodeError as je:
                print(f"   [Error JSON] No se pudo parsear la respuesta: {je}")

        return {
            "archivo": filepath.name, 
            "tp_key": tp_key, 
            "tp_id": tp_id,  # El 11141
            "test_ids": lista_de_ids_creados, # El ID del test creado
            "tp_url": f"{JIRA_URL}/browse/{tp_key}" if tp_key else None
        }
    
    except Exception as e:
        print(f"   [Error Interno] {e}")
        # RETORNO DE EMERGENCIA (Para que el main.extend() no falle)
        return {
            "archivo": filepath.name, 
            "tp_key": None, 
            "tp_id": tp_id,
            "test_ids": [], 
            "tp_url": None
        }

async def vincular_test_a_plan(plan_id, test_id, token):
    """Asocia un Test a un Test Plan en Xray via GraphQL usando IDs numéricos."""
    query = """
    mutation($planId: String!, $testIds: [String]!) {
        addTestsToTestPlan(
            issueId: $planId, 
            testIssueIds: $testIds
        ) {
            addedTests
        }
    }
    """
    # CORRECCIÓN: Usar los nombres de argumentos correctos (plan_key y test_key)
    variables = {
        "planId": str(plan_id), 
        "testIds": [str(test_id)]
    }

    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    for intento in range(3):    
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(XRAY_URL_GRAPHQL, 
                                        json={"query": query, "variables": variables}, 
                                        headers=headers,
                                        timeout=30.0
                                        )
        
                resp_json = resp.json()

                if "errors" in resp_json:
                    error_msg = resp_json["errors"][0]["message"]
                    # Si el error es de permisos/existencia, esperamos 2 segundos y reintentamos
                    if "does not exist" in error_msg.lower() and intento < 2:
                        print(f"      ⏳ Esperando indexación de Jira para Test {test_id}...")
                        await asyncio.sleep(2)
                        continue
                        print(f"      ❌ Error Xray GraphQL: {error_msg}")
                else:
                    print(f"      🔗 [Vínculo OK] Test {test_id} -> Plan {plan_id}")
                        
                return True
        except Exception as e:
                print(f"      ❌ Fallo en intento {intento + 1}: {e}")
                await asyncio.sleep(1)
    return False

async def main():

    """Función principal asíncrona que coordina todas las tareas. (Orquesta la descarga, creación de carpetas y notificación)"""
    # Usamos la variable globales para almacenar metadatos y la ruta destino
    global attachments, TARGET_DIR

    # 1. VALIDACIÓN INICIAL
    # Obtenemos la ruta donde se guardaran los archivos desde las variables de entorno
    TARGET_DIR = os.getenv('TARGET_DIR')
    current_issue_key = os.getenv('ISSUE_KEY')

    # Si no existe la ruta de destino, detenemos el script por seguridad
    if not TARGET_DIR or not current_issue_key:
        print("ERROR: TARGET_DIR o ISSUE_KEY no configurados en el entorno.")
        sys.exit(1)

    # 2. CONFIGURACIÓN DE CONEXIÓN JIRA
    # Preparamos la autenticación básica (Usuario + Token) para JIRA
    auth = HTTPBasicAuth(JIRA_USER, JIRA_TOKEN) # permite alamcenar las credenciales de jira
    
    # Iniciamos el cliente HTTP asíncrono (httpx)
    # Usamos 'async with' para segurar que la conexion se cierre correctamente al terminar
    # httpx.AsyncClient es crucial para manejar la concurrencia eficiente
    async with httpx.AsyncClient(auth=auth, headers={"Accept": "application/json"}) as client:
        
        # --- FASE 1: DESCARGA ---
        
        # 1. Obtener metadatos
        # llamamos a la API de Jira para obtener la lista de archivos adjuntos del ticket
        print(f"1. Buscando adjuntos de {current_issue_key}...")
        attachments_metadata = await fetch_jira_attachments_metadata(client)
        
        # Si la lista está vacia, no hay nada que hacer, terminamos aquí. 
        if not attachments_metadata:
            print("No se encontraron archivos adjuntos para descargar. Proceso finalizado.")
            return

        print(f"3. {len(attachments_metadata)} adjuntos encontrados. Descargando de forma CONCURRENTE en '{TARGET_DIR}'...")
        
        # 2. Iniciar tareas de descarga concurrentes
        # Creamos una lista de 'tasks' (tareas asíncronas)(cada "task" es una descarga individual)
        download_tasks = [
            download_single_attachment(client, attachment, TARGET_DIR) 
            for attachment in attachments_metadata
        ]
        
        # Esperamos a que todas las descargas finalicen (se ejecutan en paralelo/concurrencia)
        # asyncio.gather ejecuta dotas las descargas a la vez, primero espera y luego devuelve la lista de resultados
        download_results = await asyncio.gather(*download_tasks)
        download_count = sum(download_results) # Contamos cuántas descargas fueron exitosas
        
        print(f"\n4. Proceso de descarga finalizado. Total descargado: {download_count}")
        
        # si no descargo nada, se sale
        if download_count == 0:
            print("No se descargó ningún archivo. No hay nada que procesar.")
            return
        
        token_xray = await obtener_xray_token() # O como se llame tu función de login
#----------------------------------------------------------------------------------------------------------
#----------------------------------------------------------------------------------------------------------
        # --- FASE 3: PROCESAMIENTO (CREACIÓN DE CARPETAS) ---
        target_path = Path(TARGET_DIR)
        print("\n5. Creando estructuras de carpetas y subtareas...")
        files_to_process = [p for p in target_path.iterdir() if p.is_file() and 'hu' in p.name.lower()]
        
        archivos_generados = [] # Aquí guardas los datos para el correo
        ids_tests_para_vincular = [] # <--- NUEVA LISTA para los IDs numéricos
        tp_id_global = None

        if files_to_process:
            for f in files_to_process:
                resultado = await process_single_file(f)

                # 1. ¿Retornó algo la función?
                if resultado and 'test_ids' in resultado:
                    
                    # --- CASO EXITOSO: HAY IDS PARA GUARDAR ---
                    if len(resultado['test_ids']) > 0:
                        archivos_generados.append(resultado)
                        
                        # GUARDADO: Metemos los IDs numéricos en la lista global
                        ids_tests_para_vincular.extend(resultado['test_ids'])
                        
                        print(f"   ✅ ÉXITO: Se guardaron {len(resultado['test_ids'])} IDs de tests para {f.name}")
                        
                        # Guardamos el ID del Test Plan si aún no lo tenemos
                        if not tp_id_global and resultado.get('tp_id'):
                            tp_id_global = resultado['tp_id']
                    
                    # --- EL 'ELSE' DE LA MÁQUINA: RETORNO DE EMERGENCIA ---
                    else:
                        print(f"   ⚠️ ATENCIÓN: La máquina recibió un retorno vacío para {f.name}.")
                        print(f"      -> Acción: Se omite el guardado de IDs y se continúa con el siguiente archivo.")
                        # Aquí podrías incluso registrar el fallo en una lista aparte si quisieras
                
                # --- CASO DE FALLO TOTAL (La función devolvió None) ---
                else:
                    print(f"   ❌ ERROR CRÍTICO: No hubo respuesta del procesador para {f.name}.")

                # Pausa de cortesía para no bloquear la API
                print(f"   ...Esperando 15 segundos...")
                await asyncio.sleep(15)

            # --- SUB-FASE B: VINCULACIÓN MASIVA ---
            if ids_tests_para_vincular:
                # Obtenemos el ID del Test Plan (el 11141)
                # Asumo que tp_id lo obtienes al principio o viene de una variable
                print(f"\n🔗 Iniciando vinculación masiva al Test Plan {tp_id_global}...")
        
                # Espera de cortesía para que Jira termine de indexar los últimos tests creados
                print("☕ Esperando 10 segundos extra para asegurar indexación en Jira...")
                await asyncio.sleep(10)

                for t_id in ids_tests_para_vincular:
                    # Llamamos a la función que corregimos antes (con issueId)
                    exito = await vincular_test_a_plan(tp_id_global, t_id, token_xray)
                    if exito:
                        print(f"      ✅ Vinculado: {t_id}")
                    else:
                        print(f"      ⚠️ Reintentando vinculación de {t_id}...")
                        # Aquí podrías poner un reintento manual si fallara

        else:
            print("   -> No hay archivos 'hu' para procesar.")
        
        # --- FASE 4: NOTIFICACIÓN FINAL y REPORTE ---
        if archivos_generados:
            # 1. Extraemos los nombres de archivos para la lista de adjuntos físicos
            nombres_archivos_local = [res['archivo'] for res in archivos_generados]

            # 2. Consolidamos con los nombres de archivos originales descargados
            for attachment in attachments_metadata:
                fname = attachment.get('filename', '')
                if 'hu' in fname.lower():
                    nombres_archivos_local.append(fname)
            
            # Limpiamos duplicados de nombres para el servicio de email
            nombres_archivos_local = list(set(nombres_archivos_local))

            # EL PRINT QUE SOLICITASTE:
            print("\n6. Enviando notificación por correo electrónico.")

            # 3. Generamos el cuerpo del mensaje (usa los diccionarios para sacar los links de Xray)
            cuerpo_mensaje = generar_descripcion_correo(current_issue_key, archivos_generados)

            # 4. Enviamos el email
            await asyncio.to_thread(enviar_email, nombres_archivos_local, current_issue_key, cuerpo_mensaje)
            
        else:
            print("\n6. No se enviará correo. No se procesaron Historias de Usuario.")


# --- PUNTO DE ENTRADA PRINCIPAL ---
if __name__ == "__main__":

    try:
        # Inicia el bucle de eventos de asyncio y ejecuta la función 'main'
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nProceso interrumpido por el usuario.")
        sys.exit(1)