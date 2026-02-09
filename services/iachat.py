import os
import time
from openai import OpenAI
from services.process_doc import ProcessDOC # Importamos tu orquestador que usa la Factory


# ******************************************************************
# 1. PLANTILLA TÉCNICA (JSON para Xray)
# ******************************************************************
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
    Coordina todo: Lee el archivo con tu ProcessDOC (Factory) 
    y obtiene los 6 tests de la IA.
    """
    try:

        # --- PASO 1: LEER EL DOCUMENTO (Tu estructura) ---
        # Usamos tu clase ProcessDOC que ya sabe usar la Factory y los Readers concretos
        lector = ProcessDOC(file_path)
        texto_hu = lector.process()

        if not texto_hu or "Error" in texto_hu:
            return ""
        

        # --- PASO 2: CONFIGURAR LA IA ---
        client = OpenAI(
            base_url="https://openrouter.ai/api/v1",
            api_key=os.getenv('OPENROUTER_APIKEY'), # Sirve para autenticarse con tu API KEY de los Secrets
        )
        
        # 1. Construimos el prompt usando .format()
        # Aquí ya estamos metiendo el issue_code Y el texto_hu (documento)
        prompt_completo = texto_plantilla.format(
            issue_code=name_issue, 
            documento=texto_hu
        )

        # --- PASO 3: CONSULTA ---
        max_retries = 3
        for attempt in range(max_retries):
            try:
                completion = client.chat.completions.create(
                    extra_headers={
                        "HTTP-Referer": "<YOUR_SITE_URL>",
                        "X-Title": "<YOUR_SITE_NAME>",
                    },
                    model="google/gemma-3-4b-it:free", # Tu modelo correcto
                    messages=[{"role": "user", "content": prompt_completo}],
                    temperature=0.1
                )
                ai_text = completion.choices[0].message.content
                break # Si tiene éxito, salimos del bucle
            except Exception as e:
                if "429" in str(e) and attempt < max_retries - 1:
                    print(f"   ⚠️ Límite de IA alcanzado. Reintentando en 10s... (Intento {attempt+1})")
                    time.sleep(10) # Pausa para que el rate-limit se limpie
                    continue
                raise e # Si es otro error o agotamos intentos, lanzamos la excepción
        
        
        # --- PASO 4 LIMPIEZA SEGURA ---
        # Verificamos que ai_text sea realmente un String antes de usar .find()
        if isinstance(ai_text, str):
            start = ai_text.find('{')
            end = ai_text.rfind('}') + 1
            
            if start != -1 and end != 0:
                # # Esto sirve para convertir el texto final en los datos que Jira necesita
                return ai_text[start:end]
        # Si no se encontró JSON, devolvemos una estructura vacía para evitar errores
        return ""
        
    except Exception as e:
        # Si falla la conexión o cualquier otra cosa, imprimimos el error y retornamos vacío
        print(f"   [Error iachat] Falló el proceso: {e}")
        return ""
