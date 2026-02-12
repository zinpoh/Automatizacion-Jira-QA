import os  # Librería estándar de Python para interactuar con el sistema operativo (leer variables de entorno)
import sys # Librería para interactuar con el intérprete (manejo de rutas y salida del sistema)
import asyncio # Librería core para manejar la programación asíncrona (concurrencia)
import json # Librería para codificar y decodificar datos en formato JSON
from pathlib import Path # Clase para manipular rutas de archivos de forma orientada a objetos
from datetime import datetime, timedelta # Clases para manejar fechas, tiempos y cálculos de duraciones
import httpx # Librería externa (requiere pip) para realizar peticiones HTTP asíncronas
from requests.auth import HTTPBasicAuth # Clase de la librería 'requests' para manejar credenciales de usuario/token

# =========================================================================
# IMPORTACIÓN DE SERVICIOS (Módulos locales de la carpeta /services)
# =========================================================================
try:
    # Intenta importar las clases y funciones personalizadas desde los archivos en la carpeta 'services'
    from services.process_doc import ProcessDOC # Clase para extraer texto de archivos Word/PDF
    from services.email import enviar_email # Función para conectar con SMTP y enviar el reporte final
    from services.upload_attachment_to_jira import upload_attachment_to_jira # Función para subir archivos a Jira
    from services.iachat import send_chat # Función para enviar el prompt al modelo de IA
except ImportError as e:
    # Si falta algún archivo en 'services' o hay un error de nombre, detiene la ejecución
    print(f"ERROR CRÍTICO de importación: {e}. Verifique la estructura de carpetas de 'services'.")
    sys.exit(1) # Finaliza el script con código de error 1

# =========================================================================

# --- CONFIGURACIÓN DE ENTORNO ---
# Se recuperan los valores configurados en GitHub Actions o el archivo .env del sistema
JIRA_URL = os.getenv('URL_JIRA') # URL base de la instancia de Jira
JIRA_USER = os.getenv('USER_JIRA') # Correo del usuario de Jira
JIRA_TOKEN = os.getenv('JIRA_TOKEN') # API Token generado en Atlassian
ISSUE_KEY = os.getenv('ISSUE_KEY') # ID del ticket (ej: PROY-123)
TARGET_DIR = os.getenv('TARGET_DIR') # Ruta de la carpeta donde se guardarán los archivos

# --- ENDPOINT DE BUSQUEDA DE ADJUNTOS ---
# Construcción del URL de la API de Jira para consultar los adjuntos de un issue específico
ATTACHMENT_ENDPOINT = f"{JIRA_URL}/rest/api/3/issue/{ISSUE_KEY}?fields=attachment"

# --- VARIABLES XRAY ---
# Credenciales específicas para la API de Xray Cloud (Test Management)
XRAY_ID = os.getenv('XRAY_ID') # Client ID de Xray
XRAY_CLIENT = os.getenv('XRAY_CLIENT') # Client Secret de Xray
XRAY_URL_AUTH = os.getenv('XRAY_URL_AUTH') # URL para obtener el token de acceso (OAuth)
XRAY_URL_GRAPHQL = os.getenv('XRAY_URL_GRAPHQL') # URL del endpoint de GraphQL de Xray

attachments = [] # Lista global para almacenar la información de los adjuntos encontrados

# --- AUXILIARES XRAY ---

async def obtener_xray_token():
    """Esta función se encarga de autenticarse con Xray y retornar un token Bearer temporal."""
    # Prepara las credenciales en un diccionario para el cuerpo de la petición
    payload = {"client_id": XRAY_ID, "client_secret": XRAY_CLIENT}
    # Abre un cliente HTTP asíncrono
    async with httpx.AsyncClient() as client:
        # Envía una petición POST al endpoint de autenticación de Xray
        resp = await client.post(XRAY_URL_AUTH, json=payload)
        # Retorna el token de la respuesta limpiando las comillas sobrantes
        return resp.text.replace('"', '')
    
