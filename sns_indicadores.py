"""
sns_indicadores.py

Módulo aparte para subir las historias clínicas FIRMADAS a la plataforma
"Indicadores SNS" (https://emergencias.eastus2.cloudapp.azure.com).

Flujo:
  1. El usuario (facturación, enfermería, gerencia) ve las historias firmadas
     que aún no se han subido.
  2. Abre una: el sistema convierte los datos a las opciones exactas del SNS
     (medio de llegada, ARS, motivo, riesgo, destino, egreso) y sugiere el
     diagnóstico CIE-10 (primario + secundario) a partir del diagnóstico que
     escribió el médico.
  3. El usuario revisa, corrige si hace falta y pulsa "Validar y enviar".
  4. Si la plataforma no responde, el envío queda PENDIENTE con los datos ya
     validados y se reintenta luego con un clic ("Reintentar pendientes").

La clave genérica del SNS vive sólo en el servidor (variable SNS_CLAVE del
.env); nunca se muestra ni se guarda en la base de datos.
"""

from __future__ import annotations

import json
import os
import re
import socket
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from hashlib import pbkdf2_hmac
from threading import Lock

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

import ia_asistente as IA
import permisos as P
import sns_catalogos as CAT
from models import Hospital, HistoriaClinica, SnsEnvio, db, now_local_naive

bp = Blueprint("sns", __name__, url_prefix="/sns")

SNS_URL = os.getenv("SNS_URL", "https://emergencias.eastus2.cloudapp.azure.com").rstrip("/")
TIMEOUT = int(os.getenv("SNS_TIMEOUT", "25"))
# República Dominicana: UTC-4 todo el año (sin horario de verano)
UTC_OFFSET = int(os.getenv("SNS_UTC_OFFSET", "-4"))
TZ_LOCAL = timezone(timedelta(hours=UTC_OFFSET))

ESTADOS = {
    "sin_revisar": ("Sin subir", "secondary"),
    "pendiente": ("Pendiente (sin conexión)", "warning"),
    "error": ("Rechazada por el SNS", "danger"),
    "verificar": ("Verificar en el SNS", "info"),
    "enviado": ("Subida", "success"),
    "manual": ("Subida a mano", "success"),
}


class SnsError(Exception):
    """Error de comunicación. `tipo`: conexion | rechazo | clave | dudoso."""

    def __init__(self, msg: str, tipo: str = "conexion"):
        super().__init__(msg)
        self.tipo = tipo


# ======================================================================
#   TEXTO
# ======================================================================
def _norm(s) -> str:
    s = unicodedata.normalize("NFD", str(s or "").lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"[^a-z0-9.]+", " ", s).strip()


_VACIAS = {
    "de", "del", "la", "el", "los", "las", "y", "o", "en", "por", "con", "sin", "a",
    "un", "una", "otros", "otras", "otro", "otra", "no", "especificado", "especificada",
    "especificados", "clasificados", "parte", "al", "su", "se", "que", "dx", "diagnostico",
    "probable", "descartar", "d", "c", "1", "2", "3",
}


def _raices(s) -> set:
    """Palabras significativas recortadas a 5 letras (traumatismo ~ traumatico)."""
    return {w[:5] for w in _norm(s).replace(".", " ").split() if w not in _VACIAS and len(w) > 2}


# ======================================================================
#   CATÁLOGOS (respaldo + caché descargada del SNS)
# ======================================================================
_TABLAS = list(CAT.RESPALDO.keys())


def _ruta_cache() -> str:
    return os.path.join(current_app.instance_path, "sns_catalogos.json")


def catalogos() -> dict:
    datos = {k: list(v) for k, v in CAT.RESPALDO.items()}
    datos["_actualizado"] = None
    try:
        with open(_ruta_cache(), encoding="utf-8") as f:
            cache = json.load(f)
        for k in _TABLAS:
            if cache.get(k):
                datos[k] = cache[k]
        datos["_actualizado"] = cache.get("_actualizado")
    except (OSError, ValueError):
        pass
    return datos


def _guardar_cache(datos: dict) -> None:
    os.makedirs(current_app.instance_path, exist_ok=True)
    tmp = _ruta_cache() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(datos, f, ensure_ascii=False)
    os.replace(tmp, _ruta_cache())


# ======================================================================
#   CLIENTE DE LA PLATAFORMA (Supabase / PostgREST)
# ======================================================================
_lock = Lock()
_sesion = {"anon": None, "email": None, "check": None, "token": None, "vence": None}


def configurada() -> bool:
    return bool(os.getenv("SNS_CLAVE", "").strip())


def _http(url, data=None, headers=None, method=None):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, method=method or ("POST" if body else "GET"))
    req.add_header("User-Agent", "HistoriaClinicaEmergencia/1.0")
    if body is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            raw = r.read()
            return r.status, raw.decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", "replace")[:400]
        raise SnsError(f"El SNS respondió {e.code}: {detalle}", "rechazo" if 400 <= e.code < 500 else "conexion")
    except (socket.timeout, TimeoutError):
        raise SnsError("La plataforma del SNS tardó demasiado en responder.", "dudoso")
    except (urllib.error.URLError, OSError) as e:
        raise SnsError(f"No se pudo conectar con la plataforma del SNS ({getattr(e, 'reason', e)}).")


def _descubrir():
    """Lee de la propia página del SNS la llave pública (anon) y la cuenta del
    formulario. Así, si ellos las cambian, el módulo las toma solo."""
    if _sesion["anon"] and _sesion["email"]:
        return
    anon = os.getenv("SNS_ANON_KEY", "").strip() or None
    email = os.getenv("SNS_EMAIL", "").strip() or None
    check = None
    if not (anon and email):
        _, html = _http(SNS_URL + "/")
        m = re.search(r'src="(/static/js/main\.[^"]+\.js)"', html)
        if not m:
            raise SnsError("No se reconoció la página del SNS (¿cambió la plataforma?).")
        _, js = _http(SNS_URL + m.group(1))
        if not anon:
            ma = re.search(r'REACT_APP_SB_ANON:"([^"]+)"', js)
            anon = ma.group(1) if ma else None
        mf = re.search(r'form:\{email:"([^"]+)",check:"([0-9a-f]+)"\}', js)
        if mf:
            email = email or mf.group(1)
            check = mf.group(2)
    if not (anon and email):
        raise SnsError("No se pudo leer la configuración de la plataforma del SNS.")
    _sesion.update(anon=anon, email=email, check=check)


