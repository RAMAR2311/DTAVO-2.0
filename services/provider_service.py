import unicodedata
from sqlalchemy import or_
from sqlalchemy.orm import selectinload, joinedload
from models import db, Provider, ProviderInvoice, Product, SaleDetail


PROVEEDORES_IGNORADOS = {
    '',
    'nan',
    'none',
    'null',
    '-',
    'n/a',
    'na',
    'sin proveedor',
    'cliente',
    'retoma',
    'cliente/externo',
}


def limpiar_nombre_proveedor(nombre):
    """Colapsa espacios redundantes y recorta extremos en el nombre de proveedor."""
    if not nombre:
        return ''
    return ' '.join(str(nombre).strip().split())


def normalizar_nombre_proveedor(nombre):
    """Normaliza un nombre de proveedor removiendo tildes, mayúsculas y espacios extra."""
    limpio = limpiar_nombre_proveedor(nombre)
    if not limpio:
        return ''
    sin_tildes = ''.join(
        c for c in unicodedata.normalize('NFKD', limpio)
        if not unicodedata.combining(c)
    )
    return sin_tildes.lower()


def es_nombre_proveedor_valido(nombre):
    """Indica si el texto representa un proveedor real y no un marcador vacío o genérico."""
    return normalizar_nombre_proveedor(nombre) not in PROVEEDORES_IGNORADOS


def obtener_cache_proveedores():
    """Construye un diccionario {nombre_normalizado: Provider} con los proveedores existentes."""
    cache = {}
    for prov in Provider.query.order_by(Provider.id.asc()).all():
        clave = normalizar_nombre_proveedor(prov.nombre)
        if clave and clave not in cache:
            cache[clave] = prov
    return cache


def buscar_proveedor_por_nombre(nombre, providers_cache=None):
    """Busca un Provider existente comparando sin distinguir mayúsculas, tildes ni espacios."""
    clave = normalizar_nombre_proveedor(nombre)
    if not clave:
        return None
    cache = providers_cache if providers_cache is not None else obtener_cache_proveedores()
    return cache.get(clave)


def _preferir_formato_nombre(nombre_actual, nombre_candidato):
    """Prefiere la variante con tildes o mejor capitalización al crear un nuevo Provider."""
    if not nombre_actual:
        return nombre_candidato
    tiene_tilde_actual = any(ord(c) > 127 for c in nombre_actual)
    tiene_tilde_cand = any(ord(c) > 127 for c in nombre_candidato)
    if tiene_tilde_cand and not tiene_tilde_actual:
        return nombre_candidato
    if nombre_candidato != nombre_candidato.lower() and nombre_actual == nombre_actual.lower():
        return nombre_candidato
    return nombre_actual


def asegurar_proveedor(nombre, providers_cache=None, auto_flush=True):
    """Garantiza que exista un registro en Provider para el nombre dado."""
    if not es_nombre_proveedor_valido(nombre):
        return None

    nombre_limpio = limpiar_nombre_proveedor(nombre)
    clave = normalizar_nombre_proveedor(nombre_limpio)
    cache = providers_cache if providers_cache is not None else obtener_cache_proveedores()

    existente = cache.get(clave)
    if existente:
        return existente

    nuevo = Provider(nombre=nombre_limpio)
    db.session.add(nuevo)
    if auto_flush:
        db.session.flush()
    cache[clave] = nuevo
    return nuevo


def sincronizar_proveedores_desde_productos():
    """Crea registros Provider faltantes a partir de los productos de tecnología registrados."""
    valores_crudos = db.session.query(Product.proveedor).filter(
        Product.tipo_inventario.in_(['celulares', 'externos']),
        Product.proveedor.isnot(None),
        Product.proveedor != '',
    ).distinct().all()

    mejores_nombres = {}
    for (raw_nombre,) in valores_crudos:
        if not es_nombre_proveedor_valido(raw_nombre):
            continue
        limpio = limpiar_nombre_proveedor(raw_nombre)
        clave = normalizar_nombre_proveedor(limpio)
        mejores_nombres[clave] = _preferir_formato_nombre(mejores_nombres.get(clave), limpio)

    if not mejores_nombres:
        return 0

    cache = obtener_cache_proveedores()
    creados = 0
    for clave, nombre_mostrar in mejores_nombres.items():
        if clave not in cache:
            nuevo = Provider(nombre=nombre_mostrar)
            db.session.add(nuevo)
            cache[clave] = nuevo
            creados += 1

    if creados > 0:
        db.session.commit()
    return creados


