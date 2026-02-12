import smtplib  # Librería estándar de Python para el protocolo simple de transferencia de correo (SMTP)
from email.mime.text import MIMEText  # Clase para crear el contenido de texto o HTML del email
from email.mime.multipart import MIMEMultipart  # Clase para crear mensajes con múltiples partes (ej. texto + adjuntos)
from typing import List  # Para tipado de datos (indica que una variable es una lista)
import os  # Para acceder a las variables de entorno del sistema

# --- CONFIGURACIÓN DE CREDENCIALES ---

# 1. Recupera la dirección de correo remitente desde las variables de entorno del sistema
SENDER_EMAIL = os.getenv('EMAIL_SENDER') 

# 2. Recupera la "Contraseña de Aplicación" de Gmail (Token de 16 caracteres para bypass de 2FA)
SENDER_PASSWORD = os.getenv('PASSWORD_SENDER') 

# 3. Define quién recibe el correo (en este caso, se envía a sí mismo por defecto)
RECEIVER_EMAIL = SENDER_EMAIL 


# --- FUNCIÓN DE ENVÍO DE NOTIFICACIONES ---

def enviar_email(file_list: List[str], name_issue: str, cuerpo_html: str = None):
    """
    Función que construye un mensaje de correo dinámico y lo envía mediante el servidor de Gmail.
    """
    
    # 1. CONSTRUIR LISTA DE ARCHIVOS PARA EL CUERPO DEL EMAIL
    # Crea una cadena de texto HTML con etiquetas <li> (list item) para cada archivo procesado
    list_items = "".join([f"<li><strong>{filename}</strong></li>" for filename in file_list])
    
    # 2. DEFINICIÓN DEL ASUNTO
    print("Enviando CORREO de cierre...")
    # El asunto incluye dinámicamente el código del ticket de Jira (ej: PROJ-123)
    SUBJECT = f"Proceso Finalizado | Ticket: {name_issue}"
    

    # 3. LÓGICA DE SELECCIÓN DEL CONTENIDO (BODY)
    # Si no se proporciona un cuerpo externo, se usa una plantilla predefinida
    if cuerpo_html is None:
        BODY = f"""
            <h1 style='color:#1E90FF;'>Proceso de Adjuntos de JIRA Finalizado</h1><hr>
            <h3 style='color:#3CB371;'>El ticket {name_issue} en JIRA se actualizó con los siguientes archivos:</h3>
            <ul>
                {list_items}
            </ul>
            <p>Este email confirma que los archivos y carpetas generados han sido subidos a la tarjeta de JIRA.</p>
            """
    else:
        # Si se recibe contenido externo, se envuelve en un div con 'white-space: pre-wrap'
        # Esto permite que el texto plano mantenga sus saltos de línea originales al renderizarse en HTML
        BODY = f"""
            <h1 style='color:#1E90FF;'>Proceso de QA Finalizado</h1><hr>
            <div style='font-family: sans-serif; white-space: pre-wrap;'>
                {cuerpo_html}
            </div>
            """
    
    # 4. CREACIÓN DEL OBJETO DEL MENSAJE (Estructura MIME)
    mensaje = MIMEMultipart()
    mensaje["From"] = SENDER_EMAIL # Remitente
    mensaje["To"] = RECEIVER_EMAIL # Destinatario
    mensaje["Subject"] = SUBJECT    # Asunto
    
    # Convierte el string BODY en una parte de tipo HTML y la adjunta al mensaje
    mensaje.attach(MIMEText(BODY, "html"))
    
    # 5. PROCESO DE CONEXIÓN Y ENVÍO (Bloque Try-Except para manejo de errores de red)
    try:
        # Conecta al servidor SMTP de Gmail usando el puerto 587 (puerto estándar para TLS)
        server = smtplib.SMTP("smtp.gmail.com", 587)
        
        # Inicia el cifrado TLS (Transport Layer Security) para que la comunicación sea segura
        server.starttls()
        
        # Autenticación con el servidor usando las credenciales seguras
        server.login(SENDER_EMAIL, SENDER_PASSWORD)
        
        # Envía el mensaje convertido a cadena de texto plana
        server.sendmail(SENDER_EMAIL, RECEIVER_EMAIL, mensaje.as_string())
        
        print("-> Correo enviado exitosamente.")
        return True # Indica al orquestador que la notificación fue exitosa

    except Exception as e:
        # Captura errores comunes: fallo de internet, contraseña incorrecta o puerto bloqueado
        print(f"-> Error al enviar el correo: {e}")
        return False
        
    finally:
        # El bloque finally se ejecuta SIEMPRE (haya error o no)
        # Verifica si existe la conexión 'server' para cerrarla correctamente y liberar el puerto
        if 'server' in locals():
            server.quit()