async def inyectar_pasos_xray(test_id, pasos_ia, token):
    """Esta función inyecta los pasos de prueba generados por la IA en un issue de tipo Test en Xray usando GraphQL."""
    # Define la mutación GraphQL para actualizar pasos de prueba (updateTestSteps)
    query = """
    mutation($id: String!, $steps: [TestStepUpdateInput]!) {
        updateTestSteps(issueId: $id, steps: $steps) { 
            id 
        }
    }
    """
    formatted_steps = [] # Lista para almacenar los pasos en el formato exacto que pide Xray
    # Bucle para iterar sobre los pasos devueltos por la IA
    for s in pasos_ia:
        if isinstance(s, dict): # Valida que el paso sea un objeto/diccionario
            # Extrae la información usando múltiples llaves posibles (español/inglés) y limpia espacios
            action = str(s.get("accion") or s.get("action") or "").strip()
            data = str(s.get("datos") or s.get("data") or "").strip()
            result = str(s.get("resultado") or s.get("result") or "").strip()
            
            if action: # Si el paso tiene al menos una acción, se añade a la lista
                formatted_steps.append({
                    "action": action,
                    "data": data,
                    "result": result
                })

    if not formatted_steps: # Si no hay pasos válidos, sale de la función
        return
    
    # Define los encabezados de la petición, incluyendo el token Bearer obtenido anteriormente
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient() as client:
            # Ejecuta la mutación GraphQL enviando el query y las variables (ID del test y los pasos)
            resp = await client.post(XRAY_URL_GRAPHQL, 
                json={"query": query, "variables": {"id": str(test_id), "steps": formatted_steps}}, 
                headers=headers,
                timeout=30.0 # Tiempo máximo de espera de 30 segundos
            )
            
            resp_json = resp.json() # Convierte la respuesta a formato JSON de Python
            # Xray a veces responde 200 OK pero con errores en el cuerpo del JSON
            if "errors" in resp_json:
                print(f"      ⚠️ Xray GraphQL Error en {test_id}: {resp_json['errors'][0]['message']}")
            elif resp.status_code != 200: # Verifica errores de conexión HTTP
                print(f"      ⚠️ Error HTTP Xray {resp.status_code}: {resp.text}")
    except Exception as e:
        # Captura cualquier fallo de red o error inesperado durante la inyección
        print(f"      ⚠️ Fallo crítico inyectando pasos: {e}")