def _query_productos_tecnologia_con_proveedor():
    return Product.query.options(
        selectinload(Product.detalles_venta).joinedload(SaleDetail.venta),
        selectinload(Product.maneos),
    ).filter(
        Product.tipo_inventario.in_(['celulares', 'externos']),
        Product.proveedor.isnot(None),
        Product.proveedor != '',
        or_(Product.imei.is_(None), ~Product.imei.like('%-EXT')),
        or_(Product.estado_celular.is_(None), Product.estado_celular != 'Enviado'),
    )


def obtener_resumen_equipos_por_proveedor():
    """Devuelve métricas de equipos (en stock, en maneo y vendidos) agrupadas por nombre normalizado."""
    resumen = {}
    productos = _query_productos_tecnologia_con_proveedor().all()
    for p in productos:
        clave = normalizar_nombre_proveedor(p.proveedor)
        if not clave or clave in PROVEEDORES_IGNORADOS:
            continue
        entry = resumen.setdefault(clave, {
            'total': 0,
            'en_stock': 0,
            'en_maneo': 0,
            'vendidos': 0,
        })
        entry['total'] += 1
        if p.maneo_activo:
            entry['en_maneo'] += 1
        elif (p.cantidad_stock or 0) > 0:
            entry['en_stock'] += 1
        else:
            entry['vendidos'] += 1
    return resumen


def obtener_equipos_de_proveedor(provider_id, proveedor_nombre):
    """Lista todos los equipos asociados al proveedor (en stock, en maneo o vendidos) con su venta."""
    clave_objetivo = normalizar_nombre_proveedor(proveedor_nombre)
    if not clave_objetivo:
        return []

    candidatos = _query_productos_tecnologia_con_proveedor().order_by(Product.fecha_creacion.desc()).all()
    equipos = [c for c in candidatos if normalizar_nombre_proveedor(c.proveedor) == clave_objetivo]

    facturas_prov = ProviderInvoice.query.filter_by(provider_id=provider_id).all()
    imeis_en_productos = {}

    clean_imeis = [
        (c.imei or '').replace('-EXT', '').strip()
        for c in equipos
        if (c.imei or '').replace('-EXT', '').strip()
    ]
    clean_imeis = [im for im in clean_imeis if len(im) >= 6]
    if clean_imeis:
        otros = Product.query.options(selectinload(Product.detalles_venta)).filter(
            or_(
                Product.imei.in_(clean_imeis),
                Product.imei.in_([f"{im}-EXT" for im in clean_imeis]),
                Product.imei2.in_(clean_imeis),
            )
        ).all()
        for op in otros:
            if op.detalles_venta:
                for key in (op.imei, (op.imei or '').replace('-EXT', ''), op.imei2):
                    if key:
                        imeis_en_productos.setdefault(key, (op.id, op.detalles_venta[0].sale_id))

    for c in equipos:
        sale_id = c.detalles_venta[0].sale_id if c.detalles_venta else None
        clean_imei = (c.imei or '').replace('-EXT', '').strip()

        if not sale_id and clean_imei and len(clean_imei) >= 6:
            for inv in facturas_prov:
                texto = f"{inv.numero_factura or ''} {inv.descripcion or ''}".lower()
                if clean_imei.lower() in texto and inv.sale_id_detected:
                    sale_id = inv.sale_id_detected
                    break

        if not sale_id and clean_imei and clean_imei in imeis_en_productos:
            other_id, other_sale_id = imeis_en_productos[clean_imei]
            if other_id != c.id:
                sale_id = other_sale_id

        c.sale_id_display = sale_id
        if c.maneo_activo:
            c.estado_equipo = 'maneo'
        elif (c.cantidad_stock or 0) > 0:
            c.estado_equipo = 'stock'
        else:
            c.estado_equipo = 'vendido'

    return equipos