def _pbkdf(texto: str, sal: str) -> str:
    """Igual que la plataforma: PBKDF2-SHA512, 2048 iteraciones, 64 hex."""
    clave = pbkdf2_hmac("sha512", texto.encode(), f"a pich of salt for {sal}".encode(), 2048, 64)
    return clave.hex()[:64]


def _token() -> str:
    if not configurada():
        raise SnsError("Falta configurar la clave del SNS en el servidor (SNS_CLAVE).", "clave")
    ahora = datetime.now(timezone.utc)
    if _sesion["token"] and _sesion["vence"] and _sesion["vence"] > ahora + timedelta(seconds=60):
        return _sesion["token"]
    _descubrir()
    email = _sesion["email"]
    derivada = _pbkdf(os.getenv("SNS_CLAVE", "").strip(), email)
    if _sesion["check"] and _pbkdf(derivada, email + "check") != _sesion["check"]:
        raise SnsError("La clave del SNS configurada en el servidor no es válida.", "clave")
    try:
        _, raw = _http(
            f"{SNS_URL}/auth/v1/token?grant_type=password",
            {"email": email, "password": derivada},
            {"apikey": _sesion["anon"]},
        )
    except SnsError as e:
        if e.tipo == "rechazo":
            raise SnsError("El SNS no aceptó la clave configurada.", "clave")
        raise
    j = json.loads(raw)
    _sesion["token"] = j["access_token"]
    _sesion["vence"] = ahora + timedelta(seconds=int(j.get("expires_in", 3600)))
    return _sesion["token"]


def _cabeceras() -> dict:
    tok = _token()
    return {"apikey": _sesion["anon"], "Authorization": f"Bearer {tok}"}


def descargar_catalogos() -> dict:
    with _lock:
        h = _cabeceras()
        datos = {}
        for t in _TABLAS:
            _, raw = _http(f"{SNS_URL}/rest/v1/{t}?select=*", headers=h)
            datos[t] = json.loads(raw)
        datos["_actualizado"] = now_local_naive().strftime("%Y-%m-%d %H:%M")
        _guardar_cache(datos)
        return datos


def enviar_registro(payload: dict) -> None:
    with _lock:
        h = _cabeceras()
        h["Prefer"] = "return=minimal"
        _http(f"{SNS_URL}/rest/v1/patient_log", [payload], h)


# ======================================================================
#   CONVERSIÓN DE NUESTRA HISTORIA A LAS OPCIONES DEL SNS
# ======================================================================
MEDIO_LLEGADA = {"medios_propios": 0, "911": 1, "privada": 2, "crue": 3, "ambulancia": 4}

MOTIVO_SNS = {
    "cefalea": 14, "tos": 12, "palpitaciones": 20, "melena": 19, "mareos": 15,
    "dolor_toracico": 17, "herida": 2, "fiebre": 7, "disnea": 23, "vomitos": 18,
    "dolor_abdominal": 16, "diarrea": 11, "nauseas": 18,
}
ORIGEN_SNS = {"accidente_transito": 1, "violencia": 13, "embarazo": 8}

# Prioridad del formulario (I rojo … V azul) -> Clasificación de riesgo SNS
RIESGO_SNS = {1: 5, 2: 4, 3: 3, 4: 2, 5: 1}

EGRESO_SNS = {"admitido": 1, "alta": 3, "alta_peticion": 4, "fuga": 5, "fallecido": 6, "referido": 7}

# Destino dentro de la sala (procedimientos del formulario), en orden de peso
DESTINO_SNS = [("reanimacion", 5), ("sutura", 3), ("inmovilizacion", 4),
               ("nebulizacion", 2), ("observacion", 1)]

SIN_SEGURO = {"", "ninguna", "ninguno", "no", "no tiene", "sin seguro", "privado", "n a", "na"}


def _sugerir_ars(texto: str, insurers: list) -> tuple[int, str]:
    """(ins_id, texto 'otro') — 26 sin seguro, 98 otro nacional."""
    t = _norm(texto)
    if t in SIN_SEGURO:
        return 26, ""
    palabras = {w for w in t.split() if w not in {"ars", "seguro", "seguros", "salud"}}
    mejor, puntos = None, 0
    for i in insurers:
        if i["ins_id"] >= 98 or i["ins_id"] == 26:
            continue
        nom = {w for w in _norm(i["ins_na"]).split() if w not in {"ars", "seguro", "seguros", "salud", "s.a.", "srl"}}
        p = len(palabras & nom)
        if p > puntos:
            mejor, puntos = i["ins_id"], p
    if mejor is not None:
        return mejor, ""
    return 98, texto.strip()


