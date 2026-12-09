from flask import (
    Blueprint,
    jsonify,
    request,
    send_file
)
from openpyxl.drawing.image import Image
from datetime import (
    datetime,
    timedelta,
    date,
    time,
)

from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import (
    Font,
    PatternFill,
    Alignment,
    Border,
    Side
)
from openpyxl.drawing.image import Image
import os

from models import (
    Alerta,
    Vehiculo,
    Mantenimiento
)
from services.km_service import KM_TOLERANCIA
from models import (
    Mantenimiento,
    MaquinariaMantenimiento,
    Vehiculo,
    Maquinaria,
    MantenimientoProgramado,
    PlanItem,
    VehiculoPlanItem,
    MaquinariaPlanItem
)

reportes_bp = Blueprint(
    'reportes',
    __name__
)

# =====================================================
# HELPERS FECHAS
# =====================================================

def obtener_rango_fechas():

    tipo = request.args.get(
        'tipo',
        'mensual'
    )

    hoy = datetime.now()

    # =========================================
    # DIARIO
    # =========================================

    if tipo == 'diario':

        inicio = hoy.replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0
        )

        fin = hoy

    # =========================================
    # SEMANAL
    # =========================================

    elif tipo == 'semanal':

        inicio = hoy - timedelta(days=7)

        fin = hoy

    # =========================================
    # MENSUAL
    # =========================================

    elif tipo == 'mensual':

        inicio = hoy - timedelta(days=30)

        fin = hoy

    # =========================================
    # RANGO PERSONALIZADO
    # =========================================

    else:

        fecha_inicio = request.args.get(
            'fecha_inicio'
        )

        fecha_fin = request.args.get(
            'fecha_fin'
        )

        inicio = datetime.strptime(
            fecha_inicio,
            '%Y-%m-%d'
        )

        fin = datetime.strptime(
            fecha_fin,
            '%Y-%m-%d'
        )

    return inicio, fin


# =====================================================
# HELPERS INDICADOR DE MANTENIMIENTO
# =====================================================

TIPO_ALERTA_INDICADOR = 'MANTENIMIENTO'


def obtener_rango_indicador():
    """
    Rango único para el indicador de pantalla y para el Excel.

    Antes:
      - pantalla: hoy - 30 días
      - Excel: desde el día 1 del mes

    Ahora ambos usan exactamente el mismo rango.
    """
    tipo = request.args.get('tipo', 'mensual')
    hoy = date.today()

    if tipo == 'diario':
        return hoy, hoy

    if tipo == 'semanal':
        return hoy - timedelta(days=6), hoy

    if tipo == 'mensual':
        return hoy.replace(day=1), hoy

    fecha_inicio = request.args.get('fecha_inicio')
    fecha_fin = request.args.get('fecha_fin')

    if not fecha_inicio or not fecha_fin:
        return hoy.replace(day=1), hoy

    inicio = datetime.strptime(fecha_inicio, '%Y-%m-%d').date()
    fin = datetime.strptime(fecha_fin, '%Y-%m-%d').date()

    return inicio, fin


def _fecha_de_alerta(alerta):
    if isinstance(alerta.created_at, datetime):
        return alerta.created_at.date()
    return alerta.created_at


def _momento_efectivo_mantenimiento(mantenimiento):
    """
    Fecha real de la ejecución a efectos del informe.

    Se usa la mayor entre la fecha del mantenimiento y su fecha de
    registro. Así una factura cargada después sigue sumando en el
    consolidado en que venció la alerta, y un mantenimiento registrado
    el mismo día de la alerta no queda descartado por tener una fecha
    manual anterior.
    """
    momento = None

    fecha = getattr(mantenimiento, 'fecha', None)

    if isinstance(fecha, datetime):
        momento = fecha
    elif isinstance(fecha, date):
        momento = datetime.combine(fecha, time.min)

    creado = getattr(mantenimiento, 'created_at', None)

    if isinstance(creado, datetime):
        if momento is None or creado > momento:
            momento = creado

    return momento


def existe_mantenimiento_posterior(alerta):
    """
    Una alerta se considera atendida solo si existe un mantenimiento
    completado, posterior a su creación, sobre el MISMO ítem del plan.

    Se consulta sin limitar por el rango del reporte: si una alerta de
    octubre se atendió en noviembre, debe dejar de contar como pendiente.
    """
    fecha_alerta = _fecha_de_alerta(alerta)
    momento_alerta = (
        datetime.combine(fecha_alerta, time.min)
        if fecha_alerta
        else None
    )

    ultimo_km = (alerta.metadata_json or {}).get('ultimo_km')

    def posterior(mantenimiento):
        momento = _momento_efectivo_mantenimiento(mantenimiento)

        if not (
            momento is None
            or momento_alerta is None
            or momento >= momento_alerta
        ):
            return False

        km_ejecucion = getattr(mantenimiento, 'km', None)

        if ultimo_km is not None and km_ejecucion is not None:
            try:
                if int(km_ejecucion) < int(ultimo_km) - KM_TOLERANCIA:
                    return False
            except (TypeError, ValueError):
                pass

        return True

    if alerta.vehiculo_id:
        mantenimientos = Mantenimiento.query.filter(
            Mantenimiento.completado == True,
            Mantenimiento.vehiculo_plan_item_id
            == alerta.vehiculo_plan_item_id
        ).all()

        return any(posterior(m) for m in mantenimientos)

    if alerta.maquinaria_id:
        mantenimientos = MaquinariaMantenimiento.query.filter(
            MaquinariaMantenimiento.completado == True,
            MaquinariaMantenimiento.maquinaria_plan_item_id
            == alerta.maquinaria_plan_item_id
        ).all()

        return any(posterior(m) for m in mantenimientos)

    return False


def _numero_detalle(valor):
    """
    Formatea kilometrajes/horas con separador de miles colombiano.
    """
    if valor is None:
        return '—'

    try:
        return f"{float(valor):,.0f}".replace(',', '.')
    except (TypeError, ValueError):
        return str(valor)


def serializar_alerta_pendiente(alerta):
    """
    Detalle legible de una alerta MANTENIMIENTO activa que todavía no
    tiene una ejecución posterior sobre el mismo ítem del plan.

    Se usa para el desplegable de "Mantenimientos pendientes" del
    indicador HSEQ, uno por cada tipo (preventivo, correctivo,
    inspección).
    """
    metadata = alerta.metadata_json or {}

    vpi = (
        VehiculoPlanItem.query.get(alerta.vehiculo_plan_item_id)
        if alerta.vehiculo_plan_item_id
        else None
    )

    mpi = (
        MaquinariaPlanItem.query.get(alerta.maquinaria_plan_item_id)
        if alerta.maquinaria_plan_item_id
        else None
    )

    # -------------------------------------------------
    # ACTIVO
    # -------------------------------------------------

    if alerta.vehiculo_id:
        tipo_activo = 'VEHICULO'
        nombre_activo = (
            alerta.vehiculo.placa
            if alerta.vehiculo
            else metadata.get('vehiculo')
        )

    elif alerta.maquinaria_id:
        tipo_activo = 'MAQUINARIA'
        nombre_activo = (
            alerta.maquinaria.codigo
            if alerta.maquinaria
            else metadata.get('maquinaria')
        )

    else:
        tipo_activo = None
        nombre_activo = None

    plan = alerta.plan_item

    mantenimiento = (
        plan.nombre if plan else metadata.get('plan_item')
    )

    sistema = plan.sistema if plan else None

    # -------------------------------------------------
    # CONTROL (KM / DIAS / HORAS)
    # -------------------------------------------------

    control = None
    ultimo = None
    actual = None
    programado = None
    restante = None
    unidad = ''
    detalle_control = 'Sin control parametrizado'

    if vpi:
        control = vpi.tipo_control
        ultimo = vpi.ultimo_km
        actual = (
            vpi.vehiculo.km_estimado
            if vpi.vehiculo
            else metadata.get('km_actual')
        )
        programado = vpi.calcular_programado()
        restante = vpi.calcular_restante()

        if control == 'KM':
            unidad = 'km'
            detalle_control = (
                f"Último KM: {_numero_detalle(ultimo)} · "
                f"KM actual: {_numero_detalle(actual)} · "
                f"Programado: {_numero_detalle(programado)} km · "
                f"Restante: {_numero_detalle(restante)} km"
            )

        elif control == 'DIAS':
            unidad = 'días'
            detalle_control = (
                f"Última fecha: {vpi.ultima_fecha} · "
                f"Frecuencia: {_numero_detalle(vpi.frecuencia_valor)} días · "
                f"Programado: {programado} · "
                f"Restante: {_numero_detalle(restante)} días"
            )

    elif mpi:
        control = 'HORAS'
        ultimo = mpi.ultima_horas
        actual = (
            mpi.maquinaria.horometro_actual
            if mpi.maquinaria
            else None
        )
        programado = mpi.calcular_horas_programadas()
        restante = mpi.calcular_horas_restantes()
        unidad = 'h'
        detalle_control = (
            f"Últimas horas: {_numero_detalle(ultimo)} · "
            f"Horómetro actual: {_numero_detalle(actual)} · "
            f"Programado: {_numero_detalle(programado)} h · "
            f"Restante: {_numero_detalle(restante)} h"
        )

    # -------------------------------------------------
    # FECHAS
    # -------------------------------------------------

    if isinstance(alerta.created_at, datetime):
        fecha_reporte = alerta.created_at.date().isoformat()
        dias_pendiente = (
            date.today() - alerta.created_at.date()
        ).days
    else:
        fecha_reporte = str(alerta.created_at)
        dias_pendiente = None

    if hasattr(programado, 'isoformat'):
        programado = programado.isoformat()

    return {
        'alerta_id': alerta.id,
        'tipo_activo': tipo_activo,
        'activo': nombre_activo,
        'sistema': sistema,
        'mantenimiento': mantenimiento,
        'categoria': alerta.categoria,
        'prioridad': alerta.prioridad,
        'estado': alerta.estado,
        'fecha_reporte': fecha_reporte,
        'dias_pendiente': dias_pendiente,
        'control': control,
        'ultimo': ultimo,
        'actual': actual,
        'programado': programado,
        'restante': restante,
        'unidad': unidad,
        'detalle_control': detalle_control,
        'mensaje': alerta.mensaje,
    }


def _fecha_registro(valor):
    if valor is None:
        return None

    if isinstance(valor, datetime):
        return valor.date().isoformat()

    if hasattr(valor, 'isoformat'):
        return valor.isoformat()

    return str(valor)


# Mapa único de tipos: se usa en pantalla y en Excel para que cada
# indicador reciba exactamente los registros de su tipo.
TIPO_MANTENIMIENTO_INDICADOR = {

    'PREVENTIVO': 'preventivo',
    'PR': 'preventivo',

    'CORRECTIVO': 'correctivo',
    'COR': 'correctivo',
    'CO': 'correctivo',

    'INSPECCION': 'inspecciones',
    'INSPECCIÓN': 'inspecciones',
    'INS': 'inspecciones',
    'I': 'inspecciones'
}


def serializar_registro_indicador(registro, origen):
    """
    Serializa una alerta o un mantenimiento para el detalle de registros
    por tipo de mantenimiento.

    origen = 'ALERTA' | 'MANTENIMIENTO'
    """
    es_alerta = origen == 'ALERTA'

    metadata = (
        registro.metadata_json or {}
        if es_alerta
        else {}
    )

    plan = getattr(registro, 'plan_item', None)

    if plan is None:
        vpi = getattr(registro, 'vehiculo_plan_item', None)
        mpi = getattr(registro, 'maquinaria_plan_item', None)

        if vpi and vpi.plan_item:
            plan = vpi.plan_item
        elif mpi and mpi.plan_item:
            plan = mpi.plan_item

    # -------------------------------------------------
    # ACTIVO
    # -------------------------------------------------

    if getattr(registro, 'vehiculo_id', None):
        tipo_activo = 'VEHICULO'
        activo = (
            registro.vehiculo.placa
            if getattr(registro, 'vehiculo', None)
            else metadata.get('vehiculo')
        )

    elif getattr(registro, 'maquinaria_id', None):
        tipo_activo = 'MAQUINARIA'
        activo = (
            registro.maquinaria.codigo
            if getattr(registro, 'maquinaria', None)
            else metadata.get('maquinaria')
        )

    else:
        tipo_activo = None
        activo = None

    # -------------------------------------------------
    # TIPO / FECHA / ESTADO
    # -------------------------------------------------

    if es_alerta:
        tipo = (
            plan.tipo_mantenimiento
            if plan
            else (
                (metadata.get('tipo') or '').upper()
            )
        )
        fecha = registro.created_at
        estado = registro.estado
        categoria = registro.categoria
        prioridad = registro.prioridad
        completado = registro.estado == 'RESUELTA'
        descripcion = registro.mensaje or registro.titulo
        detalle_control = serializar_alerta_pendiente(
            registro
        )['detalle_control']

    else:
        tipo = (registro.tipo or '').upper()
        fecha = registro.fecha
        estado = (
            'COMPLETADO'
            if registro.completado
            else 'PENDIENTE'
        )
        categoria = None
        prioridad = None
        completado = bool(registro.completado)
        descripcion = registro.observaciones
        detalle_control = (
            f"KM: {_numero_detalle(getattr(registro, 'km', None))} · "
            f"Horas: {_numero_detalle(getattr(registro, 'horas', None))}"
        )

    return {

        'origen': origen,
        'id': registro.id,

        'fecha': _fecha_registro(fecha),

        'tipo_activo': tipo_activo,
        'activo': activo,

        'sistema': (
            plan.sistema if plan else metadata.get('sistema')
        ),
        'mantenimiento': (
            plan.nombre if plan else metadata.get('plan_item')
        ),
        'tipo': tipo,

        'estado': estado,
        'categoria': categoria,
        'prioridad': prioridad,
        'completado': completado,

        'km': (
            getattr(registro, 'km', None)
            if not es_alerta
            else (metadata.get('km_actual') or metadata.get('km_estimado'))
        ),
        'horas': (
            getattr(registro, 'horas', None)
            if not es_alerta
            else metadata.get('horas_actuales')
        ),

        'proveedor': (
            getattr(registro, 'proveedor', None)
            if not es_alerta
            else None
        ),
        'costo': (
            getattr(registro, 'costo', None)
            if not es_alerta
            else None
        ),
        'lugar': (
            getattr(registro, 'lugar', None)
            if not es_alerta
            else None
        ),
        'responsable': (
            getattr(registro, 'responsable', None)
            if not es_alerta
            else None
        ),
        'observaciones': (
            registro.observaciones
            if not es_alerta
            else None
        ),
        'soporte': (
            getattr(registro, 'soporte', None)
            if not es_alerta
            else None
        ),

        'descripcion': descripcion,
        'detalle_control': detalle_control,

        'alerta_id': registro.id if es_alerta else None,
        'mantenimiento_id': (
            getattr(registro, 'mantenimiento_id', None)
            if es_alerta
            else registro.id
        ),
    }