async def crear_y_vincular_test_plan_xray(parent_key: str, subtask_key: str):
    """Esta función crea un nuevo Test Plan en Jira y lo vincula mediante un enlace de issue al ticket padre."""
    url_issue = f"{JIRA_URL}/rest/api/3/issue" # Endpoint para crear issues en Jira
    url_link = f"{JIRA_URL}/rest/api/3/issueLink" # Endpoint para crear enlaces entre issues
    auth = (JIRA_USER, JIRA_TOKEN) # Tupla para autenticación básica
    headers = {"Accept": "application/json", "Content-Type": "application/json"} # Encabezados estándar

    # --- PASO 4: CÁLCULO DE FECHAS (Estándar 3 meses) ---
    fecha_inicio = datetime.now().strftime("%Y-%m-%d") # Fecha actual en formato año-mes-día
    fecha_fin = (datetime.now() + timedelta(days=90)).strftime("%Y-%m-%d") # Fecha de hoy + 90 días

    # --- PASO 3 y 5: CREAR EL TEST PLAN ---
    # Define la estructura del nuevo Test Plan siguiendo el formato ADF de Jira Cloud
    test_plan_payload = {
        "fields": {
            "project": {"key": parent_key.split('-')[0]}, # Extrae el código del proyecto (ej: 'PROY')
            "summary": f"Test Plan Proyecto (AUT): {parent_key}", # Título del Test Plan
            "description": { # Descripción técnica en formato ADF (requerido por API v3)
                "type": "doc",
                "version": 1,
                "content": [
                    {
                        "type": "paragraph",
                        "content": [{"text": "Generado automáticamente por el flujo de QA.", "type": "text"}]
                    }
                ]
            },
            "issuetype": {"name": "Test Plan"}, # Especifica que el tipo de ticket es un Test Plan de Xray
            "duedate": fecha_fin, # Asigna la fecha de vencimiento calculada
        }
    }

    try:
        async with httpx.AsyncClient(auth=auth) as client:
            # 1. Ejecuta la creación del Test Plan en Jira
            response = await client.post(url_issue, json=test_plan_payload, headers=headers)
            if response.status_code != 201: # 201 significa "Created"
                print(f"   [Error Xray] No se pudo crear Test Plan: {response.text}")
                return None
            
            tp_id = response.json().get("id") # ID numérico interno de Jira
            tp_key = response.json().get("key") # Clave legible de Jira (ej: PROY-500)
            print(f"   -> [Xray] Test Plan creado: {tp_key} (Vence: {fecha_fin})")

            
            # Define la relación entre el nuevo Test Plan y la subtarea de estrategia
            link_payload = {
                "type": {"name": "Relates"}, # Nombre del tipo de enlace en Jira
                "inwardIssue": {"key": tp_key}, # Issue origen
                "outwardIssue": {"key": subtask_key} # Issue destino
            }
            
            # Envía la petición para crear el vínculo físico en Jira
            link_resp = await client.post(url_link, json=link_payload, headers=headers)
            if link_resp.status_code == 201:
                print(f"   -> [Jira] Vinculado exitosamente: {tp_id} <-> {subtask_key}")
            else:
                print(f"   [Error Link] No se pudo vincular: {link_resp.text}")

            return tp_key # Retorna la clave para usarla en el reporte final

    except Exception as e:
        print(f"   [Error] Falló el flujo de creación de Test Plan: {e}")
        return None

# --- FUNCION FORMATO CORREO ---
def generar_descripcion_correo(issue_key, resultados_procesamiento):
    """Esta función construye el cuerpo del mensaje de correo en formato de texto plano."""
    url_padre = f"{JIRA_URL}/browse/{issue_key}" # Genera el link directo al ticket de Jira
    
    # Genera una lista de archivos procesados formateada con viñetas
    lista_archivos = "\n".join([f"- {res['archivo']}" for res in resultados_procesamiento])
    # Genera una lista de los Test Plans creados con sus respectivos URLs
    enlaces_tp = "\n".join([f"- Ver Test Plan: {res['tp_url']}" for res in resultados_procesamiento if res['tp_url']])
    
    # Plantilla de texto para el cuerpo del correo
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
    """Esta función crea subtareas en Jira vinculadas a un ticket padre para organizar las fases de QA."""
    url = f"{JIRA_URL}/rest/api/3/issue" # Endpoint de creación
    auth = (JIRA_USER, JIRA_TOKEN) # Credenciales
    headers = {
        "Accept": "application/json", 
        "Content-Type": "application/json"
    }
    
    # Define los datos de la subtarea
    payload = {
        "fields": {
            "project": {"key": parent_key.split('-')[0]}, # Mismo proyecto que el padre
            "parent": {"key": parent_key}, # Vinculación jerárquica obligatoria para subtareas
            "summary": titulo, # Título de la fase (Estrategia, Diseño, etc.)
            "issuetype": {"name": "Subtask"} # Identificador de tipo de issue
        }
    }

    try:
        # Usa un cliente síncrono para esta tarea específica (httpx.Client)
        with httpx.Client(auth=auth) as client:
            response = client.post(url, json=payload, headers=headers)
            if response.status_code == 201:
                subtask_key = response.json().get("key") # Obtiene la clave asignada por Jira
                print(f"   [Jira] Subtarea creada: {titulo} ({subtask_key})")
                return subtask_key # Retorna la clave para vincularla luego al Test Plan
            else:
                print(f"[Jira] Error {response.status_code}: {response.text}")
                return None
    except Exception as e:
        print(f"   [Jira] Error de conexión: {e}")
        return None

