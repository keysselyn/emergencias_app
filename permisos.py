"""
permisos.py

Roles y permisos de la Sala de Emergencia (Historia Clínica DEM-FOCEAS-001).

| Rol                       | Admisión (datos generales y personales) | Ver historia completa / imprimir | Comentar y devolver | Llenar y firmar |
|---------------------------|-----------------------------------------|----------------------------------|---------------------|-----------------|
| Enfermera                 | Sí                                      | No                               | No                  | No              |
| Facturador de admisión    | Sí                                      | Sólo firmadas, sólo lectura      | No                  | No              |
| Encargado de facturación  | Sí                                      | Sólo firmadas, sólo lectura      | No                  | No              |
| Médico                    | Sí                                      | Sí                               | No                  | Sólo de turno*  |
| Gerente de emergencias    | No                                      | Sí, sólo lectura                 | Sí                  | No              |
| Encargado de auditoría    | No                                      | Sí, sólo lectura                 | Sí                  | No              |
| Director                  | No                                      | Sí, sólo lectura                 | Sí                  | No              |

* El médico de turno sale del calendario de guardias. Un médico que no está en el
  calendario puede declararse sustituto del día (queda registrado). Una historia
  devuelta para corrección la puede corregir el médico que la firmó.

La administración de usuarios y hospitales sigue con las casillas de siempre
(administrador general / administrador de hospital), independiente del rol.
Los administradores sin rol pueden registrar admisiones y ver historias.
"""

from __future__ import annotations

import os
from datetime import datetime, time, timedelta

from models import GuardiaCalendarioMensual, GuardiaSustitucion, now_local_naive

ROLES = {
    "medico": "Médico",
    "enfermera": "Enfermera",
    "facturador_admision": "Facturador de admisión",
    "encargado_facturacion": "Encargado de facturación",
    "gerente_emergencias": "Gerente de emergencias",
    "auditoria": "Encargado de auditoría",
    "director": "Director",
}

ADMISION = {"enfermera", "facturador_admision", "encargado_facturacion", "medico"}
FACTURACION = {"facturador_admision", "encargado_facturacion"}
SUPERVISION = {"director", "gerente_emergencias", "auditoria"}

# Hora en que cambia la guardia (las guardias de 24 h empiezan a esta hora).
# Antes de esa hora, la guardia vigente es la del día anterior.
HORA_CAMBIO_GUARDIA = int(os.getenv("GUARDIA_HORA_CAMBIO", "8"))


def rol(u) -> str:
    """Rol asignado por un administrador. (Los usuarios que ya tenían exequátur
    se migraron a 'medico' al crear la columna; ver bootstrap.migrar_roles.)
    Escribir un exequátur en el perfil NO convierte a nadie en médico."""
    if not u or not getattr(u, "is_authenticated", True):
        return ""
    return (getattr(u, "rol", None) or "").strip()


def rol_nombre(u) -> str:
    r = rol(u)
    if r:
        return ROLES.get(r, r)
    if getattr(u, "is_admin", False):
        return "Admin general"
    if getattr(u, "is_hospital_admin", False):
        return "Admin de hospital"
    return "Sin rol asignado"


def _es_admin(u) -> bool:
    return bool(getattr(u, "is_admin", False) or getattr(u, "is_hospital_admin", False))


def es_medico(u) -> bool:
    return rol(u) == "medico"


def puede_admision(u) -> bool:
    return rol(u) in ADMISION or _es_admin(u)


def puede_comentar(u) -> bool:
    return rol(u) in SUPERVISION or bool(getattr(u, "is_admin", False))


def puede_ver_clinica(u, hc=None) -> bool:
    """Ver la historia completa (sólo lectura) e imprimirla."""
    r = rol(u)
    if r in SUPERVISION or r == "medico" or _es_admin(u):
        return True
    if r in FACTURACION:
        return hc is None or hc.estado == "firmada"
    return False


def ve_firmadas(u) -> bool:
    return puede_ver_clinica(u) or rol(u) in FACTURACION


# ----------------------------------------------------------------------
#   Módulos Guardias e Internamientos
#
#   | Rol                                   | Ver | Crear/editar | Borrar + calendario |
#   |---------------------------------------|-----|--------------|---------------------|
#   | Médico                                | Sí  | Sí           | No                  |
#   | Gerente de emergencias                | Sí  | Sí           | Sí (control total)  |
#   | Director, auditoría                   | Sí  | No           | No                  |
#   | Facturación, enfermera, sin rol       | No  | No           | No                  |
#   | Administrador general o de hospital   | Sí  | Sí           | Sí                  |
# ----------------------------------------------------------------------
MODULOS_VER = {"medico", "gerente_emergencias", "director", "auditoria"}
MODULOS_CREAR = {"medico", "gerente_emergencias"}


