import boto3
import json
import mysql.connector
from mysql.connector import Error
from datetime import datetime, timedelta
import pytz
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

# --- CONFIGURACIÓN DE DESTINATARIOS ---
DESTINATARIOS = ["erivas@gpconsultores.cl", "hjilberto@gpconsultores.cl", "rconstanzo@gpconsultores.cl"]

def parse_datetime(val):
    """Convierte cadenas de texto de MySQL a objetos datetime de forma segura."""
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        try:
            return datetime.strptime(val, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            try:
                return datetime.strptime(val, '%H:%M:%S')
            except ValueError:
                return val
    return val

def get_secrets():
    """Obtiene las credenciales desde AWS Secrets Manager."""
    secret_name = "prod/rds/db-mlp-secret"
    region_name = "us-east-1"
    session = boto3.session.Session()
    client = session.client(service_name='secretsmanager', region_name=region_name)
    try:
        get_secret_value_response = client.get_secret_value(SecretId=secret_name)
        return json.loads(get_secret_value_response['SecretString'])
    except Exception as e:
        print(f"❌ Error crítico: No se pudieron obtener los secretos de AWS: {e}")
        raise e

def enviar_email_profesional(errores_criticos, secrets):
    """Envía el correo si la disparidad supera las 3 horas."""
    msg = MIMEMultipart()
    msg['From'] = f"Monitoreo GP <{secrets['REMITENTE']}>"
    msg['To'] = ", ".join(DESTINATARIOS)
    msg['Subject'] = "ALERTA: Disparidad de Datos SMA Detectada"

    filas = "".join([f"<tr><td style='padding:10px; border:1px solid #ddd;'>{e['estacion']}</td>"
                     f"<td style='padding:10px; border:1px solid #ddd; text-align:center;'>{e['hora_medicion_vista']}</td>"
                     f"<td style='padding:10px; border:1px solid #ddd; text-align:center;'>{e['valor_maestro']}</td>"
                     f"<td style='padding:10px; border:1px solid #ddd; text-align:center; color:red;'>{e['valor_vista']}</td></tr>" 
                     for e in errores_criticos])

    html = f"""
    <html>
    <body style="font-family: Arial, sans-serif; color: #333;">
        <div style="max-width: 800px; margin: auto; border: 1px solid #ddd; border-radius: 8px; overflow: hidden;">
            <div style="background-color: #004a99; color: white; padding: 20px; text-align: center;">
                <h2>Alerta de Disparidad Persistente (+3h)</h2>
            </div>
            <div style="padding: 20px;">
                <table style="width: 100%; border-collapse: collapse;">
                    <thead>
                        <tr style="background-color: #eee;">
                            <th style="padding: 10px; border: 1px solid #ddd;">Estación</th>
                            <th style="padding: 10px; border: 1px solid #ddd;">Hora Medición</th>
                            <th style="padding: 10px; border: 1px solid #ddd;">Esperado</th>
                            <th style="padding: 10px; border: 1px solid #ddd;">Recibido</th>
                        </tr>
                    </thead>
                    <tbody>{filas}</tbody>
                </table>
            </div>
        </div>
    </body>
    </html>
    """
    msg.attach(MIMEText(html, 'html'))
    try:
        with smtplib.SMTP(secrets['SMTP_SERVER'], int(secrets['SMTP_PORT'])) as server:
            server.starttls()
            server.login(secrets['SMTP_USER'], secrets['SMTP_PASS'])
            server.sendmail(secrets['REMITENTE'], DESTINATARIOS, msg.as_string())
        print("📧 Email enviado con éxito.")
    except Exception as e:
        print(f"❌ Error enviando email: {e}")

def conciliar_y_validar_alarmas():
    zona_chile = pytz.timezone('America/Santiago')
    ahora_chile = datetime.now(zona_chile).replace(tzinfo=None)
    secrets = get_secrets()
    
    try:
        conexion = mysql.connector.connect(
            host=secrets['host'], user=secrets['username'],
            password=secrets['password'], database=secrets['db_contac']
        )

        if conexion.is_connected():
            cursor = conexion.cursor(dictionary=True)

            # --- 1. CONCILIACIÓN NARRATIVA ---
            print("🧹 INICIO DE CONCILIACIÓN...")
            cursor.execute("SELECT * FROM log_alarmas_sma")
            logs_activos = cursor.fetchall()
            print(f"📋 Registros en log para evaluar: {len(logs_activos)}")
            
            for log in logs_activos:
                cursor.execute("""
                    SELECT cantidad, id_verificacion FROM vista_conteo_hoy 
                    WHERE TRIM(nombre_interno) = TRIM(%s) 
                    AND hora_medicion = %s
                """, (log['estacion'], log['hora_medicion_vista']))
                dato_actual = cursor.fetchone()

                if dato_actual:
                    if dato_actual['cantidad'] >= log['valor_maestro']:
                        print(f"✅ RESUELTO: {log['estacion']} ({log['hora_medicion_vista']})")
                        cursor.execute("DELETE FROM log_alarmas_sma WHERE id_log = %s", (log['id_log'],))
                        conexion.commit()
                    else:
                        # Si el código de verificación cambió de NULL a un valor, lo actualizamos silenciosamente
                        if dato_actual['id_verificacion'] != log['id_verificacion']:
                            cursor.execute("""
                                UPDATE log_alarmas_sma 
                                SET valor_vista = %s, id_verificacion = %s 
                                WHERE id_log = %s
                            """, (dato_actual['cantidad'], dato_actual['id_verificacion'], log['id_log']))
                            conexion.commit()

            # --- 2. DETECCIÓN Y REPORTE FINAL ---
            cursor.execute("SELECT MAX(hora_medicion) as ultima FROM vista_conteo_hoy")
            res_h = cursor.fetchone()
            if not res_h or not res_h['ultima']: 
                print("⚠️ No se encontraron mediciones recientes.")
                return
            
            ultima_h = parse_datetime(res_h['ultima'])
            print(f"🚀 REPORTE FINAL | HORA VISTA: {ultima_h}")
            print("-" * 145)

            col_tipo = "extraordinario" if ultima_h.strftime('%H:%M') in ["00:00", "08:00", "16:00"] else "normal"
            
            cursor.execute(f"""
                SELECT cfg.estacion, cfg.conteo as maestro, v.id_verificacion, COALESCE(v.cantidad, 0) as vista
                FROM config_alarm cfg
                LEFT JOIN vista_conteo_hoy v ON cfg.estacion = v.nombre_interno AND v.hora_medicion = %s
                WHERE cfg.{col_tipo} = 1
            """, (ultima_h,))
            
            for item in cursor.fetchall():
                status = "✅ OK"
                if item['id_verificacion'] is None or item['vista'] < item['maestro']:
                    status = "❌ DISPARIDAD"
                    cursor.execute("SELECT id_log FROM log_alarmas_sma WHERE estacion = %s AND hora_medicion_vista = %s", 
                                 (item['estacion'], ultima_h))
                    if not cursor.fetchone():
                        cursor.execute("""
                            INSERT INTO log_alarmas_sma (fecha_evento, hora_medicion_vista, estacion, valor_maestro, valor_vista, id_verificacion, estado)
                            VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """, (ahora_chile, ultima_h, item['estacion'], item['maestro'], item['vista'], item['id_verificacion'], 'DISPARIDAD'))
                        conexion.commit()
                
                # Este es el log narrativo por cada estación que solicitaste
                print(f"{item['estacion']} | {item['maestro']} | {item['vista']} | {status}")

            # --- 3. NOTIFICACIÓN ---
            cursor.execute("SELECT * FROM log_alarmas_sma WHERE notificado = 0")
            for log_p in cursor.fetchall():
                h_medicion = parse_datetime(log_p['hora_medicion_vista'])
                if (ahora_chile - h_medicion) >= timedelta(minutes=180):
                    print(f"🔔 NOTIFICANDO: {log_p['estacion']} lleva +3h de disparidad.")
                    enviar_email_profesional([log_p], secrets)
                    cursor.execute("UPDATE log_alarmas_sma SET notificado = 1 WHERE id_log = %s", (log_p['id_log'],))
                    conexion.commit()

    finally:
        if 'conexion' in locals() and conexion.is_connected():
            conexion.close()

def lambda_handler(event, context):
    """Punto de entrada para AWS Lambda."""
    try:
        conciliar_y_validar_alarmas()
        return {
            'statusCode': 200,
            'body': json.dumps('✅ Proceso completado con éxito')
        }
    except Exception as e:
        print(f"❌ Error en el handler: {str(e)}")
        return {
            'statusCode': 500,
            'body': json.dumps(f'Error: {str(e)}')
        }

if __name__ == "__main__":
    conciliar_y_validar_alarmas()