# --- FUNCIONES ASÍNCRONAS ---
async def fetch_jira_attachments_metadata(client: httpx.AsyncClient) -> list:
    """Esta función consulta a Jira para obtener la lista de metadatos (nombres, links) de todos los adjuntos del ticket."""
    global attachments # Indica que usará la lista definida fuera de la función

    # Valida que todas las configuraciones necesarias existan
    if not all([JIRA_URL, JIRA_USER, JIRA_TOKEN, ISSUE_KEY, TARGET_DIR]):
        print("ERROR CRÍTICO: Faltan credenciales o la ruta dinámica (TARGET_DIR) no se exportó.")
        sys.exit(1)
        
    print(f"2. Obteniendo adjuntos para: {ISSUE_KEY}")
    
    try:
        # Petición GET al endpoint del issue filtrando solo el campo de adjuntos
        response = await client.get(ATTACHMENT_ENDPOINT, timeout=30.0)
        response.raise_for_status() # Lanza error si el status no es 2xx
        issue_data = response.json()
        # Extrae la lista de adjuntos de la respuesta JSON
        attachments = issue_data.get('fields', {}).get('attachment', []) 
        return attachments
    except httpx.RequestError as e:
        print(f"ERROR al conectar con la API de Jira: {e}")
        sys.exit(1)

async def download_single_attachment(client: httpx.AsyncClient, attachment: dict, target_dir: str) -> bool:
    """Esta función descarga un archivo físico desde los servidores de Jira al almacenamiento local."""
    filename = attachment['filename'] # Nombre del archivo
    content_url = attachment['content'] # URL de descarga directa
    filepath = Path(target_dir) / filename # Construcción de la ruta local final

    # --- FILTRO DE ARCHIVOS ---
    # Solo permite la descarga si el nombre contiene "hu" (Historia de Usuario)
    if "hu" not in filename.lower():
        print(f"   -> Omitiendo '{filename}': No contiene el prefijo 'hu'.")
        return False
    # ---------------------------
    
    print(f"   -> Iniciando descarga: {filename}")
    
    try:
        # Ejecuta el GET permitiendo redirecciones (Jira suele redireccionar a S3 de AWS)
        file_response = await client.get(content_url, follow_redirects=True, timeout=None)
        file_response.raise_for_status()
        
        # Crea las carpetas necesarias si no existen antes de escribir el archivo
        filepath.parent.mkdir(parents=True, exist_ok=True)
        # Escribe los bytes descargados en el archivo local
        with open(filepath, 'wb') as f:
            f.write(file_response.content)
            
        print(f"   -> Guardado OK: {filepath.name}")
        return True
        
    except httpx.RequestError as e:
        print(f"ERROR al descargar '{filename}': {e}")
        return False

def generate_folder_structure(base_path: Path, filename: str) -> Path:
    """Esta función crea físicamente las carpetas en el sistema de archivos para organizar la documentación de QA."""
    
    # Quita la extensión al nombre del archivo para usarlo como nombre de carpeta
    folder_name = filename.rsplit('.', 1)[0] 
    root_hu_path = base_path / folder_name

    # Lista de nombres de las carpetas estándar de la metodología
    folders = [
        "Estrategias de pruebas (Aut)",
        "Analisis y diseño de las pruebas (Aut)",
        "Ejecucion de pruebas (Aut)"
    ]

    # Crea cada directorio dentro de la carpeta de la HU
    for folder in folders:
        (root_hu_path / folder).mkdir(parents=True, exist_ok=True)

    return root_hu_path / "Estrategias de pruebas" # Retorna una ruta de referencia

