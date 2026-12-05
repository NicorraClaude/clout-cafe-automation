"""
Módulo 04 — Respuestas automáticas a consultas de prospectos.

Lee las respuestas que llegan al outreach y contesta las que puede responder con
los datos que tenemos. Cuando hay cualquier duda, no improvisa: avisa por mail
para que la conteste una persona.

Reglas de seguridad, en orden de importancia:
  1. Nunca inventar. Si el dato no está en la base de conocimiento, se escala.
  2. Nunca responder dos veces al mismo mensaje.
  3. Nunca responder a rebotes, autorespuestas ni casillas no-reply.
  4. Nunca hablar de costos ni márgenes.
"""

import os, re, json, imaplib, smtplib, email, datetime, importlib.util
import urllib.request, ssl
import psycopg2
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr, make_msgid, parseaddr
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), "../../.env"))

GMAIL_USER = os.environ["GMAIL_USER"]
GMAIL_PASS = os.environ["GMAIL_APP_PASSWORD"]
CLAUDE_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

# A dónde avisar cuando el sistema no sabe algo
AVISOS_A = ["nicorra@gmail.com", "cafeclout@gmail.com"]

# claude-sonnet-4-5 se dio de baja: desde el 03/12/2026 la API devolvía 404 y
# todas las consultas escalaban. Sonnet 5.5 piensa por defecto y ese pensamiento
# gasta del mismo max_tokens, así que los pedidos lo apagan con PENSAMIENTO.
MODELO = "claude-sonnet-5-5"
PENSAMIENTO = {"type": "between_tools"}
MAX_POR_CORRIDA = 15          # tope de respuestas por ejecución
DIAS_ATRAS = 3                # ventana de bandeja a revisar

CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE

REMITENTES_A_IGNORAR = (
    "mailer-daemon", "postmaster", "no-reply", "noreply", "donotreply",
    "notifications@", "notification@", "info@google", "@google.com",
)
ASUNTOS_A_IGNORAR = (
    "out of office", "fuera de la oficina", "auto", "automatic reply",
    "vacaciones", "undelivered", "delivery status", "no se pudo entregar",
)


class SinCredito(Exception):
    """Anthropic rechazó la consulta por falta de crédito."""


