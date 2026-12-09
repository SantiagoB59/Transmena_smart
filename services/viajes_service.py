from extensions import db
from services.km_service import (
    ultimo_km_conocido,
    validar_km
)


def finalizar_viaje(viaje, km_fin, observaciones=None):

    km_anterior = ultimo_km_conocido(viaje.remolque)

    if viaje.km_inicio is not None:
        km_anterior = max(
            km_anterior or 0,
            viaje.km_inicio
        )

    km_fin = validar_km(
        km_fin,
        km_anterior=km_anterior,
        campo='km_fin'
    )

    viaje.km_fin = km_fin
    viaje.observaciones = observaciones

    viaje.km_recorrido = km_fin - (viaje.km_inicio or 0)
    viaje.estado = "FINALIZADO"

    # Actualizar únicamente el remolque
    if viaje.remolque:
        viaje.remolque.km_actual = km_fin

    db.session.commit()

    return viaje
