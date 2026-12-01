from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app, send_file
from flask_login import login_required, current_user
from sqlalchemy import or_
from models import (
    db, Product, Sale, SaleDetail, SalePayment, ProductVariant, ArqueoCaja,
    Maneo, StockAdjustment, DeviceReference, Provider, InventoryAudit, InventoryAuditItem
)
from decorators import admin_required
from services.provider_service import (
    asegurar_proveedor,
    buscar_proveedor_por_nombre,
    obtener_cache_proveedores,
    sincronizar_proveedores_desde_productos,
)
from datetime import datetime
import pytz
import os
from werkzeug.utils import secure_filename
from decimal import Decimal

celulares_bp = Blueprint('celulares_bp', __name__)

def _obtener_imagen_referencia(marca, modelo_celular):
    """Obtiene el nombre de archivo de imagen guardado para una marca y referencia."""
    if not marca or not modelo_celular:
        return None
    ref = DeviceReference.query.filter(
        DeviceReference.marca.ilike(marca.strip()),
        DeviceReference.nombre.ilike(modelo_celular.strip()),
        DeviceReference.imagen.isnot(None),
        DeviceReference.imagen != '',
    ).first()
    return ref.imagen if ref else None


def obtener_hora_bogota():
    return datetime.now(pytz.timezone('America/Bogota')).replace(tzinfo=None)

