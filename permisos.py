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
ENDPOINTS_SOLO_SALA = {"perfil", "logout", "login", "static", "manifest", "sw", "offline", "healthz"}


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


def guardia_actual_de(u, hospital: str | None = None, ahora=None):
    """Día de la guardia en la que este médico está de turno ahora, o None."""
    if not es_medico(u):
        return None
    hospital = hospital or u.hospital
    ahora = ahora or now_local_naive()
    for d in guardias_vigentes(hospital, ahora):
        if any(m.id == u.id for m in medicos_de_calendario(hospital, d)):
            return d
    # Sustituto: cubre la guardia que declaró, desde su inicio hasta el
    # inicio de la siguiente (o hasta su fin si dura más de 24 h).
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

    La historia queda ligada al médico de turno que la tomó: otro médico sólo
    puede continuarla cuando el titular ya no está de turno (cambio de guardia).
    """
    if not es_medico(u) or hc.estado == "firmada":
        return False
    if hc.estado == "correccion" and hc.medico_id == u.id:
        return True  # el médico que la firmó corrige aunque no esté de turno
    if hc.estado == "atencion" and hc.medico_id:
        if hc.medico_id == u.id:
            return True  # el titular la termina aunque haya acabado su turno
        titular = hc.medico
        if titular is not None and en_turno(titular, hc.hospital):
            return False
    return en_turno(u, hc.hospital)


def es_traspaso(u, hc) -> bool:
    """El médico toma una historia en atención que era de otro (cambio de guardia)."""
    return hc.estado == "atencion" and bool(hc.medico_id) and hc.medico_id != u.id


def puede_eliminar_historia(u) -> bool:
    """Gerente de emergencias y administradores (útil para demostraciones)."""
    return modulos_total(u)


def puede_firmar(u, hc) -> bool:
    return puede_llenar(u, hc) and bool((u.exequatur or "").strip())
