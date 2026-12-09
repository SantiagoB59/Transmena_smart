"""
Validador central de kilometraje.

Todas las escrituras de km (vehículos, mantenimientos, planes, viajes e
importación) deben pasar por aquí. Así una corrección manual descabellada
no vuelve a generar alertas falsas de vencimiento.

Reglas por defecto:
- entero >= 0
- tope absoluto configurable (KM_MAXIMO, 10.000.000)
- salto máximo entre lecturas del mismo activo (KM_SALTO_MAXIMO, 50.000)
- el km no puede bajar respecto del último valor conocido
  (se permite una tolerancia pequeña de 5 km por redondeo)

Los valores se pueden ajustar con variables de entorno sin tocar código.
Un descenso real solo se permite con `correccion=True`, que debe venir
de un flujo explícito y auditado (no de un formulario normal).
"""

import os


class KmInvalido(ValueError):
    """Kilometraje rechazado por el guardián central."""


def _limite(nombre, valor_por_defecto):
    try:
        return int(os.getenv(nombre, valor_por_defecto))
    except (TypeError, ValueError):
        return valor_por_defecto


KM_MAXIMO = _limite('KM_MAXIMO', '10000000')
KM_SALTO_MAXIMO = _limite('KM_SALTO_MAXIMO', '50000')
KM_TOLERANCIA = _limite('KM_TOLERANCIA', '5')


def normalizar_km(valor, campo='km'):
    """Convierte a entero y valida el rango absoluto."""
    if valor is None or valor == '':
        raise KmInvalido(f'{campo} requerido')

    try:
        km = int(valor)
    except (TypeError, ValueError):
        raise KmInvalido(f'{campo} debe ser numérico entero')

    if km < 0:
        raise KmInvalido(f'{campo} no puede ser negativo')

    if km > KM_MAXIMO:
        raise KmInvalido(
            f'{campo} {km:,} supera el máximo permitido '
            f'de {KM_MAXIMO:,} km'
        )

    return km


def validar_km(km, *, km_anterior=None, campo='km', correccion=False):
    """
    Valida una lectura de km.

    km_anterior: último km conocido del vehículo/ítem.
    correccion: True solo para un flujo explícito de corrección histórica.
    """
    km = normalizar_km(km, campo)

    if km_anterior is None or correccion:
        return km

    anterior = normalizar_km(km_anterior, f'{campo} anterior')

    if km < anterior - KM_TOLERANCIA:
        raise KmInvalido(
            f'{campo} {km:,} es menor al último registrado '
            f'({anterior:,}). Si es una corrección, debe hacerse '
            'por el flujo de corrección auditada.'
        )

    if km - anterior > KM_SALTO_MAXIMO:
        raise KmInvalido(
            f'Salto de {km - anterior:,} km es demasiado grande '
            f'(máximo {KM_SALTO_MAXIMO:,} km entre lecturas).'
        )

    return km


def ultimo_km_conocido(vehiculo, vpi=None):
    """Mayor km confiable entre vehículo y plan."""
    valores = []

    if vehiculo is not None:
        valores.append(getattr(vehiculo, 'km_actual', None) or 0)

    if vpi is not None:
        valores.append(getattr(vpi, 'ultimo_km', None) or 0)

    return max(valores) if valores else None


def recalibrar_base_km(vehiculo, km):
    """
    Alinea la base GPS con un km confirmado, para que km_estimado no
    siga arrastrando el valor descabellado anterior.
    """
    vehiculo.km_actual = km
    vehiculo.km_base_control = km
    vehiculo.km_gps_inicial = vehiculo.km_gps or 0