@celulares_bp.route('/inventario')
@login_required
def inventario():
    q = request.args.get('q', '').strip()
    # Permitir filtrar por múltiples referencias
    referencias_seleccionadas = request.args.getlist('referencias')
    # Soporte por si viene una sola referencia como 'referencia' o separada por comas
    if not referencias_seleccionadas and request.args.get('referencia'):
        referencias_seleccionadas = [r.strip() for r in request.args.get('referencia').split(',') if r.strip()]
    estado = request.args.get('estado', 'activos').strip()
    page = request.args.get('page', 1, type=int)
    per_page = 20

    # Query for all celulares to calculate KPIs
    todos_celulares = Product.query.filter_by(tipo_inventario='celulares').all()
    
    stock_activo = 0
    costo_total = 0.0
    ventas_estimadas = 0.0
    
    for c in todos_celulares:
        if c.cantidad_stock > 0:
            stock_activo += c.cantidad_stock
            costo_total += float(c.precio_costo) * c.cantidad_stock
            ventas_estimadas += float(c.precio_sugerido) * c.cantidad_stock

    # Obtener lista única y ordenada de referencias para el filtro desplegable
    referencias_query = db.session.query(Product.modelo_celular).filter(
        Product.tipo_inventario == 'celulares',
        Product.modelo_celular != None,
        Product.modelo_celular != ''
    ).distinct().order_by(Product.modelo_celular.asc()).all()
    referencias_disponibles = [r[0] for r in referencias_query if r[0]]

    # Celulares actualmente prestados a locales vecinos (Maneo pendiente)
    celulares_en_maneo = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.maneos.any(Maneo.estado == 'PENDIENTE')
    ).count()

    from sqlalchemy.orm import selectinload, joinedload

    # Base query for table with eager loading of ventas and maneos
    base_query = Product.query.options(
        selectinload(Product.detalles_venta).joinedload(SaleDetail.venta),
        selectinload(Product.maneos)
    ).filter_by(tipo_inventario='celulares')

    if estado == 'activos':
        base_query = base_query.filter(Product.cantidad_stock > 0)
    elif estado == 'maneo':
        base_query = base_query.filter(Product.maneos.any(Maneo.estado == 'PENDIENTE'))
    elif estado == 'vendidos':
        # Vendidos reales: sin stock y que no estén en préstamo de maneo
        base_query = base_query.filter(
            Product.cantidad_stock == 0,
            ~Product.maneos.any(Maneo.estado == 'PENDIENTE')
        )

    if referencias_seleccionadas:
        base_query = base_query.filter(Product.modelo_celular.in_(referencias_seleccionadas))

    if q:
        base_query = base_query.filter(
            or_(
                Product.marca.ilike(f'%{q}%'),
                Product.modelo_celular.ilike(f'%{q}%'),
                Product.imei.ilike(f'%{q}%'),
                Product.imei2.ilike(f'%{q}%'),
                Product.proveedor.ilike(f'%{q}%'),
            )
        )

    paginacion = base_query.order_by(Product.fecha_creacion.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    auditoria_activa = InventoryAudit.query.options(
        selectinload(InventoryAudit.items)
    ).filter_by(estado='EN_CURSO').order_by(InventoryAudit.fecha_inicio.desc()).first()
    auditoria_ref = auditoria_activa or InventoryAudit.query.options(
        selectinload(InventoryAudit.items)
    ).order_by(InventoryAudit.fecha_inicio.desc()).first()

    verificados_map = {}
    if auditoria_ref:
        for it in auditoria_ref.items:
            if it.verificado:
                verificados_map[it.product_id] = it.fecha_verificacion

    return render_template('celulares/inventario.html', 
                           celulares=paginacion.items,
                           paginacion=paginacion,
                           q=q,
                           referencias_seleccionadas=referencias_seleccionadas,
                           referencia=referencias_seleccionadas[0] if len(referencias_seleccionadas) == 1 else '',
                           referencias_disponibles=referencias_disponibles,
                           estado=estado,
                           stock_activo=stock_activo,
                           costo_total=costo_total,
                           ventas_estimadas=ventas_estimadas,
                           celulares_en_maneo=celulares_en_maneo,
                           auditoria_activa=auditoria_activa,
                           auditoria_ref=auditoria_ref,
                           verificados_map=verificados_map,
                           marcas_disponibles=_obtener_marcas_disponibles())

@celulares_bp.route('/prestar/<int:id>', methods=['POST'])
@login_required
def prestar_celular(id):
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares' and not celular.imei:
        flash('El producto seleccionado no es un celular válido.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    if celular.cantidad_stock <= 0:
        flash(f'El celular "{celular.nombre}" no tiene unidades disponibles en stock para prestar.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    local_vecino = request.form.get('local_vecino', '').strip()
    if not local_vecino:
        flash('Debes indicar el nombre del local vecino o persona que recibe el celular.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    try:
        stock_anterior = celular.cantidad_stock
        celular.cantidad_stock -= 1

        nuevo_maneo = Maneo(
            product_id=celular.id,
            local_vecino=local_vecino,
            cantidad=1,
            estado='PENDIENTE'
        )
        db.session.add(nuevo_maneo)

        ajuste = StockAdjustment(
            product_id=celular.id,
            admin_id=current_user.id,
            tipo_movimiento=f'Préstamo (Maneo) a {local_vecino} [IMEI: {celular.imei or celular.sku}]',
            stock_anterior=stock_anterior,
            stock_nuevo=celular.cantidad_stock
        )
        db.session.add(ajuste)

        db.session.commit()
        flash(f'Celular {celular.nombre} (IMEI: {celular.imei}) entregado como préstamo a "{local_vecino}".', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar el préstamo del celular: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.inventario', estado='maneo'))


from sqlalchemy.exc import IntegrityError


CATALOGO_BASE_REFERENCIAS = {
    'apple': [
        'iPhone 11', 'iPhone 11 Pro', 'iPhone 11 Pro Max',
        'iPhone 12', 'iPhone 12 Mini', 'iPhone 12 Pro', 'iPhone 12 Pro Max',
        'iPhone 13', 'iPhone 13 Mini', 'iPhone 13 Pro', 'iPhone 13 Pro Max',
        'iPhone 14', 'iPhone 14 Plus', 'iPhone 14 Pro', 'iPhone 14 Pro Max',
        'iPhone 15', 'iPhone 15 Plus', 'iPhone 15 Pro', 'iPhone 15 Pro Max',
        'iPhone 16', 'iPhone 16 Plus', 'iPhone 16 Pro', 'iPhone 16 Pro Max', 'iPhone 16e',
        'iPhone 17', 'iPhone 17 Air', 'iPhone 17 Pro', 'iPhone 17 Pro Max',
        'iPhone 18', 'iPhone 18 Pro', 'iPhone 18 Pro Max',
        'iPad 10ma Gen', 'iPad 11na Gen', 'iPad Air M2', 'iPad Air M3', 'iPad Pro M4',
        'AirPods 3ra Gen', 'AirPods 4ta Gen', 'AirPods Pro 2da Gen', 'Apple Watch Series 10', 'Apple Watch Ultra 2',
    ],
    'samsung': [
        'Galaxy S23', 'Galaxy S23 FE', 'Galaxy S23 Ultra',
        'Galaxy S24', 'Galaxy S24 Plus', 'Galaxy S24 Ultra', 'Galaxy S24 FE',
        'Galaxy S25', 'Galaxy S25 Plus', 'Galaxy S25 Ultra', 'Galaxy S25 Edge',
        'Galaxy Z Fold 6', 'Galaxy Z Flip 6', 'Galaxy Z Fold 7', 'Galaxy Z Flip 7',
        'Galaxy A35 5G', 'Galaxy A54 5G', 'Galaxy A55 5G', 'Galaxy A56 5G',
    ],
    'xiaomi': [
        'Redmi Note 13', 'Redmi Note 13 Pro', 'Redmi Note 13 Pro 5G', 'Redmi Note 13 Pro+',
        'Redmi Note 14', 'Redmi Note 14 Pro', 'Redmi Note 14 Pro 5G', 'Redmi Note 14 Pro+',
        'Xiaomi 14', 'Xiaomi 14 Ultra', 'Xiaomi 15', 'Xiaomi 15 Ultra',
        'Poco X6 Pro', 'Poco X7 Pro', 'Poco F6', 'Poco F6 Pro',
    ],
    'motorola': ['Edge 40 Neo', 'Edge 50 Pro', 'Edge 50 Ultra', 'Moto G54', 'Moto G84', 'Moto G85', 'Razr 50 Ultra'],
    'honor': ['Honor Magic 6 Lite', 'Honor Magic 6 Pro', 'Honor Magic 7 Lite', 'Honor Magic 7 Pro', 'Honor 200', 'Honor 200 Pro'],
    'google': ['Pixel 8', 'Pixel 8 Pro', 'Pixel 9', 'Pixel 9 Pro', 'Pixel 9 Pro XL', 'Pixel 10', 'Pixel 10 Pro'],
}


@celulares_bp.route('/api/referencias', methods=['GET'])
@login_required
def api_obtener_referencias():
    marca = request.args.get('marca', '').strip()
    query = DeviceReference.query
    if marca:
        query = query.filter(DeviceReference.marca.ilike(marca))
    referencias_bd = query.order_by(DeviceReference.nombre.asc()).all()

    resultados = []
    vistos = set()

    # 1. Catálogo base actualizado
    if marca:
        for nombre_base in CATALOGO_BASE_REFERENCIAS.get(marca.lower(), []):
            clave = nombre_base.lower()
            if clave not in vistos:
                vistos.add(clave)
                resultados.append({'id': None, 'marca': marca, 'nombre': nombre_base, 'categoria': 'Catálogo Base'})

    # 2. Referencias guardadas en DeviceReference
    for r in referencias_bd:
        clave = (r.nombre or '').strip().lower()
        if clave and clave not in vistos:
            vistos.add(clave)
            resultados.append({'id': r.id, 'marca': r.marca, 'nombre': r.nombre, 'categoria': r.categoria})

    # 3. Modelos existentes en Product
    if marca:
        prod_modelos = db.session.query(Product.modelo_celular).filter(
            Product.tipo_inventario == 'celulares',
            Product.marca.ilike(marca),
            Product.modelo_celular.isnot(None),
            Product.modelo_celular != '',
        ).distinct().all()
        for (mod,) in prod_modelos:
            clave = mod.strip().lower()
            if clave and clave not in vistos:
                vistos.add(clave)
                resultados.append({'id': None, 'marca': marca, 'nombre': mod.strip(), 'categoria': 'Inventario'})

    return jsonify({'success': True, 'referencias': resultados})


@celulares_bp.route('/api/referencias/crear', methods=['POST'])
@login_required
def api_crear_referencia():
    data = request.get_json(silent=True) or request.form
    marca = (data.get('marca') or '').strip()
    nombre = (data.get('nombre') or '').strip()
    categoria = (data.get('categoria') or 'Referencias Personalizadas').strip()

    if not marca or not nombre:
        return jsonify({'success': False, 'message': 'La marca y el nombre de la referencia son obligatorios.'}), 400

    # Verificar si ya existe (case-insensitive)
    existente = DeviceReference.query.filter(
        DeviceReference.marca.ilike(marca),
        DeviceReference.nombre.ilike(nombre)
    ).first()

    if existente:
        return jsonify({
            'success': True,
            'message': 'La referencia ya existía.',
            'referencia': {'id': existente.id, 'marca': existente.marca, 'nombre': existente.nombre, 'categoria': existente.categoria}
        })

    try:
        nueva_ref = DeviceReference(
            marca=marca,
            nombre=nombre,
            categoria=categoria
        )
        db.session.add(nueva_ref)
        db.session.commit()
        return jsonify({
            'success': True,
            'message': 'Referencia guardada exitosamente.',
            'referencia': {'id': nueva_ref.id, 'marca': nueva_ref.marca, 'nombre': nueva_ref.nombre, 'categoria': nueva_ref.categoria}
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al guardar la referencia: {str(e)}'}), 500


def _obtener_marcas_disponibles():
    # Marcas base
    marcas = ['Apple', 'Samsung']
    # Marcas existentes en productos
    marcas_prod = db.session.query(Product.marca).filter(
        Product.tipo_inventario == 'celulares',
        Product.marca != None,
        Product.marca != ''
    ).distinct().all()
    for m in marcas_prod:
        if m[0] and m[0] not in marcas:
            marcas.append(m[0])
    # Marcas registradas en DeviceReference
    marcas_ref = db.session.query(DeviceReference.marca).distinct().all()
    for m in marcas_ref:
        if m[0] and m[0] not in marcas:
            marcas.append(m[0])
    return sorted(marcas, key=lambda x: (x not in ['Apple', 'Samsung'], x))


@celulares_bp.route('/nuevo', methods=['GET', 'POST'])
@login_required
@admin_required
def nuevo_celular():
    marcas_disponibles = _obtener_marcas_disponibles()
    sincronizar_proveedores_desde_productos()
    proveedores_disponibles = Provider.query.order_by(Provider.nombre.asc()).all()
    if request.method == 'POST':
        marca = request.form.get('marca', '').strip()
        modelo_celular = request.form.get('modelo_celular', '').strip()
        color = request.form.get('color', '').strip()
        bateria = request.form.get('bateria', '').strip()
        memoria = request.form.get('memoria', '').strip()
        imei = request.form.get('imei', '').strip() or None
        imei2 = request.form.get('imei2', '').strip() or None
        proveedor = request.form.get('proveedor', '').strip()
        inventario = request.form.get('inventario', '').strip()

        # Si se ingresó una referencia, asegurarnos de que quede guardada en DeviceReference
        if marca and modelo_celular:
            ref_existente = DeviceReference.query.filter(
                DeviceReference.marca.ilike(marca),
                DeviceReference.nombre.ilike(modelo_celular)
            ).first()
            if not ref_existente:
                nueva_ref = DeviceReference(
                    marca=marca,
                    nombre=modelo_celular,
                    categoria='Referencias Agregadas'
                )
                db.session.add(nueva_ref)
                db.session.flush()

        if imei:
            existente = Product.query.filter_by(imei=imei).first()
            if existente:
                flash(f'El IMEI "{imei}" ya se encuentra registrado en el sistema (Producto: {existente.nombre}). No se pueden duplicar IMEIs.', 'danger')
                return render_template('celulares/form_celular.html', celular=None, marcas_disponibles=marcas_disponibles, proveedores=proveedores_disponibles)
        
        precio_costo_str = request.form.get('precio_costo', '0').replace(',', '')
        precio_sugerido_str = request.form.get('precio_sugerido', '0').replace(',', '')
        precio_minimo_str = request.form.get('precio_minimo', '0').replace(',', '')
        
        tipo_dispositivo = request.form.get('tipo_dispositivo', 'Celular').strip()
        if tipo_dispositivo and tipo_dispositivo != 'Otro':
            nombre_completo = f"{tipo_dispositivo} {marca} {modelo_celular} {color} {memoria}".strip()
        else:
            nombre_completo = f"{marca} {modelo_celular} {color} {memoria}".strip()
            
        sku_base = f"CEL-{datetime.now().strftime('%Y%m%d%H%M%S')}"

        imagen_filename = None
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                upload_folder = current_app.config['UPLOAD_FOLDER']
                if not os.path.exists(upload_folder):
                    os.makedirs(upload_folder)
                file.save(os.path.join(upload_folder, filename))
                imagen_filename = filename
        if not imagen_filename:
            imagen_filename = _obtener_imagen_referencia(marca, modelo_celular)
        
        nuevo = Product(
            nombre=nombre_completo,
            sku=sku_base,
            tipo_inventario='celulares',
            cantidad_stock=1, # Siempre 1 porque es un registro único
            precio_costo=float(precio_costo_str) if precio_costo_str else 0.0,
            precio_minimo=float(precio_minimo_str) if precio_minimo_str else 0.0,
            precio_sugerido=float(precio_sugerido_str) if precio_sugerido_str else 0.0,
            marca=marca,
            modelo_celular=modelo_celular,
            color=color,
            bateria=bateria,
            memoria=memoria,
            imei=imei,
            imei2=imei2,
            proveedor=proveedor,
            inventario=inventario,
            imagen=imagen_filename
        )
        
        try:
            db.session.add(nuevo)
            asegurar_proveedor(proveedor, auto_flush=False)
            db.session.commit()
            flash(f'{tipo_dispositivo} ingresado al inventario exitosamente.', 'success')
            return redirect(url_for('celulares_bp.inventario'))
            
        except IntegrityError:
            db.session.rollback()
            flash(f'El IMEI "{imei}" ya existe registrado en la base de datos.', 'danger')
        except Exception as e:
            db.session.rollback()
            flash(f'Error al registrar el dispositivo: {str(e)}', 'danger')

    return render_template('celulares/form_celular.html', celular=None, marcas_disponibles=marcas_disponibles, proveedores=proveedores_disponibles)

@celulares_bp.route('/editar/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def editar_celular(id):
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares':
        flash('El producto seleccionado no pertenece a este inventario.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    marcas_disponibles = _obtener_marcas_disponibles()
    sincronizar_proveedores_desde_productos()
    proveedores_disponibles = Provider.query.order_by(Provider.nombre.asc()).all()
    prov_match = buscar_proveedor_por_nombre(celular.proveedor) if celular.proveedor else None
    proveedor_seleccionado = prov_match.nombre if prov_match else (celular.proveedor or '')
    if request.method == 'POST':
        imei_val = request.form.get('imei', '').strip() or None
        imei2_val = request.form.get('imei2', '').strip() or None

        if imei_val:
            existente = Product.query.filter(Product.imei == imei_val, Product.id != id).first()
            if existente:
                flash(f'El IMEI "{imei_val}" ya pertenece a otro celular registrado ({existente.nombre}).', 'danger')
                return render_template('celulares/form_celular.html', celular=celular, marcas_disponibles=marcas_disponibles, proveedores=proveedores_disponibles, proveedor_seleccionado=proveedor_seleccionado)

        celular.marca = request.form.get('marca', '').strip()
        celular.modelo_celular = request.form.get('modelo_celular', '').strip()
        celular.color = request.form.get('color', '').strip()
        celular.bateria = request.form.get('bateria', '').strip()
        celular.memoria = request.form.get('memoria', '').strip()
        celular.imei = imei_val
        celular.imei2 = imei2_val
        celular.proveedor = request.form.get('proveedor', '').strip()
        celular.inventario = request.form.get('inventario', '').strip()
        
        # Si se editó con una referencia que no existía, registrarla
        if celular.marca and celular.modelo_celular:
            ref_existente = DeviceReference.query.filter(
                DeviceReference.marca.ilike(celular.marca),
                DeviceReference.nombre.ilike(celular.modelo_celular)
            ).first()
            if not ref_existente:
                nueva_ref = DeviceReference(
                    marca=celular.marca,
                    nombre=celular.modelo_celular,
                    categoria='Referencias Agregadas'
                )
                db.session.add(nueva_ref)
                db.session.flush()

        tipo_dispositivo = request.form.get('tipo_dispositivo', 'Celular').strip()
        if tipo_dispositivo and tipo_dispositivo != 'Otro':
            celular.nombre = f"{tipo_dispositivo} {celular.marca} {celular.modelo_celular} {celular.color} {celular.memoria}".strip()
        else:
            celular.nombre = f"{celular.marca} {celular.modelo_celular} {celular.color} {celular.memoria}".strip()
            
        precio_costo_str = request.form.get('precio_costo', '0').replace(',', '')
        precio_sugerido_str = request.form.get('precio_sugerido', '0').replace(',', '')
        precio_minimo_str = request.form.get('precio_minimo', '0').replace(',', '')
        
        celular.precio_costo = float(precio_costo_str) if precio_costo_str else 0.0
        celular.precio_minimo = float(precio_minimo_str) if precio_minimo_str else 0.0
        celular.precio_sugerido = float(precio_sugerido_str) if precio_sugerido_str else 0.0
        
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                upload_folder = current_app.config['UPLOAD_FOLDER']
                if not os.path.exists(upload_folder):
                    os.makedirs(upload_folder)
                file.save(os.path.join(upload_folder, filename))
                celular.imagen = filename
            
        try:
            asegurar_proveedor(celular.proveedor, auto_flush=False)
            db.session.commit()
            flash('Celular actualizado exitosamente.', 'success')
            return redirect(url_for('celulares_bp.inventario'))
        except IntegrityError:
            db.session.rollback()
            flash(f'El IMEI "{imei_val}" ya pertenece a otro celular registrado.', 'danger')
        except Exception as e:
            db.session.rollback()
            flash(f'Error al actualizar: {str(e)}', 'danger')
            
    return render_template('celulares/form_celular.html', celular=celular, marcas_disponibles=marcas_disponibles, proveedores=proveedores_disponibles, proveedor_seleccionado=proveedor_seleccionado)

@celulares_bp.route('/eliminar/<int:id>', methods=['POST'])
@login_required
@admin_required
def eliminar_celular(id):
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares':
        flash('No es un celular', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    if celular.detalles_venta:
        flash('No se puede eliminar porque ya tiene ventas asociadas.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    
    try:
        db.session.delete(celular)
        db.session.commit()
        flash('Modelo de celular eliminado exitosamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al eliminar el modelo: {str(e)}', 'danger')
        
    return redirect(url_for('celulares_bp.inventario'))

@celulares_bp.route('/clientes')
@login_required
@admin_required
def clientes():
    from models import SaleClient
    # Subconsulta para obtener el ID de registro más reciente para cada documento único
    subquery = db.session.query(
        db.func.max(SaleClient.id)
    ).group_by(SaleClient.documento).subquery()
    
    # Obtener los clientes correspondientes a esos IDs ordenados por nombre
    clientes_lista = SaleClient.query.filter(
        SaleClient.id.in_(subquery)
    ).order_by(SaleClient.nombre).all()
    
    return render_template('celulares/clientes.html', clientes=clientes_lista)

@celulares_bp.route('/clientes/detalle/<documento>')
@login_required
@admin_required
def detalle_cliente(documento):
    from models import SaleClient
    # Obtener todas las compras asociadas a este documento
    registros = SaleClient.query.filter_by(documento=documento).order_by(SaleClient.id.desc()).all()
    if not registros:
        flash('Cliente no encontrado.', 'warning')
        return redirect(url_for('celulares_bp.clientes'))
    cliente_info = registros[0]
    return render_template('celulares/detalle_cliente.html',
                           cliente=cliente_info,
                           registros=registros)

@celulares_bp.route('/api/cliente/buscar')
@login_required
def api_buscar_cliente():
    from models import SaleClient
    documento = request.args.get('documento', '').strip()
    if not documento:
        return jsonify({'encontrado': False})
    cliente = SaleClient.query.filter_by(documento=documento).order_by(SaleClient.id.desc()).first()
    if cliente:
        return jsonify({
            'encontrado': True, 
            'nombre': cliente.nombre, 
            'telefono': cliente.telefono,
            'email': cliente.email or '',
            'direccion': cliente.direccion or ''
        })
    return jsonify({'encontrado': False})

@celulares_bp.route('/venta', methods=['GET', 'POST'])
@login_required
def venta():
    # Mostrar solo celulares que están en stock
    celulares_disponibles = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.cantidad_stock > 0
    ).all()
    
    if request.method == 'POST':
        celular_id = request.form.get('celular_id')
        precio_venta_final = float(request.form.get('precio_venta_final', 0.0))
        
        # Pagos mixtos
        metodos_pago = request.form.getlist('metodo_pago[]')
        montos_pago = request.form.getlist('monto_pago[]')
        
        if not celular_id or not metodos_pago or not montos_pago:
            flash('Datos incompletos para la venta.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        celular = Product.query.get(celular_id)
        if not celular or celular.cantidad_stock < 1:
            flash('El celular seleccionado no está disponible en stock.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        if precio_venta_final < float(celular.precio_minimo) and current_user.rol != 'admin':
            flash(f'El precio de venta no puede ser menor al mínimo permitido (${celular.precio_minimo:,.2f}).', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        # Crear la Venta General (Se registrará en cajas)
        nueva_venta = Sale(
            vendedor_id=current_user.id,
            monto_total=precio_venta_final,
            # metode_pago is legacy, we can put the primary one or 'mixto'
            metodo_pago=metodos_pago[0] if len(metodos_pago) == 1 else 'mixto',
            tipo_venta='celulares'
        )
        db.session.add(nueva_venta)
        db.session.flush()
        
        # Registrar pagos
        suma_pagos = 0.0
        for mp, monto in zip(metodos_pago, montos_pago):
            monto_float = float(monto)
            if monto_float > 0:
                pago = SalePayment(
                    sale_id=nueva_venta.id,
                    metodo_pago=mp,
                    monto=monto_float
                )
                db.session.add(pago)
                suma_pagos += monto_float
                
        if abs(suma_pagos - precio_venta_final) > 0.01:
            db.session.rollback()
            flash('La suma de los métodos de pago no coincide con el total de la venta.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        # Registrar detalle
        detalle = SaleDetail(
            sale_id=nueva_venta.id,
            product_id=celular.id,
            cantidad_vendida=1,
            precio_venta_final=precio_venta_final
        )
        db.session.add(detalle)
        
        # Descontar stock
        celular.cantidad_stock -= 1

        # Registrar factura al proveedor si corresponde
        if celular.proveedor:
            from models import ProviderInvoice
            provider_obj = buscar_proveedor_por_nombre(celular.proveedor)
            if provider_obj and celular.precio_costo and float(celular.precio_costo) > 0:
                ref_factura = celular.modelo_celular if celular.modelo_celular else celular.nombre
                if celular.imei:
                    ref_factura = f"{ref_factura} (IMEI: {celular.imei})"
                factura_prov = ProviderInvoice(
                    provider_id=provider_obj.id,
                    sale_id=nueva_venta.id,
                    monto_total=float(celular.precio_costo),
                    numero_factura=ref_factura,
                    descripcion=f"Venta #{nueva_venta.id}"
                )
                db.session.add(factura_prov)
        
        try:
            db.session.commit()
            flash('Venta de celular registrada exitosamente.', 'success')
            return redirect(url_for('celulares_bp.historial_ventas'))
        except Exception as e:
            db.session.rollback()
            flash(f'Error al registrar la venta: {str(e)}', 'danger')
            
    return render_template('celulares/venta.html', celulares=celulares_disponibles)

@celulares_bp.route('/ventas/historial')
@login_required
def historial_ventas():
    filtro_inventario = request.args.get('inventario', '').strip()
    
    # Obtener opciones únicas de inventario para el filtro
    inventarios_disponibles = db.session.query(Product.inventario).filter(
        Product.tipo_inventario == 'celulares',
        Product.inventario != None,
        Product.inventario != ''
    ).distinct().all()
    inventarios_disponibles = [inv[0] for inv in inventarios_disponibles if inv[0]]

    # Obtener las ventas donde haya al menos un detalle de un producto tipo 'celulares'
    query = Sale.query.join(SaleDetail).join(Product).filter(
        Product.tipo_inventario == 'celulares'
    )
    
    if filtro_inventario:
        query = query.filter(Product.inventario == filtro_inventario)
        
    ventas_celulares = query.order_by(Sale.fecha_venta.desc()).all()
    
    # Para la vista, queremos mostrar datos específicos
    datos_historial = []
    for v in ventas_celulares:
        # En caso de ventas mixtas, filtramos solo los detalles de celulares (aunque usualmente será 1)
        detalles_cel = [d for d in v.detalles if d.producto and d.producto.tipo_inventario == 'celulares']
        for d in detalles_cel:
            datos_historial.append({
                'id_detalle': d.id,
                'id_venta': v.id,
                'fecha': v.fecha_venta,
                'vendedor': v.vendedor.nombre,
                'celular': f"{d.producto.nombre} (IMEI: {d.producto.imei or 'N/A'})",
                'inventario': d.producto.inventario or 'N/A',
                'precio_venta': d.precio_venta_final,
                'metodo_pago': v.metodo_pago_display,
                'ok_contabilidad': getattr(d, 'ok_contabilidad', False),
                'ok_inventario': getattr(d, 'ok_inventario', False)
            })
            
    return render_template('celulares/historial_ventas.html', 
                           historial=datos_historial, 
                           inventarios_disponibles=inventarios_disponibles,
                           filtro_inventario=filtro_inventario)

@celulares_bp.route('/toggle_ok_contabilidad/<int:detail_id>', methods=['POST'])
@login_required
@admin_required
def toggle_ok_contabilidad(detail_id):
    detalle = SaleDetail.query.get_or_404(detail_id)
    detalle.ok_contabilidad = not detalle.ok_contabilidad
    db.session.commit()
    return jsonify({'success': True, 'ok_contabilidad': detalle.ok_contabilidad})

@celulares_bp.route('/toggle_ok_inventario/<int:detail_id>', methods=['POST'])
@login_required
@admin_required
def toggle_ok_inventario(detail_id):
    detalle = SaleDetail.query.get_or_404(detail_id)
    detalle.ok_inventario = not detalle.ok_inventario
    db.session.commit()
    return jsonify({'success': True, 'ok_inventario': detalle.ok_inventario})



import pandas as pd
import io

@celulares_bp.route('/descargar_plantilla')
@login_required
@admin_required
def descargar_plantilla():
    # Definir las cabeceras exactas incluyendo TIPO DISPOSITIVO
    columnas = ['TIPO DISPOSITIVO', 'MARCA', 'REFERENCIA', 'CAPACIDAD', 'BATERIA', 'COLOR', 'IMEI 1', 'IMEI 2', 'PROVEEDOR', 'INVENTARIO', 'COSTO', 'P. MINIMO', 'P. SUGERIDO']
    df = pd.DataFrame(columns=columnas)
    
    # Crear un buffer en memoria
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Plantilla Celulares')
    
    output.seek(0)
    return send_file(output, download_name='plantilla_celulares.xlsx', as_attachment=True, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@celulares_bp.route('/importar_excel', methods=['POST'])
@login_required
@admin_required
def importar_excel():
    if 'archivo_excel' not in request.files:
        flash('No se subió ningún archivo.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    file = request.files['archivo_excel']
    if file.filename == '':
        flash('El archivo está vacío.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    if not file.filename.endswith(('.xlsx', '.xls')):
        flash('Formato de archivo no válido. Debe ser Excel (.xlsx o .xls).', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    try:
        df = pd.read_excel(file)
        # Limpiar nombres de columnas (quitar espacios extra y pasarlas a mayúsculas)
        df.columns = df.columns.str.strip().str.upper()
        
        columnas_esperadas = ['MARCA', 'REFERENCIA', 'CAPACIDAD', 'BATERIA', 'COLOR', 'IMEI 1', 'IMEI 2', 'PROVEEDOR', 'INVENTARIO', 'COSTO', 'P. MINIMO', 'P. SUGERIDO']
        
        for col in columnas_esperadas:
            if col not in df.columns:
                flash(f'El archivo no tiene la columna requerida: {col}', 'danger')
                return redirect(url_for('celulares_bp.inventario'))
                
        # Limpiar NaNs
        df = df.fillna('')
        
        exitosos = 0
        omitidos = 0
        providers_cache = obtener_cache_proveedores()
        
        for index, row in df.iterrows():
            imei1 = str(row['IMEI 1']).strip()
            # Si el IMEI está vacío, omitimos la fila
            if not imei1:
                continue
                
            # Limpiamos decimales en caso de que pandas haya leido el IMEI como float e.g. 123456.0
            if imei1.endswith('.0'):
                imei1 = imei1[:-2]
                
            # Verificar si existe el IMEI actualmente activo en stock
            existente = Product.query.filter(Product.imei == imei1, Product.tipo_inventario == 'celulares', Product.cantidad_stock > 0).first()
            if existente:
                omitidos += 1
                continue
                
            tipo_disp_raw = str(row.get('TIPO DISPOSITIVO', '')).strip()
            if not tipo_disp_raw:
                tipo_disp = 'Celular'
            elif tipo_disp_raw.lower() in ['otro', 'ninguno', 'n/a']:
                tipo_disp = ''
            else:
                tipo_disp = tipo_disp_raw

            marca = str(row['MARCA']).strip()
            referencia = str(row['REFERENCIA']).strip()
            memoria = str(row['CAPACIDAD']).strip()
            bateria_raw = str(row['BATERIA']).strip()
            bateria = bateria_raw
            if bateria_raw:
                if not bateria_raw.endswith('%'):
                    try:
                        val = float(bateria_raw)
                        if val <= 1.0 and val > 0:
                            bateria = f"{int(val * 100)}%"
                        else:
                            bateria = f"{int(val)}%"
                    except ValueError:
                        pass
            color = str(row['COLOR']).strip()
            
            imei2 = str(row['IMEI 2']).strip()
            if imei2.endswith('.0'):
                imei2 = imei2[:-2]
                
            proveedor = str(row['PROVEEDOR']).strip()
            inventario = str(row.get('INVENTARIO', '')).strip()
            
            # Limpiar precios (quitar $ y comas/puntos si vienen como texto)
            def clean_price(val):
                val = str(val).strip().replace('$', '').replace(',', '').replace(' ', '')
                try:
                    return float(val) if val else 0.0
                except:
                    return 0.0
                    
            costo = clean_price(row['COSTO'])
            minimo = clean_price(row['P. MINIMO'])
            sugerido = clean_price(row['P. SUGERIDO'])
            
            if tipo_disp:
                nombre_completo = f"{tipo_disp} {marca} {referencia} {color} {memoria}".strip()
            else:
                nombre_completo = f"{marca} {referencia} {color} {memoria}".strip()
            sku_base = f"CEL-{datetime.now().strftime('%Y%m%d%H%M%S%f')}" # %f para evitar skus duplicados en el mismo segundo
            
            nuevo = Product(
                nombre=nombre_completo,
                sku=sku_base,
                tipo_inventario='celulares',
                cantidad_stock=1,
                precio_costo=costo,
                precio_minimo=minimo,
                precio_sugerido=sugerido,
                marca=marca,
                modelo_celular=referencia,
                color=color,
                bateria=bateria,
                memoria=memoria,
                imei=imei1,
                imei2=imei2,
                proveedor=proveedor,
                inventario=inventario,
                imagen=_obtener_imagen_referencia(marca, referencia),
            )
            
            db.session.add(nuevo)
            asegurar_proveedor(proveedor, providers_cache=providers_cache, auto_flush=False)
            exitosos += 1
            
        db.session.commit()
        
        mensaje = f'Carga Masiva completada: {exitosos} equipos subidos exitosamente.'
        if omitidos > 0:
            mensaje += f' Se omitieron {omitidos} equipos porque el IMEI 1 ya existía en el sistema.'
            
        flash(mensaje, 'success' if exitosos > 0 else 'warning')
        
    except Exception as e:
        db.session.rollback()
        flash(f'Ocurrió un error procesando el Excel: {str(e)}', 'danger')
        
    return redirect(url_for('celulares_bp.inventario'))


@celulares_bp.route('/trazabilidad', methods=['GET'])
@login_required
def trazabilidad():
    imei_query = request.args.get('imei', '').strip()
    clean_imei = imei_query.replace('-EXT', '').strip()
    
    eventos = []
    producto_info = None
    
    if clean_imei:
        # 1. Buscar productos que contengan el IMEI (históricos o activos)
        productos = Product.query.filter(
            or_(
                Product.imei == clean_imei,
                Product.imei2 == clean_imei,
                Product.imei == f"{clean_imei}-EXT",
                Product.imei.like(f"%{clean_imei}%"),
                Product.imei2.like(f"%{clean_imei}%")
            )
        ).all()
        
        # Guardar info principal del equipo si se encuentra
        if productos:
            p_latest = productos[-1] # El registro más reciente
            producto_info = {
                'id': p_latest.id,
                'nombre': p_latest.nombre,
                'marca': p_latest.marca,
                'modelo': p_latest.modelo_celular,
                'color': p_latest.color,
                'bateria': p_latest.bateria,
                'memoria': p_latest.memoria,
                'imei1': p_latest.imei,
                'imei2': p_latest.imei2,
                'proveedor': p_latest.proveedor,
                'inventario': p_latest.inventario,
                'stock_actual': p_latest.cantidad_stock,
                'precio_costo': p_latest.precio_costo,
                'precio_sugerido': p_latest.precio_sugerido
            }

        # Evento 1: Ingreso a inventario (para cada producto encontrado)
        for p in productos:
            eventos.append({
                'tipo': 'COMPRA_INGRESO',
                'titulo': f'Ingreso a Inventario ({p.inventario or "Tienda"})',
                'fecha': p.fecha_creacion,
                'icono': 'fa-solid fa-boxes-stacked text-primary',
                'badge_color': 'bg-primary text-white',
                'detalles': {
                    'Producto': p.nombre,
                    'Proveedor': p.proveedor or 'Cliente/Externo',
                    'Inventario': p.inventario or 'N/A',
                    'Precio Costo': f"${float(p.precio_costo or 0):,.0f}".replace(',', '.'),
                    'Precio Sugerido': f"${float(p.precio_sugerido or 0):,.0f}".replace(',', '.'),
                    'Estado Stock': 'En Stock (Disponible)' if p.cantidad_stock > 0 else 'Agotado (Vendido)'
                }
            })

        # 2. Buscar Ventas (SaleDetail) vinculadas a los productos o al IMEI
        from models import ProviderInvoice
        p_ids = [p.id for p in productos]
        
        # Buscar también productos hermanos (ej. si existió con -EXT o duplicado)
        hermanos = Product.query.filter(
            or_(
                Product.imei == f"{clean_imei}-EXT",
                Product.imei == clean_imei,
                Product.imei2 == clean_imei
            )
        ).all()
        for h in hermanos:
            if h.id not in p_ids:
                p_ids.append(h.id)

        # Buscar ventas directas en SaleDetail
        detalles_venta = []
        if p_ids:
            detalles_venta = SaleDetail.query.filter(SaleDetail.product_id.in_(p_ids)).all()
        
        ventas_procesadas = set()
        for d in detalles_venta:
            v = d.venta
            if not v or v.id in ventas_procesadas:
                continue
            ventas_procesadas.add(v.id)
            
            cliente_nombre = 'Cliente General'
            if hasattr(v, 'cliente') and v.cliente:
                cliente_nombre = f"{v.cliente.nombre} (Doc: {v.cliente.documento})"
                
            eventos.append({
                'tipo': 'VENTA',
                'titulo': f'Venta de Celular (Factura #{v.id})',
                'fecha': v.fecha_venta,
                'icono': 'fa-solid fa-cart-shopping text-success',
                'badge_color': 'bg-success text-white',
                'sale_id': v.id,
                'detalles': {
                    'Factura': f"#{v.id}",
                    'Cliente': cliente_nombre,
                    'Vendedor': v.vendedor.nombre if v.vendedor else 'N/A',
                    'Sucursal': v.sucursal or 'N/A',
                    'Precio Venta Final': f"${float(d.precio_venta_final or 0):,.0f}".replace(',', '.'),
                    'Método de Pago': v.metodo_pago_display,
                    'OK Contabilidad': 'SÍ' if d.ok_contabilidad else 'NO',
                    'OK Inventario': 'SÍ' if d.ok_inventario else 'NO'
                }
            })

        # Si aún no encontró la venta en SaleDetail, buscar a través de ProviderInvoice generada para este IMEI
        if clean_imei:
            invoices_prov = ProviderInvoice.query.filter(
                or_(
                    ProviderInvoice.numero_factura.ilike(f"%{clean_imei}%"),
                    ProviderInvoice.descripcion.ilike(f"%{clean_imei}%")
                )
            ).all()
            for inv in invoices_prov:
                if inv.sale and inv.sale.id not in ventas_procesadas:
                    v = inv.sale
                    ventas_procesadas.add(v.id)
                    cliente_nombre = 'Cliente General'
                    if hasattr(v, 'cliente') and v.cliente:
                        cliente_nombre = f"{v.cliente.nombre} (Doc: {v.cliente.documento})"
                    
                    eventos.append({
                        'tipo': 'VENTA',
                        'titulo': f'Venta de Celular (Factura #{v.id})',
                        'fecha': v.fecha_venta,
                        'icono': 'fa-solid fa-cart-shopping text-success',
                        'badge_color': 'bg-success text-white',
                        'sale_id': v.id,
                        'detalles': {
                            'Factura': f"#{v.id}",
                            'Cliente': cliente_nombre,
                            'Vendedor': v.vendedor.nombre if v.vendedor else 'N/A',
                            'Sucursal': v.sucursal or 'N/A',
                            'Monto Venta': f"${float(v.monto_total or 0):,.0f}".replace(',', '.'),
                            'Método de Pago': v.metodo_pago_display,
                            'Proveedor Liquidado': inv.provider.nombre if inv.provider else 'N/A'
                        }
                    })

        # 3. Buscar Retomas (Retoma) vinculadas al IMEI
        from models import Retoma
        retomas = Retoma.query.filter(
            or_(
                Retoma.imei1 == clean_imei,
                Retoma.imei2 == clean_imei,
                Retoma.imei1.like(f"%{clean_imei}%"),
                Retoma.imei2.like(f"%{clean_imei}%")
            )
        ).all()

        for r in retomas:
            eventos.append({
                'tipo': 'RETOMA',
                'titulo': f'Recibido como Retoma (Retoma #{r.id})',
                'fecha': r.fecha_registro,
                'icono': 'fa-solid fa-recycle text-warning',
                'badge_color': 'bg-warning text-dark',
                'sale_id': r.sale_id,
                'detalles': {
                    'Equipo Entregado': f"{r.marca or ''} {r.modelo}".strip(),
                    'Valor de Retoma': f"${float(r.valor_retoma or 0):,.0f}".replace(',', '.'),
                    'Costo Arreglos': f"${float(r.arreglos or 0):,.0f}".replace(',', '.'),
                    'Vendedor Receptor': r.vendedor.nombre if r.vendedor else 'N/A',
                    'Estado': r.estado.upper(),
                    'OK Contabilidad': 'SÍ' if r.ok_contabilidad else 'NO',
                    'Observaciones': r.observaciones or 'Sin notas'
                }
            })

        # 4. Buscar Préstamos de Maneo vinculados
        for p in productos:
            for m in p.maneos:
                eventos.append({
                    'tipo': 'MANEO',
                    'titulo': f'Préstamo a Local Vecino ({m.local_vecino})',
                    'fecha': m.fecha_prestamo,
                    'icono': 'fa-solid fa-handshake text-info',
                    'badge_color': 'bg-info text-dark',
                    'detalles': {
                        'Local Receptor': m.local_vecino,
                        'Estado': m.estado,
                        'Fecha Préstamo': m.fecha_prestamo.strftime('%d/%m/%Y %H:%M') if m.fecha_prestamo else 'N/A',
                        'Fecha Resolución': m.fecha_resolucion.strftime('%d/%m/%Y %H:%M') if m.fecha_resolucion else 'Pendiente'
                    }
                })

        # Ordenar eventos cronológicamente (de más antiguo a más reciente)
        eventos.sort(key=lambda x: x['fecha'] if x['fecha'] else datetime.min)

    return render_template('celulares/trazabilidad.html',
                           imei=clean_imei,
                           producto_info=producto_info,
                           eventos=eventos)


def _sincronizar_items_auditoria_activa(auditoria):
    """Agrega al plan en curso cualquier celular con stock activo ingresado después de iniciarlo."""
    if not auditoria or auditoria.estado != 'EN_CURSO':
        return
    existentes_ids = {it.product_id for it in auditoria.items}
    activos = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.cantidad_stock > 0
    ).all()
    agregados = 0
    for c in activos:
        if c.id not in existentes_ids:
            db.session.add(InventoryAuditItem(audit_id=auditoria.id, product_id=c.id, verificado=False))
            agregados += 1
    if agregados > 0:
        db.session.commit()


@celulares_bp.route('/verificacion', methods=['GET'])
@login_required
def verificacion_inventario():
    from sqlalchemy.orm import selectinload, joinedload
    audit_id = request.args.get('audit_id', type=int)

    auditoria = None
    if audit_id:
        auditoria = InventoryAudit.query.options(
            selectinload(InventoryAudit.items).joinedload(InventoryAuditItem.producto),
            selectinload(InventoryAudit.items).joinedload(InventoryAuditItem.verificado_por),
        ).get_or_404(audit_id)
    else:
        auditoria = InventoryAudit.query.options(
            selectinload(InventoryAudit.items).joinedload(InventoryAuditItem.producto),
            selectinload(InventoryAudit.items).joinedload(InventoryAuditItem.verificado_por),
        ).filter_by(estado='EN_CURSO').order_by(InventoryAudit.fecha_inicio.desc()).first()

    if auditoria and auditoria.estado == 'EN_CURSO':
        _sincronizar_items_auditoria_activa(auditoria)
        auditoria = InventoryAudit.query.options(
            selectinload(InventoryAudit.items).joinedload(InventoryAuditItem.producto),
            selectinload(InventoryAudit.items).joinedload(InventoryAuditItem.verificado_por),
        ).get(auditoria.id)

    auditorias_recientes = InventoryAudit.query.options(
        selectinload(InventoryAudit.items),
        joinedload(InventoryAudit.usuario),
    ).order_by(InventoryAudit.fecha_inicio.desc()).limit(10).all()

    items_ordenados = []
    proveedores_en_auditoria = []
    if auditoria:
        items_ordenados = sorted(
            auditoria.items,
            key=lambda it: (
                1 if it.verificado else 0,
                (it.producto.marca or '') if it.producto else '',
                (it.producto.modelo_celular or '') if it.producto else '',
            )
        )
        provs = sorted({
            it.producto.proveedor.strip()
            for it in auditoria.items
            if it.producto and it.producto.proveedor and it.producto.proveedor.strip()
        })
        proveedores_en_auditoria = provs

    return render_template(
        'celulares/verificacion.html',
        auditoria=auditoria,
        items=items_ordenados,
        auditorias_recientes=auditorias_recientes,
        proveedores_en_auditoria=proveedores_en_auditoria,
    )


@celulares_bp.route('/verificacion/iniciar', methods=['POST'])
@login_required
def iniciar_verificacion():
    existente = InventoryAudit.query.filter_by(estado='EN_CURSO').first()
    if existente:
        flash('Ya existe una jornada de verificación en curso. Puedes continuarla o finalizarla primero.', 'info')
        return redirect(url_for('celulares_bp.verificacion_inventario'))

    notas = request.form.get('notas', '').strip() or None
    nueva = InventoryAudit(
        usuario_id=current_user.id,
        estado='EN_CURSO',
        notas=notas,
        fecha_inicio=obtener_hora_bogota(),
    )
    db.session.add(nueva)
    db.session.flush()

    activos = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.cantidad_stock > 0
    ).order_by(Product.marca.asc(), Product.modelo_celular.asc()).all()

    for c in activos:
        db.session.add(InventoryAuditItem(audit_id=nueva.id, product_id=c.id, verificado=False))

    db.session.commit()
    flash(f'Plan de verificación #{nueva.id} iniciado con {len(activos)} equipos activos para revisar.', 'success')
    return redirect(url_for('celulares_bp.verificacion_inventario'))


@celulares_bp.route('/verificacion/escanear', methods=['POST'])
@login_required
def escanear_verificacion():
    from sqlalchemy.orm import selectinload, joinedload
    data = request.get_json(silent=True) or {}
    audit_id = data.get('audit_id')
    imei_raw = (data.get('imei') or '').strip()
    product_id = data.get('product_id')

    auditoria = InventoryAudit.query.options(
        selectinload(InventoryAudit.items).joinedload(InventoryAuditItem.producto),
    ).get(audit_id)
    if not auditoria:
        return jsonify({'success': False, 'status': 'error', 'message': 'Auditoría no encontrada.'}), 404
    if auditoria.estado != 'EN_CURSO':
        return jsonify({'success': False, 'status': 'closed', 'message': 'Esta verificación ya fue finalizada.'}), 400

    item_match = None
    if product_id is not None:
        item_match = next((it for it in auditoria.items if it.product_id == int(product_id)), None)
    elif imei_raw:
        query_norm = imei_raw.lower()
        for it in auditoria.items:
            p = it.producto
            if not p:
                continue
            if ((p.imei and p.imei.strip().lower() == query_norm)
                    or (p.imei2 and p.imei2.strip().lower() == query_norm)
                    or (p.sku and p.sku.strip().lower() == query_norm)):
                item_match = it
                break
    else:
        return jsonify({'success': False, 'status': 'error', 'message': 'Ingresa o escanea un IMEI.'}), 400

    if item_match:
        p = item_match.producto
        nombre_eq = f"{p.marca or ''} {p.modelo_celular or p.nombre}".strip()
        if product_id is not None and data.get('toggle'):
            item_match.verificado = not item_match.verificado
            item_match.fecha_verificacion = obtener_hora_bogota() if item_match.verificado else None
            item_match.verificado_por_id = current_user.id if item_match.verificado else None
            db.session.commit()
            status = 'verified' if item_match.verificado else 'unverified'
            msg = f"Equipo marcado como {'VERIFICADO' if item_match.verificado else 'PENDIENTE'}: {nombre_eq}."
        elif item_match.verificado:
            status = 'already_verified'
            hora_txt = item_match.fecha_verificacion.strftime('%d/%m %H:%M') if item_match.fecha_verificacion else ''
            msg = f"Este equipo ya estaba verificado ({nombre_eq} · {hora_txt})."
        else:
            item_match.verificado = True
            item_match.fecha_verificacion = obtener_hora_bogota()
            item_match.verificado_por_id = current_user.id
            db.session.commit()
            status = 'verified'
            msg = f"¡Verificado! {nombre_eq} (IMEI: {p.imei or p.sku})"

        return jsonify({
            'success': True,
            'status': status,
            'message': msg,
            'item': {
                'id': item_match.id,
                'product_id': item_match.product_id,
                'verificado': item_match.verificado,
                'fecha_verificacion': item_match.fecha_verificacion.strftime('%d/%m/%Y %H:%M') if item_match.fecha_verificacion else '',
                'verificado_por': current_user.nombre,
                'imei': p.imei or p.sku or '',
                'nombre': nombre_eq,
            },
            'stats': {
                'total': auditoria.total_items,
                'verificados': auditoria.total_verificados,
                'faltantes': auditoria.total_faltantes,
            }
        })

    # Si no está en los activos de la auditoría, rastrearlo en toda la BD
    clean_q = imei_raw.replace('-EXT', '').strip()
    encontrado = Product.query.filter(
        or_(
            Product.imei == imei_raw,
            Product.imei2 == imei_raw,
            Product.imei == clean_q,
            Product.imei2 == clean_q,
            Product.sku == imei_raw,
        )
    ).first()

    if encontrado:
        nombre_enc = f"{encontrado.marca or ''} {encontrado.modelo_celular or encontrado.nombre}".strip()
        if encontrado.maneo_activo:
            detalle = f"⚠️ '{nombre_enc}' figura EN MANEO (prestado a {encontrado.maneo_activo.local_vecino})."
        elif (encontrado.cantidad_stock or 0) <= 0:
            detalle = f"⚠️ '{nombre_enc}' figura como VENDIDO / sin stock en tienda."
        else:
            detalle = f"⚠️ '{nombre_enc}' pertenece a '{encontrado.tipo_inventario}', fuera de esta lista."
        return jsonify({
            'success': False,
            'status': 'not_in_audit',
            'message': detalle,
            'trace_url': url_for('celulares_bp.trazabilidad', imei=encontrado.imei or clean_q),
        }), 200

    return jsonify({
        'success': False,
        'status': 'not_found',
        'message': f"❌ El IMEI '{imei_raw}' no existe en el inventario ni en historial."
    }), 200


@celulares_bp.route('/verificacion/<int:audit_id>/finalizar', methods=['POST'])
@login_required
def finalizar_verificacion(audit_id):
    auditoria = InventoryAudit.query.get_or_404(audit_id)
    if auditoria.estado == 'EN_CURSO':
        notas = request.form.get('notas', '').strip()
        if notas:
            auditoria.notas = notas
        auditoria.estado = 'FINALIZADA'
        auditoria.fecha_fin = obtener_hora_bogota()
        db.session.commit()
        flash(
            f'Verificación #{auditoria.id} finalizada: {auditoria.total_verificados} verificados, '
            f'{auditoria.total_faltantes} faltantes.',
            'success' if auditoria.total_faltantes == 0 else 'warning'
        )
    return redirect(url_for('celulares_bp.verificacion_inventario', audit_id=auditoria.id))


@celulares_bp.route('/verificacion/<int:audit_id>/cancelar', methods=['POST'])
@login_required
def cancelar_verificacion(audit_id):
    auditoria = InventoryAudit.query.get_or_404(audit_id)
    if auditoria.estado == 'EN_CURSO':
        db.session.delete(auditoria)
        db.session.commit()
        flash('Verificación cancelada.', 'info')
    return redirect(url_for('celulares_bp.inventario'))


@celulares_bp.route('/verificacion/item/<int:item_id>/nota', methods=['POST'])
@login_required
def guardar_nota_verificacion(item_id):
    item = InventoryAuditItem.query.get_or_404(item_id)
    data = request.get_json(silent=True) or {}
    item.observacion = (data.get('observacion') or '').strip()[:255] or None
    db.session.commit()
    return jsonify({'success': True, 'observacion': item.observacion or ''})


@celulares_bp.route('/api/referencias/foto_actual', methods=['GET'])
@login_required
def obtener_foto_referencia_api():
    marca = request.args.get('marca', '').strip()
    modelo = request.args.get('modelo', '').strip()
    img = _obtener_imagen_referencia(marca, modelo)
    return jsonify({
        'success': True,
        'imagen': img,
        'imagen_url': url_for('static', filename=f'uploads/{img}') if img else None,
    })


@celulares_bp.route('/api/referencias/foto', methods=['POST'])
@login_required
def subir_foto_referencia():
    marca = request.form.get('marca', '').strip()
    modelo = request.form.get('modelo_celular', '').strip()
    aplicar_existentes = request.form.get('aplicar_existentes', '1') == '1'

    if not marca or not modelo:
        return jsonify({'success': False, 'message': 'Selecciona marca y referencia.'}), 400

    file = request.files.get('imagen')
    if not file or not file.filename:
        return jsonify({'success': False, 'message': 'Selecciona o toma una foto.'}), 400

    filename = secure_filename(file.filename)
    filename = f"ref_{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
    upload_folder = current_app.config['UPLOAD_FOLDER']
    os.makedirs(upload_folder, exist_ok=True)
    file.save(os.path.join(upload_folder, filename))

    ref = DeviceReference.query.filter(
        DeviceReference.marca.ilike(marca),
        DeviceReference.nombre.ilike(modelo),
    ).first()
    if not ref:
        ref = DeviceReference(marca=marca, nombre=modelo, categoria='Referencias Agregadas', imagen=filename)
        db.session.add(ref)
    else:
        ref.imagen = filename

    actualizados = 0
    if aplicar_existentes:
        equipos = Product.query.filter(
            Product.tipo_inventario == 'celulares',
            Product.marca.ilike(marca),
            Product.modelo_celular.ilike(modelo),
        ).all()
        for eq in equipos:
            eq.imagen = filename
            actualizados += 1

    db.session.commit()
    return jsonify({
        'success': True,
        'imagen': filename,
        'imagen_url': url_for('static', filename=f'uploads/{filename}'),
        'actualizados': actualizados,
        'message': f'Foto guardada para {marca} {modelo} y aplicada a {actualizados} equipo(s).'
    })