# ----------------------------------------------------------------------
#   Facturación y enfermería: SÓLO la Sala de Emergencia (ni dashboard, ni
#   registro diario, ni guardias, ni internamientos). En app.before_request.
# ----------------------------------------------------------------------
SOLO_SALA = FACTURACION | {"enfermera"}
ENDPOINTS_SOLO_SALA = {"perfil", "rubrica_img", "logout", "login", "static", "manifest", "sw", "offline", "healthz"}


def solo_sala(u) -> bool:
    return rol(u) in SOLO_SALA and not _es_admin(u)


def endpoint_permitido_solo_sala(endpoint: str | None) -> bool:
    endpoint = endpoint or ""
    return endpoint.startswith(("hc.", "sns.")) or endpoint in ENDPOINTS_SOLO_SALA


# ----------------------------------------------------------------------
#   Indicadores SNS: suben las historias firmadas a la plataforma del SNS.
#   El médico no hace este paso (se le descarga a admisión/facturación).
# ----------------------------------------------------------------------
SNS = FACTURACION | {"enfermera", "gerente_emergencias"}


def puede_sns(u) -> bool:
    return rol(u) in SNS or _es_admin(u)


def puede_configurar_sns(u) -> bool:
    return rol(u) == "gerente_emergencias" or _es_admin(u)


def modulos_ver(u) -> bool:
    return rol(u) in MODULOS_VER or _es_admin(u)


def modulos_crear(u) -> bool:
    return rol(u) in MODULOS_CREAR or _es_admin(u)


def modulos_total(u) -> bool:
    return rol(u) == "gerente_emergencias" or _es_admin(u)


def puede_editar_guardia(u, guardia) -> bool:
    """Médico: sólo las guardias que él registró. Gerente y admin: todas."""
    if modulos_total(u):
        return True
    return modulos_crear(u) and guardia.created_by_id == u.id


# ----------------------------------------------------------------------
#   Turno de guardia
#
#   Cada hospital configura la hora de inicio y la duración del turno
#   (por defecto 8:00 a. m. y 24 h: de 8 a 8 del día siguiente). El médico
#   de turno es el del calendario para la guardia que está vigente, o quien
#   se declaró sustituto de esa guardia.
# ----------------------------------------------------------------------
DURACION_POR_DEFECTO = 24


def _cache():
    """Memoria por solicitud (evita repetir consultas en la misma pantalla)."""
    try:
        from flask import g, has_request_context
        if has_request_context():
            if not hasattr(g, "_turnos_cache"):
                g._turnos_cache = {}
            return g._turnos_cache
    except Exception:
        pass
    return {}


def horario(hospital: str | None) -> tuple[int, int]:
    """(hora de inicio 0-23, duración en horas) del turno de ese hospital."""
    c = _cache()
    if ("horario", hospital) in c:
        return c[("horario", hospital)]
    inicio, duracion = HORA_CAMBIO_GUARDIA, DURACION_POR_DEFECTO
    if hospital:
        from models import Hospital
        h = Hospital.query.filter_by(nombre=hospital).first()
        if h is not None:
            if h.guardia_hora_inicio is not None:
                inicio = int(h.guardia_hora_inicio)
            if h.guardia_duracion_horas:
                duracion = int(h.guardia_duracion_horas)
    c[("horario", hospital)] = (inicio, duracion)
    return inicio, duracion


def horario_texto(hospital: str | None) -> str:
    inicio, duracion = horario(hospital)
    fin = (inicio + duracion) % 24

    def h12(x):
        return f"{(x % 12) or 12}:00 {'a. m.' if x < 12 else 'p. m.'}"

    dias = (inicio + duracion) // 24
    dia = "" if dias == 0 else (" del día siguiente" if dias == 1 else f" ({dias} días después)")
    return f"{h12(inicio)} a {h12(fin)}{dia} · {duracion} h"


def _inicio_turno(dia, inicio):
    return datetime.combine(dia, time(hour=inicio))


def dia_de_guardia(ahora=None, hospital: str | None = None):
    """Día de la guardia que empezó más recientemente (antes de la hora de
    inicio, es la del día anterior)."""
    ahora = ahora or now_local_naive()
    inicio, _ = horario(hospital)
    d = ahora.date()
    return d - timedelta(days=1) if ahora.hour < inicio else d