# --- PROCESAMIENTO ---
async def process_single_file(filepath: Path) -> dict | None:
    """Esta función es el cerebro del proceso: orquesta IA, creación de subtareas, creación de tests e inyección de pasos."""
    if 'hu' not in filepath.name.lower(): return None
    
    hu_name = filepath.stem # Nombre del archivo sin extensión
    print(f"\n--- Procesando HU: {hu_name} ---")
    tp_key = None # Inicializa variable para la clave del Test Plan
    tp_id = 11141 # ID predefinido para vinculación masiva (según requerimiento)
    lista_de_ids_creados = [] # Lista para recolectar IDs de los casos de prueba creados

    try:
        # 1. Ejecuta la creación de carpetas en disco
        generate_folder_structure(filepath.parent, filepath.name)

        # 2. Crea las 3 subtareas obligatorias en Jira
        print(f"   -> Creando subtareas en Jira...")
        subtareas = ["Estrategia de Pruebas", "Analisis y diseño de pruebas", "Ejecucion de pruebas"]
        
        for titulo in subtareas:
            # Ejecuta la función síncrona en un hilo separado para no bloquear el loop asíncrono
            sub_key = await asyncio.to_thread(crear_subtarea_jira, ISSUE_KEY, titulo)
            # Si es la subtarea de Estrategia, crea también el Test Plan de Xray y los vincula
            if sub_key and titulo == "Estrategia de Pruebas":
                tp_key = await crear_y_vincular_test_plan_xray(ISSUE_KEY, sub_key)

        # 3. INTELIGENCIA: Envía el archivo a la IA para obtener los casos de prueba
        if tp_key:
            print(f"   -> Generando la estructura basica para el Plan {tp_key}...")
            
            # Llama al servicio 'send_chat' pasándole el archivo físico y la clave del ticket
            ai_response_str = await asyncio.to_thread(send_chat, str(filepath), ISSUE_KEY)
            
            if not ai_response_str:
                print("   [Error] La IA no devolvió respuesta.")
                return None

            try:
                # Transforma el texto de la IA en un diccionario de datos
                data = json.loads(ai_response_str)
                # Obtiene token de Xray para las siguientes operaciones de GraphQL
                token_xray = await obtener_xray_token()
                auth = HTTPBasicAuth(JIRA_USER, JIRA_TOKEN)

                # --- EXTRACCIÓN Y LIMPIEZA ---
                for test_item in data.get('tests', []):            
                    if not isinstance(test_item, dict):
                        continue

                    # Recupera títulos y descripciones con lógica de respaldo
                    titulo_raw = test_item.get('titulo') or test_item.get('title') or "Punto de Prueba"
                    desc_raw = test_item.get('descripcion') or test_item.get('description') or "Sin descripción"
                    pasos_ia = test_item.get('pasos') if isinstance(test_item.get('pasos'), list) else []

                    # Limpia saltos de línea del título para evitar errores 400 en Jira
                    titulo_limpio = str(titulo_raw).replace('\n', ' ').replace('\r', ' ').strip()
                    summary_final = f"{titulo_limpio} | {hu_name}"[:250]

                    # Función interna para asegurar que el texto sea compatible con el formato ADF de Jira
                    def limpiar_para_adf(dato):
                        if isinstance(dato, str):
                            return dato.replace('\n', ' ').replace('\r', ' ').strip()
                        return "Contenido no procesable"

                    texto_seguro = limpiar_para_adf(desc_raw)

                    # Estructura de descripción requerida por Jira API v3
                    descripcion_adf = {
                        "type": "doc",
                        "version": 1,
                        "content": [{"type": "paragraph", "content": [{"text": texto_seguro, "type": "text"}]}]
                    }

                    # Prepara el ticket tipo 'Test' para ser creado en Jira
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
                            # Crea el issue de tipo Test
                            resp = await client.post(f"{JIRA_URL}/rest/api/3/issue", json=payload_test)

                            # VER DONDE ESTA EL ID
                            if resp.status_code == 201:
                                res_json = resp.json()
                                test_key = res_json.get("key")
                                test_id = res_json.get("id")
                                # Inyecta los pasos técnicos en el test recién creado vía GraphQL
                                await inyectar_pasos_xray(test_id, pasos_ia, token_xray)
                                # Guarda el ID para la vinculación masiva final
                                lista_de_ids_creados.append(test_id)
                                print(f"      ✅ {titulo_limpio} -> Creado y vinculado ({test_key}).")
                            else:
                                print(f"      ❌ Error Jira ({resp.status_code}): {resp.text}")
                    except Exception as e:
                        print(f"      ❌ Falló la comunicación para {titulo_limpio}: {e}")

            except json.JSONDecodeError as je:
                print(f"   [Error JSON] No se pudo parsear la respuesta: {je}")

        # Retorna el resumen del procesamiento de este archivo
        return {
            "archivo": filepath.name, 
            "tp_key": tp_key, 
            "tp_id": tp_id, 
            "test_ids": lista_de_ids_creados,
            "tp_url": f"{JIRA_URL}/browse/{tp_key}" if tp_key else None
        }
    
    except Exception as e:
        print(f"   [Error Interno] {e}")
        return {
            "archivo": filepath.name, "tp_key": None, "tp_id": tp_id, "test_ids": [], "tp_url": None
        }

