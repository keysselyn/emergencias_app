"""
historia_clinica.py

Historia Clínica Sala de Emergencia — formulario SNS DEM-FOCEAS-001.

Flujo:
  1. Admisión registra información general, triaje y datos personales  -> estado "espera"
  2. El médico ve la cola ordenada por prioridad de triaje, abre al paciente
     (estado "atencion"), llena lo patológico y autocompleta lo normal.
  3. El médico firma con su usuario + contraseña (estado "firmada"):
     el contenido queda sellado con un hash SHA-256 y ya no se puede editar.
  4. Se imprime el formulario dibujado desde cero (hc_formato.py), idéntico al
     estándar del SNS, con los logos de hospital y regional configurables.

Todo cambio queda en la bitácora HistoriaClinicaAudit.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, date, timedelta
from functools import wraps
from io import BytesIO

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import current_user, login_required

import ia_asistente as IA
import permisos as P
from models import (
    db,
    GuardiaSustitucion,
    HistoriaClinica,
    HistoriaClinicaAudit,
    HistoriaClinicaComentario,
    HistoriaClinicaVersion,
    User,
    now_local_naive,
)

bp = Blueprint("hc", __name__, url_prefix="/hc")

FORM_CODE = "DEM-FOCEAS-001"

# ======================================================================
#   CATÁLOGOS (mismo orden y texto que el formulario impreso)
# ======================================================================
PRIORIDADES = {
    1: {"label": "I", "nombre": "Resucitación", "color": "#e4191b", "texto": "#fff"},
    2: {"label": "II", "nombre": "Emergencia", "color": "#f9a800", "texto": "#000"},
    3: {"label": "III", "nombre": "Urgencia", "color": "#f5ec00", "texto": "#000"},
    4: {"label": "IV", "nombre": "Urgencia menor", "color": "#00a650", "texto": "#fff"},
    5: {"label": "V", "nombre": "Sin urgencia", "color": "#00b0f0", "texto": "#000"},
}

VIAS_LLEGADA = [
    ("medios_propios", "Medios propios"),
    ("911", "9-1-1"),
    ("crue", "CRUE"),
    ("privada", "Privada"),
    ("ambulancia", "Ambulancia No."),
]

# Filas del formulario (3 filas x 6 columnas)
MOTIVOS = [
    ("cefalea", "Cefalea"), ("tos", "Tos"), ("palpitaciones", "Palpitaciones"),
    ("hematemesis", "Hematemesis"), ("disuria", "Disuria"), ("melena", "Melena"),
    ("mareos", "Mareos"), ("epistaxis", "Epistaxis"), ("nauseas", "Nauseas"),
    ("dolor_toracico", "Dolor torácico"), ("hematuria", "Hematuria"),
    ("herida", "Herida de arma blanca o arma de fuego"),
    ("fiebre", "Fiebre"), ("disnea", "Disnea"), ("vomitos", "Vómitos"),
    ("dolor_abdominal", "Dolor abdominal"), ("diarrea", "Diarrea"), ("otro", "Otro"),
]

ORIGENES = [
    ("enfermedad_general", "Enfermedad general"),
    ("embarazo", "Embarazo"),
    ("enfermedad_profesional", "Enfermedad Profesional"),
    ("violencia", "Violencia Intrafamiliar"),
    ("accidente_transito", "Accidente de tránsito"),
    ("accidente_laboral", "Accidente Laboral"),
]

LABS = [
    ("hemograma", "Hemograma"), ("glicemia", "Glicemia"), ("urea", "Urea"),
    ("creatinina", "Creatinina"), ("ex_orina", "Ex Orina"), ("tgo", "TGO"), ("tgp", "TGP"),
    ("troponinas", "Troponinas"), ("ck", "CK"), ("cpk_mb", "CPK - MB"), ("tp", "TP"),
    ("tpt", "TPT"), ("inr", "INR"), ("gases", "Gases arteriales"),
    ("sodio", "Sodio"), ("potasio", "Potasio"), ("cloro", "Cloro"), ("bhcg", "BHCG"),
    ("amilasa", "Amilasa"), ("lipasa", "Lipasa"), ("coprologico", "Coprologico"),
    ("tipificacion", "Tipificacion"),
]

IMAGENES = [("ekg", "EKG"), ("rx", "Rayos X"), ("sonografia", "Sonografía"), ("tac", "TAC")]

PROCEDIMIENTOS = [
    ("sutura", "Sutura"), ("inmovilizacion", "Inmovilización"),
    ("reanimacion", "Reanimación"), ("nebulizacion", "Nebulización"),
    ("observacion", "Observación"),
]

DESTINOS = [
    ("admitido", "Admitido"), ("fallecido", "Fallecido"), ("fuga", "Fuga"),
    ("alta", "Alta"), ("alta_peticion", "Alta a Petición"), ("referido", "Referido a:"),
]

# Examen físico: (clave, etiqueta, texto normal sugerido)
# Los textos "normales" sólo se aplican cuando el médico pulsa "Normal" o
# "Autocompletar normales"; quedan visibles y editables antes de firmar.
EXAMEN_FISICO = [
    ("ex_aspecto", "Aspecto General",
     "Paciente consciente, orientado en tiempo, espacio y persona, hidratado, "
     "en buen estado general."),
    ("ex_cabeza", "Cabeza",
     "Normocéfalo, sin lesiones. Pupilas isocóricas normorreactivas a la luz. "
     "Mucosas húmedas y normocoloreadas."),
    ("ex_cuello", "Cuello",
     "Cilíndrico, móvil, sin adenopatías ni ingurgitación yugular. Tráquea central."),
    ("ex_corazon", "Corazón",
     "Ruidos cardíacos rítmicos, regulares, de buena intensidad, sin soplos ni galope."),
    ("ex_torax", "Tórax",
     "Simétrico, normoexpansible, sin tiraje ni lesiones."),
    ("ex_abdomen", "Abdomen",
     "Blando, depresible, no doloroso a la palpación, sin visceromegalias. "
     "Ruidos hidroaéreos presentes."),
    ("ex_genitales", "Genitales", "Diferido."),
    ("ex_pulmones", "Pulmones",
     "Murmullo vesicular audible en ambos campos pulmonares, sin ruidos agregados."),
    ("ex_extremidades", "Extremidades",
     "Simétricas, móviles, sin edema. Pulsos periféricos presentes, "
     "llenado capilar menor de 2 segundos."),
    ("ex_neuro", "Ex. Neurológico",
     "Consciente, orientado, sin déficit motor ni sensitivo aparente. "
     "Sin signos meníngeos."),
    ("ex_tacto_rectal", "Tacto Rectal", "No realizado."),
    ("ex_tacto_vaginal", "Tacto Vaginal", "No realizado."),
]

OTROS_NORMALES = {
    "antecedentes": "Niega antecedentes personales patológicos, quirúrgicos y "
                    "traumáticos conocidos.",
    "interconsulta": "no",
}

# ----------------------------------------------------------------------
#   Autocompletado acorde al paciente
#   - Textos pediátricos (< 12 años) y de lactante (< 2 años).
#   - Los sistemas relacionados con el motivo de consulta, el origen o con
#     signos vitales alterados NO se autocompletan como normales: quedan
#     vacíos y marcados para que el médico los describa.
# ----------------------------------------------------------------------
NORMALES_PEDIATRICOS = {
    "ex_aspecto": "Activo, reactivo, hidratado, sin dificultad respiratoria, en buen "
                  "estado general.",
    "ex_neuro": "Activo, reactivo al medio, sin déficit motor aparente. Sin signos "
                "meníngeos.",
}
NORMAL_CABEZA_LACTANTE = (
    "Normocéfalo, fontanela anterior normotensa. Pupilas isocóricas normorreactivas "
    "a la luz. Mucosas húmedas y normocoloreadas."
)
NO_APLICA = "No aplica."

EXAMEN_POR_MOTIVO = {
    "cefalea": ["ex_neuro", "ex_cabeza"],
    "tos": ["ex_pulmones", "ex_torax"],
    "palpitaciones": ["ex_corazon"],
    "hematemesis": ["ex_abdomen"],
    "disuria": ["ex_abdomen", "ex_genitales"],
    "melena": ["ex_abdomen", "ex_tacto_rectal"],
    "mareos": ["ex_neuro", "ex_corazon"],
    "epistaxis": ["ex_cabeza"],
    "nauseas": ["ex_abdomen"],
    "dolor_toracico": ["ex_corazon", "ex_torax", "ex_pulmones"],
    "hematuria": ["ex_abdomen", "ex_genitales"],
    "herida": ["ex_aspecto"],
    "fiebre": ["ex_aspecto"],
    "disnea": ["ex_pulmones", "ex_torax", "ex_corazon"],
    "vomitos": ["ex_abdomen"],
    "dolor_abdominal": ["ex_abdomen"],
    "diarrea": ["ex_abdomen"],
}
EXAMEN_POR_ORIGEN = {
    "embarazo": ["ex_abdomen", "ex_tacto_vaginal"],
    "violencia": ["ex_aspecto", "ex_extremidades"],
    "accidente_transito": ["ex_aspecto", "ex_extremidades", "ex_neuro"],
    "accidente_laboral": ["ex_aspecto", "ex_extremidades"],
}

CAMPOS_ADMISION = [
    "fecha", "hora_llegada", "hora_clasificacion", "hora_fin_clasificacion",
    "nombre", "apodo", "sexo", "edad", "fecha_nacimiento", "documento",
    "aseguradora", "nss", "grupo_sanguineo", "peso", "talla", "alergico",
    "direccion", "nacionalidad", "telefono", "via_llegada", "ambulancia_no",
    "paramedico", "acompanante", "parentesco", "acomp_telefono", "acomp_direccion",
]

CAMPOS_MEDICO_TEXTO = [
    "motivo_otro", "hea", "antecedentes", "obst_g", "obst_p", "obst_a", "obst_c",
    "obst_fum", "origen_otro", "ta_sis", "ta_dia", "fc", "sao2", "fr", "pulso",
    "fcf", "temp", "gcs_o", "gcs_v", "gcs_m", "labs_otros", "imagenes_parte",
    "imagenes_otras", "diagnosticos", "manejo", "proc_otros", "interconsulta",
    "especialidad", "especialista", "destino", "referido_a", "observaciones",
] + [k for k, _, _ in EXAMEN_FISICO]

CAMPOS_MEDICO_LISTA = ["motivos", "origen", "labs", "imagenes", "procedimientos"]

# Datos personales que auditoría/gerencia completan al corregir una historia firmada
CAMPOS_PERSONALES_CORRECCION = [
    ("documento", "Cédula / Pasaporte / NUI"), ("nombre", "Nombre completo"), ("apodo", "Apodo"),
    ("sexo", "Sexo"), ("fecha_nacimiento", "Fecha de nacimiento"), ("edad", "Edad"),
    ("aseguradora", "Aseguradora"), ("nss", "NSS"), ("telefono", "Teléfono"),
    ("nacionalidad", "Nacionalidad"), ("direccion", "Dirección"),
]

# Nombres legibles para la bitácora de correcciones
ETIQUETAS_CAMPOS = {
    "motivos": "motivo de consulta", "motivo_otro": "motivo de consulta (otro)",
    "hea": "historia de la enfermedad actual", "antecedentes": "antecedentes",
    "obst_g": "gestas", "obst_p": "partos", "obst_a": "abortos", "obst_c": "cesáreas",
    "obst_fum": "FUM", "origen": "origen", "origen_otro": "origen (otro)",
    "ta_sis": "TA sistólica", "ta_dia": "TA diastólica", "fc": "FC", "sao2": "SaO2",
    "fr": "FR", "pulso": "pulso", "fcf": "FCF", "temp": "temperatura",
    "gcs_o": "Glasgow ocular", "gcs_v": "Glasgow verbal", "gcs_m": "Glasgow motor",
    "labs": "laboratorios", "labs_otros": "laboratorios (otros)", "imagenes": "imágenes",
    "imagenes_parte": "imágenes (parte)", "imagenes_otras": "imágenes (otras)",
    "diagnosticos": "diagnósticos", "manejo": "manejo", "procedimientos": "procedimientos",
    "proc_otros": "procedimientos (otros)", "interconsulta": "interconsulta",
    "especialidad": "especialidad", "especialista": "especialista", "destino": "destino",
    "referido_a": "referido a", "observaciones": "observaciones",
}
ETIQUETAS_CAMPOS.update({k: n.lower() for k, n in CAMPOS_PERSONALES_CORRECCION})
ETIQUETAS_CAMPOS.update({k: "examen físico: " + str(n).lower() for k, n, _ in EXAMEN_FISICO})

# Personal que se copia de la última visita del mismo documento
CAMPOS_PACIENTE_REUSABLES = [
    "nombre", "apodo", "sexo", "fecha_nacimiento", "aseguradora", "nss",
    "grupo_sanguineo", "alergico", "direccion", "nacionalidad", "telefono",
]


# ======================================================================
#   HELPERS
# ======================================================================
def _scope_hospital():
    return None if current_user.is_admin else current_user.hospital


def _get_hc_or_404(hc_id: int) -> HistoriaClinica:
    hc = db.session.get(HistoriaClinica, hc_id)
    if not hc:
        abort(404)
    scope = _scope_hospital()
    if scope and hc.hospital != scope:
        abort(403)
    return hc


def _datos(hc: HistoriaClinica) -> dict:
    try:
        return json.loads(hc.datos or "{}")
    except (TypeError, ValueError):
        return {}


def _set_datos(hc: HistoriaClinica, d: dict) -> None:
    hc.datos = json.dumps(d, ensure_ascii=False, sort_keys=True)


def _nombre_usuario(u) -> str:
    if not u:
        return ""
    nombre = f"{u.nombre or ''} {u.apellido or ''}".strip()
    return nombre or u.username


def _audit(hc: HistoriaClinica, accion: str, detalle: str = "") -> None:
    db.session.add(
        HistoriaClinicaAudit(
            historia=hc,
            user_id=current_user.id if current_user.is_authenticated else None,
            usuario=_nombre_usuario(current_user) if current_user.is_authenticated else None,
            accion=accion,
            detalle=detalle or None,
            ip=(request.headers.get("X-Forwarded-For") or request.remote_addr or "")[:64],
        )
    )


def _calc_firma_hash(hc: HistoriaClinica) -> str:
    """Huella del contenido firmado: cualquier cambio posterior la invalida."""
    contenido = {
            "id": hc.id,
            "hospital": hc.hospital,
            "expediente": hc.expediente,
            "prioridad": hc.prioridad,
            "llegada_at": hc.llegada_at.isoformat() if hc.llegada_at else None,
            "datos": json.loads(hc.datos or "{}"),
            "firmado_por_id": hc.firmado_por_id,
            "firma_nombre": hc.firma_nombre,
            "firma_exequatur": hc.firma_exequatur,
            "firmado_at": hc.firmado_at.isoformat() if hc.firmado_at else None,
    }
    if hc.corregido_at:
        # Sólo cuando hubo corrección de auditoría/gerencia: las firmas antiguas
        # conservan su huella original.
        contenido["correccion"] = {
            "por_id": hc.corregido_por_id,
            "por": hc.corregido_por_nombre,
            "rol": hc.corregido_por_rol,
            "at": hc.corregido_at.isoformat(),
            "motivo": hc.correccion_motivo,
        }
    payload = json.dumps(contenido, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def codigo_verificacion(hash_hex: str | None) -> str:
    if not hash_hex:
        return ""
    h = hash_hex[:12].upper()
    return f"{h[0:4]}-{h[4:8]}-{h[8:12]}"


def _parse_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _fmt_fecha(s: str | None) -> str:
    d = _parse_date(s)
    return d.strftime("%d/%m/%Y") if d else (s or "")


def _hora_12(s: str | None) -> str:
    if not s:
        return ""
    try:
        return datetime.strptime(s, "%H:%M").strftime("%I:%M %p").lower()
    except ValueError:
        return s


def _gcs_total(d: dict):
    try:
        return int(d.get("gcs_o")) + int(d.get("gcs_v")) + int(d.get("gcs_m"))
    except (TypeError, ValueError):
        return None


def _leer_admision(form) -> dict:
    out = {}
    for k in CAMPOS_ADMISION:
        out[k] = (form.get(k) or "").strip()
    return out


def _aplicar_admision(hc: HistoriaClinica, form) -> list[str]:
    """Aplica los campos de admisión. Devuelve lista de errores."""
    errores = []
    d = _datos(hc)
    nuevos = _leer_admision(form)
    d.update(nuevos)

    if not d.get("nombre"):
        errores.append("El nombre del paciente es obligatorio.")

    try:
        prioridad = int(form.get("prioridad") or 0)
    except ValueError:
        prioridad = 0
    if prioridad not in PRIORIDADES:
        errores.append("Seleccione la prioridad del triaje (I a V).")

    fecha = _parse_date(d.get("fecha"))
    if not fecha:
        errores.append("La fecha es obligatoria.")
    try:
        hora = datetime.strptime(d.get("hora_llegada") or "", "%H:%M").time()
    except ValueError:
        hora = None
        errores.append("La hora de llegada es obligatoria.")

    if errores:
        return errores

    hc.prioridad = prioridad
    hc.llegada_at = datetime.combine(fecha, hora)
    hc.paciente_nombre = d["nombre"][:200]
    hc.paciente_documento = (d.get("documento") or "")[:40] or None
    hc.expediente = (form.get("expediente") or "").strip()[:50] or hc.expediente
    _set_datos(hc, d)
    return []


def _aplicar_medico(hc: HistoriaClinica, form) -> None:
    d = _datos(hc)
    for k in CAMPOS_MEDICO_TEXTO:
        d[k] = (form.get(k) or "").strip()
    for k in CAMPOS_MEDICO_LISTA:
        d[k] = form.getlist(k)
    auto = [x for x in (form.get("autocompletados") or "").split(",") if x]
    # Sólo se conservan como "autocompletados" los que no se modificaron después
    d["autocompletados"] = sorted(set(auto))
    ia = [x for x in (form.get("asistidos_ia") or "").split(",") if x in CAMPOS_MEDICO_TEXTO]
    d["asistidos_ia"] = sorted(set(ia))
    _set_datos(hc, d)


# ======================================================================
#   PERMISOS (ver permisos.py)
# ======================================================================
def _denegar(msg: str, destino: str | None = None):
    flash(msg, "danger")
    return redirect(destino or url_for("hc.tablero"))


@bp.app_context_processor
def _ctx_permisos():
    return dict(rol_nombre=P.rol_nombre, ROLES=P.ROLES)


# ======================================================================
#   VISTAS
# ======================================================================
_SIN_SEGURO = {"", "ninguna", "ninguno", "no", "no tiene", "sin seguro", "privado", "n a", "na", "n/a"}
POR_PAGINA = 25


def _ars(hc: HistoriaClinica) -> tuple[str, str]:
    """(clave, nombre a mostrar) de la aseguradora, agrupando variantes de escritura."""
    import re
    import unicodedata

    t = str(_datos(hc).get("aseguradora") or "").strip()
    k = unicodedata.normalize("NFD", t.lower())
    k = "".join(c for c in k if unicodedata.category(c) != "Mn")
    k = re.sub(r"[^a-z0-9]+", " ", k).strip()
    k = re.sub(r"^(ars|seguro)\s+", "", k)
    if k in _SIN_SEGURO:
        return "sin-seguro", "Sin seguro"
    if k.startswith("senasa"):
        return "senasa", "SENASA"
    return k, "ARS " + k.title()


@bp.route("/")
@login_required
def tablero():
    scope = _scope_hospital()
    f_hospital = (request.args.get("hospital") or "").strip()
    buscar = (request.args.get("q") or "").strip()
    f_ars = (request.args.get("ars") or "").strip()
    vista = request.args.get("vista") if request.args.get("vista") in ("cola", "firmadas") else "cola"
    todas = request.args.get("pendientes") == "todas"
    try:
        pag = max(1, int(request.args.get("pag") or 1))
    except ValueError:
        pag = 1

    base = HistoriaClinica.query
    if scope:
        base = base.filter(HistoriaClinica.hospital == scope)
    elif f_hospital:
        base = base.filter(HistoriaClinica.hospital == f_hospital)

    hospital_turno = current_user.hospital or scope or f_hospital or None
    dia_actual = P.dia_de_guardia(None, hospital_turno)
    # La fecha vieja ?fecha= sigue funcionando como día de guardia
    f_dia = _parse_date(request.args.get("dia") or request.args.get("fecha")) or dia_actual
    inicio_h, duracion_h = P.horario(hospital_turno)
    desde = datetime.combine(f_dia, datetime.min.time()) + timedelta(hours=inicio_h)
    hasta = desde + timedelta(hours=duracion_h)
    en_dia = db.and_(HistoriaClinica.llegada_at >= desde, HistoriaClinica.llegada_at < hasta)

    # Todas las abiertas (para avisos de guardias anteriores y el contador)
    abiertas_todas = (
        base.filter(HistoriaClinica.estado.in_(["espera", "atencion", "correccion"]))
        .order_by(HistoriaClinica.prioridad.asc(), HistoriaClinica.llegada_at.asc())
        .all()
    )
    del_dia = [h for h in abiertas_todas if desde <= h.llegada_at < hasta]
    fuera_dia = [h for h in abiertas_todas if not (desde <= h.llegada_at < hasta)]

    p_firmadas = P.ve_firmadas(current_user)
    firmadas_dia = []
    if p_firmadas:
        firmadas_dia = base.filter(HistoriaClinica.estado == "firmada", en_dia).order_by(
            HistoriaClinica.firmado_at.desc()
        ).all()

    # Totales del día de guardia (antes del filtro de aseguradora)
    pacientes_dia = del_dia + firmadas_dia
    if not p_firmadas:
        n_firm = base.filter(HistoriaClinica.estado == "firmada", en_dia).count()
    else:
        n_firm = len(firmadas_dia)
    conteo_ars: dict[str, list] = {}
    for h in pacientes_dia:
        k, nombre = _ars(h)
        conteo_ars.setdefault(k, [nombre, 0])[1] += 1
    ars_lista = sorted(((k, v[0], v[1]) for k, v in conteo_ars.items()), key=lambda x: (-x[2], x[1]))
    totales = {
        "pacientes": len(del_dia) + n_firm,
        "espera": sum(1 for h in del_dia if h.estado == "espera"),
        "atencion": sum(1 for h in del_dia if h.estado == "atencion"),
        "correccion": sum(1 for h in del_dia if h.estado == "correccion"),
        "firmadas": n_firm,
        "prioridad": {k: sum(1 for h in pacientes_dia if h.prioridad == k) for k in PRIORIDADES},
    }

    # Lista que se muestra
    cola = abiertas_todas if todas else del_dia
    if buscar:
        like = f"%{buscar}%"
        q_b = base.filter(
            db.or_(
                HistoriaClinica.paciente_nombre.ilike(like),
                HistoriaClinica.paciente_documento.ilike(like),
                HistoriaClinica.expediente.ilike(like),
            )
        )
        hallados = {h.id for h in q_b.filter(HistoriaClinica.estado != "firmada").with_entities(HistoriaClinica.id)}
        cola = [h for h in abiertas_todas if h.id in hallados]
        firmadas_dia = (
            q_b.filter(HistoriaClinica.estado == "firmada").order_by(HistoriaClinica.firmado_at.desc()).limit(200).all()
            if p_firmadas else []
        )
    if f_ars:
        cola = [h for h in cola if _ars(h)[0] == f_ars]
        firmadas_dia = [h for h in firmadas_dia if _ars(h)[0] == f_ars]

    en_espera = [h for h in cola if h.estado == "espera"]
    en_atencion = [h for h in cola if h.estado == "atencion"]
    en_correccion = [h for h in cola if h.estado == "correccion"]

    total_firm_lista = len(firmadas_dia)
    paginas = max(1, -(-total_firm_lista // POR_PAGINA))
    pag = min(pag, paginas)
    firmadas = firmadas_dia[(pag - 1) * POR_PAGINA: pag * POR_PAGINA]

    ahora_t = now_local_naive()
    atrasadas = [h for h in abiertas_todas if P.historia_atrasada(h, ahora_t)]
    if P.es_medico(current_user):
        atrasadas_aviso = [h for h in atrasadas if h.medico_id == current_user.id]
    elif P.puede_reasignar(current_user):
        atrasadas_aviso = atrasadas
    else:
        atrasadas_aviso = []

    params = {"dia": f_dia.isoformat(), "ars": f_ars or None, "q": buscar or None,
              "pendientes": "todas" if todas else None, "hospital": f_hospital or None, "vista": vista}

    def enlace(**cambios):
        p = {**params, "pag": None, **cambios}
        return url_for("hc.tablero", **{k: v for k, v in p.items() if v})

    return render_template(
        "hc_tablero.html",
        en_espera=en_espera,
        en_atencion=en_atencion,
        en_correccion=en_correccion,
        firmadas=firmadas,
        total_firm_lista=total_firm_lista,
        pag=pag,
        paginas=paginas,
        por_pagina=POR_PAGINA,
        vista=vista,
        todas=todas,
        f_dia=f_dia,
        es_dia_actual=(f_dia == dia_actual),
        dia_anterior=f_dia - timedelta(days=1),
        dia_siguiente=f_dia + timedelta(days=1),
        puede_siguiente=f_dia < dia_actual,
        desde=desde,
        hasta=hasta,
        f_ars=f_ars,
        ars_lista=ars_lista,
        nombre_ars=dict((k, n) for k, n, _ in ars_lista).get(f_ars, f_ars),
        ars_de=lambda h: _ars(h)[1],
        totales=totales,
        n_fuera_dia=len(fuera_dia),
        enlace=enlace,
        PRIORIDADES=PRIORIDADES,
        ahora=ahora_t,
        buscar=buscar,
        f_hospital=f_hospital,
        nombre_usuario=_nombre_usuario,
        p_admision=P.puede_admision(current_user),
        p_ver=P.puede_ver_clinica(current_user),
        p_comentar=P.puede_comentar(current_user),
        p_firmadas=p_firmadas,
        es_medico=P.es_medico(current_user),
        en_turno=P.en_turno(current_user),
        puede_llenar=lambda h: P.puede_llenar(current_user, h),
        dia_guardia=dia_actual,
        medicos_turno=P.medicos_efectivos(hospital_turno, dia_actual),
        sustituciones=P.sustituciones_del_dia(hospital_turno, dia_actual),
        horario_guardia=P.horario_texto(hospital_turno),
        atrasadas=atrasadas_aviso,
        atrasada=lambda h: h in atrasadas,
        p_reasignar=P.puede_reasignar(current_user),
        p_panel=P.ve_panel_medicos(current_user),
        p_auditoria=P.ve_auditoria_expedientes(current_user),
    )


# Lo que se revisa en una historia firmada para evitar glosas: (clave, etiqueta)
FALTAS_GLOSA = [
    ("documento", "Cédula / documento"),
    ("nss", "NSS"),
    ("motivo", "Motivo de consulta"),
    ("hea", "Historia de la enfermedad"),
    ("ta", "TA"),
    ("fc", "FC"),
    ("fr", "FR"),
    ("temp", "Temperatura"),
    ("sao2", "SaO2"),
    ("examen", "Examen físico"),
    ("diagnosticos", "Diagnósticos"),
    ("manejo", "Manejo / tratamiento"),
    ("destino", "Destino"),
    ("exequatur", "Exequátur"),
    ("rubrica", "Rúbrica del médico"),
]
ETIQUETA_FALTA = dict(FALTAS_GLOSA)
# Grupos para la pantalla: (título, ícono, color, claves)
GRUPOS_FALTA = [
    ("Datos del paciente", "person-vcard", "warning", ["documento", "nss"]),
    ("Historia clínica", "heart-pulse", "danger",
     ["motivo", "hea", "ta", "fc", "fr", "temp", "sao2", "examen", "diagnosticos", "manejo", "destino"]),
    ("Médico", "person-badge", "primary", ["exequatur", "rubrica"]),
]
COLOR_FALTA = {k: color for _, _, color, claves in GRUPOS_FALTA for k in claves}


def _faltas_glosa(hc, d: dict) -> list[str]:
    """Claves de FALTAS_GLOSA que le faltan a la historia."""
    vacio = lambda v: not (v.strip() if isinstance(v, str) else v)
    f = []
    if vacio(d.get("documento") or hc.paciente_documento):
        f.append("documento")
    if _ars(hc)[0] != "sin-seguro" and vacio(d.get("nss")):
        f.append("nss")
    if vacio(d.get("motivos")) and vacio(d.get("motivo_otro")):
        f.append("motivo")
    if vacio(d.get("hea")):
        f.append("hea")
    if vacio(d.get("ta_sis")) or vacio(d.get("ta_dia")):
        f.append("ta")
    for k in ("fc", "fr", "temp", "sao2"):
        if vacio(d.get(k)):
            f.append(k)
    if all(vacio(d.get(k)) for k, _, _ in EXAMEN_FISICO):
        f.append("examen")
    for k in ("diagnosticos", "manejo", "destino"):
        if vacio(d.get(k)):
            f.append(k)
    if vacio(hc.firma_exequatur):
        f.append("exequatur")
    if not (hc.firmado_por and hc.firmado_por.firma_img):
        f.append("rubrica")
    return f


@bp.route("/auditoria")
@login_required
def auditoria_expedientes():
    """Historias firmadas incompletas: qué le falta a cada una, para evitar glosas."""
    if not P.ve_auditoria_expedientes(current_user):
        return _denegar("Su rol no tiene acceso a la auditoría de expedientes.")
    hoy = now_local_naive().date()
    desde = _parse_date(request.args.get("desde")) or hoy.replace(day=1)
    hasta = _parse_date(request.args.get("hasta")) or hoy
    if hasta < desde:
        desde, hasta = hasta, desde
    f_falta = request.args.get("falta") if request.args.get("falta") in ETIQUETA_FALTA else ""
    f_ars = (request.args.get("ars") or "").strip()
    f_medico = request.args.get("medico", type=int)
    todas = request.args.get("todas") == "1"
    pag = max(1, request.args.get("pag", 1, type=int) or 1)

    base = HistoriaClinica.query.filter(
        HistoriaClinica.estado == "firmada",
        HistoriaClinica.llegada_at >= datetime.combine(desde, datetime.min.time()),
        HistoriaClinica.llegada_at < datetime.combine(hasta + timedelta(days=1), datetime.min.time()),
    )
    scope = _scope_hospital()
    if scope:
        base = base.filter(HistoriaClinica.hospital == scope)
    historias = base.order_by(HistoriaClinica.llegada_at.desc()).all()

    filas = [(h, _faltas_glosa(h, _datos(h))) for h in historias]
    # Opciones de filtro (sobre el período completo)
    medicos = {}
    ars_cnt: dict[str, list] = {}
    for h, _ in filas:
        if h.firmado_por_id:
            medicos[h.firmado_por_id] = h.firma_nombre or "—"
        k, n = _ars(h)
        ars_cnt.setdefault(k, [n, 0])[1] += 1
    if f_ars:
        filas = [(h, f) for h, f in filas if _ars(h)[0] == f_ars]
    if f_medico:
        filas = [(h, f) for h, f in filas if h.firmado_por_id == f_medico]
    total = len(filas)
    incompletas = [(h, f) for h, f in filas if f]
    conteo = {k: sum(1 for _, f in incompletas if k in f) for k, _ in FALTAS_GLOSA}
    lista = filas if todas else incompletas
    if f_falta:
        lista = [(h, f) for h, f in lista if f_falta in f]

    por_pag = 50
    paginas = max(1, -(-len(lista) // por_pag))
    pag = min(pag, paginas)
    params = {"desde": desde.isoformat(), "hasta": hasta.isoformat(), "falta": f_falta or None,
              "ars": f_ars or None, "medico": f_medico or None, "todas": "1" if todas else None}

    def enlace(**cambios):
        p = {**params, "pag": None, **cambios}
        return url_for("hc.auditoria_expedientes", **{k: v for k, v in p.items() if v})

    return render_template(
        "hc_auditoria.html",
        filas=lista[(pag - 1) * por_pag: pag * por_pag],
        n_lista=len(lista), total=total, n_incompletas=len(incompletas),
        conteo=conteo, FALTAS_GLOSA=FALTAS_GLOSA, ETIQUETA_FALTA=ETIQUETA_FALTA,
        GRUPOS_FALTA=GRUPOS_FALTA, COLOR_FALTA=COLOR_FALTA,
        desde=desde, hasta=hasta, f_falta=f_falta, f_ars=f_ars, f_medico=f_medico, todas=todas,
        medicos=sorted(medicos.items(), key=lambda x: x[1]),
        ars_lista=sorted(((k, v[0], v[1]) for k, v in ars_cnt.items()), key=lambda x: (-x[2], x[1])),
        ars_de=lambda h: _ars(h)[1], pag=pag, paginas=paginas, enlace=enlace,
        p_corregir=P.puede_corregir_firmada(current_user),
    )


@bp.route("/medicos")
@login_required
def panel_medicos():
    """Historias clínicas por médico: pendientes (sin firmar) y completadas."""
    if not P.ve_panel_medicos(current_user):
        return _denegar("Su rol no tiene acceso a este panel.")
    solo_mio = P.es_medico(current_user) and not (
        P.rol(current_user) in P.SUPERVISION or current_user.is_admin or current_user.is_hospital_admin)
    hospital = current_user.hospital
    if current_user.is_admin and request.args.get("hospital"):
        hospital = request.args.get("hospital")
    hoy = now_local_naive().date()
    try:
        anio = int(request.args.get("anio") or hoy.year)
        mes = int(request.args.get("mes") or hoy.month)
        desde = date(anio, mes, 1)
    except ValueError:
        anio, mes, desde = hoy.year, hoy.month, date(hoy.year, hoy.month, 1)
    hasta = date(anio + (mes == 12), mes % 12 + 1, 1)

    base = HistoriaClinica.query
    if hospital:
        base = base.filter(HistoriaClinica.hospital == hospital)
    if solo_mio:
        base = base.filter(HistoriaClinica.medico_id == current_user.id)
    abiertas = base.filter(HistoriaClinica.estado != "firmada").all()
    firmadas = base.filter(
        HistoriaClinica.estado == "firmada",
        HistoriaClinica.firmado_at >= datetime.combine(desde, datetime.min.time()),
        HistoriaClinica.firmado_at < datetime.combine(hasta, datetime.min.time()),
    ).all()

    ahora = now_local_naive()
    filas = {}

    def fila(m):
        k = m.id if m else 0
        if k not in filas:
            filas[k] = {"medico": m, "nombre": _nombre_usuario(m) if m else "Sin médico asignado",
                        "pendientes": [], "devueltas": [], "atrasadas": 0, "firmadas": []}
        return filas[k]

    if not solo_mio and hospital:
        for m in User.query.filter(User.rol == "medico", User.hospital == hospital).all():
            fila(m)
    elif solo_mio:
        fila(current_user)
    for h in abiertas:
        f = fila(h.medico)
        (f["devueltas"] if h.estado == "correccion" else f["pendientes"]).append(h)
        if P.historia_atrasada(h, ahora):
            f["atrasadas"] += 1
    for h in firmadas:
        fila(h.medico)["firmadas"].append(h)
    lista = sorted(filas.values(), key=lambda f: (-(len(f["pendientes"]) + len(f["devueltas"])), f["nombre"]))

    sel = request.args.get("medico", type=int)
    detalle = filas.get(sel) if sel is not None else (lista[0] if solo_mio and lista else None)
    if detalle:
        for k in ("pendientes", "devueltas"):
            detalle[k].sort(key=lambda h: h.llegada_at)
        detalle["firmadas"].sort(key=lambda h: h.firmado_at, reverse=True)
    return render_template(
        "hc_medicos.html", lista=lista, detalle=detalle, sel=sel, anio=anio, mes=mes,
        solo_mio=solo_mio, PRIORIDADES=PRIORIDADES, atrasada=lambda h: P.historia_atrasada(h, ahora),
        nombre_usuario=_nombre_usuario, hospital=hospital,
        totales={k: sum(len(f[k]) for f in lista) for k in ("pendientes", "devueltas", "firmadas")},
        total_atrasadas=sum(f["atrasadas"] for f in lista),
        MESES=["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio", "Agosto",
               "Septiembre", "Octubre", "Noviembre", "Diciembre"],
    )


@bp.route("/turno/sustituir", methods=["POST"])
@login_required
def sustituir():
    """El médico que no está en el calendario declara que cubre la guardia."""
    if not P.es_medico(current_user):
        return _denegar("Sólo los médicos pueden cubrir guardias.")
    if not current_user.hospital:
        return _denegar("Su usuario no tiene hospital asignado.")
    dia = P.dia_de_guardia(None, current_user.hospital)
    if P.en_turno(current_user):
        flash("Usted ya está de turno hoy.", "info")
        return redirect(url_for("hc.tablero"))
    try:
        sustituye_a = int(request.form.get("sustituye_a") or 0) or None
    except ValueError:
        sustituye_a = None
    motivo = (request.form.get("motivo") or "").strip()[:255]
    if not sustituye_a and not motivo:
        return _denegar("Indique a quién sustituye o el motivo.")
    db.session.add(
        GuardiaSustitucion(
            hospital=current_user.hospital,
            fecha=dia,
            medico_id=current_user.id,
            sustituye_a_id=sustituye_a,
            motivo=motivo or None,
        )
    )
    movidas = 0
    if sustituye_a:
        movidas = _mover_historias(current_user.hospital, dia, sustituye_a, current_user.id,
                                   "sustitución de guardia")
    db.session.commit()
    flash(f"Registrado: usted cubre la guardia del {dia:%d/%m/%Y}."
          + (f" {movidas} paciente(s) de esa guardia quedan a su cargo." if movidas else ""), "success")
    return redirect(url_for("hc.tablero"))


def _mover_historias(hospital, dia, de_id, a_id, motivo) -> int:
    """Pacientes sin firmar de esa guardia que eran de `de_id` pasan a `a_id`."""
    anterior, nuevo = db.session.get(User, de_id), db.session.get(User, a_id)
    n = 0
    for h in HistoriaClinica.query.filter(
        HistoriaClinica.hospital == hospital,
        HistoriaClinica.turno_fecha == dia,
        HistoriaClinica.medico_id == de_id,
        HistoriaClinica.estado.in_(["espera", "atencion"]),
    ).all():
        h.medico_id = a_id
        _audit(h, "reasignacion", f"De {_nombre_usuario(anterior)} a {_nombre_usuario(nuevo)} por {motivo}")
        n += 1
    return n


# ----------------------------------------------------------------------
#   Cambios de guardia entre médicos (registrados con antelación)
# ----------------------------------------------------------------------
@bp.route("/turno/cambios")
@login_required
def cambios():
    """Cambios de guardia próximos: los médicos registran los suyos."""
    if not P.ve_panel_medicos(current_user):
        return _denegar("Su rol no tiene acceso a los cambios de guardia.")
    hospital = current_user.hospital
    hoy = P.dia_de_guardia(None, hospital)
    filas = (GuardiaSustitucion.query
             .filter(GuardiaSustitucion.hospital == hospital,
                     GuardiaSustitucion.fecha >= hoy - timedelta(days=7))
             .order_by(GuardiaSustitucion.fecha).all())
    grupos = {}
    for f in filas:
        grupos.setdefault(f.cambio_id or f"s{f.id}", []).append(f)
    implicados = lambda g: {x.medico_id for x in g} | {x.sustituye_a_id for x in g}  # noqa: E731
    return render_template(
        "hc_cambios.html",
        cambios=list(grupos.items()),
        medicos=User.query.filter(User.rol == "medico", User.hospital == hospital)
        .order_by(User.nombre, User.apellido).all(),
        hoy_guardia=hoy,
        volver=url_for("hc.cambios"),
        puede_registrar=P.modulos_total(current_user) or P.es_medico(current_user),
        puede_cambio=lambda g: P.modulos_total(current_user)
        or (P.es_medico(current_user) and current_user.id in implicados(g)),
    )


@bp.route("/turno/cambio", methods=["POST"])
@login_required
def cambio_guardia():
    """El médico A cede su guardia del día X al médico B y, si es un cambio,
    A hace la guardia del día Y de B. Lo registra el gerente/administrador o
    uno de los dos médicos. Queda en auditoría."""
    volver = request.form.get("volver") or url_for("hc.cambios")
    hospital = current_user.hospital
    if not hospital:
        return _denegar("Su usuario no tiene hospital asignado.", volver)
    try:
        a_id = int(request.form.get("medico_a") or 0)
        b_id = int(request.form.get("medico_b") or 0)
        fecha_a = datetime.strptime(request.form.get("fecha_a") or "", "%Y-%m-%d").date()
        fb = request.form.get("fecha_b") or ""
        fecha_b = datetime.strptime(fb, "%Y-%m-%d").date() if fb else None
    except ValueError:
        return _denegar("Revise los médicos y las fechas del cambio.", volver)
    if not (P.modulos_total(current_user) or (P.es_medico(current_user) and current_user.id in (a_id, b_id))):
        return _denegar("Sólo el gerente o uno de los médicos del cambio puede registrarlo.", volver)
    a, b = db.session.get(User, a_id), db.session.get(User, b_id)
    if not a or not b or a.id == b.id or not P.es_medico(a) or not P.es_medico(b)             or a.hospital != hospital or b.hospital != hospital:
        return _denegar("Seleccione dos médicos distintos de este hospital.", volver)
    hoy = P.dia_de_guardia(None, hospital)
    if fecha_a < hoy or (fecha_b and fecha_b < hoy):
        return _denegar("No se pueden cambiar guardias que ya pasaron.", volver)
    if fecha_b and fecha_b == fecha_a:
        return _denegar("Las dos fechas del cambio deben ser distintas.", volver)

    def valida(quien, otro, dia):
        if not any(m.id == quien.id for m in P.medicos_efectivos(hospital, dia)):
            return f"{_nombre_usuario(quien)} no tiene guardia el {dia:%d/%m/%Y}."
        if any(m.id == otro.id for m in P.medicos_efectivos(hospital, dia)):
            return f"{_nombre_usuario(otro)} ya está de guardia el {dia:%d/%m/%Y}."
        return None

    error = valida(a, b, fecha_a) or (fecha_b and valida(b, a, fecha_b))
    if error:
        return _denegar(error, volver)
    motivo = (request.form.get("motivo") or "").strip()[:150]
    import uuid
    grupo = uuid.uuid4().hex
    texto = "Cambio de guardia" + (f": {motivo}" if motivo else "")
    pares = [(fecha_a, b, a)] + ([(fecha_b, a, b)] if fecha_b else [])
    movidas = 0
    for dia, cubre, cede in pares:
        db.session.add(GuardiaSustitucion(
            hospital=hospital, fecha=dia, medico_id=cubre.id, sustituye_a_id=cede.id,
            motivo=texto, registrado_por_id=current_user.id, cambio_id=grupo))
        movidas += _mover_historias(hospital, dia, cede.id, cubre.id, "cambio de guardia")
    db.session.commit()
    current_app.logger.info("Cambio de guardia %s registrado por %s", grupo, current_user.username)
    resumen = f"{_nombre_usuario(b)} hace la guardia del {fecha_a:%d/%m} de {_nombre_usuario(a)}"
    if fecha_b:
        resumen += f" y {_nombre_usuario(a)} la del {fecha_b:%d/%m} de {_nombre_usuario(b)}"
    flash("Cambio registrado: " + resumen + "." + (f" {movidas} paciente(s) reasignados." if movidas else ""), "success")
    return redirect(volver)


@bp.route("/turno/cambio/<grupo>/anular", methods=["POST"])
@login_required
def anular_cambio(grupo):
    volver = request.form.get("volver") or url_for("hc.cambios")
    filas = GuardiaSustitucion.query.filter_by(cambio_id=grupo, hospital=current_user.hospital).all()
    if not filas:
        return _denegar("Ese cambio no existe.", volver)
    implicados = {f.medico_id for f in filas} | {f.sustituye_a_id for f in filas}
    if not (P.modulos_total(current_user) or (P.es_medico(current_user) and current_user.id in implicados)):
        return _denegar("Sólo el gerente o uno de los médicos del cambio puede anularlo.", volver)
    hoy = P.dia_de_guardia(None, current_user.hospital)
    if any(f.fecha < hoy for f in filas):
        return _denegar("Ese cambio ya se cumplió (o está en curso); no se puede anular.", volver)
    for f in filas:
        _mover_historias(f.hospital, f.fecha, f.medico_id, f.sustituye_a_id, "anulación de cambio de guardia")
        db.session.delete(f)
    db.session.commit()
    flash("Cambio de guardia anulado.", "success")
    return redirect(volver)


@bp.route("/nuevo", methods=["GET", "POST"])
@login_required
def nuevo():
    """Admisión: información general, triaje e información personal."""
    if not P.puede_admision(current_user):
        return _denegar("Su rol no registra admisiones.")
    if request.method == "POST":
        hospital = current_user.hospital
        if current_user.is_admin and request.form.get("hospital"):
            hospital = request.form.get("hospital")
        if not hospital:
            return _denegar("Su usuario no tiene hospital asignado.")

        hc = HistoriaClinica(
            hospital=hospital,
            estado="espera",
            paciente_nombre="",
            created_by_id=current_user.id,
            datos="{}",
        )
        errores = _aplicar_admision(hc, request.form)
        if errores:
            for e in errores:
                flash(e, "danger")
            return render_template(
                "hc_admision.html", hc=None, d=_leer_admision(request.form),
                form=request.form, **_ctx_catalogos()
            )
        db.session.add(hc)
        db.session.flush()
        if not hc.expediente:
            hc.expediente = f"EM-{hc.llegada_at:%y}-{hc.id:06d}"
        detalle = f"Prioridad {PRIORIDADES[hc.prioridad]['label']}"
        # El paciente es del médico de la guardia en que llegó, lo anote o no
        dia = P.dia_de_guardia(hc.llegada_at, hospital)
        med = P.medico_de_guardia(hospital, dia)
        hc.turno_fecha = dia
        if med:
            hc.medico_id = med.id
            detalle += f". Médico de guardia: {_nombre_usuario(med)}"
        _audit(hc, "admision", detalle)
        db.session.commit()
        flash(f"Paciente {hc.paciente_nombre} registrado en la cola de emergencia.", "success")
        if request.form.get("accion") == "otro":
            return redirect(url_for("hc.nuevo"))
        return redirect(url_for("hc.tablero"))

    ahora = now_local_naive()
    d = {
        "fecha": ahora.strftime("%Y-%m-%d"),
        "hora_llegada": ahora.strftime("%H:%M"),
        "nacionalidad": "Dominicana",
    }
    return render_template("hc_admision.html", hc=None, d=d, form={}, **_ctx_catalogos())


@bp.route("/<int:hc_id>/admision", methods=["GET", "POST"])
@login_required
def editar_admision(hc_id):
    hc = _get_hc_or_404(hc_id)
    if not P.puede_admision(current_user):
        return _denegar("Su rol no modifica datos de admisión.")
    if hc.firmada:
        flash("La historia ya está firmada y no se puede modificar.", "warning")
        if P.puede_ver_clinica(current_user, hc):
            return redirect(url_for("hc.ver", hc_id=hc.id))
        return redirect(url_for("hc.tablero"))

    if request.method == "POST":
        errores = _aplicar_admision(hc, request.form)
        if errores:
            for e in errores:
                flash(e, "danger")
        else:
            hc.updated_at = now_local_naive()
            _audit(hc, "editar_admision")
            db.session.commit()
            flash("Datos de admisión actualizados.", "success")
            if request.form.get("next") == "medico" and P.puede_llenar(current_user, hc):
                return redirect(url_for("hc.atender", hc_id=hc.id))
            return redirect(url_for("hc.tablero"))

    return render_template(
        "hc_admision.html", hc=hc, d=_datos(hc), form={},
        nxt=request.args.get("next", ""), **_ctx_catalogos()
    )


@bp.route("/<int:hc_id>/atender", methods=["GET", "POST"])
@login_required
def atender(hc_id):
    """Pantalla del médico de turno (o del médico que corrige su historia)."""
    hc = _get_hc_or_404(hc_id)
    if not P.puede_llenar(current_user, hc):
        if P.es_medico(current_user) and hc.medico_id and hc.medico_id != current_user.id \
                and hc.estado != "firmada":
            flash(
                f"Esta historia está a cargo de {_nombre_usuario(hc.medico)}. Cada médico "
                "completa las historias de su servicio; para pasarla a otro médico, "
                "pídaselo al gerente de emergencias o a auditoría.",
                "warning",
            )
        elif P.es_medico(current_user) and hc.estado != "firmada":
            flash(
                "Sólo el médico de turno puede tomar este paciente. Si usted cubre la "
                "guardia, regístrelo en «Cubro la guardia de hoy».",
                "warning",
            )
        if P.puede_ver_clinica(current_user, hc):
            return redirect(url_for("hc.ver", hc_id=hc.id))
        if P.puede_admision(current_user) and not hc.firmada:
            return redirect(url_for("hc.editar_admision", hc_id=hc.id))
        return _denegar("Su rol no tiene acceso a la parte médica de la historia.")

    if request.method == "GET":
        if hc.estado == "espera":
            hc.estado = "atencion"
            hc.atencion_at = now_local_naive()
            if not hc.medico_id:
                hc.medico_id = current_user.id
                hc.turno_fecha = P.guardia_actual_de(current_user, hc.hospital) or hc.turno_fecha
            _audit(hc, "inicio_atencion", _texto_guardia(hc.turno_fecha))
            db.session.commit()
        d = _datos(hc)
        return render_template(
            "hc_medico.html", hc=hc, d=d, gcs_total=_gcs_total(d),
            puede_firmar=P.puede_firmar(current_user, hc),
            ia_activa=IA.configurada(),
            comentarios_abiertos=[c for c in hc.comentarios if not c.resuelto_at],
            **_ctx_catalogos()
        )

    # POST
    _aplicar_medico(hc, request.form)
    if hc.estado == "espera":
        hc.estado = "atencion"
        hc.atencion_at = now_local_naive()
    if not hc.medico_id:
        hc.medico_id = current_user.id
    if hc.turno_fecha is None and hc.medico_id == current_user.id:
        hc.turno_fecha = P.guardia_actual_de(current_user, hc.hospital)
    hc.updated_at = now_local_naive()
    d = _datos(hc)
    _audit(
        hc,
        "guardar" if hc.estado != "correccion" else "corregir",
        ("Autocompletados: " + ", ".join(d.get("autocompletados", [])))
        if d.get("autocompletados") else "",
    )
    db.session.commit()

    if request.form.get("accion") == "firmar":
        falta = _vitales_faltantes(d)
        if falta:
            flash("Historia guardada, pero no se puede firmar sin signos vitales completos. "
                  "Falta: " + ", ".join(falta) + ".", "danger")
            return redirect(url_for("hc.atender", hc_id=hc.id) + "#signos-vitales")
        return redirect(url_for("hc.ver", hc_id=hc.id, firmar=1))
    flash("Historia guardada.", "success")
    return redirect(url_for("hc.atender", hc_id=hc.id))


def _texto_guardia(dia) -> str:
    return f"Guardia del {dia:%d/%m/%Y}" if dia else ""


@bp.route("/<int:hc_id>/reasignar", methods=["POST"])
@login_required
def reasignar(hc_id):
    """Gerente o auditoría pasan una historia sin firmar a otro médico."""
    hc = _get_hc_or_404(hc_id)
    destino = url_for("hc.ver", hc_id=hc.id)
    if not P.puede_reasignar(current_user):
        return _denegar("Sólo el gerente de emergencias o auditoría pueden pasar la historia a otro médico.", destino)
    if hc.estado == "firmada":
        return _denegar("La historia ya está firmada; no se puede reasignar.", destino)
    motivo = (request.form.get("motivo") or "").strip()
    nuevo = db.session.get(User, request.form.get("medico_id", type=int) or 0)
    if not nuevo or not P.es_medico(nuevo) or (nuevo.hospital and nuevo.hospital != hc.hospital):
        return _denegar("Seleccione un médico de este hospital.", destino)
    if not motivo:
        return _denegar("Indique el motivo para pasar la historia a otro médico.", destino)
    if nuevo.id == hc.medico_id:
        return _denegar("La historia ya está a cargo de ese médico.", destino)
    anterior = _nombre_usuario(hc.medico) if hc.medico else "—"
    hc.medico_id = nuevo.id
    hc.turno_fecha = P.guardia_actual_de(nuevo, hc.hospital) or hc.turno_fecha
    if hc.estado == "espera":
        hc.estado, hc.atencion_at = "atencion", now_local_naive()
    hc.updated_at = now_local_naive()
    _audit(hc, "reasignacion",
           f"De {anterior} a {_nombre_usuario(nuevo)} por {_nombre_usuario(current_user)}. Motivo: {motivo}")
    db.session.commit()
    flash(f"La historia quedó a cargo de {_nombre_usuario(nuevo)}.", "success")
    return redirect(destino)


@bp.route("/<int:hc_id>/eliminar", methods=["POST"])
@login_required
def eliminar(hc_id):
    """Elimina una historia y todo su historial (gerente o administrador; para demostraciones)."""
    hc = _get_hc_or_404(hc_id)
    if not P.puede_eliminar_historia(current_user):
        return _denegar("Sólo el gerente de emergencias o un administrador puede eliminar historias.",
                        url_for("hc.ver", hc_id=hc.id))
    if (request.form.get("confirmar") or "").strip().upper() != "ELIMINAR":
        return _denegar("Para eliminar, escriba ELIMINAR en el cuadro de confirmación.",
                        url_for("hc.ver", hc_id=hc.id))
    resumen = f"historia {hc.id} · exp. {hc.expediente} · {hc.paciente_nombre} · estado {hc.estado}"
    for modelo in (HistoriaClinicaAudit, HistoriaClinicaVersion, HistoriaClinicaComentario):
        modelo.query.filter_by(historia_id=hc.id).delete(synchronize_session=False)
    db.session.delete(hc)
    db.session.commit()
    current_app.logger.warning("Historia clínica ELIMINADA por %s (usuario %s): %s",
                               _nombre_usuario(current_user), current_user.id, resumen)
    flash(f"Historia de {resumen.split(' · ')[2]} eliminada con todo su historial.", "success")
    return redirect(url_for("hc.tablero"))


@bp.route("/<int:hc_id>/ia", methods=["POST"])
@login_required
def asistente_ia(hc_id):
    """Asistente de IA: redactar la HEA o sugerir abordaje. Sólo devuelve sugerencias;
    no guarda nada en la historia (quien llena decide qué insertar).
    Lo usan el médico que atiende y, al corregir una historia firmada,
    auditoría y gerencia."""
    hc = _get_hc_or_404(hc_id)
    en_correccion = hc.firmada and P.puede_corregir_firmada(current_user)
    if not (P.puede_llenar(current_user, hc) or en_correccion):
        return jsonify({"error": "Sólo el médico que atiende (o auditoría y gerencia al corregir) puede usar el asistente."}), 403
    body = request.get_json(silent=True) or {}
    accion = body.get("accion")
    if accion not in ("hea", "sugerencias", "examen", "examen_completar"):
        return jsonify({"error": "Acción inválida."}), 400
    if accion == "examen_completar" and not en_correccion:
        return jsonify({"error": "Completar el examen con IA sólo está disponible al corregir una historia firmada."}), 403

    # Datos de admisión guardados + lo que el médico tiene en pantalla (aún sin guardar)
    d = _datos(hc)
    en_pantalla = body.get("datos") or {}
    for k in CAMPOS_MEDICO_TEXTO:
        if isinstance(en_pantalla.get(k), str):
            d[k] = en_pantalla[k].strip()[:4000]
    for k in CAMPOS_MEDICO_LISTA:
        if isinstance(en_pantalla.get(k), list):
            d[k] = [str(x) for x in en_pantalla[k]][:40]
    p = PRIORIDADES.get(hc.prioridad)
    d["prioridad_label"] = f"{p['label']} ({p['nombre']})" if p else ""

    catalogos = _ctx_catalogos()
    try:
        if accion == "hea":
            resultado = {"texto": IA.redactar_hea(d, catalogos)}
        elif accion == "examen":
            resultado = {"guia": IA.guia_examen(d, catalogos)}
        elif accion == "examen_completar":
            vacios = [k for k, _, _ in EXAMEN_FISICO if not str(d.get(k) or "").strip()]
            resultado = {"examen": IA.completar_examen(d, catalogos, vacios)}
        else:
            resultado = IA.sugerir(d, catalogos)
    except IA.IAError as e:
        return jsonify({"error": str(e)}), 502
    detalle_ia = IA.proveedor() + (" · durante corrección" if en_correccion else "")
    if accion == "examen_completar":
        detalle_ia += " · Sugirió: " + ", ".join(ETIQUETAS_CAMPOS.get(k, k) for k in resultado["examen"])
    _audit(hc, "ia_" + accion, detalle_ia[:1000])
    db.session.commit()
    resultado["proveedor"] = IA.proveedor()
    return jsonify(resultado)


@bp.route("/<int:hc_id>")
@login_required
def ver(hc_id):
    hc = _get_hc_or_404(hc_id)
    if not P.puede_ver_clinica(current_user, hc):
        if P.puede_admision(current_user) and not hc.firmada:
            return redirect(url_for("hc.editar_admision", hc_id=hc.id))
        return _denegar("Su rol sólo puede ver historias firmadas o datos de admisión.")
    d = _datos(hc)
    integridad = None
    if hc.firmada:
        integridad = _calc_firma_hash(hc) == hc.firma_hash
    versiones = [
        (v, _calc_firma_hash(_hc_desde_version(hc, v)) == v.firma_hash)
        for v in hc.versiones
    ]
    return render_template(
        "hc_ver.html",
        hc=hc,
        d=d,
        gcs_total=_gcs_total(d),
        integridad=integridad,
        codigo=codigo_verificacion(hc.firma_hash),
        faltantes=_faltantes(d),
        vitales_faltan=_vitales_faltantes(d),
        faltas_glosa=(_faltas_glosa(hc, d)
                      if hc.firmada and P.ve_auditoria_expedientes(current_user) else None),
        ETIQUETA_FALTA=ETIQUETA_FALTA, GRUPOS_FALTA=GRUPOS_FALTA,
        versiones=versiones,
        codigo_verificacion=codigo_verificacion,
        p_llenar=P.puede_llenar(current_user, hc),
        p_firmar=P.puede_firmar(current_user, hc),
        p_comentar=P.puede_comentar(current_user),
        p_admision=P.puede_admision(current_user),
        p_eliminar=P.puede_eliminar_historia(current_user),
        p_reasignar=P.puede_reasignar(current_user) and hc.estado != "firmada",
        p_corregir=P.puede_corregir_firmada(current_user) and hc.firmada,
        medicos_hosp=(
            User.query.filter(User.rol == "medico", User.hospital == hc.hospital)
            .order_by(User.nombre, User.apellido).all()
            if P.puede_reasignar(current_user) and hc.estado != "firmada" else []
        ),
        atrasada=P.historia_atrasada(hc),
        texto_guardia=_texto_guardia(hc.turno_fecha),
        abrir_firma=request.args.get("firmar") == "1",
        nombre_usuario=_nombre_usuario,
        **_ctx_catalogos(),
    )


VITALES_OBLIGATORIOS = (
    ("ta_sis", "TA sistólica"), ("ta_dia", "TA diastólica"), ("fc", "FC"),
    ("fr", "FR"), ("temp", "temperatura"), ("sao2", "SaO2"),
)


def _vitales_faltantes(d: dict) -> list[str]:
    """Signos vitales obligatorios para firmar (desde 2026-12-10)."""
    return [et for k, et in VITALES_OBLIGATORIOS if not str(d.get(k) or "").strip()]


def _faltantes(d: dict) -> list[str]:
    """Campos mínimos recomendados antes de firmar (aviso, no bloqueo)."""
    f = []
    if not (d.get("motivos") or d.get("motivo_otro")):
        f.append("Motivo de consulta")
    if not d.get("hea"):
        f.append("Historia de la enfermedad actual")
    vf = _vitales_faltantes(d)
    if vf:
        f.append("Signos vitales (" + ", ".join(vf) + ")")
    if not d.get("diagnosticos"):
        f.append("Diagnósticos")
    if not d.get("destino"):
        f.append("Destino")
    return f


@bp.route("/<int:hc_id>/firmar", methods=["POST"])
@login_required
def firmar(hc_id):
    hc = _get_hc_or_404(hc_id)
    if hc.firmada:
        flash("Esta historia ya fue firmada.", "info")
        return redirect(url_for("hc.ver", hc_id=hc.id))
    if not P.puede_firmar(current_user, hc):
        return _denegar(
            "Sólo el médico de turno (o el que la firmó, si fue devuelta) con "
            "exequátur registrado puede firmar.",
            url_for("hc.ver", hc_id=hc.id),
        )
    if not current_user.check_password(request.form.get("password") or ""):
        _audit(hc, "firma_fallida", "Contraseña incorrecta")
        db.session.commit()
        flash("Contraseña incorrecta. La historia no fue firmada.", "danger")
        return redirect(url_for("hc.ver", hc_id=hc.id, firmar=1))
    falta = _vitales_faltantes(_datos(hc))
    if falta:
        flash("No se puede firmar sin signos vitales completos. Falta: "
              + ", ".join(falta) + ".", "danger")
        return redirect(url_for("hc.atender", hc_id=hc.id) + "#signos-vitales")

    refirma = hc.estado == "correccion"
    ahora = now_local_naive().replace(microsecond=0)
    hc.estado = "firmada"
    hc.medico_id = current_user.id
    hc.firmado_por_id = current_user.id
    hc.firma_nombre = _nombre_usuario(current_user)
    hc.firma_exequatur = (current_user.exequatur or "").strip()
    hc.firmado_at = ahora
    _limpiar_correccion(hc)
    hc.firma_hash = _calc_firma_hash(hc)
    numero = len(hc.versiones) + 1
    db.session.add(
        HistoriaClinicaVersion(
            historia=hc, numero=numero, expediente=hc.expediente,
            prioridad=hc.prioridad, paciente_nombre=hc.paciente_nombre,
            datos=hc.datos, firmado_at=ahora, firmado_por_id=current_user.id,
            firma_nombre=hc.firma_nombre, firma_exequatur=hc.firma_exequatur,
            firma_hash=hc.firma_hash,
        )
    )
    resueltos = 0
    for c in hc.comentarios:
        if not c.resuelto_at:
            c.resuelto_at = ahora
            c.resuelto_por = hc.firma_nombre
            resueltos += 1
    detalle = f"Versión {numero} · Código {codigo_verificacion(hc.firma_hash)}"
    if resueltos:
        detalle += f" · {resueltos} comentario(s) atendido(s)"
    _audit(hc, "refirmar" if refirma else "firmar", detalle)
    db.session.commit()
    flash("Historia firmada. Ya puede imprimirla para el expediente.", "success")
    return redirect(url_for("hc.ver", hc_id=hc.id))


def _limpiar_correccion(hc: HistoriaClinica) -> None:
    hc.corregido_por_id = None
    hc.corregido_por_nombre = None
    hc.corregido_por_rol = None
    hc.corregido_at = None
    hc.correccion_motivo = None


_META_DATOS = {"autocompletados", "asistidos_ia"}


def _campos_cambiados(antes: dict, despues: dict) -> list[str]:
    claves = (set(antes) | set(despues)) - _META_DATOS
    vacio = lambda v: v in (None, "", [])
    return sorted(
        k for k in claves
        if antes.get(k) != despues.get(k) and not (vacio(antes.get(k)) and vacio(despues.get(k)))
    )


@bp.route("/<int:hc_id>/corregir", methods=["GET", "POST"])
@login_required
def corregir_firmada(hc_id):
    """Auditoría / gerencia corrigen una historia firmada sin devolverla.
    La firma del médico tratante se conserva; se guarda una versión nueva con
    quién corrigió, cuándo y por qué, y queda en la bitácora."""
    hc = _get_hc_or_404(hc_id)
    if not hc.firmada:
        return _denegar("Sólo se corrigen así las historias ya firmadas.", url_for("hc.ver", hc_id=hc.id))
    if not P.puede_corregir_firmada(current_user):
        return _denegar("Sólo la gerencia de emergencias o auditoría pueden corregir una historia firmada.",
                        url_for("hc.ver", hc_id=hc.id))

    def pantalla(d, motivo=""):
        return render_template(
            "hc_medico.html", hc=hc, d=d, gcs_total=_gcs_total(d),
            puede_firmar=False, ia_activa=IA.configurada(), comentarios_abiertos=[],
            modo_correccion=True, motivo_correccion=motivo,
            CAMPOS_PERSONALES_CORRECCION=CAMPOS_PERSONALES_CORRECCION,
            faltas_glosa=_faltas_glosa(hc, _datos(hc)),
            ETIQUETA_FALTA=ETIQUETA_FALTA, GRUPOS_FALTA=GRUPOS_FALTA,
            **_ctx_catalogos()
        )

    if request.method == "GET":
        return pantalla(_datos(hc))

    motivo = (request.form.get("motivo_correccion") or "").strip()[:500]
    antes = _datos(hc)
    _aplicar_medico(hc, request.form)
    # Datos personales del paciente que faltaron en la admisión (evita glosas)
    d = _datos(hc)
    for k, _ in CAMPOS_PERSONALES_CORRECCION:
        if k in request.form:
            d[k] = (request.form.get(k) or "").strip()[:200]
    d["nombre"] = d.get("nombre") or antes.get("nombre") or hc.paciente_nombre or ""
    _set_datos(hc, d)
    hc.paciente_nombre = (d["nombre"] or hc.paciente_nombre)[:200]
    hc.paciente_documento = (d.get("documento") or "")[:40] or None
    despues = _datos(hc)
    cambios = _campos_cambiados(antes, despues)

    error = None
    if not cambios:
        error = ("info", "No hubo cambios en la historia. No se registró ninguna corrección.")
    elif len(motivo) < 5:
        error = ("warning", "Escriba el motivo de la corrección.")
    elif not current_user.check_password(request.form.get("password") or ""):
        error = ("danger", "Contraseña incorrecta. La corrección no se guardó.")
    if error:
        db.session.rollback()  # no se guarda nada de lo editado
        if error[0] == "danger":
            _audit(hc, "correccion_fallida", "Contraseña incorrecta")
            db.session.commit()
        flash(error[1], error[0])
        if not cambios:
            return redirect(url_for("hc.ver", hc_id=hc.id))
        return pantalla(despues, motivo)  # se devuelve lo escrito para no perderlo

    ahora = now_local_naive().replace(microsecond=0)
    hc.corregido_por_id = current_user.id
    hc.corregido_por_nombre = _nombre_usuario(current_user)
    hc.corregido_por_rol = P.rol_nombre(current_user)
    hc.corregido_at = ahora
    hc.correccion_motivo = motivo
    hc.updated_at = ahora
    hc.firma_hash = _calc_firma_hash(hc)
    numero = len(hc.versiones) + 1
    db.session.add(
        HistoriaClinicaVersion(
            historia=hc, numero=numero, expediente=hc.expediente,
            prioridad=hc.prioridad, paciente_nombre=hc.paciente_nombre,
            datos=hc.datos, firmado_at=hc.firmado_at, firmado_por_id=hc.firmado_por_id,
            firma_nombre=hc.firma_nombre, firma_exequatur=hc.firma_exequatur,
            firma_hash=hc.firma_hash,
            corregido_por_id=hc.corregido_por_id, corregido_por_nombre=hc.corregido_por_nombre,
            corregido_por_rol=hc.corregido_por_rol, corregido_at=ahora,
            correccion_motivo=motivo,
        )
    )
    etiquetas = ", ".join(ETIQUETAS_CAMPOS.get(k, k.replace("_", " ")) for k in cambios)
    con_ia = [k for k in cambios if k in set(despues.get("asistidos_ia") or []) - set(antes.get("asistidos_ia") or [])]
    if con_ia:
        etiquetas += " · Con IA: " + ", ".join(ETIQUETAS_CAMPOS.get(k, k) for k in con_ia)
    _audit(
        hc, "correccion_supervision",
        f"Versión {numero} · Firma de {hc.firma_nombre} conservada · Motivo: {motivo} · "
        f"Campos: {etiquetas} · Código {codigo_verificacion(hc.firma_hash)}"[:1000],
    )
    db.session.commit()
    flash(f"Corrección guardada como versión {numero}. La firma de {hc.firma_nombre} se conserva "
          "y la corrección quedó en la bitácora.", "success")
    return redirect(url_for("hc.ver", hc_id=hc.id))


@bp.route("/<int:hc_id>/comentar", methods=["POST"])
@login_required
def comentar(hc_id):
    """Director / gerente / auditoría: observación para que el médico corrija."""
    hc = _get_hc_or_404(hc_id)
    if not P.puede_comentar(current_user):
        return _denegar("Su rol no puede comentar historias.", url_for("hc.ver", hc_id=hc.id))
    texto = (request.form.get("texto") or "").strip()
    if not texto:
        return _denegar("Escriba el comentario.", url_for("hc.ver", hc_id=hc.id))
    devolver = hc.firmada and request.form.get("devolver") == "on"
    db.session.add(
        HistoriaClinicaComentario(
            historia=hc, user_id=current_user.id, usuario=_nombre_usuario(current_user),
            rol=P.rol_nombre(current_user), texto=texto, devolvio=devolver,
        )
    )
    if devolver:
        # La versión firmada queda guardada en historias_clinicas_versiones.
        hc.estado = "correccion"
        hc.medico_id = hc.firmado_por_id or hc.medico_id
        hc.firmado_at = None
        hc.firmado_por_id = None
        hc.firma_nombre = None
        hc.firma_exequatur = None
        hc.firma_hash = None
        _limpiar_correccion(hc)
        _audit(hc, "devuelta_correccion", texto[:250])
        flash("Comentario registrado. La historia fue devuelta al médico para corrección.",
              "success")
    else:
        _audit(hc, "comentario", texto[:250])
        flash("Comentario registrado.", "success")
    db.session.commit()
    return redirect(url_for("hc.ver", hc_id=hc.id))


@bp.route("/<int:hc_id>/pdf")
@login_required
def pdf(hc_id):
    hc = _get_hc_or_404(hc_id)
    if not P.puede_ver_clinica(current_user, hc):
        return _denegar("Su rol sólo puede imprimir historias firmadas.")
    _audit(hc, "imprimir", "" if hc.firmada else "Borrador")
    db.session.commit()
    return _respuesta_pdf(generar_pdf(hc), f"HC-{hc.expediente or hc.id}.pdf")


@bp.route("/<int:hc_id>/version/<int:numero>/pdf")
@login_required
def pdf_version(hc_id, numero):
    hc = _get_hc_or_404(hc_id)
    # Versiones anteriores: para revisión (médicos, supervisión, administración).
    # Facturación trabaja sólo con la versión vigente firmada.
    if not P.puede_ver_clinica(current_user) or P.rol(current_user) in P.FACTURACION:
        return _denegar("Su rol no puede ver versiones anteriores.")
    v = next((v for v in hc.versiones if v.numero == numero), None)
    if not v:
        abort(404)
    _audit(hc, "imprimir", f"Versión {numero}")
    db.session.commit()
    return _respuesta_pdf(
        generar_pdf(_hc_desde_version(hc, v)), f"HC-{hc.expediente or hc.id}-v{numero}.pdf"
    )


def _hc_desde_version(hc: HistoriaClinica, v) -> HistoriaClinica:
    """Historia transitoria (no se guarda) con el contenido de una versión firmada."""
    return HistoriaClinica(
        id=hc.id, hospital=hc.hospital, expediente=v.expediente, prioridad=v.prioridad,
        llegada_at=hc.llegada_at, estado="firmada", paciente_nombre=v.paciente_nombre,
        datos=v.datos, firmado_at=v.firmado_at, firmado_por_id=v.firmado_por_id,
        firma_nombre=v.firma_nombre, firma_exequatur=v.firma_exequatur,
        firma_hash=v.firma_hash,
        corregido_por_id=v.corregido_por_id, corregido_por_nombre=v.corregido_por_nombre,
        corregido_por_rol=v.corregido_por_rol, corregido_at=v.corregido_at,
        correccion_motivo=v.correccion_motivo,
    )


def _respuesta_pdf(data: bytes, nombre: str):
    resp = make_response(data)
    resp.headers["Content-Type"] = "application/pdf"
    resp.headers["Content-Disposition"] = f'inline; filename="{nombre}"'
    return resp


@bp.route("/formato")
@bp.route("/formato/<int:hospital_id>")
@login_required
def formato_vacio(hospital_id=None):
    """Formulario DEM-FOCEAS-001 en blanco (respaldo en papel / revisar logos)."""
    from models import Hospital

    nombre = current_user.hospital
    if hospital_id is not None:
        h = db.session.get(Hospital, hospital_id)
        if not h:
            abort(404)
        scope = _scope_hospital()
        if scope and h.nombre != scope:
            abort(403)
        nombre = h.nombre
    return _respuesta_pdf(generar_pdf_vacio(nombre), f"{FORM_CODE}.pdf")


@bp.route("/api/paciente")
@login_required
def api_paciente():
    """Datos personales de la última visita del mismo documento."""
    if not P.puede_admision(current_user):
        return jsonify({})
    documento = (request.args.get("documento") or "").strip()
    if len(documento) < 5:
        return jsonify({})
    q = HistoriaClinica.query.filter(HistoriaClinica.paciente_documento == documento)
    scope = _scope_hospital()
    if scope:
        q = q.filter(HistoriaClinica.hospital == scope)
    hc = q.order_by(HistoriaClinica.id.desc()).first()
    if not hc:
        return jsonify({})
    d = _datos(hc)
    out = {k: d.get(k, "") for k in CAMPOS_PACIENTE_REUSABLES}
    out["expediente"] = hc.expediente or ""
    out["ultima_visita"] = hc.llegada_at.strftime("%d/%m/%Y") if hc.llegada_at else ""
    return jsonify(out)


@bp.route("/api/cola")
@login_required
def api_cola():
    """Conteo para refrescar el tablero sin recargar a ciegas."""
    q = HistoriaClinica.query.filter(
        HistoriaClinica.estado.in_(["espera", "atencion", "correccion"])
    )
    scope = _scope_hospital()
    if scope:
        q = q.filter(HistoriaClinica.hospital == scope)
    ultimo = q.with_entities(db.func.max(HistoriaClinica.id)).scalar() or 0
    return jsonify({"abiertas": q.count(), "ultimo": ultimo})


def _ctx_catalogos() -> dict:
    return dict(
        PRIORIDADES=PRIORIDADES,
        VIAS_LLEGADA=VIAS_LLEGADA,
        MOTIVOS=MOTIVOS,
        ORIGENES=ORIGENES,
        LABS=LABS,
        IMAGENES=IMAGENES,
        PROCEDIMIENTOS=PROCEDIMIENTOS,
        DESTINOS=DESTINOS,
        EXAMEN_FISICO=EXAMEN_FISICO,
        OTROS_NORMALES=OTROS_NORMALES,
        REGLAS_AUTO={
            "pediatricos": NORMALES_PEDIATRICOS,
            "cabeza_lactante": NORMAL_CABEZA_LACTANTE,
            "no_aplica": NO_APLICA,
            "por_motivo": EXAMEN_POR_MOTIVO,
            "por_origen": EXAMEN_POR_ORIGEN,
            "motivos": dict(MOTIVOS),
            "origenes": dict(ORIGENES),
        },
        fmt_fecha=_fmt_fecha,
        etiquetas=lambda sel, opciones: ", ".join(
            dict(opciones).get(k, k) for k in (sel or [])
        ),
    )


# ======================================================================
#   IMPRESIÓN SOBRE EL FORMULARIO ORIGINAL
# ======================================================================
# Coordenadas en puntos PDF medidas sobre DEM-FOCEAS-001 (carta 612 x 792),
# origen arriba-izquierda (y = posición de la línea de escritura).
PAGE_H = 792.0
INK = (0.05, 0.08, 0.25)  # azul tinta oscuro

CB = 13.6  # tamaño de casilla

P1_TEXTO = {
    # clave: (x0, x1, y_linea)
    "fecha": (497, 576, 115.0),
    "hora_llegada": (276, 372, 128.9),
    "hora_clasificacion": (276, 372, 142.0),
    "hora_fin_clasificacion": (276, 372, 162.8),
    "nombre": (65, 372, 214.3),
    "apodo": (429, 576, 214.3),
    "sexo": (52, 96, 232.6),
    "edad": (137, 188, 232.6),
    "fecha_nacimiento": (297, 386, 232.6),
    "documento": (483, 576, 232.6),
    "aseguradora": (82, 200, 250.8),
    "nss": (231, 400, 250.8),
    "grupo_sanguineo": (483, 576, 250.8),
    "peso": (53, 92, 268.1),
    "talla": (137, 188, 268.1),
    "alergico": (258, 576, 268.1),
    "direccion": (70, 562, 284.3),
    "nacionalidad": (97, 295, 300.7),
    "telefono": (337, 430, 300.7),
    "ambulancia_no": (105, 141, 396.0),
    "paramedico": (258, 576, 335.5),
    "acompanante": (258, 576, 351.7),
    "parentesco": (258, 413, 367.9),
    "acomp_telefono": (470, 576, 367.9),
    "acomp_direccion": (258, 576, 384.1),
    "motivo_otro": (442, 576, 480.8),
    "origen_otro": (297, 576, 739.3),
}

P1_PRIORIDAD_X = {1: 399.8, 2: 440.5, 3: 481.2, 4: 521.9, 5: 562.6}
P1_PRIORIDAD_Y = 134.2

P1_VIA = {  # (x, y_top)
    "medios_propios": (35.5, 322.5), "911": (35.5, 338.7), "crue": (35.5, 354.9),
    "privada": (35.5, 371.1), "ambulancia": (35.5, 387.3),
}

_MOT_COLS = [32.3, 91.4, 154.0, 233.7, 326.9, 393.5]
_MOT_ROWS = [430.0, 448.6, 467.2]
P1_MOTIVOS = {
    clave: (_MOT_COLS[i % 6], _MOT_ROWS[i // 6]) for i, (clave, _) in enumerate(MOTIVOS)
}

P1_HEA = [(37, 576, y) for y in (519.6, 535.8, 548.4, 561.4)]
P1_ANTECEDENTES = [(37, 576, y) for y in (609.8, 626.0, 642.2, 655.2)]
P1_OBST = {"obst_g": 129.6, "obst_p": 159.0, "obst_a": 190.3, "obst_c": 221.9}
P1_OBST_Y = 663.3
P1_FUM = (288, 360, 674.5)

P1_ORIGEN = {
    "enfermedad_general": (35.5, 710.2), "embarazo": (148.8, 710.2),
    "enfermedad_profesional": (260.8, 710.2), "violencia": (399.6, 710.2),
    "accidente_transito": (35.5, 726.4), "accidente_laboral": (148.8, 726.4),
}

# ---------- Página 2 ----------
P2_TEXTO = {
    "ta_sis": (51, 86, 85.4),
    "ta_dia": (94, 122, 85.4),
    "fc": (203, 242, 85.4),
    "sao2": (334, 372, 85.4),
    "fr": (51, 95, 101.6),
    "pulso": (151, 201, 101.6),
    "fcf": (231, 274, 101.6),
    "temp": (334, 372, 101.6),
    "labs_otros": (151, 440, 600.6),
    "imagenes_parte": (415, 576, 636.3),
    "imagenes_otras": (83, 576, 652.5),
}
P2_GCS = {"gcs_o": (431, 452), "gcs_v": (467, 484), "gcs_m": (504, 520), "total": (535, 553)}
P2_GCS_Y = 102.0

P2_EXAMEN = {
    "ex_aspecto": [(97, 576, 160.6), (97, 576, 173.5)],
    "ex_cabeza": [(83, 576, 186.6), (83, 576, 199.7)],
    "ex_cuello": [(83, 576, 212.6), (83, 576, 225.6)],
    "ex_corazon": [(83, 576, 241.4), (83, 576, 254.0)],
    "ex_torax": [(83, 576, 267.0), (83, 576, 280.0)],
    "ex_abdomen": [(83, 576, 295.9), (83, 576, 311.9)],
    "ex_genitales": [(83, 576, 326.9), (83, 576, 341.9)],
    "ex_pulmones": [(83, 576, 354.8), (83, 576, 367.8)],
    "ex_extremidades": [(83, 576, 380.8), (97, 576, 393.7)],
    "ex_neuro": [(97, 576, 406.7), (97, 576, 419.6)],
    "ex_tacto_rectal": [(83, 576, 432.6), (83, 576, 445.6)],
    "ex_tacto_vaginal": [(83, 576, 458.5), (83, 576, 471.5)],
}

_LAB_COLS = [35.5, 108.1, 187.8, 257.5, 345.4, 413.2, 481.0]
_LAB_ROWS = [542.4, 558.6, 574.8, 591.6]
P2_LABS = {
    clave: (_LAB_COLS[i % 7], _LAB_ROWS[i // 7]) for i, (clave, _) in enumerate(LABS)
}
P2_LABS_OTROS_BOX = (108.1, 591.6)
P2_IMAGENES = {"ekg": (35.5, 627.4), "rx": (108.1, 627.4), "sonografia": (187.8, 627.4),
               "tac": (257.5, 627.4)}
P2_IMAGENES_OTRAS_BOX = (35.5, 643.6)
P2_DIAGNOSTICOS = [(37, 576, y) for y in (692.2, 708.4, 724.6)]

# ---------- Página 3 ----------
P3_MANEJO = [(37, 576, y) for y in (81.3, 97.5, 113.7)]
P3_PROC = {"sutura": (35.5, 155.7), "inmovilizacion": (108.1, 155.7),
           "reanimacion": (184.0, 155.7), "nebulizacion": (253.7, 155.7),
           "observacion": (345.4, 155.7)}
P3_PROC_OTROS_BOX = (35.5, 171.5)
P3_PROC_OTROS = (83, 295, 183.7)
P3_INTERCONSULTA = {"no": (35.5, 203.1), "si": (108.1, 203.1)}
P3_ESPECIALIDAD = (217, 576, 211.1)
P3_ESPECIALISTA = [(97, 576, y) for y in (227.3, 241.3, 255.3)]
P3_DESTINO = {"admitido": (35.5, 285.1), "fallecido": (108.1, 285.1),
              "fuga": (187.8, 285.1), "alta": (257.5, 285.1),
              "alta_peticion": (345.4, 285.1), "referido": (35.5, 301.3)}
P3_REFERIDO = (97, 576, 314.2)
P3_OBSERVACIONES = [(24, 576, 349.9 + i * 19.27) for i in range(18)]
P3_FIRMAS_Y = 728.8
P3_MEDICO = (22.2, 149.2)
P3_FIRMA = (162.6, 310.6)
P3_EXEQUATUR = (332.0, 454.2)


def _logos(nombre_hospital: str | None):
    """Rutas en disco del logo del hospital y del logo regional (configurables
    en Administración > Hospitales). Si el hospital no tiene logo regional se
    usa static/img/logo_regional.png."""
    from models import Hospital

    static = current_app.static_folder
    h = Hospital.query.filter_by(nombre=nombre_hospital).first() if nombre_hospital else None
    logo_h = h.get_logo_fs_path() if h else None
    logo_r = h.get_logo_regional_fs_path() if h else None
    if not logo_r or not os.path.isfile(logo_r):
        logo_r = os.path.join(static, "img", "logo_regional.png")
    return logo_h, logo_r


def _dibujar_rubrica(c, png, x0, x1, y_base, alto_max=30.0):
    """Dibuja la rúbrica centrada en la columna de firma, apoyada sobre y_base."""
    from reportlab.lib.utils import ImageReader

    try:
        img = ImageReader(BytesIO(png))
        iw, ih = img.getSize()
    except Exception:
        return
    ancho_max = (x1 - x0) - 6
    esc = min(ancho_max / iw, alto_max / ih)
    w, h = iw * esc, ih * esc
    x = x0 + ((x1 - x0) - w) / 2
    y = PAGE_H - y_base + 1.5
    c.drawImage(img, x, y, width=w, height=h, mask="auto")


class _Pluma:
    """Escribe sobre una página usando coordenadas arriba-izquierda."""

    FONT = "Helvetica"

    def __init__(self, canvas):
        self.c = canvas
        self.c.setFillColorRGB(*INK)
        self.c.setStrokeColorRGB(*INK)

    def _w(self, s, size):
        from reportlab.pdfbase.pdfmetrics import stringWidth

        return stringWidth(s, self.FONT, size)

    def texto(self, s, x0, x1, y_line, size=9.0, min_size=5.5, centrado=False):
        s = " ".join(str(s or "").split())
        if not s:
            return
        ancho = x1 - x0
        while size > min_size and self._w(s, size) > ancho:
            size -= 0.25
        while self._w(s, size) > ancho and len(s) > 1:
            s = s[:-2] + "…"
        self.c.setFont(self.FONT, size)
        x = x0 + (ancho - self._w(s, size)) / 2 if centrado else x0
        self.c.drawString(x, PAGE_H - y_line + 2.2, s)

    def _wrap(self, texto, size, anchos):
        """Reparte el texto en tantas líneas como anchos; devuelve (lineas, sobrante)."""
        parrafos = [" ".join(p.split()) for p in str(texto).splitlines()]
        parrafos = [p for p in parrafos if p]
        palabras = []
        for i, p in enumerate(parrafos):
            if i:
                palabras.append("\n")
            palabras.extend(p.split(" "))
        lineas, actual, idx = [], "", 0
        for w in palabras:
            if idx >= len(anchos):
                return lineas, True
            if w == "\n":
                if actual:
                    lineas.append(actual)
                    idx += 1
                    actual = ""
                continue
            cand = f"{actual} {w}" if actual else w
            if self._w(cand, size) <= anchos[idx]:
                actual = cand
            else:
                if actual:
                    lineas.append(actual)
                    idx += 1
                    if idx >= len(anchos):
                        return lineas, True
                actual = w
                while self._w(actual, size) > anchos[idx]:  # palabra larguísima
                    actual = actual[:-1]
        if actual:
            if idx >= len(anchos):
                return lineas, True
            lineas.append(actual)
        return lineas, False

    def parrafo(self, texto, renglones, size=9.0, min_size=6.0):
        """Escribe un texto multilínea sobre renglones [(x0, x1, y_line), ...].

        Si no cabe, reduce la letra y, como último recurso, usa dos filas
        por renglón (letra pequeña) para no perder información.
        """
        texto = str(texto or "").strip()
        if not texto or not renglones:
            return
        s = size
        while True:
            lineas, sobra = self._wrap(texto, s, [x1 - x0 for x0, x1, _ in renglones])
            if not sobra or s <= min_size:
                break
            s -= 0.5
        if sobra:
            # Modo denso: dos filas por renglón
            s = 5.5
            dobles = []
            for i, (x0, x1, y) in enumerate(renglones):
                prev_y = renglones[i - 1][2] if i else y - 13
                dobles.append((x0, x1, y - (y - prev_y) / 2 + 1))
                dobles.append((x0, x1, y))
            renglones = dobles
            lineas, sobra = self._wrap(texto, s, [x1 - x0 for x0, x1, _ in renglones])
            if sobra and lineas:
                ult = lineas[-1]
                while self._w(ult + " …", s) > renglones[len(lineas) - 1][1] - renglones[len(lineas) - 1][0]:
                    ult = ult[:-1]
                lineas[-1] = ult + " …"
        self.c.setFont(self.FONT, s)
        for (x0, _x1, y), ln in zip(renglones, lineas):
            self.c.drawString(x0, PAGE_H - y + 2.2, ln)

    def marca(self, x, y_top, w=CB, h=CB, grosor=1.3):
        """Marca una casilla con una X."""
        m = 2.6
        self.c.setLineWidth(grosor)
        y0 = PAGE_H - y_top
        self.c.line(x + m, y0 - m, x + w - m, y0 - h + m)
        self.c.line(x + m, y0 - h + m, x + w - m, y0 - m)

    def en_casilla(self, s, x, y_top, w=CB, size=8.0):
        s = str(s or "").strip()
        if not s:
            return
        while size > 5 and self._w(s, size) > w - 1:
            size -= 0.5
        self.c.setFont(self.FONT, size)
        self.c.drawString(x + (w - self._w(s, size)) / 2, PAGE_H - y_top - CB + 3.8, s)


def _overlay_borrador(c):
    c.saveState()
    c.setFillColorRGB(0.8, 0.1, 0.1, alpha=0.18)
    c.setFont("Helvetica-Bold", 54)
    c.translate(306, 396)
    c.rotate(40)
    c.drawCentredString(0, 0, "BORRADOR - NO FIRMADO")
    c.restoreState()


def generar_pdf(hc: HistoriaClinica) -> bytes:
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas as rl_canvas

    from hc_formato import configurar_fuentes, dibujar_formulario

    configurar_fuentes(current_app.static_folder)
    logo_h, logo_r = _logos(hc.hospital)
    d = _datos(hc)
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=letter)
    c.setTitle(f"Historia Clínica Sala de Emergencia - {hc.paciente_nombre}")
    c.setSubject(f"{FORM_CODE} Exp. {hc.expediente or ''}")
    c.setAuthor(hc.hospital or "")

    # ------------------------- PÁGINA 1 -------------------------
    dibujar_formulario(c, 1, logo_h, logo_r, hc.hospital)
    p = _Pluma(c)
    for k, (x0, x1, y) in P1_TEXTO.items():
        val = d.get(k)
        if k in ("fecha", "fecha_nacimiento"):
            val = _fmt_fecha(val)
        elif k.startswith("hora"):
            val = _hora_12(val)
        elif k == "sexo":
            val = {"M": "Masculino", "F": "Femenino"}.get(val, val)
        elif k == "edad" and val and str(val).isdigit():
            val = f"{val} años"
        elif k == "peso" and val:
            val = f"{val} kg" if not str(val).lower().endswith(("kg", "lb")) else val
        elif k == "talla" and val:
            val = f"{val} cm" if str(val).replace(".", "").isdigit() else val
        p.texto(val, x0, x1, y)

    # No. expediente (recuadro)
    if hc.expediente:
        p.texto(hc.expediente, 84, 186, 147.0, size=12, centrado=True)

    if hc.prioridad in P1_PRIORIDAD_X:
        x = P1_PRIORIDAD_X[hc.prioridad]
        c.setStrokeColorRGB(0, 0, 0)
        p.marca(x, P1_PRIORIDAD_Y, w=13.7, h=14.2, grosor=2.0)
        c.setLineWidth(1.4)
        c.rect(x - 2.5, PAGE_H - P1_PRIORIDAD_Y - 14.2 - 2.5, 13.7 + 5, 14.2 + 5)
        c.setStrokeColorRGB(*INK)

    via = d.get("via_llegada")
    if via in P1_VIA:
        p.marca(*P1_VIA[via])

    for m in d.get("motivos") or []:
        if m in P1_MOTIVOS:
            p.marca(*P1_MOTIVOS[m])
    if d.get("motivo_otro") and "otro" not in (d.get("motivos") or []):
        p.marca(*P1_MOTIVOS["otro"])

    p.parrafo(d.get("hea"), P1_HEA)
    p.parrafo(d.get("antecedentes"), P1_ANTECEDENTES)
    for k, x in P1_OBST.items():
        p.en_casilla(d.get(k), x, P1_OBST_Y)
    if d.get("obst_fum"):
        p.texto(_fmt_fecha(d.get("obst_fum")), *P1_FUM, size=8)

    for o in d.get("origen") or []:
        if o in P1_ORIGEN:
            p.marca(*P1_ORIGEN[o])

    if not hc.firmada:
        _overlay_borrador(c)
    c.showPage()

    # ------------------------- PÁGINA 2 -------------------------
    dibujar_formulario(c, 2)
    p = _Pluma(c)
    for k, (x0, x1, y) in P2_TEXTO.items():
        p.texto(d.get(k), x0, x1, y, centrado=k in ("ta_sis", "ta_dia", "fc", "sao2", "fr",
                                                   "pulso", "fcf", "temp"))
    total = _gcs_total(d)
    for k, (x0, x1) in P2_GCS.items():
        val = total if k == "total" else d.get(k)
        p.texto("" if val is None else val, x0, x1, P2_GCS_Y, size=8.5, centrado=True)

    for k, renglones in P2_EXAMEN.items():
        p.parrafo(d.get(k), renglones, size=8.5)

    for lab in d.get("labs") or []:
        if lab in P2_LABS:
            p.marca(*P2_LABS[lab])
    if d.get("labs_otros"):
        p.marca(*P2_LABS_OTROS_BOX)
    for im in d.get("imagenes") or []:
        if im in P2_IMAGENES:
            p.marca(*P2_IMAGENES[im])
    if d.get("imagenes_otras"):
        p.marca(*P2_IMAGENES_OTRAS_BOX)
    p.parrafo(d.get("diagnosticos"), P2_DIAGNOSTICOS)

    if not hc.firmada:
        _overlay_borrador(c)
    c.showPage()

    # ------------------------- PÁGINA 3 -------------------------
    dibujar_formulario(c, 3)
    p = _Pluma(c)
    p.parrafo(d.get("manejo"), P3_MANEJO)
    for pr in d.get("procedimientos") or []:
        if pr in P3_PROC:
            p.marca(*P3_PROC[pr])
    if d.get("proc_otros"):
        p.marca(*P3_PROC_OTROS_BOX)
        p.texto(d.get("proc_otros"), *P3_PROC_OTROS)
    ic = d.get("interconsulta")
    if ic in P3_INTERCONSULTA:
        p.marca(*P3_INTERCONSULTA[ic])
    if ic == "si":
        p.texto(d.get("especialidad"), *P3_ESPECIALIDAD)
        p.parrafo(d.get("especialista"), P3_ESPECIALISTA)
    dest = d.get("destino")
    if dest in P3_DESTINO:
        p.marca(*P3_DESTINO[dest])
    if dest == "referido":
        p.texto(d.get("referido_a"), *P3_REFERIDO)
    p.parrafo(d.get("observaciones"), P3_OBSERVACIONES)

    # Firmas
    medico_nombre = hc.firma_nombre or (_nombre_usuario(hc.medico) if hc.medico else "")
    exequatur = hc.firma_exequatur or (hc.medico.exequatur if hc.medico else "")
    p.texto(medico_nombre, *P3_MEDICO, P3_FIRMAS_Y, size=8.5, centrado=True)
    p.texto(exequatur, *P3_EXEQUATUR, P3_FIRMAS_Y, size=8.5, centrado=True)
    if hc.firmada:
        if hc.firmado_por and hc.firmado_por.firma_img:
            _dibujar_rubrica(c, hc.firmado_por.firma_img, *P3_FIRMA, P3_FIRMAS_Y, alto_max=34.0)
    else:
        _overlay_borrador(c)
    c.showPage()
    c.save()

    return buf.getvalue()


def generar_pdf_vacio(nombre_hospital: str | None) -> bytes:
    """Formulario en blanco con los logos configurados del hospital."""
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas as rl_canvas

    from hc_formato import configurar_fuentes, dibujar_formulario

    configurar_fuentes(current_app.static_folder)
    logo_h, logo_r = _logos(nombre_hospital)
    buf = BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=letter)
    c.setTitle("Historia Clínica Sala de Emergencia")
    c.setSubject(FORM_CODE)
    for n in (1, 2, 3):
        dibujar_formulario(c, n, logo_h, logo_r, nombre_hospital)
        c.showPage()
    c.save()
    return buf.getvalue()
