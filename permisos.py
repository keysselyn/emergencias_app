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
from datetime import timedelta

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
#   Facturación: SÓLO la Sala de Emergencia (ni dashboard, ni registro
#   diario, ni guardias, ni internamientos). Aplicado en app.before_request.
# ----------------------------------------------------------------------
SOLO_SALA = FACTURACION
ENDPOINTS_SOLO_SALA = {"perfil", "logout", "login", "static", "manifest", "sw", "offline", "healthz"}


def solo_sala(u) -> bool:
    return rol(u) in SOLO_SALA and not _es_admin(u)


def endpoint_permitido_solo_sala(endpoint: str | None) -> bool:
    endpoint = endpoint or ""
    return endpoint.startswith("hc.") or endpoint in ENDPOINTS_SOLO_SALA


def modulos_ver(u) -> bool:
    return rol(u) in MODULOS_VER or _es_admin(u)


def modulos_crear(u) -> bool:
    return rol(u) in MODULOS_CREAR or _es_admin(u)


def modulos_total(u) -> bool:
    return rol(u) == "gerente_emergencias" or _es_admin(u)


# ----------------------------------------------------------------------
#   Turno de guardia
# ----------------------------------------------------------------------
def dia_de_guardia(ahora=None):
    ahora = ahora or now_local_naive()
    d = ahora.date()
    return d - timedelta(days=1) if ahora.hour < HORA_CAMBIO_GUARDIA else d


def medicos_de_calendario(hospital: str, dia) -> list:
    """Médicos programados en el calendario de guardias para ese día."""
    if not hospital:
        return []
    filas = GuardiaCalendarioMensual.query.filter_by(
        hospital=hospital, anio=dia.year, mes=dia.month
    ).all()
    return [f.medico for f in filas if dia.day in f.dias_list and f.medico]


def sustituciones_del_dia(hospital: str, dia) -> list:
    if not hospital:
        return []
    return (
        GuardiaSustitucion.query.filter_by(hospital=hospital, fecha=dia)
        .order_by(GuardiaSustitucion.created_at.asc())
        .all()
    )


def en_turno(u, hospital: str | None = None, ahora=None) -> bool:
    if not es_medico(u):
        return False
    hospital = hospital or u.hospital
    dia = dia_de_guardia(ahora)
    if any(m.id == u.id for m in medicos_de_calendario(hospital, dia)):
        return True
    return any(s.medico_id == u.id for s in sustituciones_del_dia(hospital, dia))


def puede_llenar(u, hc) -> bool:
    """Puede escribir la parte médica de la historia."""
    if not es_medico(u) or hc.estado == "firmada":
        return False
    if hc.estado == "correccion" and hc.medico_id == u.id:
        return True  # el médico que la firmó corrige aunque no esté de turno
    return en_turno(u, hc.hospital)


def puede_firmar(u, hc) -> bool:
    return puede_llenar(u, hc) and bool((u.exequatur or "").strip())