def _dt_local(fecha: str, hora: str):
    if not fecha or not hora:
        return None
    try:
        return datetime.strptime(f"{fecha} {hora[:5]}", "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def _edad(d: dict, ref: datetime) -> tuple[int, int]:
    """(años, meses): el SNS acepta una sola de las dos."""
    fn = d.get("fecha_nacimiento")
    if fn:
        try:
            n = datetime.strptime(fn[:10], "%Y-%m-%d")
            meses = (ref.year - n.year) * 12 + ref.month - n.month - (1 if ref.day < n.day else 0)
            if meses < 12:
                return 0, max(meses, 0)
            return meses // 12, 0
        except ValueError:
            pass
    m = re.search(r"\d+", str(d.get("edad") or ""))
    if m:
        n = int(m.group())
        if "mes" in str(d.get("edad")).lower():
            return 0, n
        return n, 0
    return 0, 0


def borrador(hc: HistoriaClinica, d: dict, cat: dict) -> dict:
    """Valores sugeridos para el formulario del SNS (todos editables)."""
    llegada = _dt_local(d.get("fecha"), d.get("hora_llegada")) or hc.llegada_at
    ini = _dt_local(d.get("fecha"), d.get("hora_clasificacion")) or llegada
    fin = _dt_local(d.get("fecha"), d.get("hora_fin_clasificacion")) or ini
    # si el triaje cruzó la medianoche
    if ini and llegada and ini < llegada:
        ini += timedelta(days=1)
    if fin and ini and fin < ini:
        fin += timedelta(days=1)
    anios, meses = _edad(d, llegada or now_local_naive())

    motivos = d.get("motivos") or []
    origen = d.get("origen") or []
    rsn, rsn_otro = 99, ""
    for o in origen:
        if o in ORIGEN_SNS:
            rsn = ORIGEN_SNS[o]
            break
    else:
        for m in motivos:
            if m in MOTIVO_SNS:
                rsn = MOTIVO_SNS[m]
                break
    if rsn == 99:
        rsn_otro = (d.get("motivo_otro") or ", ".join(motivos) or "").strip()[:100]

    ins_id, ins_otro = _sugerir_ars(d.get("aseguradora") or "", cat["insurers"])

    procs = d.get("procedimientos") or []
    dest = 6  # Medicación
    for k, v in DESTINO_SNS:
        if k in procs:
            dest = v
            break

    disc = EGRESO_SNS.get(d.get("destino"), 3)
    egreso = egreso_sugerido(fin, hc.firmado_at, hc.prioridad, dest, disc)
    diag = sugerir_diagnostico(d.get("diagnosticos") or "", cat)
    return {
        "p_name": (hc.paciente_nombre or "").strip(),
        "p_age_yr": anios,
        "p_age_mth": meses,
        "trans_id": MEDIO_LLEGADA.get(d.get("via_llegada"), 0),
        "ins_id": ins_id,
        "other_ins_na": ins_otro,
        "rsn_id": rsn,
        "other_rsn_na": rsn_otro,
        "arrival": llegada.strftime("%Y-%m-%dT%H:%M") if llegada else "",
        "triage_beg": ini.strftime("%Y-%m-%dT%H:%M") if ini else "",
        "triage_end": fin.strftime("%Y-%m-%dT%H:%M") if fin else "",
        "risk_id": RIESGO_SNS.get(hc.prioridad),
        "diag_pri_cd": diag["primario"],
        "diag_sec_cd": diag["secundario"],
        "diag_candidatos": diag["candidatos"],
        "dest_id": dest,
        "discharge": egreso.strftime("%Y-%m-%dT%H:%M"),
        "disc_id": disc,
    }


def egreso_sugerido(fin, firma, prioridad, dest: int, disc: int) -> datetime:
    """Egreso para el SNS. En observación (destino en sala 1) o ingreso (razón de
    egreso 1): la hora de la firma, como siempre. En lo demás: fin del triaje + 2 h
    en prioridad I y II (rojo y naranja), + 1 h en el resto."""
    if fin and dest != 1 and disc != 1:
        return fin + timedelta(hours=2 if prioridad in (1, 2) else 1)
    egreso = firma or now_local_naive()
    return fin if fin and egreso < fin else egreso


# ----------------------------------------------------------------------
#   Diagnóstico CIE-10 sugerido
# ----------------------------------------------------------------------
_COD = re.compile(r"\b([A-TV-Z])\s?(\d{2})(?:\.(\d))?\b", re.I)


def _cod_valor(letra, num, dec=None):
    return (letra.upper(), int(num) + (int(dec) / 10 if dec else 0))


def _en_rango(codigo: tuple, especificacion: str) -> bool:
    """¿El código (letra, valor) cae en 'I60-I69', 'K29', 'B82.9' o 'R31, R33'?"""
    letra, valor = codigo
    for parte in especificacion.replace(" ", "").split(","):
        lim = [_COD.fullmatch(x) for x in parte.split("-")]
        if not lim or not all(lim):
            continue
        a, b = _cod_valor(*lim[0].groups()), _cod_valor(*lim[-1].groups())
        if a[0] != letra:
            continue
        if len(lim) == 1:
            exacto = lim[0].group(3) is not None
            if (exacto and abs(a[1] - valor) < 0.05) or (not exacto and int(a[1]) == int(valor)):
                return True
        elif a[1] <= valor < int(b[1]) + 1:
            return True
    return False


def _opciones_diag(cat: dict) -> list:
    """Lista plana de opciones válidas: cada secundario, y cada primario que
    no tiene secundarios (el SNS acepta primario solo en ese caso)."""
    pri = {p["diag_pri_cd"]: p["diag_pri_na"].strip() for p in cat["diag_primary"]}
    con_sec = {s["diag_pri_cd"] for s in cat["diag_secondary"]}
    ops = []
    for s in cat["diag_secondary"]:
        ops.append({
            "pri": s["diag_pri_cd"], "sec": s["diag_sec_cd"],
            "texto": f'{s["diag_sec_cd"]} · {s["diag_sec_na"].strip()}',
            "grupo": pri.get(s["diag_pri_cd"], ""),
            "_r": _raices(s["diag_sec_na"]) | _raices(pri.get(s["diag_pri_cd"], "")),
        })
    for cd, na in pri.items():
        if cd not in con_sec:
            corto = cd if len(cd) <= 12 else cd.split(",")[0] + "…"
            ops.append({"pri": cd, "sec": None, "texto": f"{corto} · {na}", "grupo": na, "_r": _raices(na)})
    return ops


# Términos y abreviaturas frecuentes en emergencia -> código CIE-10 de referencia
SINONIMOS = {
    "coronari": "I24", "infarto agudo": "I21", "infarto de miocardio": "I21", "iam": "I21",
    "angina": "I20", "cardiopatia isquemica": "I25",
    "hta": "I10", "hipertens": "I10", "emergencia hipertensiva": "I10", "urgencia hipertensiva": "I10",
    "gastroenteritis": "A09", "sindrome diarreico": "A09", "diarrea": "A09", "gea": "A09",
    "gastritis": "K29", "duodenitis": "K29",
    "neumonia": "J18", "bronconeumonia": "J18", "gripe": "J11", "influenza": "J11",
    "resfriado": "J00", "rinofaringitis": "J00", "faringitis": "J02", "faringoamigdalitis": "J03",
    "amigdalitis": "J03", "sinusitis": "J01", "laringitis": "J05", "ivrs": "J06", "irab": "J06",
    "infeccion respiratoria": "J06",
    "ivu": "N39", "infeccion urinaria": "N39", "infeccion de vias urinarias": "N39",
    "litiasis renal": "N20", "colico renal": "N23", "insuficiencia renal": "N19", "erc": "N18",
    "dengue": "A90", "fiebre tifoidea": "A01", "malaria": "B54", "leptospirosis": "A27",
    "sindrome febril": "R50", "fiebre": "R50",
    "cetoacidosis": "E11.1", "hipoglucemia": "E16.1", "diabet": "E11", "dm2": "E11", "dm tipo": "E11",
    "acv": "I64", "ecv": "I64", "evento cerebrovascular": "I64", "ictus": "I64", "hemorragia cerebral": "I61",
    "lumbalgia": "M54", "dorsalgia": "M54", "cervicalgia": "M54", "lumbociatalgia": "M54",
    "mialgia": "M79", "conjuntivitis": "H10", "celulitis": "L03", "dermatitis": "L30",
    "apendicitis": "K35", "estrenimiento": "K59.0",
    "intoxicacion alcoholica": "Y91.9", "etilica": "Y91.9", "embriaguez": "Y91.9",
    "ansiedad": "R45", "crisis de panico": "R45", "agitacion": "R46",
    "cefalea": "R51", "migrana": "R51", "anemia": "D64", "vertigo": "R42", "mareo": "R42", "sincope": "R55",
    "dolor abdominal": "R10.4", "abdomen agudo": "R10.4", "dolor pelvico": "R10.2",
    "quemadura": "T30", "tce": "S06", "trauma craneo": "S09", "traumatismo craneo": "S09",
    "herida en cuero cabelludo": "S01", "preeclampsia": "O14", "amenaza de aborto": "O20",
    "hiperemesis": "O21", "embarazo": "Z34",
}


def sugerir_diagnostico(texto: str, cat: dict, n: int = 6) -> dict:
    """Primer diagnóstico escrito por el médico -> códigos del SNS."""
    texto = (texto or "").strip()
    primera = next((l for l in re.split(r"[\n;]", texto) if l.strip()), "")
    primera = re.sub(r"^\s*(dx\s*:?)?\s*\d+\s*[.)-]\s*", "", primera, flags=re.I)
    ops = _opciones_diag(cat)
    raices = _raices(primera) or _raices(texto)
    codigos = [_cod_valor(*m.groups()) for m in _COD.finditer(texto)]
    base = f" {_norm(primera or texto)} "
    hallados = []
    for termino, cod in SINONIMOS.items():
        m = re.search(r"\b" + re.escape(termino), base)
        if m:
            hallados.append((m.start(), -len(termino), cod))
    if hallados:  # manda el término que aparece primero (y el más largo)
        codigos.append(_cod_valor(*_COD.fullmatch(min(hallados)[2]).groups()))
    puntuadas = []
    for o in ops:
        p = 0.0
        for c in codigos:
            if o["sec"] and _COD.match(o["sec"]) and _en_rango(c, o["sec"]):
                p += 10
            elif _en_rango(c, o["pri"]):
                p += 4
        if raices:
            comun = raices & o["_r"]
            p += len(comun) * 2 - 0.05 * len(o["_r"])
        if p > 0:
            puntuadas.append((p, o))
    puntuadas.sort(key=lambda x: -x[0])
    if puntuadas:  # descartar coincidencias débiles frente a la mejor
        tope = puntuadas[0][0]
        puntuadas = [x for x in puntuadas if x[0] >= max(1.5, tope * 0.35)]
    candidatos = [{k: v for k, v in o.items() if k != "_r"} for _, o in puntuadas[:n]]
    mejor = candidatos[0] if candidatos else None
    return {
        "primario": mejor["pri"] if mejor else None,
        "secundario": mejor["sec"] if mejor else None,
        "candidatos": candidatos,
        "texto": primera.strip(),
    }


def sugerir_diagnostico_ia(texto: str, d: dict, cat: dict) -> dict | None:
    """Pide a la IA elegir entre opciones válidas. Sólo se envía el texto
    del diagnóstico (anonimizado), nunca datos del paciente."""
    if not IA.configurada() or not texto.strip():
        return None
    ops = _opciones_diag(cat)
    local = sugerir_diagnostico(texto, cat, n=25)["candidatos"]
    lista = local or [{k: v for k, v in o.items() if k != "_r"} for o in ops if o["sec"] is None]
    lineas = "\n".join(f'{i + 1}. {o["texto"]} (grupo: {o["grupo"]})' for i, o in enumerate(lista[:40]))
    limpio = IA._anonimizar(texto, d)[:600]
    msg = [
        {"role": "system", "content": (
            "Eres codificador CIE-10 de un hospital dominicano. Elige UNA opción de la "
            "lista que mejor corresponda al diagnóstico principal. Responde sólo JSON: "
            '{"opcion": <número>} o {"opcion": 0} si ninguna aplica.')},
        {"role": "user", "content": f"Diagnóstico del médico:\n{limpio}\n\nOpciones:\n{lineas}"},
    ]
    try:
        raw = IA._chat(msg, max_tokens=60, json_mode=True)
        k = int(json.loads(re.search(r"\{.*\}", raw, re.S).group()).get("opcion", 0))
    except Exception:
        return None
    if 1 <= k <= len(lista):
        o = lista[k - 1]
        return {"primario": o["pri"], "secundario": o["sec"], "texto": o["texto"]}
    return None


# ----------------------------------------------------------------------
#   Validación (mismas reglas que el formulario del SNS)
# ----------------------------------------------------------------------
def _dt_form(v):
    try:
        return datetime.strptime(v, "%Y-%m-%dT%H:%M")
    except (TypeError, ValueError):
        return None


def _iso_utc(dt: datetime) -> str:
    return dt.replace(tzinfo=TZ_LOCAL).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def validar(form, cat: dict, hosp: Hospital | None) -> tuple[dict | None, list]:
    err = []
    ids = lambda t, k: {int(x[k]) for x in cat[t]}  # noqa: E731

    def entero(k):
        try:
            return int(form.get(k))
        except (TypeError, ValueError):
            return None

    if not hosp or not hosp.sns_region_id or not hosp.sns_hospital_id:
        err.append("Falta configurar la región y el hospital del SNS (botón Configurar).")
    nombre = (form.get("p_name") or "").strip()
    if not nombre:
        err.append("Nombre del paciente.")
    edad = entero("edad")
    periodo = form.get("edad_periodo")
    if edad is None or edad < 0 or (periodo == "meses" and edad > 11) or edad > 120:
        err.append("Edad (en meses sólo de 0 a 11).")
    trans, ins, rsn, risk, dest, disc = (entero(k) for k in
                                         ("trans_id", "ins_id", "rsn_id", "risk_id", "dest_id", "disc_id"))
    if trans not in ids("transportation", "trans_id"):
        err.append("Medio de llegada.")
    if ins not in ids("insurers", "ins_id"):
        err.append("Seguro médico.")
    if rsn not in ids("reasons", "rsn_id"):
        err.append("Motivo de consulta.")
    if risk not in ids("risks", "risk_id"):
        err.append("Clasificación de riesgo.")
    if dest not in ids("destinations", "dest_id"):
        err.append("Destino en sala de emergencia.")
    if disc not in ids("discharge", "disc_id"):
        err.append("Razón de egreso.")
    otro_ins = (form.get("other_ins_na") or "").strip()
    otro_rsn = (form.get("other_rsn_na") or "").strip()
    if ins is not None and ins >= 98 and not otro_ins:
        err.append("Escriba el nombre del otro seguro.")
    if rsn is not None and rsn >= 98 and not otro_rsn:
        err.append("Escriba el otro motivo de consulta.")

    pri = form.get("diag_pri_cd") or ""
    sec = form.get("diag_sec_cd") or None
    pris = {p["diag_pri_cd"] for p in cat["diag_primary"]}
    secs_de = [s["diag_sec_cd"] for s in cat["diag_secondary"] if s["diag_pri_cd"] == pri]
    if pri not in pris:
        err.append("Diagnóstico primario.")
    elif secs_de and sec not in secs_de:
        err.append("Diagnóstico secundario (este grupo lo exige).")
    elif not secs_de:
        sec = sec if sec and any(s["diag_sec_cd"] == sec for s in cat["diag_secondary"]) else None
    if not cat["diag_secondary"]:
        err.append("Actualice los catálogos del SNS para tener los diagnósticos secundarios.")

    t_lleg, t_ini, t_fin, t_egr = (_dt_form(form.get(k)) for k in
                                   ("arrival", "triage_beg", "triage_end", "discharge"))
    if not all((t_lleg, t_ini, t_fin, t_egr)):
        err.append("Fechas y horas (ingreso, triaje y egreso).")
    else:
        if not (t_lleg <= t_ini <= t_fin):
            err.append("El triaje debe empezar después del ingreso y terminar después de empezar.")
        if t_egr < t_fin:
            err.append("El egreso no puede ser antes del final del triaje.")
        if t_egr - t_fin > timedelta(hours=24):
            err.append("El egreso no puede ser más de 24 horas después del triaje.")
        if t_egr > now_local_naive() + timedelta(minutes=5):
            err.append("El egreso no puede estar en el futuro.")
    if err:
        return None, err

    payload = {
        "rgn_id": hosp.sns_region_id,
        "hosp_id": hosp.sns_hospital_id,
        "p_name": nombre[:200],
        "p_age_yr": edad if periodo != "meses" else 0,
        "p_age_mth": edad if periodo == "meses" else 0,
        "trans_id": trans,
        "ins_id": ins,
        "rsn_id": rsn,
        "arrival_ts": _iso_utc(t_lleg),
        "triage_beg_ts": _iso_utc(t_ini),
        "triage_end_ts": _iso_utc(t_fin),
        "risk_id": risk,
        "diag_pri_cd": pri,
        "diag_sec_cd": sec,
        "dest_id": dest,
        "discharge_ts": _iso_utc(t_egr),
        "disc_id": disc,
    }
    if ins >= 98:
        payload["other_ins_na"] = otro_ins[:100]
    if rsn >= 98:
        payload["other_rsn_na"] = otro_rsn[:100]
    return payload, []


# ======================================================================
#   ENVÍO AUTOMÁTICO
# ======================================================================
def subir_automatico(hosp: Hospital, ahora: bool = False) -> dict:
    """Sube las historias firmadas del hospital desde que se encendió el envío
    automático (con ``ahora``, botón «Subir ahora»: aunque esté apagado), si el
    sistema pudo clasificar su diagnóstico en el CIE-10 del SNS y pasan la
    validación (p. ej. que el egreso ya no sea futuro). Las demás quedan en
    «Por subir» para revisarlas a mano. Reintenta también las pendientes.
    Sólo mira lo firmado en la última semana."""
    from historia_clinica import _audit, _datos

    r = {"subidas": 0, "omitidas": 0, "fallidas": 0}
    if not hosp or (not hosp.sns_automatico_desde and not ahora) or not configurada():
        return r

    pendientes = (SnsEnvio.query.filter(SnsEnvio.estado == "pendiente", SnsEnvio.payload.isnot(None),
                                        SnsEnvio.hospital == hosp.nombre)
                  .order_by(SnsEnvio.id).limit(200).all())
    for env in pendientes:
        ok = _intentar(env)
        db.session.commit()
        if ok:
            r["subidas"] += 1
            continue
        r["fallidas"] += 1
        if env.estado == "pendiente":  # sin conexión: en la próxima vuelta
            return r

    semana = now_local_naive() - timedelta(days=7)
    desde = semana if ahora else max(hosp.sns_automatico_desde or semana, semana)
    cat = catalogos()
    historias = (HistoriaClinica.query
                 .filter(HistoriaClinica.estado == "firmada", HistoriaClinica.hospital == hosp.nombre,
                         HistoriaClinica.firmado_at >= desde)
                 .outerjoin(SnsEnvio, SnsEnvio.historia_id == HistoriaClinica.id)
                 .filter(SnsEnvio.id.is_(None))
                 .order_by(HistoriaClinica.firmado_at.asc()).all())
    for hc in historias:
        v = borrador(hc, _datos(hc), cat)
        meses = int(v.get("p_age_mth") or 0)
        v["edad"], v["edad_periodo"] = (meses, "meses") if meses and not v.get("p_age_yr") else (v.get("p_age_yr"), "anios")
        payload, errores = validar(v, cat, hosp) if v.get("diag_pri_cd") else (None, ["sin diagnóstico"])
        if errores:
            r["omitidas"] += 1
            continue
        env = SnsEnvio(historia_id=hc.id, hospital=hc.hospital, payload=json.dumps(payload, ensure_ascii=False))
        db.session.add(env)
        ok = _intentar(env)
        _audit(hc, "sns_envio", "Subida al SNS (automático)" if ok else f"SNS: {env.estado} — {env.ultimo_error}")
        db.session.commit()
        if ok:
            r["subidas"] += 1
            continue
        r["fallidas"] += 1
        if env.estado == "pendiente":
            break
    return r


@bp.cli.command("enviar")
def enviar_cli():
    """Envío automático al SNS de todos los hospitales que lo tienen encendido.
    Para el cron, cada 30 minutos:  flask --app app sns enviar"""
    for hosp in Hospital.query.filter(Hospital.activo.is_(True), Hospital.sns_automatico_desde.isnot(None)).all():
        with current_app.test_request_context():  # la bitácora lee usuario e IP de la petición
            r = subir_automatico(hosp)
        print(f"{hosp.nombre}: {r['subidas']} subida(s), {r['omitidas']} para revisar a mano, {r['fallidas']} sin subir.")


# ======================================================================
#   VISTAS
# ======================================================================
def _requiere_sns():
    if not P.puede_sns(current_user):
        abort(403)


def _scope():
    return None if current_user.is_admin else current_user.hospital


def _hospital_obj(nombre):
    return Hospital.query.filter_by(nombre=nombre).first() if nombre else None


def _historia(hc_id) -> HistoriaClinica:
    hc = db.session.get(HistoriaClinica, hc_id)
    if not hc:
        abort(404)
    if _scope() and hc.hospital != _scope():
        abort(403)
    if hc.estado != "firmada":
        flash("Sólo se suben historias firmadas por el médico.", "warning")
        abort(redirect(url_for("sns.lista")))
    return hc


def _intentar(env: SnsEnvio) -> bool:
    """Envía un registro ya validado. Devuelve True si quedó subido."""
    env.intentos = (env.intentos or 0) + 1
    env.updated_at = now_local_naive()
    try:
        enviar_registro(json.loads(env.payload))
    except SnsError as e:
        env.ultimo_error = str(e)[:500]
        env.estado = {"rechazo": "error", "dudoso": "verificar"}.get(e.tipo, "pendiente")
        return False
    env.estado = "enviado"
    env.enviado_at = now_local_naive()
    env.ultimo_error = None
    return True


@bp.route("/")
@login_required
def lista():
    _requiere_sns()
    vista = request.args.get("ver", "por_subir")
    q = HistoriaClinica.query.filter(HistoriaClinica.estado == "firmada")
    if _scope():
        q = q.filter(HistoriaClinica.hospital == _scope())
    q = q.outerjoin(SnsEnvio, SnsEnvio.historia_id == HistoriaClinica.id)
    subidas = SnsEnvio.estado.in_(("enviado", "manual"))
    conteo_por_subir = q.filter(db.or_(SnsEnvio.id.is_(None), db.not_(subidas))).count()
    conteo_pend = q.filter(SnsEnvio.estado == "pendiente").count()
    if vista == "subidas":
        q = q.filter(subidas).order_by(SnsEnvio.enviado_at.desc(), HistoriaClinica.firmado_at.desc())
    else:
        q = q.filter(db.or_(SnsEnvio.id.is_(None), db.not_(subidas))).order_by(HistoriaClinica.firmado_at.asc())
    filas = q.add_entity(SnsEnvio).limit(300).all()
    hosp = _hospital_obj(request.args.get("hospital") if current_user.is_admin and request.args.get("hospital") else current_user.hospital)
    return render_template(
        "sns_lista.html",
        filas=filas,
        vista=vista,
        conteo_por_subir=conteo_por_subir,
        conteo_pend=conteo_pend,
        ESTADOS=ESTADOS,
        configurada=configurada(),
        hosp=hosp,
        puede_configurar=P.puede_configurar_sns(current_user),
        cat_actualizado=catalogos().get("_actualizado"),
        hospitales=[h.nombre for h in Hospital.query.filter_by(activo=True).order_by(Hospital.nombre)]
        if current_user.is_admin else [],
    )


@bp.route("/<int:hc_id>", methods=["GET", "POST"])
@login_required
def revisar(hc_id):
    _requiere_sns()
    hc = _historia(hc_id)
    from historia_clinica import _datos, _audit, PRIORIDADES, DESTINOS, VIAS_LLEGADA, MOTIVOS

    d = _datos(hc)
    cat = catalogos()
    env = SnsEnvio.query.filter_by(historia_id=hc.id).first()
    hosp = _hospital_obj(hc.hospital)

    if request.method == "POST":
        if env and env.estado in ("enviado", "manual"):
            flash("Esta historia ya está subida al SNS.", "info")
            return redirect(url_for("sns.lista"))
        accion = request.form.get("accion", "enviar")
        if accion == "manual":
            env = env or SnsEnvio(historia_id=hc.id, hospital=hc.hospital)
            env.estado, env.enviado_at = "manual", now_local_naive()
            env.revisado_por_id, env.revisado_at = current_user.id, now_local_naive()
            db.session.add(env)
            _audit(hc, "sns_manual", "Marcada como subida a mano al SNS")
            db.session.commit()
            flash("Marcada como subida a mano.", "success")
            return redirect(url_for("sns.lista"))

        payload, errores = validar(request.form, cat, hosp)
        if errores:
            for e in errores:
                flash(e, "danger")
            valores = dict(request.form)
            valores["diag_candidatos"] = sugerir_diagnostico(d.get("diagnosticos") or "", cat)["candidatos"]
            return _render_revisar(hc, d, cat, env, hosp, valores)
        env = env or SnsEnvio(historia_id=hc.id, hospital=hc.hospital)
        env.payload = json.dumps(payload, ensure_ascii=False)
        env.revisado_por_id, env.revisado_at = current_user.id, now_local_naive()
        db.session.add(env)
        ok = _intentar(env)
        _audit(hc, "sns_envio", "Subida al SNS" if ok else f"SNS: {env.estado} — {env.ultimo_error}")
        db.session.commit()
        if ok:
            flash(f"Historia de {hc.paciente_nombre} subida al SNS.", "success")
            sig = _siguiente(hc)
            return redirect(url_for("sns.revisar", hc_id=sig) if sig else url_for("sns.lista"))
        if env.estado == "pendiente":
            flash("No hubo conexión con el SNS. Quedó PENDIENTE con los datos ya validados; "
                  "use «Reintentar pendientes» más tarde.", "warning")
        elif env.estado == "verificar":
            flash("El SNS no respondió a tiempo: puede que sí la haya recibido. Revise en "
                  "«Pendientes de egreso» del SNS antes de reenviar.", "warning")
        else:
            flash(f"El SNS rechazó el registro: {env.ultimo_error}", "danger")
        return redirect(url_for("sns.lista"))

    valores = None
    if env and env.payload:
        valores = _valores_de_payload(json.loads(env.payload), cat)
        valores["diag_candidatos"] = sugerir_diagnostico(d.get("diagnosticos") or "", cat)["candidatos"]
    return _render_revisar(hc, d, cat, env, hosp, valores or borrador(hc, d, cat))


def _siguiente(hc):
    q = (HistoriaClinica.query.filter(HistoriaClinica.estado == "firmada",
                                      HistoriaClinica.hospital == hc.hospital,
                                      HistoriaClinica.id != hc.id)
         .outerjoin(SnsEnvio, SnsEnvio.historia_id == HistoriaClinica.id)
         .filter(SnsEnvio.id.is_(None))
         .order_by(HistoriaClinica.firmado_at.asc()).first())
    return q.id if q else None


def _valores_de_payload(p: dict, cat: dict) -> dict:
    def local(v):
        try:
            dt = datetime.strptime(v[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            return dt.astimezone(TZ_LOCAL).strftime("%Y-%m-%dT%H:%M")
        except (TypeError, ValueError):
            return ""
    return {
        **p,
        "arrival": local(p.get("arrival_ts")), "triage_beg": local(p.get("triage_beg_ts")),
        "triage_end": local(p.get("triage_end_ts")), "discharge": local(p.get("discharge_ts")),
    }


def _render_revisar(hc, d, cat, env, hosp, v):
    from historia_clinica import PRIORIDADES, DESTINOS, VIAS_LLEGADA, MOTIVOS

    if "edad" not in v:
        meses = int(v.get("p_age_mth") or 0)
        v["edad"], v["edad_periodo"] = (meses, "meses") if meses and not v.get("p_age_yr") else (v.get("p_age_yr"), "anios")
    etiqueta = lambda lista, k: dict(lista).get(k, k or "—")  # noqa: E731
    resumen = {
        "Vía de llegada": etiqueta(VIAS_LLEGADA, d.get("via_llegada")),
        "Aseguradora": d.get("aseguradora") or "—",
        "Motivos": ", ".join(etiqueta(MOTIVOS, m) for m in d.get("motivos") or []) or d.get("motivo_otro") or "—",
        "Prioridad": (PRIORIDADES.get(hc.prioridad) or {}).get("nombre", "—"),
        "Destino": etiqueta(DESTINOS, d.get("destino")),
    }
    return render_template(
        "sns_revisar.html", hc=hc, d=d, cat=cat, env=env, hosp=hosp, v=v,
        resumen=resumen, ESTADOS=ESTADOS, ia=IA.configurada(), configurada=configurada(),
    )


@bp.route("/<int:hc_id>/diagnostico_ia", methods=["POST"])
@login_required
def diagnostico_ia(hc_id):
    _requiere_sns()
    hc = _historia(hc_id)
    from historia_clinica import _datos

    d = _datos(hc)
    r = sugerir_diagnostico_ia(d.get("diagnosticos") or "", d, catalogos())
    if not r:
        return jsonify(ok=False, error="La IA no pudo sugerir un diagnóstico."), 200
    return jsonify(ok=True, **r)


@bp.route("/subir_ahora", methods=["POST"])
@login_required
def subir_ahora():
    """Botón «Subir ahora»: lo mismo que el envío automático, en este momento."""
    _requiere_sns()
    if not configurada():
        flash("La clave del SNS aún no está configurada en el servidor.", "warning")
        return redirect(url_for("sns.lista"))
    nombre = request.form.get("hospital") if current_user.is_admin else current_user.hospital
    hosp = _hospital_obj(nombre)
    if not hosp:
        flash("Seleccione un hospital.", "danger")
        return redirect(url_for("sns.lista"))
    r = subir_automatico(hosp, ahora=True)
    texto = f"{r['subidas']} historia(s) subidas al SNS"
    if r["omitidas"]:
        texto += f"; {r['omitidas']} quedan para revisar a mano (sin diagnóstico clasificable o con datos por corregir)"
    if r["fallidas"]:
        texto += f"; {r['fallidas']} no se pudieron subir (vea su estado)"
    flash(texto + ".", "warning" if r["fallidas"] else "success")
    return redirect(url_for("sns.lista"))


@bp.route("/reintentar", methods=["POST"])
@login_required
def reintentar():
    _requiere_sns()
    q = SnsEnvio.query.filter(SnsEnvio.estado == "pendiente", SnsEnvio.payload.isnot(None))
    if _scope():
        q = q.filter(SnsEnvio.hospital == _scope())
    subidas, quedan = 0, 0
    for env in q.order_by(SnsEnvio.id).limit(200).all():
        if _intentar(env):
            subidas += 1
        else:
            quedan += 1
            if env.estado == "pendiente":  # sin conexión: no insistir con el resto
                db.session.commit()
                break
        db.session.commit()
    if subidas:
        flash(f"{subidas} historia(s) subidas al SNS.", "success")
    if quedan:
        flash("La plataforma del SNS sigue sin responder; las demás quedan pendientes.", "warning")
    if not subidas and not quedan:
        flash("No hay envíos pendientes.", "info")
    return redirect(url_for("sns.lista"))


@bp.route("/<int:hc_id>/confirmar", methods=["POST"])
@login_required
def confirmar(hc_id):
    """Para el estado 'verificar': el usuario comprobó en el SNS si llegó."""
    _requiere_sns()
    hc = _historia(hc_id)
    env = SnsEnvio.query.filter_by(historia_id=hc.id).first_or_404()
    if request.form.get("llego") == "si":
        env.estado, env.enviado_at, env.ultimo_error = "enviado", env.enviado_at or now_local_naive(), None
        flash("Confirmada como subida.", "success")
    else:
        env.estado = "pendiente"
        flash("Quedó pendiente para reenviar.", "info")
    env.updated_at = now_local_naive()
    db.session.commit()
    return redirect(url_for("sns.lista"))


@bp.route("/catalogos", methods=["POST"])
@login_required
def actualizar_catalogos():
    _requiere_sns()
    try:
        datos = descargar_catalogos()
        flash(f"Catálogos del SNS actualizados ({len(datos['diag_secondary'])} diagnósticos secundarios).", "success")
    except SnsError as e:
        flash(str(e), "danger")
    return redirect(url_for("sns.lista"))


@bp.route("/configurar", methods=["POST"])
@login_required
def configurar():
    if not P.puede_configurar_sns(current_user):
        abort(403)
    nombre = request.form.get("hospital") if current_user.is_admin else current_user.hospital
    hosp = _hospital_obj(nombre)
    if not hosp:
        flash("Seleccione un hospital.", "danger")
        return redirect(url_for("sns.lista"))
    try:
        hosp.sns_region_id = int(request.form.get("sns_region_id"))
        hosp.sns_hospital_id = int(request.form.get("sns_hospital_id"))
    except (TypeError, ValueError):
        flash("La región y el hospital del SNS deben ser números (p. ej. 5 y 191).", "danger")
        return redirect(url_for("sns.lista"))
    # Al encender el envío automático se anota la hora: sólo se suben solas las firmadas desde entonces.
    if request.form.get("automatico"):
        hosp.sns_automatico_desde = hosp.sns_automatico_desde or now_local_naive()
    else:
        hosp.sns_automatico_desde = None
    db.session.commit()
    flash("Configuración del SNS guardada.", "success")
    return redirect(url_for("sns.lista"))


# ======================================================================
#   TABLERO (lo que ya se subió al SNS)
# ======================================================================
COLOR_RIESGO = {1: "#3b82f6", 2: "#22c55e", 3: "#eab308", 4: "#f97316", 5: "#ef4444"}


def _ts_local(s):
    """'2026-12-04T12:10:00.000Z' (UTC) → datetime local sin zona."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(TZ_LOCAL).replace(tzinfo=None) if dt.tzinfo else dt


def _minutos(a, b):
    return (b - a).total_seconds() / 60 if a and b and b >= a else None


def _barras(conteo: dict, nombres: dict, top: int | None = None, colores: dict | None = None,
            orden: list | None = None) -> list:
    filas = ([(k, conteo[k]) for k in orden if conteo.get(k)] if orden
             else sorted(conteo.items(), key=lambda kv: -kv[1]))
    if top:
        filas = filas[:top]
    mayor = max((n for _, n in filas), default=0) or 1
    return [{"nombre": nombres.get(k, str(k)), "n": n, "pct": round(n * 100 / mayor),
             "color": (colores or {}).get(k)} for k, n in filas]


def resumen_tablero(payloads: list, cat: dict, desde, hasta) -> dict:
    """Indicadores de lo subido entre ``desde`` y ``hasta`` (fechas, por la llegada)."""
    from collections import Counter

    def nombres(clave, id_, na):
        return {x[id_]: x[na] for x in cat.get(clave) or []}

    otros = {98: "Otro motivo", 99: "Otro motivo"}
    filas = []
    for p in payloads:
        lleg = _ts_local(p.get("arrival_ts"))
        if lleg and desde <= lleg.date() <= hasta:
            filas.append((p, lleg))

    por_dia = Counter(l.date() for _, l in filas)
    dias = (hasta - desde).days + 1
    serie = [desde + timedelta(days=i) for i in range(dias)]
    mayor_dia = max(por_dia.values(), default=0) or 1

    def prom(vals):
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    a_triaje = prom(_minutos(l, _ts_local(p.get("triage_beg_ts"))) for p, l in filas)
    triaje = prom(_minutos(_ts_local(p.get("triage_beg_ts")), _ts_local(p.get("triage_end_ts"))) for p, _ in filas)
    estancia = prom(_minutos(l, _ts_local(p.get("discharge_ts"))) for p, l in filas)

    motivos = Counter()
    for p, _ in filas:
        motivos[99 if p.get("rsn_id") in (98, 99) else p.get("rsn_id")] += 1

    return {
        "total": len(filas),
        "por_dia_prom": round(len(filas) / dias, 1) if dias else 0,
        "a_triaje": a_triaje,
        "triaje": triaje,
        "estancia": estancia,
        "dias": [{"fecha": d, "n": por_dia.get(d, 0), "pct": round(por_dia.get(d, 0) * 100 / mayor_dia)} for d in serie],
        "riesgo": _barras(Counter(p.get("risk_id") for p, _ in filas), nombres("risks", "risk_id", "risk_na"),
                          colores=COLOR_RIESGO, orden=[5, 4, 3, 2, 1]),
        "destino": _barras(Counter(p.get("dest_id") for p, _ in filas), nombres("destinations", "dest_id", "dest_na")),
        "egreso": _barras(Counter(p.get("disc_id") for p, _ in filas), nombres("discharge", "disc_id", "disc_na")),
        "llegada": _barras(Counter(p.get("trans_id") for p, _ in filas), nombres("transportation", "trans_id", "trans_ty")),
        "motivo": _barras(motivos, {**nombres("reasons", "rsn_id", "rsn_na"), **otros}, top=10),
        "diagnostico": _barras(Counter(p.get("diag_pri_cd") for p, _ in filas if p.get("diag_pri_cd")),
                               {k: f"{k} · {v}" for k, v in nombres("diag_primary", "diag_pri_cd", "diag_pri_na").items()},
                               top=10),
        "seguro": _barras(Counter(p.get("ins_id") for p, _ in filas), nombres("insurers", "ins_id", "ins_na"), top=8),
    }


@bp.route("/tablero")
@login_required
def tablero():
    _requiere_sns()
    hoy = now_local_naive().date()
    try:
        dias = max(1, min(int(request.args.get("dias", 60)), 366))
    except ValueError:
        dias = 60
    desde, hasta = hoy - timedelta(days=dias - 1), hoy
    nombre = (request.args.get("hospital") or None) if current_user.is_admin else current_user.hospital
    q = SnsEnvio.query.filter(SnsEnvio.estado.in_(("enviado", "manual")), SnsEnvio.payload.isnot(None))
    if nombre:
        q = q.filter(SnsEnvio.hospital == nombre)
    payloads = []
    for (texto,) in q.with_entities(SnsEnvio.payload).all():
        try:
            payloads.append(json.loads(texto))
        except (TypeError, ValueError):
            continue
    return render_template(
        "sns_tablero.html",
        t=resumen_tablero(payloads, catalogos(), desde, hasta),
        dias=dias, desde=desde, hasta=hasta, hospital=nombre,
        hospitales=[h.nombre for h in Hospital.query.filter_by(activo=True).order_by(Hospital.nombre)]
        if current_user.is_admin else [],
    )