def guardias_vigentes(hospital: str | None, ahora=None) -> list:
    """Días de guardia cuyo turno cubre este momento (más de uno si dura >24 h)."""
    ahora = ahora or now_local_naive()
    inicio, duracion = horario(hospital)
    dias = []
    for k in range(0, duracion // 24 + 2):
        d = ahora.date() - timedelta(days=k)
        ini = _inicio_turno(d, inicio)
        if ini <= ahora < ini + timedelta(hours=duracion):
            dias.append(d)
    return dias


def medicos_de_calendario(hospital: str, dia) -> list:
    """Médicos programados en el calendario de guardias para ese día."""
    if not hospital:
        return []
    c = _cache()
    clave = ("cal", hospital, dia.year, dia.month)
    if clave not in c:
        c[clave] = GuardiaCalendarioMensual.query.filter_by(
            hospital=hospital, anio=dia.year, mes=dia.month
        ).all()
    return [f.medico for f in c[clave] if dia.day in f.dias_list and f.medico]


def sustituciones_del_dia(hospital: str, dia) -> list:
    if not hospital:
        return []
    return (
        GuardiaSustitucion.query.filter_by(hospital=hospital, fecha=dia)
        .order_by(GuardiaSustitucion.created_at.asc())
        .all()
    )


def medicos_efectivos(hospital: str | None, dia) -> list:
    """Médicos que de verdad hacen la guardia de ese día: los del calendario,
    menos los que cambiaron o cedieron su guardia, más quienes la cubren."""
    if not hospital or not dia:
        return []
    sust = sustituciones_del_dia(hospital, dia)
    reemplazados = {s.sustituye_a_id for s in sust if s.sustituye_a_id}
    presentes = [m for m in medicos_de_calendario(hospital, dia) if m.id not in reemplazados]
    presentes += [s.medico for s in sust if s.medico]
    return list({m.id: m for m in presentes if es_medico(m)}.values())


def medico_de_guardia(hospital: str | None, dia):
    """Médico responsable de los pacientes de esa guardia (o None si no hay o si
    hay más de uno: entonces el paciente lo toma el médico de turno que lo atienda)."""
    efectivos = medicos_efectivos(hospital, dia)
    return efectivos[0] if len(efectivos) == 1 else None


def guardia_actual_de(u, hospital: str | None = None, ahora=None):
    """Día de la guardia en la que este médico está de turno ahora, o None."""
    if not es_medico(u):
        return None
    hospital = hospital or u.hospital
    ahora = ahora or now_local_naive()
    for d in guardias_vigentes(hospital, ahora):
        if any(m.id == u.id for m in medicos_efectivos(hospital, d)):
            return d
    # Sustituto declarado: cubre la guardia desde su inicio hasta el inicio de
    # la siguiente (o hasta su fin si dura más de 24 h).
    inicio, duracion = horario(hospital)
    d = dia_de_guardia(ahora, hospital)
    for dia in {d, *guardias_vigentes(hospital, ahora)}:
        ini = _inicio_turno(dia, inicio)
        if ini <= ahora < ini + timedelta(hours=max(duracion, 24)):
            if any(s.medico_id == u.id for s in sustituciones_del_dia(hospital, dia)):
                return dia
    return None


def en_turno(u, hospital: str | None = None, ahora=None) -> bool:
    return guardia_actual_de(u, hospital, ahora) is not None


def puede_llenar(u, hc) -> bool:
    """Puede escribir la parte médica de la historia.

    Cada médico es responsable de las historias de su servicio: la que tomó
    queda a su nombre y sólo él la llena, corrige y firma, esté o no de turno.
    Pasarla a otro médico lo hacen el gerente o auditoría (reasignar).
    Un paciente que nadie ha tomado lo toma el médico que está de turno.
    """
    if not es_medico(u) or hc.estado == "firmada":
        return False
    if hc.medico_id:
        return hc.medico_id == u.id
    return en_turno(u, hc.hospital)


REASIGNAN = {"gerente_emergencias", "auditoria"}


def puede_reasignar(u) -> bool:
    """Pasar una historia sin firmar a otro médico: gerente, auditoría y administradores."""
    return rol(u) in REASIGNAN or _es_admin(u)


def puede_corregir_firmada(u) -> bool:
    """Corregir una historia ya firmada conservando la firma del médico tratante:
    sólo gerencia de emergencias y auditoría (queda en la bitácora)."""
    return rol(u) in REASIGNAN


def ve_panel_medicos(u) -> bool:
    """Panel de historias por médico: dirección, gerencia, auditoría y admin
    ven a todos; cada médico ve sólo lo suyo."""
    return rol(u) in SUPERVISION or _es_admin(u) or es_medico(u)


def ve_auditoria_expedientes(u) -> bool:
    """Revisión de historias firmadas incompletas (para evitar glosas)."""
    return rol(u) in SUPERVISION or rol(u) == "encargado_facturacion" or _es_admin(u)


def historia_atrasada(hc, ahora=None) -> bool:
    """Historia sin firmar que viene de una guardia que ya terminó."""
    if hc.estado not in ("espera", "atencion", "correccion") or not hc.medico_id:
        return False
    ahora = ahora or now_local_naive()
    if hc.turno_fecha:
        return hc.turno_fecha not in guardias_vigentes(hc.hospital, ahora)
    _, duracion = horario(hc.hospital)
    ref = hc.atencion_at or hc.llegada_at
    return bool(ref and ahora - ref > timedelta(hours=duracion))


def puede_eliminar_historia(u) -> bool:
    """Gerente de emergencias y administradores (útil para demostraciones)."""
    return modulos_total(u)


def puede_firmar(u, hc) -> bool:
    return puede_llenar(u, hc) and bool((u.exequatur or "").strip())
