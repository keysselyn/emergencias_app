"""
ia_asistente.py

Asistente de IA para la Historia Clínica de Emergencia.

- Usa cualquier API compatible con OpenAI (/chat/completions). Por defecto Groq,
  cuyo plan gratuito no usa los datos para entrenar. Se configura en .env:

      IA_API_KEY=gsk_...                                  (obligatorio para activar)
      IA_BASE_URL=https://api.groq.com/openai/v1          (opcional)
      IA_MODEL=qwen/qwen3.8-27b                           (opcional)

- Sin dependencias nuevas: usa urllib de la biblioteca estándar.
- PRIVACIDAD: sólo se envían datos clínicos. Nunca nombre, apodo, cédula, NSS,
  dirección, teléfono, expediente ni datos del acompañante (ver _contexto_clinico).
- Todo lo que devuelve es una SUGERENCIA: el médico la revisa y decide si la usa.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

BASE_URL = os.getenv("IA_BASE_URL", "https://api.groq.com/openai/v1").rstrip("/")
MODELO = os.getenv("IA_MODEL", "qwen/qwen3.8-27b")
TIMEOUT = int(os.getenv("IA_TIMEOUT", "40"))


class IAError(Exception):
    """Error presentable al médico."""


def configurada() -> bool:
    return bool(os.getenv("IA_API_KEY", "").strip())


def proveedor() -> str:
    host = re.sub(r"^https?://", "", BASE_URL).split("/")[0]
    return f"{host} · {MODELO}"


# ----------------------------------------------------------------------
#   Contexto clínico anonimizado
# ----------------------------------------------------------------------
CAMPOS_IDENTIFICADORES = ("nombre", "apodo", "documento", "nss", "telefono", "direccion",
                           "acompanante", "acomp_telefono", "acomp_direccion", "paramedico")
CAMPOS_TEXTO_LIBRE = ("hea", "antecedentes", "motivo_otro", "origen_otro")


def _anonimizar(texto: str, d: dict) -> str:
    """Quita de un texto libre el nombre, apodo, cédula, teléfono, etc. del paciente
    por si el médico los escribió en sus notas."""
    if not texto:
        return texto
    piezas, numeros = set(), set()
    for k in CAMPOS_IDENTIFICADORES:
        v = (d.get(k) or "").strip()
        if not v:
            continue
        piezas.add(v)
        if k in ("nombre", "apodo", "acompanante", "paramedico"):
            piezas.update(p for p in v.split() if len(p) >= 3)
        if k in ("documento", "nss", "telefono", "acomp_telefono"):
            solo = re.sub(r"\D", "", v)
            if len(solo) >= 5:
                numeros.add(solo)
    # Números (cédula, teléfono...) aunque se escriban con guiones, puntos o espacios
    for n in sorted(numeros, key=len, reverse=True):
        patron = r"(?<!\d)" + r"[\s.\-]?".join(n) + r"(?!\d)"
        texto = re.sub(patron, "[dato omitido]", texto)
    for p in sorted(piezas, key=len, reverse=True):
        texto = re.sub(r"(?<!\w)" + re.escape(p) + r"(?!\w)", "[dato omitido]", texto, flags=re.I)
    return texto


def _contexto_clinico(d: dict, catalogos: dict) -> str:
    """Resume SÓLO datos clínicos (sin identificadores) para enviar al modelo."""
    d = dict(d)
    for k in CAMPOS_TEXTO_LIBRE + tuple(k for k, _, _ in catalogos["EXAMEN_FISICO"]):
        if isinstance(d.get(k), str):
            d[k] = _anonimizar(d[k], d)
    motivos = dict(catalogos["MOTIVOS"])
    origenes = dict(catalogos["ORIGENES"])
    lineas = []

    sexo = {"M": "masculino", "F": "femenino"}.get(d.get("sexo"), "no indicado")
    edad = (d.get("edad") or "").strip()
    lineas.append(f"Paciente {sexo}, edad: {edad + ' años' if edad else 'no indicada'}.")
    if d.get("peso"):
        lineas.append(f"Peso: {d['peso']} kg.")
    if d.get("alergico"):
        lineas.append(f"Alergias: {d['alergico']}.")
    if d.get("prioridad_label"):
        lineas.append(f"Triaje: prioridad {d['prioridad_label']}.")

    mot = [motivos.get(m, m) for m in d.get("motivos") or []]
    if d.get("motivo_otro"):
        mot.append(d["motivo_otro"])
    if mot:
        lineas.append("Motivos de consulta: " + ", ".join(mot) + ".")
    if d.get("hea"):
        lineas.append("Notas del médico sobre la enfermedad actual: " + d["hea"])
    if d.get("antecedentes"):
        lineas.append("Antecedentes: " + d["antecedentes"])
    obst = [f"{k.upper()}{d.get('obst_' + k)}" for k in ("g", "p", "a", "c") if d.get("obst_" + k)]
    if obst or d.get("obst_fum"):
        lineas.append("Obstétricos: " + " ".join(obst) + (f" FUM {d['obst_fum']}" if d.get("obst_fum") else ""))
    org = [origenes.get(o, o) for o in d.get("origen") or []]
    if d.get("origen_otro"):
        org.append(d["origen_otro"])
    if org:
        lineas.append("Origen: " + ", ".join(org) + ".")

    sv = []
    if d.get("ta_sis"):
        sv.append(f"TA {d['ta_sis']}/{d.get('ta_dia') or '?'} mmHg")
    for k, et, u in (("fc", "FC", "lpm"), ("fr", "FR", "rpm"), ("pulso", "Pulso", ""),
                     ("sao2", "SaO2", "%"), ("temp", "Temp", "°C"), ("fcf", "FCF", "")):
        if d.get(k):
            sv.append(f"{et} {d[k]}{(' ' + u) if u else ''}")
    try:
        gcs = int(d.get("gcs_o")) + int(d.get("gcs_v")) + int(d.get("gcs_m"))
        sv.append(f"Glasgow {gcs}/15")
    except (TypeError, ValueError):
        pass
    if sv:
        lineas.append("Signos vitales: " + ", ".join(sv) + ".")

    ex = [f"{et}: {d[k]}" for k, et, _ in catalogos["EXAMEN_FISICO"] if d.get(k)]
    if ex:
        lineas.append("Examen físico: " + " | ".join(ex))
    return "\n".join(lineas)


# ----------------------------------------------------------------------
#   Llamada al proveedor
# ----------------------------------------------------------------------
SISTEMA = (
    "Eres un asistente clínico para médicos de la sala de emergencias de un hospital "
    "público de la República Dominicana. Escribes en español médico formal y conciso. "
    "Tus respuestas son apoyo a la decisión: el médico tratante revisa y decide. "
    "Nunca inventes datos del paciente que no estén en la información recibida."
)


def _chat(mensajes: list, max_tokens: int = 900, json_mode: bool = False) -> str:
    clave = os.getenv("IA_API_KEY", "").strip()
    if not clave:
        raise IAError("El asistente de IA no está configurado (falta IA_API_KEY).")
    cuerpo = {"model": MODELO, "messages": mensajes, "temperature": 0.2, "max_tokens": max_tokens}
    if json_mode:
        cuerpo["response_format"] = {"type": "json_object"}
    req = urllib.request.Request(
        f"{BASE_URL}/chat/completions",
        data=json.dumps(cuerpo).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {clave}",
            "Content-Type": "application/json",
            "User-Agent": "emergencias-app",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise IAError("Se alcanzó el límite gratuito del asistente. Intente en un minuto.")
        if e.code in (401, 403):
            raise IAError("La clave del asistente de IA no es válida.")
        if e.code == 400 and json_mode:
            return _chat(mensajes, max_tokens, json_mode=False)  # modelo sin modo JSON
        raise IAError(f"El servicio de IA respondió con error {e.code}.")
    except (urllib.error.URLError, TimeoutError, OSError):
        raise IAError("No se pudo conectar con el servicio de IA. Intente de nuevo.")
    try:
        texto = data["choices"][0]["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        raise IAError("Respuesta inesperada del servicio de IA.")
    # Algunos modelos incluyen su razonamiento interno entre <think>...</think>
    texto = re.sub(r"<think>.*?</think>", "", texto, flags=re.S | re.I).strip()
    if not texto:
        raise IAError("La IA no devolvió texto. Intente de nuevo.")
    return texto


# ----------------------------------------------------------------------
#   Funciones del asistente
# ----------------------------------------------------------------------
def redactar_hea(d: dict, catalogos: dict) -> str:
    """Convierte las notas breves del médico en una HEA formal."""
    ctx = _contexto_clinico(d, catalogos)
    if not (d.get("hea") or d.get("motivos") or d.get("motivo_otro")):
        raise IAError("Escriba primero unas notas breves en la historia o marque los motivos.")
    texto = _chat([
        {"role": "system", "content": SISTEMA},
        {"role": "user", "content": (
            "Redacta la HISTORIA DE LA ENFERMEDAD ACTUAL para la historia clínica de emergencia, "
            "en un solo párrafo de 3 a 6 oraciones, en tercera persona "
            "(\"Paciente ... que acude por ...\"). Incluye inicio, evolución, características y "
            "síntomas acompañantes SÓLO si aparecen en los datos. No agregues diagnósticos, "
            "tratamiento, signos vitales ni examen físico. No uses viñetas ni títulos. "
            "Devuelve únicamente el párrafo.\n\nDATOS:\n" + ctx
        )},
    ], max_tokens=500)
    return re.sub(r"^\s*(historia de la enfermedad actual|hea)\s*:\s*", "", texto, flags=re.I).strip()


def sugerir(d: dict, catalogos: dict) -> dict:
    """Diagnósticos diferenciales, estudios y manejo inicial sugeridos."""
    ctx = _contexto_clinico(d, catalogos)
    labs = ", ".join(k for k, _ in catalogos["LABS"])
    imgs = ", ".join(k for k, _ in catalogos["IMAGENES"])
    texto = _chat([
        {"role": "system", "content": SISTEMA},
        {"role": "user", "content": (
            "Con los datos del paciente, sugiere el abordaje inicial en emergencia. "
            "Responde SÓLO un objeto JSON con estas claves:\n"
            '{"diagnosticos": ["diagnóstico presuntivo más probable", "diferencial", ...] (máx. 4),\n'
            ' "laboratorios": [claves], "imagenes": [claves],\n'
            ' "manejo": ["medida o medicamento con dosis, vía y frecuencia para adulto", ...] (máx. 6),\n'
            ' "alertas": ["signos de alarma, contraindicaciones o interacciones relevantes", ...]}\n'
            f"Claves válidas de laboratorios: {labs}.\nClaves válidas de imágenes: {imgs}.\n"
            "Reglas: usa nombres genéricos de medicamentos; respeta las alergias indicadas; si es "
            "menor de 18 años calcula por kg sólo si hay peso y dilo; si puede estar embarazada, "
            "considéralo. No inventes datos.\n\nDATOS:\n" + ctx
        )},
    ], max_tokens=900, json_mode=True)
    m = re.search(r"\{.*\}", texto, re.S)
    try:
        res = json.loads(m.group(0) if m else texto)
    except (ValueError, AttributeError):
        raise IAError("La IA no devolvió sugerencias legibles. Intente de nuevo.")

    def lista(k, n):
        v = res.get(k) or []
        return [str(x).strip() for x in v if str(x).strip()][:n] if isinstance(v, list) else []

    validos_lab = {k for k, _ in catalogos["LABS"]}
    validos_img = {k for k, _ in catalogos["IMAGENES"]}
    return {
        "diagnosticos": lista("diagnosticos", 4),
        "laboratorios": [x for x in lista("laboratorios", 22) if x in validos_lab],
        "imagenes": [x for x in lista("imagenes", 4) if x in validos_img],
        "manejo": lista("manejo", 6),
        "alertas": lista("alertas", 5),
    }


def guia_examen(d: dict, catalogos: dict) -> dict:
    """Qué buscar y describir en cada sistema relevante para ESTE paciente.
    Es una guía para el médico; no son hallazgos y no se insertan en la historia."""
    if not (d.get("motivos") or d.get("motivo_otro") or d.get("hea")):
        raise IAError("Marque el motivo de consulta o escriba la historia primero.")
    sistemas = {k: et for k, et, _ in catalogos["EXAMEN_FISICO"]}
    lista_sist = "\n".join(f"- {k}: {et}" for k, et in sistemas.items())
    texto = _chat([
        {"role": "system", "content": SISTEMA},
        {"role": "user", "content": (
            "Para este paciente de emergencia, indica qué debe buscar y describir el médico en el "
            "examen físico, SÓLO en los sistemas relevantes para el caso (entre 3 y 7). Para cada "
            "sistema escribe una frase corta con los signos específicos a explorar (no hallazgos "
            "inventados, no diagnósticos). Responde SÓLO un objeto JSON cuyas claves sean las del "
            "listado y cuyo valor sea esa frase.\nSistemas disponibles:\n" + lista_sist +
            "\n\nDATOS:\n" + _contexto_clinico(d, catalogos)
        )},
    ], max_tokens=700, json_mode=True)
    m = re.search(r"\{.*\}", texto, re.S)
    try:
        res = json.loads(m.group(0) if m else texto)
    except (ValueError, AttributeError):
        raise IAError("La IA no devolvió una guía legible. Intente de nuevo.")
    if isinstance(res.get("guia"), dict):
        res = res["guia"]
    guia = {}
    for k, v in res.items():
        if k in sistemas and isinstance(v, str) and v.strip():
            guia[k] = v.strip()[:240]
        if len(guia) >= 7:
            break
    if not guia:
        raise IAError("La IA no devolvió una guía utilizable. Intente de nuevo.")
    return guia


def completar_examen(d: dict, catalogos: dict, vacios: list) -> dict:
    """Corrección por auditoría/gerencia: redacta el examen físico SÓLO de los
    sistemas vacíos, a partir de lo que el médico ya documentó (motivo, notas,
    signos vitales, otros sistemas y diagnóstico). Lo que no esté respaldado
    por esos datos se describe como normal acorde a la edad y el sexo; la IA no
    debe inventar hallazgos patológicos. Quien corrige revisa antes de guardar."""
    if not (d.get("motivos") or d.get("motivo_otro") or d.get("hea") or d.get("diagnosticos")):
        raise IAError("La historia no tiene motivo, notas ni diagnóstico en que basar el examen.")
    sistemas = {k: (et, normal) for k, et, normal in catalogos["EXAMEN_FISICO"] if k in vacios}
    if not sistemas:
        raise IAError("No hay sistemas vacíos en el examen físico.")
    lista = "\n".join(f"- {k}: {et} (redacción normal de referencia: {normal})"
                      for k, (et, normal) in sistemas.items())
    extra = ""
    if d.get("diagnosticos"):
        extra = "\nDiagnóstico del médico: " + _anonimizar(str(d["diagnosticos"]), d)
    texto = _chat([
        {"role": "system", "content": SISTEMA},
        {"role": "user", "content": (
            "Completa el examen físico de esta historia de emergencia SÓLO para los sistemas del "
            "listado (están vacíos). Reglas: 1) usa únicamente lo documentado abajo (signos vitales, "
            "notas, otros sistemas, diagnóstico); 2) si un hallazgo anormal no está documentado, NO "
            "lo inventes: describe el sistema como normal acorde a la edad y el sexo, adaptando la "
            "redacción de referencia; 3) si los datos documentados indican una alteración en ese "
            "sistema (por ejemplo, signos vitales alterados), descríbela tal como está documentada; "
            "4) frases cortas, español médico formal. Responde SÓLO un objeto JSON cuyas claves sean "
            "las del listado y cuyo valor sea el texto del examen.\nSistemas a completar:\n" + lista +
            "\n\nDATOS DOCUMENTADOS:\n" + _contexto_clinico(d, catalogos) + extra
        )},
    ], max_tokens=1400, json_mode=True)
    m = re.search(r"\{.*\}", texto, re.S)
    try:
        res = json.loads(m.group(0) if m else texto)
    except (ValueError, AttributeError):
        raise IAError("La IA no devolvió un examen legible. Intente de nuevo.")
    if isinstance(res.get("examen"), dict):
        res = res["examen"]
    out = {k: v.strip()[:600] for k, v in res.items() if k in sistemas and isinstance(v, str) and v.strip()}
    if not out:
        raise IAError("La IA no devolvió un examen utilizable. Intente de nuevo.")
    return out
