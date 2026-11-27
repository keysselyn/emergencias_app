# sync_emergencias.py
"""
Sincroniza GuardiaEmergencia -> EmergencyRecord (clave única: fecha + hospital).

La guardia es la fuente de verdad para estos campos del registro diario:
    atenciones      = total_matutino + total_vespertino + total_nocturno
    ingresos        = ingresados_total
    traslados       = referidos
    defunciones     = fallecidos
    eventualidades  = eventualidades

Estos campos NO existen en la guardia, por lo que nunca se tocan:
    alta_voluntario, motivo_traslado, hospital_referencia

Ninguna función hace commit: lo hace la ruta que las llama, para que
guardia y registro se guarden en la misma transacción.
"""
from models import db, EmergencyRecord, GuardiaEmergencia


def datos_desde_guardia(g) -> dict:
    """Valores del registro diario que se derivan de una guardia."""
    return {
        "atenciones": (
            (g.total_matutino or 0)
            + (g.total_vespertino or 0)
            + (g.total_nocturno or 0)
        ),
        "ingresos": g.ingresados_total or 0,
        "traslados": g.referidos or 0,
        "defunciones": g.fallecidos or 0,
        "eventualidades": g.eventualidades or "",
    }


def tiene_datos_manuales(rec) -> bool:
    """True si el registro tiene datos que solo existen ahí (no vienen de la guardia)."""
    return bool(
        (rec.alta_voluntario or 0) > 0
        or (rec.motivo_traslado or "").strip()
        or (rec.hospital_referencia or "").strip()
    )


def sync_record_desde_guardia(g, old_key=None, overwrite=True):
    """
    Crea o actualiza el EmergencyRecord de (g.fecha, g.hospital).

    old_key: (fecha, hospital) que tenía la guardia ANTES de editarla.
             Si cambió, el registro anterior se mueve a la nueva clave
             (o se elimina si ya existía uno nuevo y no tiene datos manuales).
    overwrite: si False, solo crea registros faltantes y no pisa los existentes.

    Devuelve (registro, fue_creado).
    """
    datos = datos_desde_guardia(g)

    rec = EmergencyRecord.query.filter_by(fecha=g.fecha, hospital=g.hospital).first()

    # La guardia cambió de fecha u hospital
    if old_key and old_key != (g.fecha, g.hospital):
        old_rec = EmergencyRecord.query.filter_by(
            fecha=old_key[0], hospital=old_key[1]
        ).first()
        if old_rec:
            if rec is None:
                old_rec.fecha = g.fecha
                old_rec.hospital = g.hospital
                rec = old_rec
            elif not tiene_datos_manuales(old_rec):
                db.session.delete(old_rec)

    if rec is None:
        rec = EmergencyRecord(
            fecha=g.fecha,
            hospital=g.hospital,
            created_by_id=g.created_by_id,
            **datos,
        )
        db.session.add(rec)
        return rec, True

    if overwrite:
        for campo, valor in datos.items():
            setattr(rec, campo, valor)
    return rec, False


def quitar_record_de_guardia(g) -> bool:
    """
    Al eliminar una guardia, elimina su registro diario SOLO si no tiene
    datos manuales. Devuelve True si lo eliminó.
    """
    rec = EmergencyRecord.query.filter_by(fecha=g.fecha, hospital=g.hospital).first()
    if rec and not tiene_datos_manuales(rec):
        db.session.delete(rec)
        return True
    return False


def backfill(overwrite=False):
    """
    Recorre todas las guardias existentes y crea los registros diarios que falten.
    Con overwrite=True también actualiza los ya existentes con los datos de la guardia.
    Devuelve (creados, actualizados).
    """
    creados = actualizados = 0
    for g in GuardiaEmergencia.query.order_by(GuardiaEmergencia.fecha.asc()).all():
        _, fue_creado = sync_record_desde_guardia(g, overwrite=overwrite)
        if fue_creado:
            creados += 1
        elif overwrite:
            actualizados += 1
    return creados, actualizados