async def vincular_test_a_plan(plan_id, test_id, token):
    """Esta función asocia un Test individual a un Test Plan global usando GraphQL de Xray."""
    # Mutación GraphQL para agregar tests a un plan
    query = """
    mutation($planId: String!, $testIds: [String]!) {
        addTestsToTestPlan(issueId: $planId, testIssueIds: $testIds) {
            addedTests
        }
    }
    """
    variables = {"planId": str(plan_id), "testIds": [str(test_id)]}
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    
    # Implementa hasta 3 intentos por si Jira aún no ha indexado el nuevo issue
    for intento in range(3):    
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(XRAY_URL_GRAPHQL, json={"query": query, "variables": variables}, headers=headers, timeout=30.0)
                resp_json = resp.json()

                if "errors" in resp_json:
                    error_msg = resp_json["errors"][0]["message"]
                    # Si el error indica que el issue "no existe" (por lentitud de Jira), espera y reintenta
                    if "does not exist" in error_msg.lower() and intento < 2:
                        print(f"      ⏳ Esperando indexación de Jira para Test {test_id}...")
                        await asyncio.sleep(2)
                        continue
                else:
                    print(f"      🔗 [Vínculo OK] Test {test_id} -> Plan {plan_id}")
                return True
        except Exception as e:
            print(f"      ❌ Fallo en intento {intento + 1}: {e}")
            await asyncio.sleep(1)
    return False