def obtener_registros_indicador(
    fecha_inicio,
    fecha_fin,
    vehiculo_id=None,
    maquinaria_id=None
):
    """
    Fuente única de registros del indicador HSEQ.

    Devuelve, para CADA tipo de mantenimiento, tres listas:

      - reportados: alertas MANTENIMIENTO creadas en el período
      - ejecutados: esas MISMAS alertas que tienen un mantenimiento
        completado posterior sobre el mismo ítem del plan
      - pendientes: el resto de esas alertas (sin mantenimiento)

    Por construcción: reportados = ejecutados + pendientes.
    La usan tanto el endpoint de pantalla como el de exportación Excel,
    de modo que ambos traen exactamente los mismos registros por tipo.
    """
    resultado = {

        'preventivo': {
            'reportados': [],
            'ejecutados': [],
            'pendientes': []
        },

        'correctivo': {
            'reportados': [],
            'ejecutados': [],
            'pendientes': []
        },

        'inspecciones': {
            'reportados': [],
            'ejecutados': [],
            'pendientes': []
        }
    }

    # =================================================
    # ALERTAS REPORTADAS EN EL PERÍODO
    # =================================================

    query_alertas = Alerta.query.filter(
        Alerta.tipo == TIPO_ALERTA_INDICADOR,
        Alerta.created_at >= fecha_inicio,
        Alerta.created_at < (fecha_fin + timedelta(days=1))
    )

    if vehiculo_id:
        query_alertas = query_alertas.filter(
            Alerta.vehiculo_id == vehiculo_id
        )

    if maquinaria_id:
        query_alertas = query_alertas.filter(
            Alerta.maquinaria_id == maquinaria_id
        )

    alertas_reportadas = query_alertas.all()

    # =================================================
    # TIPO DEL PLAN ITEM
    # =================================================
    # Los pendientes SALEN de las alertas reportadas en el
    # período: nunca pueden superar a los reportados.

    plan_item_ids = {
        alerta.plan_item_id
        for alerta in alertas_reportadas
        if alerta.plan_item_id is not None
    }

    tipos_plan = {}

    if plan_item_ids:
        tipos_plan = {
            plan.id: (plan.tipo_mantenimiento or '').upper()
            for plan in PlanItem.query.filter(
                PlanItem.id.in_(plan_item_ids)
            ).all()
        }

    def clave_de_alerta(alerta):
        return TIPO_MANTENIMIENTO_INDICADOR.get(
            tipos_plan.get(alerta.plan_item_id, '')
        )

    def serializar_atendida(alerta, ejecucion):
        """
        Una alerta atendida conserva su fecha/activo/sistema, pero se
        enriquece con los datos reales de la ejecución que la cerró.
        """
        registro = serializar_registro_indicador(alerta, 'ALERTA')
        datos = serializar_registro_indicador(
            ejecucion, 'MANTENIMIENTO'
        )

        registro['estado'] = 'COMPLETADO'
        registro['completado'] = True
        registro['mantenimiento_id'] = datos['mantenimiento_id']

        for campo in (
            'km', 'horas', 'proveedor', 'costo', 'lugar',
            'responsable', 'observaciones', 'soporte',
            'descripcion', 'detalle_control'
        ):
            registro[campo] = datos[campo]

        return registro

    def mantenimientos_candidatos(alerta):
        """Mantenimientos completados que pueden atender la alerta."""
        fecha_alerta = _fecha_de_alerta(alerta)
        momento_alerta = (
            datetime.combine(fecha_alerta, time.min)
            if fecha_alerta
            else None
        )
        metadata = alerta.metadata_json or {}
        ultimo_km = metadata.get('ultimo_km')
        encontrados = []

        if getattr(alerta, 'mantenimiento_id', None):
            mantenimiento = Mantenimiento.query.get(
                alerta.mantenimiento_id
            )
            if mantenimiento and mantenimiento.completado:
                encontrados.append(mantenimiento)

        if getattr(alerta, 'maquinaria_mantenimiento_id', None):
            mantenimiento = MaquinariaMantenimiento.query.get(
                alerta.maquinaria_mantenimiento_id
            )
            if mantenimiento and mantenimiento.completado:
                encontrados.append(mantenimiento)

        if alerta.vehiculo_id and alerta.vehiculo_plan_item_id:
            encontrados.extend(
                Mantenimiento.query.filter(
                    Mantenimiento.completado == True,
                    Mantenimiento.vehiculo_plan_item_id
                    == alerta.vehiculo_plan_item_id
                ).all()
            )

        elif alerta.maquinaria_id and alerta.maquinaria_plan_item_id:
            encontrados.extend(
                MaquinariaMantenimiento.query.filter(
                    MaquinariaMantenimiento.completado == True,
                    MaquinariaMantenimiento.maquinaria_plan_item_id
                    == alerta.maquinaria_plan_item_id
                ).all()
            )

        # Quitar repetidos (puede venir por id directo y por ítem).
        vistos = set()
        unicos = []

        for mantenimiento in encontrados:
            clave = (
                type(mantenimiento).__name__,
                mantenimiento.id
            )
            if clave in vistos:
                continue

            momento = _momento_efectivo_mantenimiento(mantenimiento)

            # Un mantenimiento anterior a la alerta no la atiende,
            # aunque esté enlazado directamente por una resolución vieja.
            if (
                momento_alerta is not None
                and momento is not None
                and momento < momento_alerta
            ):
                continue

            # La ejecución no puede tener menos km que el último km
            # conocido por la alerta (descabellados históricos).
            km_ejecucion = getattr(mantenimiento, 'km', None)

            if (
                ultimo_km is not None
                and km_ejecucion is not None
            ):
                try:
                    if (
                        int(km_ejecucion)
                        < int(ultimo_km) - KM_TOLERANCIA
                    ):
                        continue
                except (TypeError, ValueError):
                    pass

            vistos.add(clave)
            unicos.append(mantenimiento)

        unicos.sort(
            key=lambda m: (
                _momento_efectivo_mantenimiento(m) or datetime.min,
                m.id or 0
            )
        )

        return unicos

    def mantenimiento_posterior(alerta):
        """Primer mantenimiento candidato que atiende la alerta."""
        candidatos = mantenimientos_candidatos(alerta)
        return candidatos[0] if candidatos else None

    # =================================================
    # DEDUPLICACIÓN DE TRANSICIONES DE ESTADO
    # =================================================
    # Históricamente el motor insertó dos alertas (PENDIENTE y
    # VENCIDO) para el MISMO ítem del plan y el mismo día. Ambas
    # quedaron en la BD, así que el informe debe contarlas una
    # sola vez. Se conserva la más representativa: primero la que
    # tiene ejecución real, luego la de mayor severidad y, por
    # último, la más reciente.
    PESO_CATEGORIA = {
        'VENCIDO': 2,
        'POR_VENCER': 1,
        'PENDIENTE': 1,
    }

    def clave_de_duplicado(alerta):
        return (
            getattr(alerta, 'vehiculo_id', None),
            getattr(alerta, 'maquinaria_id', None),
            getattr(alerta, 'vehiculo_plan_item_id', None),
            getattr(alerta, 'maquinaria_plan_item_id', None),
            getattr(alerta, 'plan_item_id', None),
            getattr(alerta, 'vehiculo_plan_item_detalle_id', None),
            _fecha_de_alerta(alerta),
        )

    def alerta_es_destino_original(alerta, mantenimiento):
        """
        La ejecución solo cuenta en la alerta más antigua del mismo
        ítem. Así una factura registrada después sigue sumando en el
        mes en que se venció, pero NO se repite en un consolidado
        posterior.
        """
        momento = _momento_efectivo_mantenimiento(mantenimiento)

        if momento is None or alerta.created_at is None:
            return True

        if alerta.created_at > momento:
            return False

        consulta = Alerta.query.filter(
            Alerta.tipo == TIPO_ALERTA_INDICADOR,
            Alerta.created_at < alerta.created_at,
            Alerta.created_at <= momento,
            Alerta.id != alerta.id
        )

        if alerta.vehiculo_id and alerta.vehiculo_plan_item_id:
            consulta = consulta.filter(
                Alerta.vehiculo_plan_item_id
                == alerta.vehiculo_plan_item_id
            )
        elif alerta.maquinaria_id and alerta.maquinaria_plan_item_id:
            consulta = consulta.filter(
                Alerta.maquinaria_plan_item_id
                == alerta.maquinaria_plan_item_id
            )
        else:
            return True

        clave_actual = clave_de_duplicado(alerta)

        for otra in consulta.all():
            # PENDIENTE/VENCIDO del mismo día son la misma alerta.
            if clave_de_duplicado(otra) == clave_actual:
                continue

            return False

        return True

    def prioridad_de_grupo(item):
        alerta, ejecucion = item
        fecha = getattr(alerta, 'created_at', None)
        return (
            1 if ejecucion else 0,
            PESO_CATEGORIA.get(
                (alerta.categoria or '').upper(), 0
            ),
            fecha.timestamp() if hasattr(fecha, 'timestamp') else 0,
            alerta.id or 0,
        )

    grupos_por_item = {}

    for alerta in alertas_reportadas:

        clave = clave_de_alerta(alerta)

        if clave not in resultado:
            continue

        ejecucion = None

        for candidato in mantenimientos_candidatos(alerta):
            if alerta_es_destino_original(alerta, candidato):
                ejecucion = candidato
                break

        clave_grupo = (clave, clave_de_duplicado(alerta))

        grupos_por_item.setdefault(
            clave_grupo, []
        ).append((alerta, ejecucion))

    for (clave, _), grupo in grupos_por_item.items():

        alerta, ejecucion = max(
            grupo,
            key=prioridad_de_grupo
        )

        registro = serializar_registro_indicador(
            alerta, 'ALERTA'
        )

        resultado[clave]['reportados'].append(registro)

        if ejecucion:
            resultado[clave]['ejecutados'].append(
                serializar_atendida(alerta, ejecucion)
            )
        else:
            pendiente = dict(registro)

            # Un enlace directo viejo no puede seguir apareciendo
            # como ejecución en una alerta que el informe dejó
            # pendiente.
            pendiente['mantenimiento_id'] = None

            resultado[clave]['pendientes'].append(
                pendiente
            )

    # Orden cronológico dentro de cada lista.
    for tipo in resultado:
        for grupo in resultado[tipo]:
            resultado[tipo][grupo] = sorted(
                resultado[tipo][grupo],
                key=lambda registro: registro['fecha'] or ''
            )

    return resultado


# =====================================================
# ESTILOS EXCEL
# =====================================================

header_fill = PatternFill(
    start_color='1E3A8A',
    end_color='1E3A8A',
    fill_type='solid'
)

title_fill = PatternFill(
    start_color='2563EB',
    end_color='2563EB',
    fill_type='solid'
)

white_font = Font(
    color='FFFFFF',
    bold=True
)

title_font = Font(
    color='FFFFFF',
    bold=True,
    size=18
)

subtitle_font = Font(
    color='FFFFFF',
    bold=True,
    size=13
)

center = Alignment(
    horizontal='center',
    vertical='center'
)

thin = Side(
    border_style='thin',
    color='D1D5DB'
)

border = Border(
    left=thin,
    right=thin,
    top=thin,
    bottom=thin
)


# =====================================================
# REPORTE ALERTAS JSON
# =====================================================
from datetime import datetime, time
from flask import request, jsonify
from models import Maquinaria

@reportes_bp.route('/alertas', methods=['GET'])
def reporte_alertas():

    inicio, fin = obtener_rango_fechas()

    # =========================================
    # 🔥 NORMALIZAR RANGO (CLAVE DEL PROBLEMA)
    # =========================================
    if hasattr(inicio, "date"):
        inicio = datetime.combine(inicio.date(), time.min)
    else:
        inicio = datetime.combine(inicio, time.min)

    if hasattr(fin, "date"):
        fin = datetime.combine(fin.date(), time.max)
    else:
        fin = datetime.combine(fin, time.max)

    categoria = request.args.get('categoria')
    vehiculo_id = request.args.get('vehiculo_id')
    maquinaria_id = request.args.get('maquinaria_id')

    query = Alerta.query.filter(
        Alerta.created_at >= inicio,
        Alerta.created_at <= fin
    )

    # =========================================
    # FILTRO CATEGORÍA
    # =========================================
    if categoria:
        query = query.filter(
            Alerta.tipo == categoria
        )

    # =========================================
    # FILTRO VEHÍCULO
    # =========================================
    if vehiculo_id:
        query = query.filter(
            Alerta.vehiculo_id == vehiculo_id
        )
    if maquinaria_id:
        query = query.filter(
            Alerta.maquinaria_id == maquinaria_id
        )

    alertas = query.all()


    data = []

    for alerta in alertas:

        vehiculo = None
        maquinaria = None

        if alerta.vehiculo_id:
            vehiculo = Vehiculo.query.get(alerta.vehiculo_id)

        if alerta.maquinaria_id:
            maquinaria = Maquinaria.query.get(alerta.maquinaria_id)

        data.append({
            'id': alerta.id,
            'vehiculo': (
                vehiculo.placa
                if vehiculo
                else maquinaria.codigo if maquinaria else None
            ),
            'tipo': alerta.tipo,
            'categoria': alerta.categoria,
            'prioridad': alerta.prioridad,
            'estado': alerta.estado,
            'mensaje': alerta.mensaje,
            'fecha': alerta.created_at.isoformat() if alerta.created_at else None
        })

    return jsonify(data)