def _cargar_alertas():
    ruta = os.path.join(os.path.dirname(__file__), "alertas.py")
    spec = importlib.util.spec_from_file_location("_ale", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _marcar_respondio(lead_id: str):
    """
    Quien nos escribe ya respondió: sale de la secuencia de follow-ups.

    Lo hace check_replies, pero si esa revisión falla (el 26/10/2026 un error la
    cortaba entera) el lead seguía recibiendo el email 3 aunque ya hubiera
    contestado. Como este paso lee los mismos mensajes, lo marca también.
    """
    ruta = os.path.join(os.path.dirname(__file__), "../03-followups/check_replies.py")
    spec = importlib.util.spec_from_file_location("_cr", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.mark_replied(lead_id)


def db_conn():
    return psycopg2.connect(
        host=os.environ["SUPABASE_DB_HOST"],
        port=int(os.environ.get("SUPABASE_DB_PORT", 5432)),
        dbname="postgres",
        user=os.environ.get("SUPABASE_DB_USER", "postgres"),
        password=os.environ["SUPABASE_DB_PASS"],
        sslmode="require", connect_timeout=20,
    )


def _cargar_conocimiento():
    ruta = os.path.join(os.path.dirname(__file__), "conocimiento.py")
    spec = importlib.util.spec_from_file_location("_con", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ── Registro de lo ya respondido ─────────────────────────────────────────────

def crear_tabla():
    """Guarda qué mensajes ya se procesaron, para no contestar dos veces."""
    conn = db_conn(); cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS respuestas_auto (
            id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            gmail_msg_id    text UNIQUE NOT NULL,
            lead_id         uuid REFERENCES leads(id),
            de              text,
            asunto          text,
            accion          text,          -- 'respondido' | 'escalado' | 'ignorado'
            motivo          text,
            respuesta       text,
            creado_at       timestamptz DEFAULT now()
        )
    """)
    conn.commit(); cur.close(); conn.close()


def ya_procesado(msg_id: str) -> bool:
    conn = db_conn(); cur = conn.cursor()
    cur.execute("SELECT 1 FROM respuestas_auto WHERE gmail_msg_id = %s", (msg_id,))
    r = cur.fetchone() is not None
    cur.close(); conn.close()
    return r


def registrar(msg_id, lead_id, de, asunto, accion, motivo=None, respuesta=None):
    conn = db_conn(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO respuestas_auto (gmail_msg_id, lead_id, de, asunto, accion, motivo, respuesta)
        VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (gmail_msg_id) DO NOTHING
    """, (msg_id, lead_id, de, asunto, accion, motivo, respuesta))
    conn.commit(); cur.close(); conn.close()


# ── Decidir qué contestar ────────────────────────────────────────────────────

INSTRUCCIONES = """Sos Nicolás, de Clout Café, un tostadero de Buenos Aires. Respondés
por email a consultas de comercios y empresas que recibieron nuestro mensaje.

REGLA PRINCIPAL, POR ENCIMA DE TODO: no inventes NADA. Solo podés afirmar lo que
está textualmente en la INFORMACIÓN DISPONIBLE de abajo. Si la consulta pide un
dato que no está ahí —un precio que no figura, un plazo, un descuento especial,
una condición distinta, disponibilidad de stock, algo de facturación, el precio de
los extras, un envío al interior— NO respondas: escalá.

Ante la más mínima duda, escalá. Es mucho peor mandar un dato equivocado a un
cliente que demorar la respuesta unas horas.

NO DES POR SENTADA LA SITUACIÓN DEL CLIENTE. Antes de responder, preguntate:
¿estoy suponiendo algo que el mensaje no dice? Si la respuesta depende de si
tienen o no una máquina, de cuántas sucursales manejan, de qué consumo tienen o
de con quién trabajan hoy, y el mensaje no lo aclara sin lugar a dudas, ESCALÁ.

Ejemplo real de un error a evitar: un cliente escribió que "una empresa nos
provee máquinas Bunn en concesión". Eso significa que NO son dueños de las
máquinas: se las da un proveedor, y para cambiarse necesitarían que nosotros
hiciéramos lo mismo. Responder "como ya tienen las máquinas, les vendemos el
café" es leer al revés y perder el negocio.

ESCALÁ SIEMPRE, sin excepción, cuando:
· piden que proveamos máquinas, sobre todo si son varias o hay sucursales
· hoy trabajan con otro proveedor y evalúan cambiarse
· el pedido no encaja exactamente en alguno de los esquemas de comodato tal
  como están definidos
Esas son negociaciones que cierra Nico, no consultas de precio.

También escalá si:
· quieren cerrar una compra, coordinar una entrega o hablar de un contrato
· aceptan la visita, proponen un día o nos piden que pasemos
· hay un reclamo, una queja o algo que suene delicado
· piden hablar por teléfono o reunirse
· la consulta es confusa o no se entiende qué necesitan
· responden algo que no es una consulta comercial
· es un acuse de recibo automático ("confirmamos recepción de su correo",
  "su mensaje fue recibido", "le responderemos a la brevedad"). Contestarle a
  un contestador automático no sirve para nada y puede generar un ida y vuelta
  entre robots. Esto vale SIEMPRE, aunque la consulta sea vieja: la disculpa
  por demora no es motivo para responderle a una máquina.

NUNCA ofrezcas mandar una muestra de café por correo, ni aunque la pidan.
Desde el 20/10/2026 no se mandan a quien no conocemos: respondían solo con una
dirección y no compraba nadie. Si piden que se la mandemos igual, escalá a Nico
en vez de prometer el envío.

Lo que sí se ofrece es pasar a que prueben: vamos con varias variedades y con
todo el equipo para prepararlas —molino, dripper, filtros y balanza—, así el
cliente no tiene que poner ni preparar nada.

Esa prueba es de FILTRADO. NUNCA ofrezcas probar en espresso: para eso el
cliente tendría que vaciar su tolva, cortar el servicio y regular la molienda
varias veces, y nadie lo hace por un café que todavía no compró. Si piden
probarlo en espresso, escalá: eso lo arregla Nico y significa que la venta ya
está avanzada.

NUNCA menciones costos internos, márgenes ni cuánto nos cuesta el café.

NUNCA uses las palabras "precio minorista" ni "precio mayorista" con el cliente:
son etiquetas de nuestra planilla interna. Decí el número y qué incluye, como lo
diría un vendedor: "te lo mantengo en $X el kilo", no "va a precio minorista".

Si la persona dice que no le interesa o que ya tiene proveedor: agradecé en una
línea, dejá la puerta abierta y no insistas. Eso se responde, no se escala.

TONO: rioplatense natural, directo y cordial. Sin exclamaciones de más, sin sonar
a robot ni a vendedor. Respuestas cortas: 2 a 5 líneas. Firmá siempre:

Nicolás · Clout Café
wa.me/5491163729303

NOS PASAN OTRO CONTACTO. Si la persona que contesta nos deriva a otra —"escribile
a compras@empresa.com", "hablá con Juan, te paso el mail", "yo no me encargo,
mandáselo a..."— devolvé la acción "derivar" con esa dirección. Agregá también
dos líneas para contestarle a quien nos la pasó: agradecer y avisar que le
escribimos.

Para que sea una derivación, la persona nos tiene que estar pasando el contacto.
Una dirección que aparece en la firma, en un pie de página, en un texto legal o
citada de otro mail NO es una derivación. Si no queda clarísimo, escalá. Si nos
pasa más de un contacto, escalá.

Devolvé SOLO un objeto JSON, sin nada alrededor:
{"accion": "responder", "respuesta": "el texto del email"}
o
{"accion": "derivar", "email": "la dirección que nos pasaron", "nombre": "el nombre si lo dijo, o null", "respuesta": "las dos líneas para quien nos la pasó"}
o
{"accion": "escalar", "motivo": "en una línea, qué dato falta o por qué no podés"}"""


# Qué propuesta recibió cada rubro: tiene que coincidir con get_templates() de
# send_emails.py (cuatro grupos desde el 03/10/2026).
RUBROS_TRANSITO = {"educacion", "clinica_salud", "gimnasio", "museo_cultura"}
RUBROS_OFICINA = {"empresa_corporativo", "oficina"}


def tipo_de_cliente(rubro: str | None) -> str:
    """Determina qué versión de la propuesta recibió, para poder responder por ella."""
    if not rubro:
        return "sin dato — si la respuesta depende del rubro, escalá"
    if rubro == "coworking":
        return ("COWORKING — recibió la propuesta de máquina automática de espresso con leche "
                "(sin cargo desde 30 kg/mes) y un descuento para que sus miembros lleven café a casa")
    if rubro in RUBROS_TRANSITO:
        return (f"LUGAR DE MUCHO TRÁNSITO (rubro: {rubro}) — recibió la propuesta de máquina de "
                "autoservicio de hasta 16 bebidas que funciona con fichas")
    if rubro in RUBROS_OFICINA:
        return f"OFICINA / EMPRESA (rubro: {rubro}) — recibió la propuesta corporativa"
    return (f"COMERCIO GASTRONÓMICO (rubro: {rubro}) — recibió la propuesta gastronómica "
            "(espresso con molino en comodato desde 30 kg/mes, o solo el café)")


def dias_de_demora(msg) -> int:
    """Cuántos días pasaron desde que el cliente escribió."""
    from email.utils import parsedate_to_datetime
    try:
        fecha = parsedate_to_datetime(msg.get("Date"))
        if fecha.tzinfo is None:
            fecha = fecha.replace(tzinfo=datetime.timezone.utc)
        return (datetime.datetime.now(datetime.timezone.utc) - fecha).days
    except Exception:
        return 0


def decidir(consulta: str, de: str, empresa: str, contexto: str,
            rubro: str | None = None, demora_dias: int = 0) -> dict:
    # Si la consulta lleva más de una semana sin respuesta, se pide disculpas.
    # Sin exagerar: una línea al principio y seguir con la respuesta.
    nota_demora = ""
    if demora_dias >= 7:
        nota_demora = (
            f"\n\nATENCIÓN: esta consulta llegó hace {demora_dias} días y todavía no "
            "se respondió. Empezá el mail con una disculpa breve y sobria por la "
            "demora —una sola línea, sin dramatizar ni dar explicaciones— y seguí "
            "con la respuesta normal."
        )
    prompt = (
        f"INFORMACIÓN DISPONIBLE (esto es TODO lo que sabés):\n{contexto}\n\n"
        f"---\nConsulta recibida\nDe: {de}\nEmpresa: {empresa or 'sin dato'}\n"
        f"Tipo de cliente: {tipo_de_cliente(rubro)}\n\n"
        f"{consulta[:3000]}"
        + nota_demora
    )
    cuerpo = json.dumps({
        "model": MODELO,
        "max_tokens": 900,
        "thinking": PENSAMIENTO,
        "system": INSTRUCCIONES,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=cuerpo,
        headers={"x-api-key": CLAUDE_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
    )
    try:
        resp = json.load(urllib.request.urlopen(req, timeout=90, context=CTX))
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", errors="ignore")[:500]
        # Anthropic devuelve 400 con "credit balance is too low" cuando se acaba
        if "credit balance" in detalle.lower() or "insufficient" in detalle.lower():
            raise SinCredito(detalle) from e
        raise
    texto = "".join(b.get("text", "") for b in resp.get("content", []))

    m = re.search(r"\{.*\}", texto, re.S)
    if not m:
        return {"accion": "escalar", "motivo": "no se pudo interpretar la respuesta del modelo"}
    try:
        d = json.loads(m.group(0))
    except json.JSONDecodeError:
        return {"accion": "escalar", "motivo": "respuesta del modelo mal formada"}

    if d.get("accion") == "responder" and not (d.get("respuesta") or "").strip():
        return {"accion": "escalar", "motivo": "el modelo devolvió una respuesta vacía"}
    return d


# ── Envío ────────────────────────────────────────────────────────────────────

def enviar(destino: str, asunto: str, cuerpo: str, in_reply_to: str | None = None,
           referencias: str = "") -> bool:
    """
    Envía la respuesta dentro del hilo original.

    Gmail agrupa la conversación por las cabeceras In-Reply-To y References, y
    guarda solo una copia en Enviados. Para el cliente y para Nico el mail se ve
    como cualquier respuesta escrita a mano desde la casilla.
    """
    msg = MIMEMultipart("alternative")
    msg["From"] = formataddr(("Nicolás · Clout Café", GMAIL_USER))
    msg["To"] = destino
    msg["Subject"] = asunto if asunto.lower().startswith("re:") else f"Re: {asunto}"
    msg["Message-ID"] = make_msgid(domain="gmail.com")
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        # La cadena completa, no solo el mensaje anterior: si el hilo ya tenía
        # idas y vueltas, sin esto Gmail lo puede separar en dos conversaciones.
        cadena = f"{referencias} {in_reply_to}".strip() if referencias else in_reply_to
        msg["References"] = cadena
    msg.attach(MIMEText(cuerpo, "plain", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=45) as s:
            s.login(GMAIL_USER, GMAIL_PASS)
            s.sendmail(GMAIL_USER, destino, msg.as_string())
        return True
    except Exception as e:
        print(f"    ✗ no se pudo enviar a {destino}: {e}")
        return False


def _derivaciones():
    ruta = os.path.join(os.path.dirname(__file__), "derivaciones.py")
    spec = importlib.util.spec_from_file_location("_der", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def resumen_de_lo_respondido(respuestas: list[dict], derivadas: list[dict] | None = None):
    """
    Copia a Nico de todo lo que el sistema contestó, con la consulta original
    al lado.

    No es para que apruebe nada —ya salió— sino para que pueda detectar a tiempo
    una respuesta mal interpretada y corregirla con el cliente el mismo día.
    """
    derivadas = derivadas or []
    if not respuestas and not derivadas:
        return
    partes = [
        f"El sistema respondió {len(respuestas)} consulta(s) hoy.",
        "Si alguna quedó mal, todavía estás a tiempo de escribirle vos.",
        "",
    ]
    for dv in derivadas:
        partes += [
            "=" * 62,
            f"CONTACTO DERIVADO · {dv['empresa'] or dv['de']}",
            "=" * 62,
            "",
            f"{dv['de']} nos pasó el contacto de {dv['contacto']}.",
            f"{dv['detalle']}.",
            "",
            "LO QUE ESCRIBIÓ",
            dv["consulta"][:600].strip(),
            "",
        ]
    for i, r in enumerate(respuestas, 1):
        partes += [
            "=" * 62,
            f"{i}. {r['empresa'] or r['de']}  <{r['de']}>",
            "=" * 62,
            "",
            "LO QUE PREGUNTÓ",
            r["consulta"][:900].strip(),
            "",
            "LO QUE CONTESTÓ EL SISTEMA",
            r["respuesta"].strip(),
            "",
        ]
    cuerpo = "\n".join(partes)

    msg = MIMEMultipart("alternative")
    msg["From"] = formataddr(("Clout Café · Avisos", GMAIL_USER))
    msg["To"] = ", ".join(AVISOS_A)
    msg["Subject"] = (f"Respuestas enviadas hoy ({len(respuestas)})"
                      + (f" y {len(derivadas)} contacto(s) derivado(s)" if derivadas else ""))
    msg.attach(MIMEText(cuerpo, "plain", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=45) as s:
            s.login(GMAIL_USER, GMAIL_PASS)
            s.sendmail(GMAIL_USER, AVISOS_A, msg.as_string())
        print(f"  📋 Resumen de {len(respuestas)} respuestas enviado a Nico")
    except Exception as e:
        print(f"  ✗ No se pudo enviar el resumen: {e}")


BORRADOR = """Escribí un borrador de respuesta para que Nico lo revise y lo mande él.

No sale automáticamente: lo va a leer una persona que conoce el negocio y lo va
a ajustar. Podés proponer condiciones y números, pero marcá entre [corchetes]
todo lo que estés suponiendo o que Nico tenga que definir.

RELEÉ EL MENSAJE ANTES DE ESCRIBIR. No des por sentada la situación del cliente:
si dice que otro proveedor le da las máquinas, NO tiene máquinas propias. Si algo
no queda claro, ponelo entre [corchetes] en vez de inventarlo.

CÓMO SE OFRECE LA MÁQUINA: una sin costo por cada 30 kg de consumo mensual. Las
que excedan ese volumen, $200.000 por mes cada una.

NUNCA digas "precio minorista" ni "precio mayorista": son etiquetas internas.
Decí el número y qué incluye, como un vendedor: "te lo mantengo en $X el kilo".

Tono rioplatense, directo y comercial. Texto plano, sin asteriscos ni markdown.
Firmá siempre así:

Nicolás · Clout Café
wa.me/5491163729303

Devolvé SOLO el texto del email, sin asunto ni comentarios alrededor."""


def redactar_borrador(consulta: str, de: str, empresa: str, contexto: str,
                      rubro: str | None) -> str:
    """Propuesta de respuesta para las consultas que escalan."""
    prompt = (
        f"INFORMACIÓN DISPONIBLE:\n{contexto}\n\n---\nConsulta de {de}"
        f" ({empresa or 'sin dato'})\nTipo de cliente: {tipo_de_cliente(rubro)}\n\n"
        f"{consulta[:3000]}"
    )
    cuerpo = json.dumps({
        "model": MODELO, "max_tokens": 900, "thinking": PENSAMIENTO, "system": BORRADOR,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=cuerpo,
        headers={"x-api-key": CLAUDE_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        resp = json.load(urllib.request.urlopen(req, timeout=90, context=CTX))
        return "".join(b.get("text", "") for b in resp.get("content", [])).strip()
    except Exception:
        return ""


def avisar(de: str, empresa: str, asunto: str, consulta: str, motivo: str,
           borrador: str = ""):
    """Aviso a Nico cuando el sistema no sabe algo. Va a las dos casillas."""
    bloque_borrador = ""
    if borrador:
        bloque_borrador = (
            f"\n\nBORRADOR SUGERIDO (revisalo antes de mandarlo)\n"
            f"{'-' * 55}\n{borrador}\n{'-' * 55}\n"
        )
    cuerpo = f"""Llegó una consulta que el sistema no puede responder solo.

POR QUÉ NO LA RESPONDIÓ
{motivo}

DE
{de}{f'  ({empresa})' if empresa else ''}

ASUNTO
{asunto}

CONSULTA
{'-' * 55}
{consulta[:2500]}
{'-' * 55}{bloque_borrador}

Respondé directamente desde cafeclout@gmail.com: el mensaje original está en la
bandeja. El sistema no le contestó nada a esta persona.
"""
    msg = MIMEMultipart("alternative")
    msg["From"] = formataddr(("Clout Café · Avisos", GMAIL_USER))
    msg["To"] = ", ".join(AVISOS_A)
    msg["Subject"] = f"[Responder a mano] {empresa or de}"
    msg.attach(MIMEText(cuerpo, "plain", "utf-8"))
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=45) as s:
            s.login(GMAIL_USER, GMAIL_PASS)
            s.sendmail(GMAIL_USER, AVISOS_A, msg.as_string())
        print(f"    📨 aviso enviado a {', '.join(AVISOS_A)}")
    except Exception as e:
        print(f"    ✗ no se pudo avisar: {e}")


# ── Lectura de la bandeja ────────────────────────────────────────────────────

def texto_plano(msg) -> str:
    """Cuerpo del mensaje, sin la parte citada del email anterior."""
    cuerpo = ""
    if msg.is_multipart():
        for parte in msg.walk():
            if parte.get_content_type() == "text/plain":
                try:
                    cuerpo += parte.get_payload(decode=True).decode(
                        parte.get_content_charset() or "utf-8", errors="ignore")
                except Exception:
                    pass
    else:
        try:
            cuerpo = msg.get_payload(decode=True).decode("utf-8", errors="ignore")
        except Exception:
            cuerpo = ""
    # Cortar la cita del mensaje original
    for marca in ("\nEl ", "\n>", "\nOn ", "\n-----", "\n________"):
        i = cuerpo.find(marca)
        if i > 60:
            cuerpo = cuerpo[:i]
    return cuerpo.strip()


def hay_que_ignorar(de: str, asunto: str) -> str | None:
    d, a = de.lower(), (asunto or "").lower()
    if any(x in d for x in REMITENTES_A_IGNORAR):
        return "remitente automático"
    if any(x in a for x in ASUNTOS_A_IGNORAR):
        return "autorespuesta o rebote"
    return None


ETIQUETA_GMAIL = "Respondido automatico"


def marcar_en_gmail(imap, num, respondido: bool):
    """
    Deja la marca en el mensaje del cliente para que Nico lo ubique.

    · Leído: el sistema ya se ocupó, no queda como pendiente.
    · Estrella: para que salte a la vista y pueda darle seguimiento.
    · Etiqueta: permite filtrar después todo lo que contestó el sistema.

    Si algo de esto falla no se corta el proceso: son marcas de organización,
    el mail al cliente ya salió igual.
    """
    try:
        imap.store(num, "+FLAGS", "\\Seen")
        imap.store(num, "+FLAGS", "\\Flagged")
        etiqueta = ETIQUETA_GMAIL if respondido else f"{ETIQUETA_GMAIL}/Para responder"
        imap.store(num, "+X-GM-LABELS", f'"{etiqueta}"')
    except Exception as e:
        print(f"    (no se pudo marcar en Gmail: {e})")


def leads_por_email() -> dict:
    """Los datos del lead que escribe. Van completos porque, si nos deriva a un
    colega, el contacto nuevo hereda el comercio, el rubro y la zona."""
    campos = ["id", "nombre_contacto", "nombre_lugar", "email", "rubro",
              "barrio", "ciudad", "provincia"]
    conn = db_conn(); cur = conn.cursor()
    cur.execute(f"""SELECT lower(email), {", ".join(campos)}
                    FROM leads WHERE email IS NOT NULL""")
    d = {}
    for fila in cur.fetchall():
        lead = dict(zip(campos, fila[1:]))
        lead["id"] = str(lead["id"])
        d[fila[0]] = lead
    cur.close(); conn.close()
    return d


def run(dry_run: bool = False, dias: int = DIAS_ATRAS, solo_de: str | None = None):
    """
    solo_de: procesar únicamente los mensajes de esa dirección. Sirve para
    disparar a mano un caso puntual sin tocar el resto de la bandeja.
    """
    if not CLAUDE_KEY:
        print("⚠️  Falta ANTHROPIC_API_KEY — no se pueden generar respuestas.")
        return

    crear_tabla()
    contexto = _cargar_conocimiento().armar_contexto()
    conocidos = leads_por_email()

    m = imaplib.IMAP4_SSL("imap.gmail.com")
    m.login(GMAIL_USER, GMAIL_PASS)
    m.select("INBOX")
    desde = (datetime.date.today() - datetime.timedelta(days=dias)).strftime("%d-%b-%Y")
    _, res = m.search(None, f"SINCE {desde}")
    ids = res[0].split()
    print(f"Revisando {len(ids)} mensajes de los últimos {dias} días"
          f"{' [SIMULACIÓN]' if dry_run else ''}")

    respondidos = escalados = 0
    enviadas = []
    derivadas = []
    for num in ids:
        if respondidos + escalados >= MAX_POR_CORRIDA:
            print(f"  Tope de {MAX_POR_CORRIDA} alcanzado; el resto queda para la próxima.")
            break
        try:
            _, data = m.fetch(num, "(BODY.PEEK[])")
            msg = email.message_from_bytes(data[0][1])
        except Exception:
            continue

        try:
            # Los encabezados con acentos llegan como objetos Header, no como texto:
            # hay que pasarlos a str o el .lower() corta toda la corrida.
            msg_id = str(msg.get("Message-ID", "") or "")
            de_crudo = str(msg.get("From", "") or "")
            _, de = parseaddr(de_crudo)
            asunto = str(msg.get("Subject", "") or "") or "(sin asunto)"
            if not msg_id or not de:
                continue

            if solo_de and de.lower() != solo_de.lower():
                continue

            # Solo se contesta a gente a la que nosotros escribimos
            lead = conocidos.get(de.lower())
            if not lead:
                continue
            lead_id, empresa, rubro = lead["id"], lead["nombre_lugar"], lead["rubro"]

            motivo_ignorar = hay_que_ignorar(de_crudo, asunto)
            if motivo_ignorar:
                if not dry_run and not ya_procesado(msg_id):
                    registrar(msg_id, lead_id, de, asunto, "ignorado", motivo_ignorar)
                continue

            if ya_procesado(msg_id):
                continue

            if not dry_run:
                try:
                    _marcar_respondio(lead_id)
                except Exception as e:
                    print(f"    (no se pudo marcar como respondido: {e})")

            consulta = texto_plano(msg)
            if len(consulta) < 5:
                continue

            demora = dias_de_demora(msg)
            etiqueta = f"  ({demora} días sin responder)" if demora >= 7 else ""
            print(f"\n  → {empresa or de} <{de}>{etiqueta}")
            print(f"    {consulta[:110].replace(chr(10), ' ')}...")

            try:
                d = decidir(consulta, de, empresa, contexto, rubro,
                            dias_de_demora(msg))
            except SinCredito as e:
                # Sin crédito no se puede responder ninguna: se corta y se avisa.
                print("    ✗ Sin crédito de Claude — se detienen las respuestas")
                _cargar_alertas().sin_credito_claude(str(e))
                break
            except Exception as e:
                d = {"accion": "escalar", "motivo": f"error al consultar el modelo: {e}"}

            if d.get("accion") == "derivar":
                direccion = (d.get("email") or "").strip()
                nombre_nuevo = (d.get("nombre") or "").strip() or None
                print(f"    ↪ nos pasan otro contacto: {direccion or '(vacío)'}")
                conn = db_conn()
                try:
                    ok, detalle = _derivaciones().derivar(conn, direccion, nombre_nuevo, lead, dry_run)
                finally:
                    conn.close()
                print(f"      {'✓' if ok else '✗'} {detalle}")
                if ok and not dry_run:
                    # Y se le contesta a quien nos pasó el dato, en el mismo hilo.
                    gracias = d.get("respuesta") or (
                        f"Gracias, {(lead.get('nombre_contacto') or '').split(' ')[0]}. Le escribo ahora mismo.\n\n"
                        "Nicolás · Clout Café\nwa.me/5491163729303")
                    enviar(de, asunto, gracias, msg_id, str(msg.get("References", "") or ""))
                    registrar(msg_id, lead_id, de, asunto, "derivado", detalle, gracias)
                    marcar_en_gmail(m, num, respondido=True)
                    derivadas.append({"de": de, "empresa": empresa, "contacto": direccion,
                                      "consulta": consulta, "detalle": detalle})
                    respondidos += 1
                elif not ok and not dry_run:
                    # Si no se pudo derivar, no se pierde: lo mira una persona.
                    motivo = f"nos pasaron un contacto y no se pudo derivar: {detalle}"
                    borrador = redactar_borrador(consulta, de, empresa, contexto, rubro)
                    avisar(de, empresa, asunto, consulta, motivo, borrador)
                    registrar(msg_id, lead_id, de, asunto, "escalado", motivo)
                    marcar_en_gmail(m, num, respondido=False)
                    escalados += 1
                elif dry_run:
                    respondidos += 1

            elif d.get("accion") == "responder":
                print(f"    ✓ responde: {d['respuesta'][:90].replace(chr(10),' ')}...")
                if dry_run:
                    respondidos += 1
                elif enviar(de, asunto, d["respuesta"], msg_id,
                            str(msg.get("References", "") or "")):
                    registrar(msg_id, lead_id, de, asunto, "respondido",
                              respuesta=d["respuesta"])
                    respondidos += 1
                    marcar_en_gmail(m, num, respondido=True)
                    enviadas.append({"de": de, "empresa": empresa,
                                     "consulta": consulta, "respuesta": d["respuesta"]})
            else:
                motivo = d.get("motivo", "sin motivo")
                print(f"    ⚠️  escala: {motivo}")
                if not dry_run:
                    borrador = redactar_borrador(consulta, de, empresa, contexto, rubro)
                    avisar(de, empresa, asunto, consulta, motivo, borrador)
                    registrar(msg_id, lead_id, de, asunto, "escalado", motivo)
                    # Las escaladas quedan SIN leer a propósito: las tiene que
                    # contestar una persona, así que deben seguir pendientes.
                    marcar_en_gmail(m, num, respondido=False)
                escalados += 1
        except Exception as e:
            # Un mensaje raro no puede dejar sin contestar al resto de la bandeja.
            print(f"    ✗ no se pudo procesar un mensaje ({e}); sigo con el resto")

    m.logout()
    if not dry_run:
        resumen_de_lo_respondido(enviadas, derivadas)
    print(f"\n✅ {respondidos} respondidas · {escalados} escaladas a Nico")
    return respondidos, escalados


if __name__ == "__main__":
    import sys
    run(dry_run="--dry" in sys.argv)
