import os  # Librería estándar de Python para interactuar con el sistema operativo (leer variables de entorno)
import time # Librería estándar para manejar pausas y retardos (usada aquí para el reintento de la API)
from openai import OpenAI # Clase principal de la librería de OpenAI para conectar con modelos de lenguaje
from services.process_doc import ProcessDOC # Importación de tu clase personalizada para procesar documentos (PDF/Word)

# ******************************************************************
# 1. PLANTILLA TÉCNICA (Prompt Engineering para la IA)
# ******************************************************************
# Definición de una cadena de texto (string) multilínea que sirve como instrucción maestra para la IA
texto_plantilla = """
ACTÚA COMO UN EXPERTO EN QA AUTOMATION. 
ANALIZA LA HISTORIA DE USUARIO Y GENERA UN PLAN DE PRUEBAS TÉCNICO EN JSON.

REQUISITOS OBLIGATORIOS:
1. Responde ÚNICAMENTE el objeto JSON puro.

2. Deben ser exactamente estos 6 tests en una lista llamada "tests":
   - ALCANCE | {issue_code}
   - ESTRATEGIAS | {issue_code}
   - CRITERIOS | {issue_code}
   - ENTREGABLES | {issue_code}
   - ENTORNO | {issue_code}
   - RIESGOS | {issue_code}

3. Cada objeto del test debe tener esta estructura EXACTA para Jira (ADF):
   "titulo": "Nombre del test",
   "descripcion": {{
     "type": "doc",
     "version": 1,
     "content": [
       {{
         "type": "paragraph",
         "content": [{{ "text": "Resumen de la prueba aquí", "type": "text" }}]
       }}
     ]
   }},
   "pasos": []

HISTORIA DE USUARIO A ANALIZAR:
{documento}
"""

# ******************************************************************
# 2. FUNCIÓN MAESTRA
# ******************************************************************
def send_chat(file_path: str, name_issue: str) -> str:
    """
    Esta función coordina la lectura del archivo local, la configuración del cliente de IA,
    el manejo de errores de conexión y la limpieza del JSON devuelto.
    """
    try:
        # --- PASO 1: LEER EL DOCUMENTO (Extracción de texto) ---
        # Instancia la clase ProcessDOC pasando la ruta del archivo (PDF/DOCX)
        lector = ProcessDOC(file_path)
        # Ejecuta el método process() que utiliza el patrón Factory para extraer el texto plano
        texto_hu = lector.process()

        # Validación: Si el texto está vacío o contiene un mensaje de error, cancela el proceso
        if not texto_hu or "Error" in texto_hu:
            return "" # Retorna vacío para que el orquestador principal sepa que no hubo datos
        

        # --- PASO 2: CONFIGURAR LA IA (OpenRouter) ---
        # Inicializa el cliente de OpenAI pero apuntando a OpenRouter (un agregador de múltiples IAs)
        client = OpenAI(
            base_url="https://openrouter.ai/api/v1", # URL del servidor intermedio
            api_key=os.getenv('OPENROUTER_APIKEY'), # Recupera la llave secreta desde las variables de entorno
        )
        
        # Inyecta dinámicamente el código del ticket y el contenido del documento en la plantilla
        prompt_completo = texto_plantilla.format(
            issue_code=name_issue, # Reemplaza {issue_code}
            documento=texto_hu # Reemplaza {documento}
        )

        # --- PASO 3: CONSULTA A LA IA (Con lógica de reintentos) ---
        max_retries = 3 # Define un máximo de 3 intentos en caso de error de saturación
        for attempt in range(max_retries): # Inicia el bucle de intentos
            try:
                # Envía la petición al modelo de IA configurado
                completion = client.chat.completions.create(
                    extra_headers={
                        "HTTP-Referer": "<YOUR_SITE_URL>", # Requerido por OpenRouter para estadísticas
                        "X-Title": "<YOUR_SITE_NAME>", # Nombre de la aplicación para los logs de OpenRouter
                    },
                    model="google/gemma-3-4b-it:free", # Especifica el modelo de Google alojado en OpenRouter
                    messages=[{"role": "user", "content": prompt_completo}], # Define el rol y el mensaje
                    temperature=0.1 # Nivel de creatividad bajo (0.1) para asegurar respuestas técnicas precisas
                )
                # Extrae el contenido de texto de la primera respuesta de la IA
                ai_text = completion.choices[0].message.content
                break # Si la petición fue exitosa, rompe el bucle de reintentos
            except Exception as e:
                # Si el error es un código 429 (Demasiadas peticiones) y quedan intentos disponibles
                if "429" in str(e) and attempt < max_retries - 1:
                    print(f"   ⚠️ Límite de IA alcanzado. Reintentando en 10s... (Intento {attempt+1})")
                    time.sleep(10) # Pausa la ejecución por 10 segundos antes de volver a intentar
                    continue # Vuelve al inicio del bucle for
                raise e # Si es un error diferente o ya no hay intentos, lanza la excepción al bloque except padre
        
        
        # --- PASO 4: LIMPIEZA SEGURA (Extracción del bloque JSON) ---
        # A veces la IA responde con texto adicional antes o después del código JSON
        if isinstance(ai_text, str): # Verifica que la respuesta sea realmente una cadena de texto
            # Busca la posición del primer carácter '{' que inicia el JSON
            start = ai_text.find('{')
            # Busca la posición del último carácter '}' que cierra el JSON
            end = ai_text.rfind('}') + 1
            
            # Si se encontró un bloque entre llaves válido
            if start != -1 and end != 0:
                # Retorna únicamente la parte del texto que corresponde al objeto JSON
                return ai_text[start:end]
        
        # En caso de que no haya una estructura JSON válida, retorna un string vacío
        return ""
        
    except Exception as e:
        # Captura errores de red, fallos de API Key o errores de lectura de archivo
        print(f"   [Error iachat] Falló el proceso: {e}")
        return "" # Retorna vacío para evitar que el script principal falle al intentar procesar un None