async def main():
    """Función principal (Orquestador) que coordina el flujo completo del script."""
    global attachments, TARGET_DIR

    # 1. VALIDACIÓN: Asegura que las variables de entorno críticas existan
    TARGET_DIR = os.getenv('TARGET_DIR')
    current_issue_key = os.getenv('ISSUE_KEY')

    if not TARGET_DIR or not current_issue_key:
        print("ERROR: TARGET_DIR o ISSUE_KEY no configurados en el entorno.")
        sys.exit(1)

    # 2. CLIENTE HTTP: Prepara la conexión con Jira
    auth = HTTPBasicAuth(JIRA_USER, JIRA_TOKEN)
    async with httpx.AsyncClient(auth=auth, headers={"Accept": "application/json"}) as client:
        
        # --- FASE 1: DESCARGA ---
        print(f"1. Buscando adjuntos de {current_issue_key}...")
        # Obtiene la lista de adjuntos desde la API de Jira
        attachments_metadata = await fetch_jira_attachments_metadata(client)
        
        if not attachments_metadata:
            print("No se encontraron archivos adjuntos para descargar. Proceso finalizado.")
            return

        print(f"3. {len(attachments_metadata)} adjuntos encontrados. Descargando de forma CONCURRENTE...")
        
        # Crea una lista de tareas de descarga para ejecutarlas en paralelo
        download_tasks = [
            download_single_attachment(client, attachment, TARGET_DIR) 
            for attachment in attachments_metadata
        ]
        
        # Ejecuta todas las descargas simultáneamente y espera los resultados
        download_results = await asyncio.gather(*download_tasks)
        download_count = sum(download_results)
        
        print(f"\n4. Proceso de descarga finalizado. Total descargado: {download_count}")
        
        if download_count == 0:
            return
        

        
        # Obtiene el token de Xray para las operaciones de procesamiento posteriores
        token_xray = await obtener_xray_token() 

        # --- FASE 3: PROCESAMIENTO ---
        target_path = Path(TARGET_DIR)
        print("\n5. Creando estructuras de carpetas y subtareas...")
        # Filtra solo los archivos descargados que contienen "hu" en el nombre
        files_to_process = [p for p in target_path.iterdir() if p.is_file() and 'hu' in p.name.lower()]
        
        archivos_generados = [] # Información para el correo
        ids_tests_para_vincular = [] # IDs para la vinculación masiva final
        tp_id_global = None # ID del Test Plan contenedor

        if files_to_process:
            for f in files_to_process:
                # Procesa cada archivo (IA + Subtareas + Tests)
                resultado = await process_single_file(f)

                if resultado and 'test_ids' in resultado:
                    if len(resultado['test_ids']) > 0:
                        archivos_generados.append(resultado)
                        # Agrega los nuevos IDs a la lista de vinculación masiva
                        ids_tests_para_vincular.extend(resultado['test_ids'])
                        if not tp_id_global and resultado.get('tp_id'):
                            tp_id_global = resultado['tp_id'] # Guarda el ID 11141
                    else:
                        print(f"   ⚠️ ATENCIÓN: Retorno vacío para {f.name}.")
                else:
                    print(f"   ❌ ERROR CRÍTICO: No hubo respuesta para {f.name}.")

                # Espera 5 segundos entre archivos para evitar saturar la API de Jira/IA
                print(f"   ...Esperando 5 segundos...")
                await asyncio.sleep(5)

            # --- VINCULACIÓN MASIVA ---
            if ids_tests_para_vincular:
                print(f"\n🔗 Iniciando vinculación masiva al Test Plan {tp_id_global}...")
                # Tiempo extra para que Jira termine de procesar los últimos cambios antes de vincular
                print("☕ Esperando 3 segundos extra para asegurar indexación...")
                await asyncio.sleep(3)

                for t_id in ids_tests_para_vincular:
                    # Vincula cada test creado al Test Plan Global (11141)
                    await vincular_test_a_plan(tp_id_global, t_id, token_xray)

        else:
            print("   -> No hay archivos 'hu' para procesar.")
        
        # --- FASE 4: NOTIFICACIÓN ---
        if archivos_generados:
            nombres_archivos_local = [res['archivo'] for res in archivos_generados]
            # Asegura que todos los archivos 'hu' descargados se incluyan en el reporte
            for attachment in attachments_metadata:
                fname = attachment.get('filename', '')
                if 'hu' in fname.lower():
                    nombres_archivos_local.append(fname)
            
            nombres_archivos_local = list(set(nombres_archivos_local)) # Quita duplicados

            print("\n6. Enviando notificación por correo electrónico.")
            # Construye el texto del correo
            cuerpo_mensaje = generar_descripcion_correo(current_issue_key, archivos_generados)
            # Llama a la función de envío de email en un hilo separado
            await asyncio.to_thread(enviar_email, nombres_archivos_local, current_issue_key, cuerpo_mensaje)
            
        else:
            print("\n6. No se enviará correo. No se procesaron Historias de Usuario.")

# --- PUNTO DE ENTRADA PRINCIPAL ---
if __name__ == "__main__":
    try:
        # Lanza el loop asíncrono que inicia toda la orquestación
        asyncio.run(main())
    except KeyboardInterrupt:
        # Maneja la interrupción manual (Ctrl+C) de forma limpia
        print("\nProceso interrumpido por el usuario.")
        sys.exit(1)