# =====================================================
# EXPORTAR ALERTAS EXCEL
# =====================================================
@reportes_bp.route(
    '/alertas/excel',
    methods=['GET']
)
def exportar_alertas_excel():

    inicio, fin = obtener_rango_fechas()

    categoria = request.args.get(
        'categoria'
    )

    vehiculo_id = request.args.get(
        'vehiculo_id'
    )

    query = Alerta.query.filter(
        Alerta.created_at >= inicio,
        Alerta.created_at <= fin
    )

    # =========================================
    # FILTRO CATEGORÍA
    # =========================================

    if categoria:

        query = query.filter(
            Alerta.tipo == categoria
        )

    # =========================================
    # FILTRO VEHÍCULO
    # =========================================

    if vehiculo_id:

        query = query.filter(
            Alerta.vehiculo_id == vehiculo_id
        )

    alertas = query.all()

    wb = Workbook()

    ws = wb.active

    ws.title = 'Alertas'

    # =================================================
    # HEADER EMPRESA
    # =================================================

    ws.merge_cells('A1:G1')

    ws['A1'] = 'TRANSMENA Y CARGA SAS'

    ws['A1'].font = title_font
    ws['A1'].fill = title_fill
    ws['A1'].alignment = center

    ws.merge_cells('A2:G2')

    ws['A2'] = 'REPORTE CORPORATIVO DE ALERTAS'

    ws['A2'].font = subtitle_font
    ws['A2'].fill = header_fill
    ws['A2'].alignment = center

    ws.merge_cells('A3:G3')

    ws['A3'] = (
        f'Generado: '
        f'{datetime.now().strftime("%Y-%m-%d %H:%M")}'
    )

    ws['A3'].alignment = center

    # =================================================
    # ENCABEZADOS
    # =================================================

    headers = [

        'ID',
        'VEHÍCULO',
        'TIPO',
        'CATEGORÍA',
        'PRIORIDAD',
        'ESTADO',
        'FECHA'
    ]

    row_num = 5

    for col_num, header in enumerate(headers, 1):

        cell = ws.cell(
            row=row_num,
            column=col_num
        )

        cell.value = header
        cell.font = white_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = border

    # =================================================
    # DATA
    # =================================================

    current_row = 6

    for alerta in alertas:

        vehiculo = None
        maquinaria = None

        if alerta.vehiculo_id:
            vehiculo = Vehiculo.query.get(alerta.vehiculo_id)

        if alerta.maquinaria_id:
            maquinaria = Maquinaria.query.get(alerta.maquinaria_id)

        # Si la alerta está resuelta, en el Excel la prioridad
        # aparecerá como RESUELTA.
        prioridad_excel = (
            'RESUELTA'
            if alerta.estado == 'RESUELTA'
            else alerta.prioridad
        )

        values = [

            alerta.id,

            vehiculo.placa
            if vehiculo
            else maquinaria.codigo if maquinaria else 'N/A',

            alerta.tipo,

            alerta.categoria,

            prioridad_excel,

            alerta.estado,

            alerta.created_at.strftime(
                '%Y-%m-%d %H:%M'
            ) if alerta.created_at else ''
        ]

        for col_num, value in enumerate(values, 1):

            cell = ws.cell(
                row=current_row,
                column=col_num
            )

            cell.value = value
            cell.border = border
            cell.alignment = center

            # =========================================
            # COLOR PRIORIDAD
            # =========================================

            if col_num == 5:

                if value == 'RESUELTA':

                    cell.fill = PatternFill(
                        start_color='86EFAC',
                        end_color='86EFAC',
                        fill_type='solid'
                    )

                elif value == 'CRITICA':

                    cell.fill = PatternFill(
                        start_color='FCA5A5',
                        end_color='FCA5A5',
                        fill_type='solid'
                    )

                elif value == 'ALTA':

                    cell.fill = PatternFill(
                        start_color='FDBA74',
                        end_color='FDBA74',
                        fill_type='solid'
                    )

                elif value == 'MEDIA':

                    cell.fill = PatternFill(
                        start_color='FDE68A',
                        end_color='FDE68A',
                        fill_type='solid'
                    )

                elif value == 'BAJA':

                    cell.fill = PatternFill(
                        start_color='86EFAC',
                        end_color='86EFAC',
                        fill_type='solid'
                    )

            # =========================================
            # COLOR ESTADO
            # =========================================

            if col_num == 6:

                if value == 'RESUELTA':

                    cell.fill = PatternFill(
                        start_color='86EFAC',
                        end_color='86EFAC',
                        fill_type='solid'
                    )

                elif value == 'PENDIENTE':

                    cell.fill = PatternFill(
                        start_color='FCA5A5',
                        end_color='FCA5A5',
                        fill_type='solid'
                    )

        current_row += 1

    # =================================================
    # TAMAÑO COLUMNAS
    # =================================================

    columnas = {

        'A': 10,
        'B': 22,
        'C': 20,
        'D': 20,
        'E': 15,
        'F': 15,
        'G': 25
    }

    for col, width in columnas.items():

        ws.column_dimensions[col].width = width

    # =================================================
    # GENERAR ARCHIVO
    # =================================================

    output = BytesIO()

    wb.save(output)

    output.seek(0)

    return send_file(

        output,

        download_name=
            f'REPORTE_ALERTAS_{datetime.now().strftime("%Y%m%d_%H%M")}.xlsx',

        as_attachment=True,

        mimetype=
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
# =====================================================
# SEMÁFORO ALERTAS
# =====================================================

@reportes_bp.route(
    '/semaforo-alertas',
    methods=['GET']
)
def semaforo_alertas():

    criticas = Alerta.query.filter_by(
        prioridad='CRITICA',
        estado='ACTIVA'
    ).count()

    altas = Alerta.query.filter_by(
        prioridad='ALTA',
        estado='ACTIVA'
    ).count()

    medias = Alerta.query.filter_by(
        prioridad='MEDIA',
        estado='ACTIVA'
    ).count()

    bajas = Alerta.query.filter_by(
        prioridad='BAJA',
        estado='ACTIVA'
    ).count()

    total = (
        criticas
        + altas
        + medias
        + bajas
    )

    return jsonify({

        'total': total,

        'criticas': criticas,

        'altas': altas,

        'medias': medias,

        'bajas': bajas
    })

# =====================================================
# REPORTE MANTENIMIENTOS
# =====================================================
@reportes_bp.route(
    '/mantenimientos',
    methods=['GET']
)
def reporte_mantenimientos():

    inicio, fin = obtener_rango_fechas()

    vehiculo_id = request.args.get('vehiculo_id')
    maquinaria_id = request.args.get('maquinaria_id')
    tipo_activo = request.args.get('tipo_activo')

    data = []

    # =========================================
    # MANTENIMIENTOS VEHÍCULOS
    # =========================================

    if tipo_activo != 'MAQUINARIA':

        query = (
            Mantenimiento.query
            .filter(
                Mantenimiento.fecha >= inicio,
                Mantenimiento.fecha <= fin
            )
        )

        if vehiculo_id:
            query = query.filter(
                Mantenimiento.vehiculo_id == vehiculo_id
            )

        mantenimientos = query.all()

        for m in mantenimientos:

            vehiculo = Vehiculo.query.get(m.vehiculo_id)

            data.append({

                'id': m.id,
                'tipo_activo': 'VEHICULO',
                'vehiculo': vehiculo.placa if vehiculo else None,
                'tipo': m.tipo,
                'fecha': str(m.fecha),
                'km': m.km,
                'valor': getattr(m, 'valor', None),
                'observaciones': m.observaciones

            })

    # =========================================
    # MANTENIMIENTOS MAQUINARIA
    # =========================================

    if tipo_activo != 'VEHICULO':

        query = (
            MaquinariaMantenimiento.query
            .filter(
                MaquinariaMantenimiento.fecha >= inicio,
                MaquinariaMantenimiento.fecha <= fin
            )
        )

        if maquinaria_id:
            query = query.filter(
                MaquinariaMantenimiento.maquinaria_id == maquinaria_id
            )

        mantenimientos_maquinaria = query.all()

        for m in mantenimientos_maquinaria:

            maquinaria = Maquinaria.query.get(m.maquinaria_id)

            data.append({

                'id': m.id,
                'tipo_activo': 'MAQUINARIA',
                'vehiculo': maquinaria.codigo if maquinaria else None,
                'tipo': m.tipo,
                'fecha': str(m.fecha),
                'km': m.horas,
                'valor': m.costo,
                'observaciones': m.observaciones

            })

    # =========================================
    # ORDENAR POR FECHA DESCENDENTE
    # =========================================

    data.sort(
        key=lambda x: x['fecha'],
        reverse=True
    )

    return jsonify(data)
# =====================================================
# FORMATO PROFESIONAL MANTENIMIENTO VEHÍCULO
# =====================================================



@reportes_bp.route(
    '/mantenimiento-formato/<int:vehiculo_id>',
    methods=['GET']
)
def exportar_formato_mantenimiento(vehiculo_id):

    from io import BytesIO
    import os
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image
    from openpyxl.styles import (
        Font,
        PatternFill,
        Border,
        Side,
        Alignment
    )

    # =================================================
    # VEHÍCULO
    # =================================================

    vehiculo = Vehiculo.query.get_or_404(
        vehiculo_id
    )

    # =================================================
    # MANTENIMIENTOS
    # =================================================

    mantenimientos = (

        Mantenimiento.query

        .filter(
            Mantenimiento.vehiculo_id == vehiculo_id
        )

        .order_by(
            Mantenimiento.fecha.desc()
        )

        .all()
    )

    # =================================================
    # EXCEL
    # =================================================

    wb = Workbook()

    ws = wb.active

    ws.title = 'R. MANTENIMIENTO'

    ws.sheet_view.showGridLines = False

    # =================================================
    # ANCHO COLUMNAS
    # =================================================

    columnas = {

        'A': 15,   # Fecha
        'B': 12,   # Sistema (Reducido ya que solo llevará iniciales)
        'C': 20,   # Descripción (Parte 1)
        'D': 18,   # Descripción (Parte 2)
        'E': 18,   # Descripción (Parte 3)
        'F': 18,   # Descripción (Parte 4)
        'G': 18,   # Insumos (Parte 1)
        'H': 18,   # Insumos (Parte 2)
        'I': 12,   # Responsable
        'J': 12,   # Preventivo
        'K': 18,   # Correctivo
        'L': 30    # Soporte

    }

    for col, width in columnas.items():

        ws.column_dimensions[col].width = width

    # =================================================
    # ESTILOS
    # =================================================

    azul_oscuro = PatternFill(
        start_color='1F4E78',
        end_color='1F4E78',
        fill_type='solid'
    )

    azul_claro = PatternFill(
        start_color='D9EAF7',
        end_color='D9EAF7',
        fill_type='solid'
    )

    azul_header = PatternFill(
        start_color='8DB4E2',
        end_color='8DB4E2',
        fill_type='solid'
    )

    gris = PatternFill(
        start_color='F2F2F2',
        end_color='F2F2F2',
        fill_type='solid'
    )

    thin = Side(
        border_style='thin',
        color='BFBFBF'
    )

    border = Border(
        left=thin,
        right=thin,
        top=thin,
        bottom=thin
    )

    center = Alignment(
        horizontal='center',
        vertical='center',
        wrap_text=True
    )

    left = Alignment(
        horizontal='left',
        vertical='center',
        wrap_text=True
    )

    titulo_font = Font(
        bold=True,
        color='FFFFFF',
        size=14
    )

    subtitulo_font = Font(
        bold=True,
        color='FFFFFF',
        size=11
    )

    bold = Font(
        bold=True,
        size=10,
        color='1F1F1F'
    )

    normal = Font(
        size=10,
        color='333333'
    )

    white_bold = Font(
        bold=True,
        size=10,
        color='FFFFFF'
    )

    # =================================================
    # ALTURA FILAS
    # =================================================

    for i in range(1, 60):

        ws.row_dimensions[i].height = 28

    ws.row_dimensions[1].height = 35
    ws.row_dimensions[2].height = 30
    ws.row_dimensions[3].height = 30

    # =================================================
    # LOGO
    # =================================================

    ws.merge_cells('A1:B3')

    for row in ws['A1:B3']:

        for cell in row:

            cell.fill = azul_oscuro
            cell.border = border

    logo = Image('static/logo_transmena.jpg')

    logo.width = 260
    logo.height = 128

    ws.add_image(logo, 'A1')

    ws.merge_cells('C1:G2')

    ws['C1'] = 'GESTIÓN DIRECCIÓN DE PROYECTOS'

    ws['C1'].fill = azul_oscuro
    ws['C1'].font = titulo_font
    ws['C1'].alignment = center
    ws['C1'].border = border

    ws.merge_cells('C3:G3')

    ws['C3'] = 'REPORTE DE MANTENIMIENTO VEHICULAR'

    ws['C3'].fill = azul_claro

    ws['C3'].font = Font(
        bold=True,
        size=12,
        color='1F1F1F'
    )

    ws['C3'].alignment = center
    ws['C3'].border = border

    info_header = [

        ('H1:I1', 'VERSIÓN: 006'),
        ('H2:I2', 'CÓDIGO: PROY-R-022'),
        ('H3:I3', 'PÁGINA: 1 DE 1')

    ]

    for rango, texto in info_header:

        ws.merge_cells(rango)

        cell = rango.split(':')[0]

        ws[cell] = texto

        ws[cell].fill = azul_oscuro

        ws[cell].font = white_bold

        ws[cell].alignment = center

        ws[cell].border = border

    # =================================================
    # DATOS VEHÍCULO
    # =================================================

    ws.merge_cells('A5:K5')

    ws['A5'] = 'INFORMACIÓN GENERAL DEL VEHÍCULO'

    ws['A5'].fill = azul_oscuro

    ws['A5'].font = subtitulo_font

    ws['A5'].alignment = center

    ws['A5'].border = border

    tipo_vehiculo = ''

    if vehiculo.tipo_vehiculo:

        tipo_vehiculo = getattr(
            vehiculo.tipo_vehiculo,
            'nombre',
            str(vehiculo.tipo_vehiculo)
        )

    datos = [

        ('CLASE VEHÍCULO', tipo_vehiculo),
        ('MODELO', str(vehiculo.modelo or '')),

        ('PLACA', str(vehiculo.placa or '')),
        ('MARCA', str(vehiculo.marca or '')),

        ('KILÓMETRAJE', str(vehiculo.km_actual or '')),
        ('ESTADO', str(getattr(vehiculo, 'estado', 'ACTIVO')))

    ]

    posiciones = [

        ('A7:B7', 'C7:E7'),
        ('F7:G7', 'H7:K7'),

        ('A9:B9', 'C9:E9'),
        ('F9:G9', 'H9:K9'),

        ('A11:B11', 'C11:E11'),
        ('F11:G11', 'H11:K11')

    ]

    for i, (label_pos, value_pos) in enumerate(posiciones):

        label, value = datos[i]

        ws.merge_cells(label_pos)

        label_cell = label_pos.split(':')[0]

        ws[label_cell] = label

        ws[label_cell].fill = azul_claro

        ws[label_cell].font = bold

        ws[label_cell].alignment = center

        ws[label_cell].border = border

        ws.merge_cells(value_pos)

        value_cell = value_pos.split(':')[0]

        ws[value_cell] = value

        ws[value_cell].fill = gris

        ws[value_cell].font = normal

        ws[value_cell].alignment = center

        ws[value_cell].border = border

    # =================================================
    # HEADER TABLA
    # =================================================

    headers = [

        'FECHA',
        
        'SISTEMA',

        'DESCRIPCIÓN DETALLADA DEL\nMANTENIMIENTO',

        'INSUMOS Y\nREPUESTOS',

        'ENTIDAD Y/O\nRESPONSABLE',

        'MANTENIMIENTO\nPREVENTIVO',

        'MANTENIMIENTO\nCORRECTIVO',

        'SOPORTE'

    ]

    merges = [

        'A14:A15',   # Fecha

        'B14:B15',   # Sistema

        'C14:F15',   # Descripción

        'G14:H15',   # Insumos

        'I14:I15',   # Responsable

        'J14:J15',   # Preventivo

        'K14:K15',   # Correctivo

        'L14:L15'    # Soporte

    ]

    for i, merge in enumerate(merges):

        ws.merge_cells(merge)

        cell = merge.split(':')[0]

        ws[cell] = headers[i]

        ws[cell].fill = azul_header

        ws[cell].font = Font(
            bold=True,
            size=9
        )

        ws[cell].alignment = center

        ws[cell].border = border

    ws.row_dimensions[14].height = 38
    ws.row_dimensions[15].height = 38

    # =================================================
    # DICCIONARIO DE CONVENCIONES (Para Iniciales)
    # =================================================
    mapa_sistemas = {
        'SISTEMA DE LUBRICACIÓN': 'SL',
        'SISTEMA DE COMBUSTIBLE': 'SC',
        'SISTEMA ELÉCTRICO': 'SEL',
        'SISTEMA DE FRENOS': 'SF',
        'SISTEMA DE TRANSMISIÓN': 'ST',
        'SISTEMA DE DIRECCIÓN': 'SD',
        'SISTEMA DE MOTOR': 'SM',
        'SISTEMA DE SUSPENSIÓN': 'SS',
        'SISTEMA DE ESCAPE': 'SES',
        'SISTEMA DE LLANTAS': 'SLL'
    }

    # =================================================
    # TABLA MANTENIMIENTOS
    # =================================================

    fila_actual = 16

    for m in mantenimientos[:18]:

        # =================================================
        # FECHA DEL MANTENIMIENTO
        # =================================================

        if m.fecha:

            if hasattr(m.fecha, 'strftime'):

                ws[f'A{fila_actual}'] = (
                    m.fecha.strftime('%d/%m/%Y')
                )

            else:

                ws[f'A{fila_actual}'] = str(m.fecha)

        else:

            ws[f'A{fila_actual}'] = ''


        # =================================================
        # SISTEMA (Conversión automática a iniciales)
        # =================================================

        sistema_nombre = getattr(m.plan_item, 'sistema', '') or ''
        # Limpiamos espacios y convertimos a mayúsculas para asegurar coincidencia técnica
        sistema_key = str(sistema_nombre).strip().upper()
        
        # Si coincide con el diccionario ponemos la sigla, si no, dejamos el valor original
        ws[f'B{fila_actual}'] = mapa_sistemas.get(sistema_key, sistema_nombre)
        
        # =================================================
        # DESCRIPCIÓN DEL MANTENIMIENTO
        # =================================================

        ws.merge_cells(
            f'C{fila_actual}:F{fila_actual}'
        )

        descripcion = ""

        if getattr(m.plan_item, 'nombre', None):

            descripcion += (
                f"{m.plan_item.nombre}"
            )

        if getattr(m, 'observaciones', None):

            if descripcion:

                descripcion += "\n\n"

            descripcion += (
                f"Observaciones: {m.observaciones}"
            )

        ws[f'C{fila_actual}'] = descripcion

        # =================================================
        # INSUMOS / REPUESTOS
        # (Actualmente se usa proveedor)
        # =================================================

        ws.merge_cells(
            f'G{fila_actual}:H{fila_actual}'
        )

        ws[f'G{fila_actual}'] = (
            str(
                getattr(
                    m,
                    'proveedor',
                    ''
                ) or ''
            )
        )

        # =================================================
        # RESPONSABLE
        # =================================================

        ws[f'I{fila_actual}'] = (
            str(
                getattr(
                    m,
                    'responsable',
                    ''
                ) or ''
            )
        )

        # =================================================
        # PREVENTIVO / CORRECTIVO
        # =================================================

        if (
            str(
                getattr(
                    m,
                    'type' if hasattr(m, 'type') else 'tipo', 
                    ''
                )
            ).upper()
            ==
            'PREVENTIVO'
        ):

            ws[f'J{fila_actual}'] = '✔'

        else:

            ws[f'K{fila_actual}'] = '✔'

        # =================================================
        # SOPORTE
        # =================================================

        if m.soporte:

            ruta_imagen = os.path.join(
                os.getcwd(),
                m.soporte
            )

            if os.path.exists(ruta_imagen):

                try:

                    img = Image(
                        ruta_imagen
                    )

                    img.width = 180
                    img.height = 140

                    ws.add_image(
                        img,
                        f'L{fila_actual}'
                    )

                except Exception:

                    pass

        # =================================================
        # ESTILOS CELDAS (A hasta L -> 1 hasta 12)
        # =================================================

        for col in range(1, 13):

            cell = ws.cell(
                row=fila_actual,
                column=col
            )

            cell.border = border

            cell.alignment = Alignment(
                horizontal='center',
                vertical='center',
                wrap_text=True
            )

            cell.font = normal

        # La descripción queda alineada a la izquierda
        ws[f'C{fila_actual}'].alignment = left

        # Fecha centrada
        ws[f'A{fila_actual}'].alignment = center

        # Colorear filas pares
        if fila_actual % 2 == 0:

            for col in range(1, 13):

                ws.cell(
                    row=fila_actual,
                    column=col
                ).fill = gris

        # Altura suficiente para texto + imagen
        ws.row_dimensions[
            fila_actual
        ].height = 110

        fila_actual += 1

    # =================================================
    # FILAS VACÍAS (Hasta columna L -> 12)
    # =================================================

    while fila_actual <= 34:

        for col in range(1, 13):

            cell = ws.cell(
                row=fila_actual,
                column=col
            )

            cell.border = border

            cell.alignment = center

            cell.font = normal

            if fila_actual % 2 == 0:

                cell.fill = gris

        ws.row_dimensions[fila_actual].height = 30

        fila_actual += 1

    # =================================================
    # TABLA CONVENCIONES
    # =================================================

    ws.merge_cells('A36:K36')

    ws['A36'] = (
        'TABLA DE CONVENCIONES - SISTEMAS DE MANTENIMIENTO'
    )

    ws['A36'].fill = azul_oscuro

    ws['A36'].font = subtitulo_font

    ws['A36'].alignment = center

    ws['A36'].border = border

    convenciones = [

        ('SISTEMA DE LUBRICACIÓN', 'SL'),
        ('SISTEMA DE COMBUSTIBLE', 'SC'),
        ('SISTEMA ELÉCTRICO', 'SEL'),
        ('SISTEMA DE FRENOS', 'SF'),
        ('SISTEMA DE TRANSMISIÓN', 'ST'),

    ]

    fila_conv = 37

    for nombre, sigla in convenciones:

        ws.merge_cells(
            f'A{fila_conv}:C{fila_conv}'
        )

        ws[f'A{fila_conv}'] = nombre

        ws[f'D{fila_conv}'] = sigla

        ws[f'A{fila_conv}'].border = border
        ws[f'D{fila_conv}'].border = border

        ws[f'A{fila_conv}'].alignment = center
        ws[f'D{fila_conv}'].alignment = center

        ws[f'A{fila_conv}'].fill = azul_claro
        ws[f'D{fila_conv}'].fill = gris

        fila_conv += 1

    convenciones2 = [

        ('SISTEMA DE DIRECCIÓN', 'SD'),
        ('SISTEMA DE MOTOR', 'SM'),
        ('SISTEMA DE SUSPENSIÓN', 'SS'),
        ('SISTEMA DE ESCAPE', 'SES'),
        ('SISTEMA DE LLANTAS', 'SLL'),

    ]

    fila_conv = 37

    for nombre, sigla in convenciones2:

        ws.merge_cells(
            f'F{fila_conv}:H{fila_conv}'
        )

        ws[f'F{fila_conv}'] = nombre

        ws[f'I{fila_conv}'] = sigla

        ws[f'F{fila_conv}'].border = border
        ws[f'I{fila_conv}'].border = border

        ws[f'F{fila_conv}'].alignment = center
        ws[f'I{fila_conv}'].alignment = center

        ws[f'F{fila_conv}'].fill = azul_claro
        ws[f'I{fila_conv}'].fill = gris

        fila_conv += 1
        
    # =================================================
    # EXPORTAR
    # =================================================

    output = BytesIO()

    wb.save(output)

    output.seek(0)

    return send_file(

        output,

        download_name=(
            f'FORMATO_MANTENIMIENTO_'
            f'{vehiculo.placa}.xlsx'
        ),

        as_attachment=True,

        mimetype=(
            'application/vnd.openxmlformats-'
            'officedocument.spreadsheetml.sheet'
        )
    )
   
@reportes_bp.route(
    '/alertas-formato/<int:vehiculo_id>',
    methods=['GET']
)
def exportar_formato_alertas(vehiculo_id):

    from io import BytesIO
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.drawing.image import Image
    from openpyxl.styles import (
        Font,
        PatternFill,
        Border,
        Side,
        Alignment
    )

    vehiculo = Vehiculo.query.get_or_404(vehiculo_id)

    alertas = (
        Alerta.query
        .filter(Alerta.vehiculo_id == vehiculo_id)
        .order_by(Alerta.created_at.desc())
        .all()
    )

    wb = Workbook()
    ws = wb.active

    ws.title = 'R. ALERTAS'
    ws.sheet_view.showGridLines = False

    # =================================================
    # COLUMNAS
    # =================================================

    columnas = {
        'A': 18,
        'B': 18,
        'C': 18,
        'D': 18,
        'E': 16,
        'F': 16,
        'G': 18,
        'H': 12,
        'I': 12
    }

    for col, width in columnas.items():
        ws.column_dimensions[col].width = width

    # =================================================
    # ESTILOS
    # =================================================

    azul_oscuro = PatternFill(start_color='1F4E78', fill_type='solid')
    azul_claro = PatternFill(start_color='D9EAF7', fill_type='solid')
    azul_header = PatternFill(start_color='8DB4E2', fill_type='solid')
    gris = PatternFill(start_color='F2F2F2', fill_type='solid')

    thin = Side(border_style='thin', color='BFBFBF')

    border = Border(
        left=thin,
        right=thin,
        top=thin,
        bottom=thin
    )

    center = Alignment(
        horizontal='center',
        vertical='center',
        wrap_text=True
    )

    left = Alignment(
        horizontal='left',
        vertical='center',
        wrap_text=True
    )

    titulo_font = Font(bold=True, color='FFFFFF', size=14)
    subtitulo_font = Font(bold=True, color='FFFFFF', size=11)
    normal = Font(size=10, color='333333')
    white_bold = Font(bold=True, color='FFFFFF', size=10)

    # =================================================
    # ALTURA FILAS
    # =================================================

    for i in range(1, 60):
        ws.row_dimensions[i].height = 28

    ws.row_dimensions[1].height = 35
    ws.row_dimensions[2].height = 30
    ws.row_dimensions[3].height = 30

    # =================================================
    # HEADER (NO TOCADO)
    # =================================================

    ws.merge_cells('A1:B3')

    for row in ws['A1:B3']:
        for cell in row:
            cell.fill = azul_oscuro
            cell.border = border

    logo = Image('static/logo_transmena.jpg')
    logo.width = 260
    logo.height = 128
    ws.add_image(logo, 'A1')

    ws.merge_cells('C1:G2')

    ws['C1'] = 'GESTIÓN DIRECCIÓN DE PROYECTOS'
    ws['C1'].fill = azul_oscuro
    ws['C1'].font = titulo_font
    ws['C1'].alignment = center
    ws['C1'].border = border

    ws.merge_cells('C3:G3')

    ws['C3'] = 'REPORTE DE ALERTAS VEHICULARES'
    ws['C3'].fill = azul_claro
    ws['C3'].font = Font(bold=True, size=12, color='1F1F1F')
    ws['C3'].alignment = center
    ws['C3'].border = border

    # =================================================
    # INFO HEADER
    # =================================================

    info_header = [
        ('H1:I1', 'VERSIÓN: 001'),
        ('H2:I2', 'CÓDIGO: ALERT-R-001'),
        ('H3:I3', 'PÁGINA: 1 DE 1')
    ]

    for rango, texto in info_header:
        ws.merge_cells(rango)
        cell = rango.split(':')[0]

        ws[cell] = texto
        ws[cell].fill = azul_oscuro
        ws[cell].font = white_bold
        ws[cell].alignment = center
        ws[cell].border = border

    # =================================================
    # VEHÍCULO
    # =================================================

    ws.merge_cells('A5:I5')

    ws['A5'] = 'INFORMACIÓN GENERAL DEL VEHÍCULO'
    ws['A5'].fill = azul_oscuro
    ws['A5'].font = subtitulo_font
    ws['A5'].alignment = center
    ws['A5'].border = border

    datos = [
        ('CLASE VEHÍCULO', getattr(vehiculo.tipo_vehiculo, 'nombre', '')),
        ('MODELO', vehiculo.modelo or ''),
        ('PLACA', vehiculo.placa or ''),
        ('MARCA', vehiculo.marca or ''),
        ('KM ACTUAL', vehiculo.km_actual or ''),
        ('ESTADO', getattr(vehiculo, 'estado', 'ACTIVO'))
    ]

    posiciones = [
        ('A7:B7', 'C7:E7'),
        ('F7:G7', 'H7:I7'),
        ('A9:B9', 'C9:E9'),
        ('F9:G9', 'H9:I9'),
        ('A11:B11', 'C11:E11'),
        ('F11:G11', 'H11:I11')
    ]

    for i, (label_pos, value_pos) in enumerate(posiciones):

        label, value = datos[i]

        ws.merge_cells(label_pos)
        lc = label_pos.split(':')[0]

        ws[lc] = label
        ws[lc].fill = azul_claro
        ws[lc].font = Font(bold=True, size=10)
        ws[lc].alignment = center
        ws[lc].border = border

        ws.merge_cells(value_pos)
        vc = value_pos.split(':')[0]

        ws[vc] = value
        ws[vc].fill = gris
        ws[vc].alignment = center
        ws[vc].border = border

    # =================================================
    # HEADER TABLA
    # =================================================

    headers = ['TIPO', 'CATEGORÍA', 'PRIORIDAD', 'ESTADO', 'MENSAJE']
    merges = ['A14:B15', 'C14:C15', 'D14:D15', 'E14:E15', 'F14:I15']

    for i, merge in enumerate(merges):

        ws.merge_cells(merge)
        cell = merge.split(':')[0]

        ws[cell] = headers[i]
        ws[cell].fill = azul_header
        ws[cell].font = Font(bold=True, size=10)
        ws[cell].alignment = center
        ws[cell].border = border

    ws.row_dimensions[14].height = 38
    ws.row_dimensions[15].height = 38

    # =================================================
    # COLORES POR ESTADO / PRIORIDAD
    # =================================================

    def color(valor):
        if valor == 'CRITICA':
            return PatternFill(start_color='FCA5A5', fill_type='solid')
        if valor == 'ALTA':
            return PatternFill(start_color='FDBA74', fill_type='solid')
        if valor == 'MEDIA':
            return PatternFill(start_color='FDE68A', fill_type='solid')
        if valor == 'BAJA':
            return PatternFill(start_color='86EFAC', fill_type='solid')
        return None

    # =================================================
    # TABLA
    # =================================================

    fila = 16

    for a in alertas:

        ws.merge_cells(f'A{fila}:B{fila}')
        ws.merge_cells(f'F{fila}:I{fila}')  # MENSAJE BIEN COMBINADO

        ws[f'A{fila}'] = a.tipo
        ws[f'C{fila}'] = a.categoria
        ws[f'D{fila}'] = a.prioridad
        ws[f'E{fila}'] = a.estado
        ws[f'F{fila}'] = a.mensaje

        # base estilo
        for col in range(1, 10):
            c = ws.cell(row=fila, column=col)
            c.border = border
            c.alignment = center
            c.font = normal

        ws[f'A{fila}'].alignment = left
        ws[f'F{fila}'].alignment = left

        # colores
        if color(a.prioridad):
            ws[f'D{fila}'].fill = color(a.prioridad)

        if color(a.estado):
            ws[f'E{fila}'].fill = color(a.estado)

        # zebra
        if fila % 2 == 0:
            for col in range(1, 10):
                ws.cell(row=fila, column=col).fill = gris

        fila += 1

    # =================================================
    # BORDE EXTERIOR (CUADRO FINAL)
    # =================================================

    for r in range(14, fila):
        for c in range(1, 10):
            ws.cell(row=r, column=c).border = border

    # =================================================
    # EXPORTAR
    # =================================================

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    return send_file(
        output,
        download_name=f'FORMATO_ALERTAS_{vehiculo.placa}.xlsx',
        as_attachment=True,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    
# =====================================================
# INDICADOR - CUMPLIMIENTO DE MANTENIMIENTO
# =====================================================

from datetime import timedelta


@reportes_bp.route(
    '/indicador-mantenimiento',
    methods=['GET']
)
def indicador_mantenimiento():

    fecha_inicio, fecha_fin = obtener_rango_indicador()

    # =================================================
    # FILTROS
    # =================================================

    vehiculo_id = request.args.get(
        'vehiculo_id',
        type=int
    )

    maquinaria_id = request.args.get(
        'maquinaria_id',
        type=int
    )

    # =================================================
    # 1. ALERTAS DE MANTENIMIENTO REPORTADAS
    # =================================================
    #
    # Una alerta MANTENIMIENTO representa una
    # actividad/necesidad reportada.
    #
    # IMPORTANTE:
    # Se utiliza created_at porque representa el
    # momento en que fue creada/reportada la alerta.
    #
    # No se utiliza fecha_evento porque puede contener
    # fechas históricas o cambiar cuando el sistema
    # vuelve a generar/revisar la alerta.
    # =================================================

    # El indicador SOLO usa alertas de tipo MANTENIMIENTO.
    # Nunca alertas de DOCUMENTO, GPS, VENCIMIENTO, etc.
    query_alertas = Alerta.query.filter(
        Alerta.tipo == TIPO_ALERTA_INDICADOR,
        Alerta.created_at >= fecha_inicio,
        Alerta.created_at < (
            fecha_fin + timedelta(days=1)
        )
    )

    # =================================================
    # FILTRO VEHÍCULO
    # =================================================

    if vehiculo_id:

        query_alertas = query_alertas.filter(
            Alerta.vehiculo_id == vehiculo_id
        )

    # =================================================
    # FILTRO MAQUINARIA
    # =================================================

    if maquinaria_id:

        query_alertas = query_alertas.filter(
            Alerta.maquinaria_id == maquinaria_id
        )

    alertas_mantenimiento = query_alertas.all()

    # =================================================
    # 1b. ALERTAS ACTIVAS DE TODOS LOS PERÍODOS
    # =================================================
    # Los pendientes son un estado ACTUAL, no un dato del
    # período. Una alerta reportada en octubre y no atendida
    # sigue pendiente en noviembre, por eso se consultan sin
    # el filtro de fechas del indicador.
    query_pendientes = Alerta.query.filter(
        Alerta.tipo == TIPO_ALERTA_INDICADOR,
        Alerta.estado == 'ACTIVA'
    )

    if vehiculo_id:
        query_pendientes = query_pendientes.filter(
            Alerta.vehiculo_id == vehiculo_id
        )

    if maquinaria_id:
        query_pendientes = query_pendientes.filter(
            Alerta.maquinaria_id == maquinaria_id
        )

    alertas_pendientes_totales = query_pendientes.all()

    # =================================================
    # 2. OBTENER TIPOS DE PLAN ITEM
    # =================================================

    plan_item_ids = {
        alerta.plan_item_id
        for alerta in (
            alertas_mantenimiento + alertas_pendientes_totales
        )
        if alerta.plan_item_id is not None
    }

    tipos_plan_item = {}

    if plan_item_ids:

        registros_plan = PlanItem.query.filter(
            PlanItem.id.in_(plan_item_ids)
        ).all()

        tipos_plan_item = {
            plan.id: (
                plan.tipo_mantenimiento or ''
            ).upper()
            for plan in registros_plan
        }

    # =================================================
    # 3. CLASIFICAR ALERTAS
    # =================================================
    #
    # IMPORTANTE:
    #
    # PREVENTIVO:
    #   Solo alertas PREVENTIVO
    #
    # INSPECCION:
    #   Solo alertas INSPECCION
    #
    # CORRECTIVO:
    #   Solo alertas CORRECTIVO
    #
    # Las inspecciones NO se suman al preventivo
    # en este endpoint ni en el Excel HSEQ-R-159.
    # Cada tipo se reporta en su propio indicador.
    # =================================================

    alertas_preventivas = []
    alertas_inspecciones = []
    alertas_correctivas = []

    for alerta in alertas_mantenimiento:

        tipo = tipos_plan_item.get(
            alerta.plan_item_id,
            ''
        )

        # -------------------------------------------------
        # PREVENTIVO
        # -------------------------------------------------

        if tipo == 'PREVENTIVO':

            alertas_preventivas.append(
                alerta
            )

        # -------------------------------------------------
        # INSPECCION
        # -------------------------------------------------

        elif tipo == 'INSPECCION':

            alertas_inspecciones.append(
                alerta
            )

        # -------------------------------------------------
        # CORRECTIVO
        # -------------------------------------------------

        elif tipo == 'CORRECTIVO':

            alertas_correctivas.append(
                alerta
            )

    # =================================================
    # 3b. PENDIENTES
    # =================================================
    # Se obtienen de obtener_registros_indicador(), la
    # misma fuente que alimenta el desplegable y el Excel,
    # para que el conteo y el detalle nunca divergan.

    # =================================================
    # 4. MANTENIMIENTOS REALMENTE EJECUTADOS
    # =================================================
    #
    # NO utilizamos Alerta.estado para determinar
    # si el mantenimiento fue ejecutado.
    #
    # Utilizamos los registros reales de:
    #
    #   mantenimientos
    #   maquinaria_mantenimientos
    #
    # con completado = True.
    # =================================================

    # =================================================
    # 4.1 MANTENIMIENTOS DE VEHÍCULOS
    # =================================================

    query_mantenimientos = Mantenimiento.query.filter(
        Mantenimiento.fecha >= fecha_inicio,
        Mantenimiento.fecha <= fecha_fin,
        Mantenimiento.completado == True
    )

    if vehiculo_id:

        query_mantenimientos = (
            query_mantenimientos.filter(
                Mantenimiento.vehiculo_id == vehiculo_id
            )
        )

    mantenimientos_vehiculos = (
        query_mantenimientos.all()
    )

    # =================================================
    # 4.2 MANTENIMIENTOS DE MAQUINARIA
    # =================================================

    query_mantenimientos_maquinaria = (
        MaquinariaMantenimiento.query.filter(
            MaquinariaMantenimiento.fecha >= fecha_inicio,
            MaquinariaMantenimiento.fecha <= fecha_fin,
            MaquinariaMantenimiento.completado == True
        )
    )

    if maquinaria_id:

        query_mantenimientos_maquinaria = (
            query_mantenimientos_maquinaria.filter(
                MaquinariaMantenimiento.maquinaria_id
                == maquinaria_id
            )
        )

    mantenimientos_maquinaria = (
        query_mantenimientos_maquinaria.all()
    )

    # =================================================
    # 5. CLASIFICAR MANTENIMIENTOS DE VEHÍCULOS
    # =================================================

    # -------------------------------------------------
    # PREVENTIVOS
    # -------------------------------------------------

    mantenimientos_preventivos_vehiculos = [
        m
        for m in mantenimientos_vehiculos
        if (m.tipo or '').upper()
        == 'PREVENTIVO'
    ]

    # -------------------------------------------------
    # INSPECCIONES
    # -------------------------------------------------

    mantenimientos_inspecciones_vehiculos = [
        m
        for m in mantenimientos_vehiculos
        if (m.tipo or '').upper()
        == 'INSPECCION'
    ]

    # -------------------------------------------------
    # CORRECTIVOS
    # -------------------------------------------------

    mantenimientos_correctivos_vehiculos = [
        m
        for m in mantenimientos_vehiculos
        if (m.tipo or '').upper()
        == 'CORRECTIVO'
    ]

    # =================================================
    # 6. CLASIFICAR MANTENIMIENTOS DE MAQUINARIA
    # =================================================
    #
    # En la BD actualmente:
    #
    #   I = INSPECCION
    #
    # También soportamos:
    #
    #   INSPECCION
    #
    # por si posteriormente se guarda con ese nombre.
    # =================================================

    # -------------------------------------------------
    # PREVENTIVOS
    # -------------------------------------------------

    mantenimientos_preventivos_maquinaria = [
        m
        for m in mantenimientos_maquinaria
        if (m.tipo or '').upper()
        == 'PREVENTIVO'
    ]

    # -------------------------------------------------
    # INSPECCIONES
    # -------------------------------------------------

    mantenimientos_inspecciones_maquinaria = [
        m
        for m in mantenimientos_maquinaria
        if (m.tipo or '').upper()
        in [
            'INSPECCION',
            'I'
        ]
    ]

    # -------------------------------------------------
    # CORRECTIVOS
    # -------------------------------------------------

    mantenimientos_correctivos_maquinaria = [
        m
        for m in mantenimientos_maquinaria
        if (m.tipo or '').upper()
        == 'CORRECTIVO'
    ]

    # =================================================
    # 7. INDICADOR PREVENTIVO
    # =================================================
    #
    # Fuente ÚNICA para pantalla, desplegable y Excel:
    #   reportados = alertas del período por tipo normalizado
    #   ejecutados = esas alertas con mantenimiento completado
    #   pendientes = reportados − ejecutados
    #
    # Por eso ejecutados + pendientes = reportados siempre.
    # =================================================

    registros_por_tipo = obtener_registros_indicador(
        fecha_inicio,
        fecha_fin,
        vehiculo_id,
        maquinaria_id
    )

    # =================================================
    # 7b. PROGRAMADO VS REALIZADO EN EL PERÍODO
    # =================================================
    # PROGRAMADOS = alertas del período (misma fuente del KPI).
    # REALIZADOS = mantenimientos completados cuya fecha de
    # registro (created_at) cae dentro del período.
    inicio_dt = datetime.combine(fecha_inicio, time.min)
    fin_exclusivo = datetime.combine(
        fecha_fin + timedelta(days=1),
        time.min
    )

    def tipo_realizado(mantenimiento):
        tipo = (getattr(mantenimiento, 'tipo', '') or '').upper()

        if tipo in ('PREVENTIVO', 'P'):
            return 'preventivo'

        if tipo in ('INSPECCION', 'I'):
            return 'inspecciones'

        if tipo == 'CORRECTIVO':
            return 'correctivo'

        return None

    def clave_comparacion(registro):
        return (
            registro.get('tipo_activo'),
            registro.get('activo'),
            registro.get('sistema'),
            registro.get('mantenimiento')
        )

    realizados_periodo = {
        'preventivo': [],
        'correctivo': [],
        'inspecciones': []
    }

    consulta_realizados = Mantenimiento.query.filter(
        Mantenimiento.completado == True,
        Mantenimiento.created_at >= inicio_dt,
        Mantenimiento.created_at < fin_exclusivo
    )

    if vehiculo_id:
        consulta_realizados = consulta_realizados.filter(
            Mantenimiento.vehiculo_id == vehiculo_id
        )

    for mantenimiento in consulta_realizados.all():
        clave = tipo_realizado(mantenimiento)

        if not clave:
            continue

        registro = serializar_registro_indicador(
            mantenimiento, 'MANTENIMIENTO'
        )
        registro['fecha_registro'] = _fecha_registro(
            mantenimiento.created_at
        )
        realizados_periodo[clave].append(registro)

    consulta_realizados_maquinaria = (
        MaquinariaMantenimiento.query.filter(
            MaquinariaMantenimiento.completado == True,
            MaquinariaMantenimiento.created_at >= inicio_dt,
            MaquinariaMantenimiento.created_at < fin_exclusivo
        )
    )

    if maquinaria_id:
        consulta_realizados_maquinaria = (
            consulta_realizados_maquinaria.filter(
                MaquinariaMantenimiento.maquinaria_id
                == maquinaria_id
            )
        )

    for mantenimiento in consulta_realizados_maquinaria.all():
        clave = tipo_realizado(mantenimiento)

        if not clave:
            continue

        registro = serializar_registro_indicador(
            mantenimiento, 'MANTENIMIENTO'
        )
        registro['fecha_registro'] = _fecha_registro(
            mantenimiento.created_at
        )
        realizados_periodo[clave].append(registro)

    programado_vs_realizado = {}

    for clave_tipo, realizados in realizados_periodo.items():
        programados = [
            dict(registro)
            for registro in registros_por_tipo[clave_tipo]['reportados']
        ]

        realizados = sorted(
            realizados,
            key=lambda r: (
                r.get('fecha_registro')
                or r.get('fecha')
                or '',
                r.get('id') or 0
            )
        )

        fechas_programadas = {}

        for registro in programados:
            fechas_programadas.setdefault(
                clave_comparacion(registro),
                []
            ).append(registro.get('fecha'))

        for registro in programados:
            registro['tiene_realizacion'] = any(
                fecha and registro.get('fecha')
                and fecha >= registro['fecha']
                for fecha in fechas_programadas.get(
                    clave_comparacion(registro), []
                )
            )

        for registro in realizados:
            fecha_real = (
                registro.get('fecha_registro')
                or registro.get('fecha')
                or ''
            )

            registro['corresponde_programado'] = any(
                fecha and fecha <= fecha_real
                for fecha in fechas_programadas.get(
                    clave_comparacion(registro), []
                )
            )

        programado_vs_realizado[clave_tipo] = {
            'programados': len(programados),
            'realizados': len(realizados),
            'diferencia': len(realizados) - len(programados),
            'programados_lista': programados,
            'realizados_lista': realizados
        }

    preventivos_reportados = len(
        registros_por_tipo['preventivo']['reportados']
    )

    preventivos_ejecutados = len(
        registros_por_tipo['preventivo']['ejecutados']
    )

    preventivos_pendientes = len(
        registros_por_tipo['preventivo']['pendientes']
    )

    correctivos_pendientes = len(
        registros_por_tipo['correctivo']['pendientes']
    )

    inspecciones_pendientes = len(
        registros_por_tipo['inspecciones']['pendientes']
    )

    if preventivos_reportados == 0:

        porcentaje_preventivo = 0

    else:

        porcentaje_preventivo = (
            preventivos_ejecutados
            / preventivos_reportados
        ) * 100

    # =================================================
    # 8. INDICADOR DE INSPECCIONES
    # =================================================
    #
    # REPORTADAS:
    #   Alertas INSPECCION
    #
    # EJECUTADAS:
    #   Mantenimientos INSPECCION completados
    #
    # Para maquinaria:
    #   I = INSPECCION
    # =================================================

    inspecciones_reportadas = len(
        registros_por_tipo['inspecciones']['reportados']
    )

    inspecciones_ejecutadas = len(
        registros_por_tipo['inspecciones']['ejecutados']
    )

    if inspecciones_reportadas == 0:

        porcentaje_inspecciones = 0

    else:

        porcentaje_inspecciones = (
            inspecciones_ejecutadas
            / inspecciones_reportadas
        ) * 100

    # =================================================
    # 9. INDICADOR CORRECTIVO
    # =================================================
    #
    # REPORTADOS:
    #   Alertas CORRECTIVO
    #
    # EJECUTADOS:
    #   Mantenimientos CORRECTIVO completados
    # =================================================

    correctivos_reportados = len(
        registros_por_tipo['correctivo']['reportados']
    )

    correctivos_ejecutados = len(
        registros_por_tipo['correctivo']['ejecutados']
    )

    if correctivos_reportados == 0:

        porcentaje_correctivo = 0

    else:

        porcentaje_correctivo = (
            correctivos_ejecutados
            / correctivos_reportados
        ) * 100

    # =================================================
    # 10. DETALLE VEHÍCULOS
    # =================================================

    alertas_preventivas_vehiculos = [
        alerta
        for alerta in alertas_preventivas
        if alerta.vehiculo_id is not None
    ]

    alertas_inspecciones_vehiculos = [
        alerta
        for alerta in alertas_inspecciones
        if alerta.vehiculo_id is not None
    ]

    alertas_correctivas_vehiculos = [
        alerta
        for alerta in alertas_correctivas
        if alerta.vehiculo_id is not None
    ]

    # =================================================
    # 11. DETALLE MAQUINARIA
    # =================================================

    alertas_preventivas_maquinaria = [
        alerta
        for alerta in alertas_preventivas
        if alerta.maquinaria_id is not None
    ]

    alertas_inspecciones_maquinaria = [
        alerta
        for alerta in alertas_inspecciones
        if alerta.maquinaria_id is not None
    ]

    alertas_correctivas_maquinaria = [
        alerta
        for alerta in alertas_correctivas
        if alerta.maquinaria_id is not None
    ]

    # =================================================
    # 12. RESPUESTA
    # =================================================

    def conteo_activo(tipo, grupo, tipo_activo):
        return len([
            registro
            for registro in registros_por_tipo[tipo][grupo]
            if registro['tipo_activo'] == tipo_activo
        ])

    return jsonify({

        # =================================================
        # INDICADORES
        # =================================================

        "indicadores": {

            # ---------------------------------------------
            # FUENTE ÚNICA DE ALERTAS
            # ---------------------------------------------

            "fuente_alertas": TIPO_ALERTA_INDICADOR,

            # ---------------------------------------------
            # PREVENTIVO
            # ---------------------------------------------

            "preventivo": {

                "reportados": (
                    preventivos_reportados
                ),

                "ejecutados": (
                    preventivos_ejecutados
                ),

                "pendientes": (
                    preventivos_pendientes
                ),

                "porcentaje": round(
                    porcentaje_preventivo,
                    2
                ),

                "meta": 90,

                "cumple_meta": (
                    porcentaje_preventivo >= 90
                ),

                "metodo_calculo": (
                    "Alertas preventivas del período atendidas con "
                    "mantenimiento completado / alertas preventivas "
                    "reportadas × 100. "
                    "Pendientes = reportados − ejecutados."
                )
            },

            # ---------------------------------------------
            # INSPECCIONES
            # ---------------------------------------------

            "inspecciones": {

                "reportadas": (
                    inspecciones_reportadas
                ),

                "resueltas": (
                    inspecciones_ejecutadas
                ),

                "pendientes": (
                    inspecciones_pendientes
                ),

                "porcentaje": round(
                    porcentaje_inspecciones,
                    2
                ),

                "metodo_calculo": (
                    "Alertas de inspección del período atendidas con "
                    "mantenimiento completado / inspecciones reportadas "
                    "× 100. Pendientes = reportadas − ejecutadas."
                )
            },

            # ---------------------------------------------
            # CORRECTIVO
            # ---------------------------------------------

            "correctivo": {

                "mantenimientos_reportados": (
                    correctivos_reportados
                ),

                "mantenimientos_cerrados": (
                    correctivos_ejecutados
                ),

                "pendientes": (
                    correctivos_pendientes
                ),

                "porcentaje": round(
                    porcentaje_correctivo,
                    2
                ),

                "meta": 90,

                "cumple_meta": (
                    porcentaje_correctivo >= 90
                ),

                "metodo_calculo": (
                    "Alertas correctivas del período cerradas con "
                    "mantenimiento completado / alertas correctivas "
                    "reportadas × 100. Pendientes = reportados − cerrados."
                )
            }
        },

        # =================================================
        # VEHÍCULOS
        # =================================================

        "vehiculos": {

            "preventivos_programados": (
                conteo_activo('preventivo', 'reportados', 'VEHICULO')
            ),

            "preventivos_ejecutados": (
                conteo_activo('preventivo', 'ejecutados', 'VEHICULO')
            ),

            "inspecciones": (
                conteo_activo('inspecciones', 'reportados', 'VEHICULO')
            ),

            "inspecciones_ejecutadas": (
                conteo_activo('inspecciones', 'ejecutados', 'VEHICULO')
            ),

            "correctivos": (
                conteo_activo('correctivo', 'reportados', 'VEHICULO')
            ),

            "correctivos_cerrados": (
                conteo_activo('correctivo', 'ejecutados', 'VEHICULO')
            )
        },

        # =================================================
        # MAQUINARIA
        # =================================================

        "maquinaria": {

            "preventivos_programados": (
                conteo_activo('preventivo', 'reportados', 'MAQUINARIA')
            ),

            "preventivos_ejecutados": (
                conteo_activo('preventivo', 'ejecutados', 'MAQUINARIA')
            ),

            "inspecciones": (
                conteo_activo('inspecciones', 'reportados', 'MAQUINARIA')
            ),

            "inspecciones_ejecutadas": (
                conteo_activo('inspecciones', 'ejecutados', 'MAQUINARIA')
            ),

            "correctivos": (
                conteo_activo('correctivo', 'reportados', 'MAQUINARIA')
            ),

            "correctivos_cerrados": (
                conteo_activo('correctivo', 'ejecutados', 'MAQUINARIA')
            )
        },

        # =================================================
        # REGISTROS POR TIPO (MISMA FUENTE QUE EL EXCEL)
        # =================================================

        "registros_por_tipo": registros_por_tipo,

        # =================================================
        # PROGRAMADO VS REALIZADO EN EL PERÍODO
        # =================================================

        "programado_vs_realizado": programado_vs_realizado,

        # =================================================
        # PENDIENTES POR TIPO (DESPLEGABLE HSEQ)
        # =================================================

        "pendientes_detalle": {

            "preventivo": (
                registros_por_tipo['preventivo']['pendientes']
            ),

            "correctivo": (
                registros_por_tipo['correctivo']['pendientes']
            ),

            "inspecciones": (
                registros_por_tipo['inspecciones']['pendientes']
            )
        },

        # =================================================
        # PERIODO
        # =================================================

        "periodo": {

            "inicio": str(fecha_inicio),

            "fin": str(fecha_fin)
        },

        # =================================================
        # FILTROS
        # =================================================

        "filtros": {

            "vehiculo_id": vehiculo_id,

            "maquinaria_id": maquinaria_id
        }
    })
 
@reportes_bp.route(
    '/indicador-mantenimiento/exportar',
    methods=['GET']
)
def exportar_indicador_mantenimiento():

    try:

        from io import BytesIO
        import os

        from flask import (
            request,
            jsonify,
            send_file
        )

        from openpyxl import Workbook
        from openpyxl.drawing.image import Image

        from openpyxl.styles import (
            Font,
            PatternFill,
            Border,
            Side,
            Alignment
        )

        from openpyxl.worksheet.page import PageMargins

        from datetime import date

        # ==========================================================
        # FECHA DE GENERACION
        # ==========================================================

        hoy = date.today()

        # ==========================================================
        # FILTROS
        # ==========================================================

        tipo = request.args.get(
            'tipo',
            'mensual'
        )

        vehiculo_id = request.args.get(
            'vehiculo_id'
        )

        maquinaria_id = request.args.get(
            'maquinaria_id'
        )

        fecha_inicio = request.args.get(
            'fecha_inicio'
        )

        fecha_fin = request.args.get(
            'fecha_fin'
        )

        # ==========================================================
        # CONVERSIÓN DE IDS
        # ==========================================================

        if vehiculo_id in ['', 'null', 'None']:
            vehiculo_id = None

        elif vehiculo_id:
            vehiculo_id = int(
                vehiculo_id
            )

        if maquinaria_id in ['', 'null', 'None']:
            maquinaria_id = None

        elif maquinaria_id:
            maquinaria_id = int(
                maquinaria_id
            )

        # ==========================================================
        # FECHAS (mismo rango que la pantalla)
        # ==========================================================

        fecha_inicio_obj, fecha_fin_obj = obtener_rango_indicador()

        if fecha_inicio_obj > fecha_fin_obj:

            return jsonify({
                'error':
                    'La fecha inicial no puede ser mayor que la fecha final'
            }), 400

        # ==========================================================
        # NOMBRE DEL ACTIVO
        # ==========================================================

        activo = 'Todos los activos'

        if vehiculo_id:

            vehiculo = Vehiculo.query.get(
                vehiculo_id
            )

            if vehiculo:

                activo = vehiculo.placa

        elif maquinaria_id:

            maquinaria = Maquinaria.query.get(
                maquinaria_id
            )

            if maquinaria:

                activo = maquinaria.codigo

        # ==========================================================
        # ALERTAS DE MANTENIMIENTO
        # ==========================================================

        query_alertas = Alerta.query.filter(

            Alerta.tipo == TIPO_ALERTA_INDICADOR,

            Alerta.created_at >= fecha_inicio_obj,

            Alerta.created_at < (
                fecha_fin_obj + timedelta(days=1)
            )
        )

        if vehiculo_id:

            query_alertas = query_alertas.filter(
                Alerta.vehiculo_id == vehiculo_id
            )

        if maquinaria_id:

            query_alertas = query_alertas.filter(
                Alerta.maquinaria_id == maquinaria_id
            )

        alertas_mantenimiento = (
            query_alertas.all()
        )

        # ==========================================================
        # OBTENER PLAN ITEMS
        # ==========================================================

        plan_item_ids = {

            alerta.plan_item_id

            for alerta in alertas_mantenimiento

            if alerta.plan_item_id is not None
        }

        tipos_plan_item = {}

        if plan_item_ids:

            registros_plan = (
                PlanItem.query
                .filter(
                    PlanItem.id.in_(
                        plan_item_ids
                    )
                )
                .all()
            )

            tipos_plan_item = {

                plan.id:
                    (
                        plan.tipo_mantenimiento
                        or ''
                    ).upper()

                for plan in registros_plan
            }

        # ==========================================================
        # CLASIFICAR ALERTAS
        # ==========================================================

        alertas_preventivas = []

        alertas_inspecciones = []

        alertas_correctivas = []

        for alerta in alertas_mantenimiento:

            tipo_plan = tipos_plan_item.get(
                alerta.plan_item_id,
                ''
            )

            if tipo_plan == 'PREVENTIVO':

                alertas_preventivas.append(
                    alerta
                )

            elif tipo_plan == 'INSPECCION':

                alertas_inspecciones.append(
                    alerta
                )

            elif tipo_plan == 'CORRECTIVO':

                alertas_correctivas.append(
                    alerta
                )

        # ==========================================================
        # REPORTADOS
        # ==========================================================

        preventivos_reportados = len(
            alertas_preventivas
        )

        inspecciones_reportadas = len(
            alertas_inspecciones
        )

        correctivos_reportados = len(
            alertas_correctivas
        )

        # ==========================================================
        # PREVENTIVOS VEHÍCULOS
        # ==========================================================

        query_preventivos_vehiculos = (
            Mantenimiento.query.filter(

                Mantenimiento.fecha
                >= fecha_inicio_obj,

                Mantenimiento.fecha
                <= fecha_fin_obj,

                Mantenimiento.tipo
                == 'PREVENTIVO',

                Mantenimiento.completado
                == True
            )
        )

        if vehiculo_id:

            query_preventivos_vehiculos = (
                query_preventivos_vehiculos.filter(
                    Mantenimiento.vehiculo_id
                    == vehiculo_id
                )
            )

        preventivos_vehiculos = (
            query_preventivos_vehiculos.count()
        )

        # ==========================================================
        # INSPECCIONES VEHÍCULOS
        # ==========================================================

        query_inspecciones_vehiculos = (
            Mantenimiento.query.filter(

                Mantenimiento.fecha
                >= fecha_inicio_obj,

                Mantenimiento.fecha
                <= fecha_fin_obj,

                Mantenimiento.tipo
                == 'INSPECCION',

                Mantenimiento.completado
                == True
            )
        )

        if vehiculo_id:

            query_inspecciones_vehiculos = (
                query_inspecciones_vehiculos.filter(
                    Mantenimiento.vehiculo_id
                    == vehiculo_id
                )
            )

        inspecciones_vehiculos = (
            query_inspecciones_vehiculos.count()
        )

        # ==========================================================
        # PREVENTIVOS MAQUINARIA
        # ==========================================================

        query_preventivos_maquinaria = (
            MaquinariaMantenimiento.query.filter(

                MaquinariaMantenimiento.fecha
                >= fecha_inicio_obj,

                MaquinariaMantenimiento.fecha
                <= fecha_fin_obj,

                MaquinariaMantenimiento.tipo
                == 'PREVENTIVO',

                MaquinariaMantenimiento.completado
                == True
            )
        )

        if maquinaria_id:

            query_preventivos_maquinaria = (
                query_preventivos_maquinaria.filter(
                    MaquinariaMantenimiento.maquinaria_id
                    == maquinaria_id
                )
            )

        preventivos_maquinaria = (
            query_preventivos_maquinaria.count()
        )

        # ==========================================================
        # INSPECCIONES MAQUINARIA
        # ==========================================================
        #
        # En maquinaria pueden existir:
        #
        # INSPECCION
        # I
        #
        # ==========================================================

        query_inspecciones_maquinaria = (
            MaquinariaMantenimiento.query.filter(

                MaquinariaMantenimiento.fecha
                >= fecha_inicio_obj,

                MaquinariaMantenimiento.fecha
                <= fecha_fin_obj,

                MaquinariaMantenimiento.completado
                == True
            )
        )

        if maquinaria_id:

            query_inspecciones_maquinaria = (
                query_inspecciones_maquinaria.filter(
                    MaquinariaMantenimiento.maquinaria_id
                    == maquinaria_id
                )
            )

        inspecciones_maquinaria_lista = [

            mantenimiento

            for mantenimiento
            in query_inspecciones_maquinaria.all()

            if (
                (mantenimiento.tipo or '').upper()
                in [
                    'INSPECCION',
                    'I'
                ]
            )
        ]

        inspecciones_maquinaria = len(
            inspecciones_maquinaria_lista
        )

        # ==========================================================
        # PREVENTIVO HSEQ
        # ==========================================================
        #
        # IMPORTANTE:
        #
        # El indicador preventivo SOLO considera actividades PREVENTIVAS.
        # Las inspecciones se reportan en su propio indicador y NO se
        # suman al preventivo en ningún endpoint ni en el Excel.
        #
        # ==========================================================

        preventivos_programados = (
            preventivos_reportados
        )

        preventivos_ejecutados = (

            preventivos_vehiculos

            + preventivos_maquinaria
        )

        # ==========================================================
        # CORRECTIVOS VEHÍCULOS REPORTADOS
        # ==========================================================

        query_correctivos_vehiculos = (
            Mantenimiento.query.filter(

                Mantenimiento.fecha
                >= fecha_inicio_obj,

                Mantenimiento.fecha
                <= fecha_fin_obj,

                Mantenimiento.tipo
                == 'CORRECTIVO'
            )
        )

        if vehiculo_id:

            query_correctivos_vehiculos = (
                query_correctivos_vehiculos.filter(
                    Mantenimiento.vehiculo_id
                    == vehiculo_id
                )
            )

        correctivos_vehiculos_reportados = (
            query_correctivos_vehiculos.count()
        )

        # ==========================================================
        # CORRECTIVOS VEHÍCULOS CERRADOS
        # ==========================================================

        query_correctivos_vehiculos_cerrados = (
            Mantenimiento.query.filter(

                Mantenimiento.fecha
                >= fecha_inicio_obj,

                Mantenimiento.fecha
                <= fecha_fin_obj,

                Mantenimiento.tipo
                == 'CORRECTIVO',

                Mantenimiento.completado
                == True
            )
        )

        if vehiculo_id:

            query_correctivos_vehiculos_cerrados = (
                query_correctivos_vehiculos_cerrados.filter(
                    Mantenimiento.vehiculo_id
                    == vehiculo_id
                )
            )

        correctivos_vehiculos_cerrados = (
            query_correctivos_vehiculos_cerrados.count()
        )

        # ==========================================================
        # CORRECTIVOS MAQUINARIA REPORTADOS
        # ==========================================================

        query_correctivos_maquinaria_reportados = (
            MaquinariaMantenimiento.query.filter(

                MaquinariaMantenimiento.fecha
                >= fecha_inicio_obj,

                MaquinariaMantenimiento.fecha
                <= fecha_fin_obj,

                MaquinariaMantenimiento.tipo
                == 'CORRECTIVO'
            )
        )

        if maquinaria_id:

            query_correctivos_maquinaria_reportados = (
                query_correctivos_maquinaria_reportados.filter(
                    MaquinariaMantenimiento.maquinaria_id
                    == maquinaria_id
                )
            )

        correctivos_maquinaria_reportados = (
            query_correctivos_maquinaria_reportados.count()
        )

        # ==========================================================
        # CORRECTIVOS MAQUINARIA CERRADOS
        # ==========================================================

        query_correctivos_maquinaria_cerrados = (
            MaquinariaMantenimiento.query.filter(

                MaquinariaMantenimiento.fecha
                >= fecha_inicio_obj,

                MaquinariaMantenimiento.fecha
                <= fecha_fin_obj,

                MaquinariaMantenimiento.tipo
                == 'CORRECTIVO',

                MaquinariaMantenimiento.completado
                == True
            )
        )

        if maquinaria_id:

            query_correctivos_maquinaria_cerrados = (
                query_correctivos_maquinaria_cerrados.filter(
                    MaquinariaMantenimiento.maquinaria_id
                    == maquinaria_id
                )
            )

        correctivos_maquinaria_cerrados = (
            query_correctivos_maquinaria_cerrados.count()
        )

        # ==========================================================
        # CORRECTIVOS TOTALES
        # ==========================================================

        correctivos_reportados = (

            correctivos_vehiculos_reportados

            + correctivos_maquinaria_reportados
        )

        correctivos_cerrados = (

            correctivos_vehiculos_cerrados

            + correctivos_maquinaria_cerrados
        )

        # ==========================================================
        # UNIFICACIÓN CON PANTALLA
        # ==========================================================
        # Las consultas anteriores se conservan solo como referencia.
        # Los valores que se escriben en el Excel salen de la MISMA
        # fuente que la pantalla: alertas del período vinculadas a su
        # mantenimiento completado.
        # ==========================================================

        registros_unificados = obtener_registros_indicador(
            fecha_inicio_obj,
            fecha_fin_obj,
            vehiculo_id,
            maquinaria_id
        )

        preventivos_reportados = len(
            registros_unificados['preventivo']['reportados']
        )

        inspecciones_reportadas = len(
            registros_unificados['inspecciones']['reportados']
        )

        correctivos_reportados = len(
            registros_unificados['correctivo']['reportados']
        )

        preventivos_programados = (
            preventivos_reportados
        )

        preventivos_ejecutados = (
            len(registros_unificados['preventivo']['ejecutados'])
        )

        inspecciones_ejecutadas = len(
            registros_unificados['inspecciones']['ejecutados']
        )

        correctivos_cerrados = len(
            registros_unificados['correctivo']['ejecutados']
        )

        # ==========================================================
        # PORCENTAJE PREVENTIVO
        # ==========================================================

        if preventivos_programados > 0:

            porcentaje_preventivo = (

                preventivos_ejecutados
                /
                preventivos_programados

            ) * 100

        else:

            porcentaje_preventivo = 0

        # ==========================================================
        # PORCENTAJE CORRECTIVO
        # ==========================================================

        if correctivos_reportados > 0:

            porcentaje_correctivo = (

                correctivos_cerrados
                /
                correctivos_reportados

            ) * 100

        else:

            porcentaje_correctivo = 0

        # ==========================================================
        # PORCENTAJE INSPECCIONES
        # ==========================================================

        if inspecciones_reportadas > 0:

            porcentaje_inspecciones = (

                inspecciones_ejecutadas
                /
                inspecciones_reportadas

            ) * 100

        else:

            porcentaje_inspecciones = 0

        # ==========================================================
        # LIMITAR PORCENTAJES
        # ==========================================================

        porcentaje_preventivo = min(
            porcentaje_preventivo,
            100
        )

        porcentaje_correctivo = min(
            porcentaje_correctivo,
            100
        )

        porcentaje_inspecciones = min(
            porcentaje_inspecciones,
            100
        )

        # ==========================================================
        # ESTADOS
        # ==========================================================

        cumple_preventivo = (
            porcentaje_preventivo >= 90
        )

        cumple_correctivo = (
            porcentaje_correctivo >= 90
        )

        cumple_inspecciones = (
            porcentaje_inspecciones >= 90
        )

        # ==========================================================
        # CREAR EXCEL
        # ==========================================================

        wb = Workbook()

        ws = wb.active

        ws.title = 'HSEQ-R-159'

        ws.sheet_view.showGridLines = False

        # ==========================================================
        # COLUMNAS
        # ==========================================================

        columnas = {

            'A': 24,
            'B': 18,
            'C': 18,
            'D': 18,
            'E': 18,
            'F': 18,
            'G': 18,
            'H': 18,
            'I': 18,
            'J': 18

        }

        for col, width in columnas.items():

            ws.column_dimensions[
                col
            ].width = width

        # ==========================================================
        # COLORES
        # ==========================================================

        azul_oscuro = PatternFill(
            start_color='1F4E78',
            end_color='1F4E78',
            fill_type='solid'
        )

        azul_header = PatternFill(
            start_color='8DB4E2',
            end_color='8DB4E2',
            fill_type='solid'
        )

        azul_claro = PatternFill(
            start_color='D9EAF7',
            end_color='D9EAF7',
            fill_type='solid'
        )

        gris = PatternFill(
            start_color='F2F2F2',
            end_color='F2F2F2',
            fill_type='solid'
        )

        verde = PatternFill(
            start_color='E2F0D9',
            end_color='E2F0D9',
            fill_type='solid'
        )

        rojo = PatternFill(
            start_color='F4CCCC',
            end_color='F4CCCC',
            fill_type='solid'
        )

        # ==========================================================
        # BORDES
        # ==========================================================

        thin = Side(
            style='thin',
            color='B7B7B7'
        )

        border = Border(
            left=thin,
            right=thin,
            top=thin,
            bottom=thin
        )

        # ==========================================================
        # FUENTES
        # ==========================================================

        titulo_font = Font(
            bold=True,
            color='FFFFFF',
            size=14
        )

        subtitulo_font = Font(
            bold=True,
            color='1F1F1F',
            size=12
        )

        blanco_negrita = Font(
            bold=True,
            color='FFFFFF',
            size=10
        )

        negrita = Font(
            bold=True,
            color='1F1F1F',
            size=10
        )

        normal = Font(
            color='333333',
            size=10
        )

        # ==========================================================
        # ALINEACIONES
        # ==========================================================

        center = Alignment(
            horizontal='center',
            vertical='center',
            wrap_text=True
        )

        left = Alignment(
            horizontal='left',
            vertical='center',
            wrap_text=True
        )

        # ==========================================================
        # ENCABEZADO
        # ==========================================================

        ws.row_dimensions[1].height = 35
        ws.row_dimensions[2].height = 30
        ws.row_dimensions[3].height = 30

        # ==========================================================
        # LOGO
        # ==========================================================

        ws.merge_cells(
            'A1:B3'
        )

        for row in ws['A1:B3']:

            for cell in row:

                cell.fill = azul_oscuro
                cell.border = border

        ruta_logo = (
            'static/logo_transmena.jpg'
        )

        if os.path.exists(ruta_logo):

            logo = Image(
                ruta_logo
            )

            logo.width = 190
            logo.height = 85

            ws.add_image(
                logo,
                'A1'
            )

        else:

            ws['A1'] = 'TRANSMENA'

            ws['A1'].font = titulo_font

            ws['A1'].alignment = center

        # ==========================================================
        # TÍTULO PRINCIPAL
        # ==========================================================

        ws.merge_cells(
            'C1:H2'
        )

        ws['C1'] = (
            'MATRIZ DE INDICADORES DE RESOLUCION  40595 DE 2022'
        )

        ws['C1'].fill = azul_oscuro
        ws['C1'].font = titulo_font
        ws['C1'].alignment = center
        ws['C1'].border = border

        # ==========================================================
        # SUBTÍTULO
        # ==========================================================

        ws.merge_cells(
            'C3:H3'
        )

        ws['C3'] = (
            'MATRIZ DE INDICADORES HSEQ'
        )

        ws['C3'].fill = azul_claro
        ws['C3'].font = subtitulo_font
        ws['C3'].alignment = center
        ws['C3'].border = border

        # ==========================================================
        # INFORMACIÓN DOCUMENTO
        # ==========================================================

        info_header = [

            (
                'I1:J1',
                'VERSIÓN: 002'
            ),

            (
                'I2:J2',
                'CÓDIGO: HSEQ-R-159'
            ),

            (
                'I3:J3',
                'PÁGINA: 15 DE 16'
            )

        ]

        for rango, texto in info_header:

            ws.merge_cells(
                rango
            )

            celda = rango.split(':')[0]

            ws[celda] = texto

            ws[celda].fill = azul_oscuro
            ws[celda].font = blanco_negrita
            ws[celda].alignment = center
            ws[celda].border = border

        # ==========================================================
        # INFORMACIÓN DEL PERÍODO
        # ==========================================================

        ws.merge_cells(
            'A5:J5'
        )

        ws['A5'] = (
            'INFORMACIÓN DEL PERÍODO'
        )

        ws['A5'].fill = azul_oscuro
        ws['A5'].font = blanco_negrita
        ws['A5'].alignment = center

        for col in range(1, 11):

            ws.cell(
                5,
                col
            ).border = border

        # ==========================================================
        # PERÍODO
        # ==========================================================

        ws.merge_cells(
            'A6:B6'
        )

        ws['A6'] = (
            'PERÍODO ANALIZADO'
        )

        ws['A6'].fill = gris
        ws['A6'].font = negrita
        ws['A6'].alignment = left

        ws.merge_cells(
            'C6:F6'
        )

        ws['C6'] = (
            f'{fecha_inicio_obj.strftime("%d/%m/%Y")} - '
            f'{fecha_fin_obj.strftime("%d/%m/%Y")}'
        )

        ws['C6'].alignment = left

        ws.merge_cells(
            'G6:H6'
        )

        ws['G6'] = 'ACTIVO'

        ws['G6'].fill = gris
        ws['G6'].font = negrita
        ws['G6'].alignment = left

        ws.merge_cells(
            'I6:J6'
        )

        ws['I6'] = activo
        ws['I6'].alignment = left

        # ==========================================================
        # TIPO DE REPORTE
        # ==========================================================

        ws.merge_cells(
            'A7:B7'
        )

        ws['A7'] = (
            'TIPO DE REPORTE'
        )

        ws['A7'].fill = gris
        ws['A7'].font = negrita
        ws['A7'].alignment = left

        ws.merge_cells(
            'C7:F7'
        )

        nombres_tipo = {

            'diario': 'DIARIO',

            'semanal': 'SEMANAL',

            'mensual': 'MENSUAL',

            'rango': 'RANGO'

        }

        ws['C7'] = nombres_tipo.get(
            tipo,
            tipo.upper()
        )

        ws['C7'].alignment = left

        ws.merge_cells(
            'G7:H7'
        )

        ws['G7'] = (
            'FECHA DE GENERACIÓN'
        )

        ws['G7'].fill = gris
        ws['G7'].font = negrita
        ws['G7'].alignment = left

        ws.merge_cells(
            'I7:J7'
        )

        ws['I7'] = hoy.strftime(
            '%d/%m/%Y'
        )

        ws['I7'].alignment = left

        # ==========================================================
        # BORDES INFORMACIÓN
        # ==========================================================

        for fila in [6, 7]:

            for col in range(1, 11):

                ws.cell(
                    fila,
                    col
                ).border = border

        # ==========================================================
        # FUNCIÓN PARA BORDES COMPLETOS
        # ==========================================================

        def aplicar_bordes(
            fila_inicio,
            fila_fin,
            col_inicio,
            col_fin
        ):

            for fila_borde in range(
                fila_inicio,
                fila_fin + 1
            ):

                for col_borde in range(
                    col_inicio,
                    col_fin + 1
                ):

                    ws.cell(
                        fila_borde,
                        col_borde
                    ).border = border

        # ==========================================================
        # FUNCIÓN PARA COMBINAR CON BORDES
        # ==========================================================

        def combinar_con_borde(
            fila,
            col_inicio,
            col_fin
        ):

            # Aplicar primero
            aplicar_bordes(
                fila,
                fila,
                col_inicio,
                col_fin
            )

            # Combinar
            ws.merge_cells(
                start_row=fila,
                start_column=col_inicio,
                end_row=fila,
                end_column=col_fin
            )

            # Volver a aplicar
            aplicar_bordes(
                fila,
                fila,
                col_inicio,
                col_fin
            )

        # ==========================================================
        # FUNCIÓN INDICADOR
        # ==========================================================

        def escribir_indicador(

            fila,

            titulo,

            definicion,

            interpretacion,

            tipo_indicador,

            fuente,

            proceso,

            sentido,

            meta,

            metodo,

            frecuencia,

            programados,

            ejecutados,

            porcentaje,

            estado

        ):

            # ======================================================
            # TÍTULO
            # ======================================================

            combinar_con_borde(
                fila,
                1,
                10
            )

            celda_titulo = ws.cell(
                fila,
                1
            )

            celda_titulo.value = titulo

            celda_titulo.fill = azul_oscuro

            celda_titulo.font = blanco_negrita

            celda_titulo.alignment = center

            ws.row_dimensions[
                fila
            ].height = 32

            # ======================================================
            # CAMPOS
            # ======================================================

            campos = [

                (
                    'DEFINICIÓN DEL INDICADOR',
                    definicion,
                    60
                ),

                (
                    'INTERPRETACIÓN DEL INDICADOR',
                    interpretacion,
                    70
                ),

                (
                    'TIPO DE INDICADOR',
                    tipo_indicador,
                    32
                ),

                (
                    'FUENTE DE LA INFORMACIÓN',
                    fuente,
                    65
                ),

                (
                    'PROCESO RESPONSABLE',
                    proceso,
                    32
                ),

                (
                    'SENTIDO',
                    sentido,
                    32
                ),

                (
                    'PERSONAS QUE DEBEN CONOCER EL RESULTADO',
                    'Gerencia, HSEQ, Operaciones y Mantenimiento',
                    38
                ),

                (
                    'META',
                    meta,
                    32
                ),

                (
                    'MÉTODO DE CÁLCULO',
                    metodo,
                    60
                ),

                (
                    'FRECUENCIA',
                    frecuencia,
                    38
                )
            ]

            fila_actual = fila + 1

            for nombre, valor, altura in campos:

                # ==================================================
                # A:B - ETIQUETA
                # ==================================================

                combinar_con_borde(
                    fila_actual,
                    1,
                    2
                )

                etiqueta = ws.cell(
                    fila_actual,
                    1
                )

                etiqueta.value = nombre

                etiqueta.fill = gris

                etiqueta.font = negrita

                etiqueta.alignment = left

                # ==================================================
                # C:J - CONTENIDO
                # ==================================================

                combinar_con_borde(
                    fila_actual,
                    3,
                    10
                )

                valor_cell = ws.cell(
                    fila_actual,
                    3
                )

                valor_cell.value = valor

                valor_cell.font = normal

                valor_cell.alignment = left

                # ==================================================
                # ASEGURAR TODOS LOS BORDES
                # ==================================================

                aplicar_bordes(
                    fila_actual,
                    fila_actual,
                    1,
                    10
                )

                ws.row_dimensions[
                    fila_actual
                ].height = altura

                fila_actual += 1

            # ======================================================
            # RESULTADO DEL PERÍODO
            # ======================================================

            combinar_con_borde(
                fila_actual,
                1,
                10
            )

            resultado = ws.cell(
                fila_actual,
                1
            )

            resultado.value = (
                'RESULTADO DEL PERÍODO'
            )

            resultado.fill = azul_header

            resultado.font = negrita

            resultado.alignment = center

            fila_actual += 1

            # ======================================================
            # ENCABEZADOS RESULTADO
            # ======================================================

            encabezados = [

                'PROGRAMADOS / REPORTADOS',

                'EJECUTADOS / CERRADOS',

                'CUMPLIMIENTO',

                'META',

                'ESTADO'

            ]

            rangos = [

                (1, 2),

                (3, 4),

                (5, 6),

                (7, 8),

                (9, 10)

            ]

            valores = [

                programados,

                ejecutados,

                porcentaje / 100,

                0.90,

                estado

            ]

            # ======================================================
            # ENCABEZADOS
            # ======================================================

            for i in range(5):

                col_inicio = rangos[i][0]

                col_fin = rangos[i][1]

                combinar_con_borde(

                    fila_actual,

                    col_inicio,

                    col_fin
                )

                cell = ws.cell(
                    fila_actual,
                    col_inicio
                )

                cell.value = encabezados[i]

                cell.fill = azul_oscuro

                cell.font = blanco_negrita

                cell.alignment = center

                aplicar_bordes(

                    fila_actual,

                    fila_actual,

                    col_inicio,

                    col_fin
                )

            fila_actual += 1

            # ======================================================
            # VALORES
            # ======================================================

            for i in range(5):

                col_inicio = rangos[i][0]

                col_fin = rangos[i][1]

                combinar_con_borde(

                    fila_actual,

                    col_inicio,

                    col_fin
                )

                cell = ws.cell(
                    fila_actual,
                    col_inicio
                )

                cell.value = valores[i]

                cell.alignment = center

                cell.font = Font(
                    bold=True,
                    size=12
                )

                # ==================================================
                # PORCENTAJES
                # ==================================================

                if i in [2, 3]:

                    cell.number_format = (
                        '0.00%'
                    )

                # ==================================================
                # ESTADO
                # ==================================================

                if i == 4:

                    if estado == 'CUMPLE':

                        cell.fill = verde

                    else:

                        cell.fill = rojo

                    cell.font = Font(
                        bold=True,
                        size=11
                    )

                aplicar_bordes(

                    fila_actual,

                    fila_actual,

                    col_inicio,

                    col_fin
                )

            ws.row_dimensions[
                fila_actual
            ].height = 34

            return fila_actual + 2

        # ==========================================================
        # FRECUENCIA
        # ==========================================================

        frecuencia_reporte = (

            f'Fecha desde: '
            f'{fecha_inicio_obj.strftime("%d/%m/%Y")} '
            f'| Fecha hasta: '
            f'{fecha_fin_obj.strftime("%d/%m/%Y")}'
        )

        # ==========================================================
        # INDICADOR PREVENTIVO
        # ==========================================================

        siguiente_fila = escribir_indicador(

            9,

            'INDICADOR DE CUMPLIMIENTO DEL MANTENIMIENTO PREVENTIVO',

            'Mide el cumplimiento de las actividades de mantenimiento '
            'preventivo reportadas durante el período evaluado.',

            'Permite determinar el porcentaje de actividades preventivas '
            'ejecutadas frente a las actividades preventivas reportadas. '
            'Las inspecciones se evalúan en un indicador independiente.',

            'Gestión y cumplimiento.',

            'Alertas de mantenimiento, plan de mantenimiento, órdenes '
            'de trabajo, registros de mantenimiento y hojas de vida '
            'de vehículos y maquinaria.',

            'Gestión de Operaciones y Mantenimiento',

            'Ascendente.',

            '≥ 90 %.',

            '(Mantenimientos preventivos ejecutados / '
            'Mantenimientos preventivos reportados) × 100',

            frecuencia_reporte,

            preventivos_programados,

            preventivos_ejecutados,

            porcentaje_preventivo,

            'CUMPLE'
            if cumple_preventivo
            else 'NO CUMPLE'
        )

        # ==========================================================
        # INDICADOR CORRECTIVO
        # ==========================================================

        siguiente_fila = escribir_indicador(

            siguiente_fila,

            'INDICADOR DE CUMPLIMIENTO DEL MANTENIMIENTO CORRECTIVO',

            'Mide el cumplimiento de las actividades de mantenimiento '
            'correctivo reportadas durante el período evaluado.',

            'Permite evaluar la capacidad de la organización para atender '
            'y cerrar las fallas identificadas en vehículos y maquinaria.',

            'Gestión y eficacia.',

            'Reportes de fallas, órdenes de trabajo, registros de '
            'mantenimiento correctivo y hojas de vida.',

            'Gestión de Operaciones y Mantenimiento',

            'Ascendente.',

            '≥ 90 %.',

            '(Mantenimientos correctivos cerrados / '
            'Mantenimientos correctivos reportados) × 100',

            frecuencia_reporte,

            correctivos_reportados,

            correctivos_cerrados,

            porcentaje_correctivo,

            'CUMPLE'
            if cumple_correctivo
            else 'NO CUMPLE'
        )

        # ==========================================================
        # INDICADOR INSPECCIONES
        # ==========================================================

        siguiente_fila = escribir_indicador(

            siguiente_fila,

            'INDICADOR DE CUMPLIMIENTO DE INSPECCIONES',

            'Mide el cumplimiento de las inspecciones reportadas '
            'durante el período evaluado.',

            'Permite identificar el porcentaje de inspecciones ejecutadas '
            'frente a las inspecciones reportadas.',

            'Gestión y cumplimiento.',

            'Alertas de inspección y registros de inspecciones '
            'de vehículos y maquinaria.',

            'Gestión de Operaciones y Mantenimiento',

            'Ascendente.',

            'Indicador informativo.',

            '(Inspecciones ejecutadas / '
            'Inspecciones reportadas) × 100',

            frecuencia_reporte,

            inspecciones_reportadas,

            inspecciones_ejecutadas,

            porcentaje_inspecciones,

            'CUMPLE'
            if cumple_inspecciones
            else 'NO CUMPLE'
        )

        # ==========================================================
        # PIE DE DOCUMENTO
        # ==========================================================

        fila_pie = siguiente_fila + 1

        combinar_con_borde(
            fila_pie,
            1,
            10
        )

        ws.cell(
            fila_pie,
            1
        ).value = (
            'Documento generado automáticamente por Transmena Smart'
            'para Transmena y Carga.'
        )

        ws.cell(
            fila_pie,
            1
        ).font = Font(
            italic=True,
            size=9,
            color='666666'
        )

        ws.cell(
            fila_pie,
            1
        ).alignment = center

        # ==========================================================
        # CONFIGURACIÓN DE IMPRESIÓN
        # ==========================================================

        ws.freeze_panes = 'A9'

        ws.print_area = (
            f'A1:J{fila_pie}'
        )

        ws.page_setup.orientation = (
            'portrait'
        )

        ws.page_setup.paperSize = (
            ws.PAPERSIZE_A4
        )

        ws.page_setup.fitToWidth = 1

        ws.page_setup.fitToHeight = 0

        ws.sheet_properties.pageSetUpPr.fitToPage = True

        ws.page_margins = PageMargins(

            left=0.25,

            right=0.25,

            top=0.35,

            bottom=0.35,

            header=0.15,

            footer=0.15
        )

        # ==========================================================
        # HOJA: REGISTROS POR TIPO DE MANTENIMIENTO
        # ==========================================================
        # Cada tipo trae sus propios registros: reportados (alertas),
        # ejecutados (mantenimientos) y pendientes. Son los mismos
        # registros que muestra la pantalla.

        ws_registros = wb.create_sheet('REGISTROS POR TIPO')
        ws_registros.sheet_view.showGridLines = False

        encabezados_registros = [

            'TIPO',
            'ORIGEN',
            'FECHA',
            'ACTIVO',
            'SISTEMA',
            'MANTENIMIENTO',
            'ESTADO',
            'KM',
            'HORAS',
            'PROVEEDOR',
            'COSTO',
            'LUGAR',
            'RESPONSABLE',
            'DETALLE CONTROL',
            'DESCRIPCION',
            'SOPORTE'
        ]

        anchos_registros = [
            16, 16, 13, 14, 20, 26, 14, 12, 10,
            18, 12, 18, 18, 46, 46, 34
        ]

        letras_columnas = [
            'A', 'B', 'C', 'D', 'E', 'F', 'G', 'H',
            'I', 'J', 'K', 'L', 'M', 'N', 'O', 'P'
        ]

        for letra, ancho in zip(
            letras_columnas,
            anchos_registros
        ):
            ws_registros.column_dimensions[
                letra
            ].width = ancho

        for columna, titulo in enumerate(
            encabezados_registros,
            start=1
        ):
            celda = ws_registros.cell(
                1,
                columna,
                titulo
            )
            celda.fill = azul_oscuro
            celda.font = blanco_negrita
            celda.alignment = center
            celda.border = border

        ws_registros.row_dimensions[1].height = 28

        registros_indicador = obtener_registros_indicador(

            fecha_inicio_obj,
            fecha_fin_obj,
            vehiculo_id,
            maquinaria_id
        )

        nombres_tipos = {

            'preventivo': 'PREVENTIVO',
            'correctivo': 'CORRECTIVO',
            'inspecciones': 'INSPECCIONES'
        }

        nombres_grupos = {

            'reportados': 'REPORTADOS',
            'ejecutados': 'EJECUTADOS',
            'pendientes': 'PENDIENTES'
        }

        fila_registro = 2

        for clave_tipo, grupos in registros_indicador.items():

            for clave_grupo, registros in grupos.items():

                if not registros:
                    continue

                ws_registros.merge_cells(
                    start_row=fila_registro,
                    start_column=1,
                    end_row=fila_registro,
                    end_column=len(encabezados_registros)
                )

                celda_grupo = ws_registros.cell(
                    fila_registro,
                    1,
                    (
                        f"{nombres_tipos[clave_tipo]} - "
                        f"{nombres_grupos[clave_grupo]} "
                        f"({len(registros)})"
                    )
                )
                celda_grupo.fill = azul_claro
                celda_grupo.font = negrita
                celda_grupo.alignment = left
                celda_grupo.border = border

                fila_registro += 1

                for registro in registros:

                    valores_registro = [

                        nombres_tipos[clave_tipo],
                        registro['origen'],
                        registro['fecha'],
                        registro['activo'],
                        registro['sistema'],
                        registro['mantenimiento'],
                        registro['estado'],
                        registro['km'],
                        registro['horas'],
                        registro['proveedor'],
                        registro['costo'],
                        registro['lugar'],
                        registro['responsable'],
                        registro['detalle_control'],
                        registro['descripcion'],
                        registro['soporte']
                    ]

                    for columna, valor in enumerate(
                        valores_registro,
                        start=1
                    ):
                        celda = ws_registros.cell(
                            fila_registro,
                            columna,
                            valor
                        )
                        celda.font = normal
                        celda.alignment = left
                        celda.border = border

                    fila_registro += 1

        if fila_registro == 2:

            ws_registros.cell(
                2,
                1,
                (
                    'No hay registros de mantenimiento '
                    'para los filtros seleccionados.'
                )
            )

        ws_registros.freeze_panes = 'A2'

        # ==========================================================
        # GENERAR ARCHIVO
        # ==========================================================

        output = BytesIO()

        wb.save(
            output
        )

        output.seek(0)

        nombre_archivo = (
            'HSEQ-R-159-Indicadores-Mantenimiento.xlsx'
        )

        return send_file(

            output,

            as_attachment=True,

            download_name=nombre_archivo,

            mimetype=(
                'application/vnd.openxmlformats-officedocument.'
                'spreadsheetml.sheet'
            )
        )

    except Exception as e:

        import traceback

        traceback.print_exc()

        return jsonify({

            'error':
                'Error generando el indicador HSEQ',

            'detalle':
                str(e)

        }), 500