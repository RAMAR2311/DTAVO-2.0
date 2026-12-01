import os
from datetime import datetime
import pytz
from werkzeug.utils import secure_filename
from flask import Blueprint, render_template, request, redirect, url_for, flash, current_app, jsonify
from flask_login import login_required, current_user
from models import db, Provider, ProviderInvoice, ProviderPayment
from decorators import admin_required
from services.provider_service import (
    sincronizar_proveedores_desde_productos,
    obtener_resumen_equipos_por_proveedor,
    obtener_equipos_de_proveedor,
    normalizar_nombre_proveedor,
    buscar_proveedor_por_nombre,
    limpiar_nombre_proveedor,
)

providers_bp = Blueprint('providers_bp', __name__)

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'pdf'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

@providers_bp.route('/')
@login_required
@admin_required
def list_providers():
    sincronizar_proveedores_desde_productos()
    proveedores = Provider.query.order_by(Provider.nombre.asc()).all()
    resumen_por_nombre = obtener_resumen_equipos_por_proveedor()
    resumen_equipos = {
        prov.id: resumen_por_nombre.get(
            normalizar_nombre_proveedor(prov.nombre),
            {'total': 0, 'en_stock': 0, 'en_maneo': 0, 'vendidos': 0}
        )
        for prov in proveedores
    }
    return render_template('providers/list.html', proveedores=proveedores, resumen_equipos=resumen_equipos)

@providers_bp.route('/crear', methods=['POST'])
@login_required
@admin_required
def create_provider():
    nombre = limpiar_nombre_proveedor(request.form.get('nombre', ''))
    empresa = request.form.get('empresa', '').strip()
    telefono = request.form.get('telefono', '').strip()

    if not nombre:
        flash('El nombre del proveedor es obligatorio.', 'danger')
        return redirect(url_for('providers_bp.list_providers'))

    existente = buscar_proveedor_por_nombre(nombre)
    if existente:
        flash(f'El proveedor "{existente.nombre}" ya se encuentra registrado.', 'warning')
        return redirect(url_for('providers_bp.list_providers'))

    nuevo_proveedor = Provider(
        nombre=nombre,
        empresa=empresa,
        telefono=telefono
    )
    db.session.add(nuevo_proveedor)
    db.session.commit()
    
    flash('Proveedor registrado exitosamente.', 'success')
    return redirect(url_for('providers_bp.list_providers'))

@providers_bp.route('/api/crear_rapido', methods=['POST'])
@login_required
def create_provider_api():
    nombre = limpiar_nombre_proveedor(request.form.get('nombre', ''))
    empresa = request.form.get('empresa', '').strip()
    telefono = request.form.get('telefono', '').strip()

    if not nombre:
        return jsonify({'success': False, 'message': 'El nombre del proveedor es obligatorio.'}), 400

    existente = buscar_proveedor_por_nombre(nombre)
    if existente:
        return jsonify({
            'success': True,
            'provider': {'id': existente.id, 'nombre': existente.nombre},
            'message': 'El proveedor ya existía.'
        })

    nuevo_proveedor = Provider(
        nombre=nombre,
        empresa=empresa,
        telefono=telefono
    )
    db.session.add(nuevo_proveedor)
    db.session.commit()
    
    return jsonify({
        'success': True,
        'provider': {
            'id': nuevo_proveedor.id,
            'nombre': nuevo_proveedor.nombre
        }
    })

@providers_bp.route('/<int:id>')
@login_required
@admin_required
def detail(id):
    proveedor = Provider.query.get_or_404(id)
    # The models use @property to calculate totals automatically.
    facturas = ProviderInvoice.query.filter_by(provider_id=id).order_by(ProviderInvoice.fecha_factura.desc()).all()
    pagos = ProviderPayment.query.filter_by(provider_id=id).order_by(ProviderPayment.fecha_pago.desc()).all()
    
    try:
        celulares = obtener_equipos_de_proveedor(id, proveedor.nombre)
    except Exception as err:
        current_app.logger.error(f"Error cargando celulares del proveedor: {err}", exc_info=True)
        celulares = []

    en_stock_count = sum(1 for c in celulares if getattr(c, 'estado_equipo', '') == 'stock')
    en_maneo_count = sum(1 for c in celulares if getattr(c, 'estado_equipo', '') == 'maneo')
    vendidos_count = sum(1 for c in celulares if getattr(c, 'estado_equipo', '') == 'vendido')
    costo_stock = sum(float(c.precio_costo or 0) for c in celulares if getattr(c, 'estado_equipo', '') in ('stock', 'maneo'))
    costo_vendidos = sum(float(c.precio_costo or 0) for c in celulares if getattr(c, 'estado_equipo', '') == 'vendido')

    return render_template('providers/detail.html', 
                           proveedor=proveedor, 
                           facturas=facturas, 
                           pagos=pagos,
                           celulares=celulares,
                           en_stock_count=en_stock_count,
                           en_maneo_count=en_maneo_count,
                           vendidos_count=vendidos_count,
                           costo_stock=costo_stock,
                           costo_vendidos=costo_vendidos)

@providers_bp.route('/<int:id>/invoice', methods=['POST'])
@login_required
@admin_required
def add_invoice(id):
    proveedor = Provider.query.get_or_404(id)
    
    try:
        monto_total = float(request.form.get('monto_total', 0))
    except ValueError:
        monto_total = 0.0

    if monto_total <= 0:
        flash('El monto de la factura debe ser mayor a 0.', 'danger')
        return redirect(url_for('providers_bp.detail', id=id))

    numero_factura = request.form.get('numero_factura', '').strip()
    descripcion = request.form.get('descripcion', '').strip()
    
    sale_id_val = request.form.get('sale_id', '').strip()
    sale_id = int(sale_id_val) if sale_id_val and sale_id_val.isdigit() else None
    
    filename = None
    if 'comprobante' in request.files:
        file = request.files['comprobante']
        if file and file.filename != '' and allowed_file(file.filename):
            ext = file.filename.rsplit('.', 1)[1].lower()
            timestamp = datetime.now(pytz.timezone('America/Bogota')).strftime('%Y%m%d%H%M%S')
            filename = f"prov_{id}_{timestamp}.{ext}"
            
            # Ensure the directory exists
            upload_folder = os.path.join(current_app.static_folder, 'uploads', 'providers')
            os.makedirs(upload_folder, exist_ok=True)
            
            file_path = os.path.join(upload_folder, filename)
            file.save(file_path)

    nueva_factura = ProviderInvoice(
        provider_id=id,
        sale_id=sale_id,
        monto_total=monto_total,
        numero_factura=numero_factura,
        descripcion=descripcion,
        comprobante=filename
    )
    
    db.session.add(nueva_factura)
    db.session.commit()
    
    flash('Factura registrada correctamente.', 'success')
    return redirect(url_for('providers_bp.detail', id=id))

@providers_bp.route('/<int:id>/payment', methods=['POST'])
@login_required
@admin_required
def add_payment(id):
    proveedor = Provider.query.get_or_404(id)
    
    try:
        monto_abonado = float(request.form.get('monto_abonado', 0))
    except ValueError:
        monto_abonado = 0.0

    if monto_abonado <= 0:
        flash('El monto del abono debe ser mayor a 0.', 'danger')
        return redirect(url_for('providers_bp.detail', id=id))

    observacion = request.form.get('observacion', '').strip()
    metodo_pago = request.form.get('metodo_pago', 'efectivo').strip()
    
    nuevo_pago = ProviderPayment(
        provider_id=id,
        monto_abonado=monto_abonado,
        metodo_pago=metodo_pago,
        observacion=observacion
    )
    
    db.session.add(nuevo_pago)
    db.session.flush()

    # --- INTEGRACIÓN CON BANCOS: DESCONTAR ABONO DEL MÉTODO ESCOGIDO ---
    from services.bank_service import registrar_movimiento_banco
    proveedor = Provider.query.get(id)
    nombre_prov = proveedor.nombre if proveedor else f'ID {id}'
    registrar_movimiento_banco(
        codigo_metodo=metodo_pago,
        monto=monto_abonado,
        tipo_movimiento='EGRESO',
        origen='ABONO_PROVEEDOR',
        descripcion=f'Abono a Proveedor: {nombre_prov} (Abono #{nuevo_pago.id})',
        referencia_id=nuevo_pago.id,
        usuario_id=current_user.id
    )

    db.session.commit()
    
    flash(f'Abono registrado correctamente y descontado de Bancos ({metodo_pago.capitalize()}).', 'success')
    return redirect(url_for('providers_bp.detail', id=id))

@providers_bp.route('/eliminar/<int:id>', methods=['POST'])
@login_required
@admin_required
def delete_provider(id):
    proveedor = Provider.query.get_or_404(id)
    
    # Delete physical files
    facturas = ProviderInvoice.query.filter_by(provider_id=id).all()
    upload_folder = os.path.join(current_app.static_folder, 'uploads', 'providers')
    for f in facturas:
        if f.comprobante:
            file_path = os.path.join(upload_folder, f.comprobante)
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except:
                    pass
    
    db.session.delete(proveedor)
    db.session.commit()
    
    flash('Proveedor eliminado correctamente.', 'success')
    return redirect(url_for('providers_bp.list_providers'))

@providers_bp.route('/editar/<int:id>', methods=['POST'])
@login_required
@admin_required
def edit_provider(id):
    proveedor = Provider.query.get_or_404(id)
    nombre_anterior = proveedor.nombre
    clave_anterior = normalizar_nombre_proveedor(nombre_anterior)
    nombre = limpiar_nombre_proveedor(request.form.get('nombre', ''))
    empresa = request.form.get('empresa', '').strip()
    telefono = request.form.get('telefono', '').strip()

    if not nombre:
        flash('El nombre del proveedor es obligatorio.', 'danger')
        return redirect(request.referrer or url_for('providers_bp.list_providers'))

    proveedor.nombre = nombre
    proveedor.empresa = empresa
    proveedor.telefono = telefono

    if clave_anterior and nombre_anterior != nombre:
        from models import Product
        for prod in Product.query.filter(Product.proveedor.isnot(None), Product.proveedor != '').all():
            if normalizar_nombre_proveedor(prod.proveedor) == clave_anterior:
                prod.proveedor = nombre

    try:
        db.session.commit()
        flash(f'Proveedor "{nombre}" actualizado correctamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al actualizar el proveedor: {str(e)}', 'danger')

    return redirect(request.referrer or url_for('providers_bp.list_providers'))

@providers_bp.route('/payment/eliminar/<int:payment_id>', methods=['POST'])
@login_required
@admin_required
def delete_payment(payment_id):
    pago = ProviderPayment.query.get_or_404(payment_id)
    provider_id = pago.provider_id
    try:
        from services.bank_service import revertir_movimiento_banco
        revertir_movimiento_banco(origen='ABONO_PROVEEDOR', referencia_id=payment_id)

        db.session.delete(pago)
        db.session.commit()
        flash('Abono eliminado correctamente y reversado en Bancos.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al eliminar el abono: {str(e)}', 'danger')

    return redirect(url_for('providers_bp.detail', id=provider_id))

@providers_bp.route('/invoice/eliminar/<int:invoice_id>', methods=['POST'])
@login_required
@admin_required
def delete_invoice(invoice_id):
    factura = ProviderInvoice.query.get_or_404(invoice_id)
    provider_id = factura.provider_id
    try:
        if factura.comprobante:
            upload_folder = os.path.join(current_app.static_folder, 'uploads', 'providers')
            file_path = os.path.join(upload_folder, factura.comprobante)
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except:
                    pass

        db.session.delete(factura)
        db.session.commit()
        flash('Factura eliminada correctamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al eliminar la factura: {str(e)}', 'danger')

    return redirect(url_for('providers_bp.detail', id=provider_id))

@providers_bp.route('/invoice/editar/<int:invoice_id>', methods=['POST'])
@login_required
@admin_required
def edit_invoice(invoice_id):
    factura = ProviderInvoice.query.get_or_404(invoice_id)
    provider_id = factura.provider_id

    try:
        monto_total = float(request.form.get('monto_total', 0))
    except ValueError:
        monto_total = 0.0

    if monto_total <= 0:
        flash('El monto de la factura debe ser mayor a 0.', 'danger')
        return redirect(url_for('providers_bp.detail', id=provider_id))

    factura.monto_total = monto_total
    factura.numero_factura = request.form.get('numero_factura', '').strip()
    factura.descripcion = request.form.get('descripcion', '').strip()
    
    sale_id_val = request.form.get('sale_id', '').strip()
    factura.sale_id = int(sale_id_val) if sale_id_val and sale_id_val.isdigit() else None

    if 'comprobante' in request.files:
        file = request.files['comprobante']
        if file and file.filename != '' and allowed_file(file.filename):
            ext = file.filename.rsplit('.', 1)[1].lower()
            timestamp = datetime.now(pytz.timezone('America/Bogota')).strftime('%Y%m%d%H%M%S')
            filename = f"prov_{provider_id}_{timestamp}.{ext}"

            upload_folder = os.path.join(current_app.static_folder, 'uploads', 'providers')
            os.makedirs(upload_folder, exist_ok=True)

            if factura.comprobante:
                old_path = os.path.join(upload_folder, factura.comprobante)
                if os.path.exists(old_path):
                    try:
                        os.remove(old_path)
                    except:
                        pass

            file_path = os.path.join(upload_folder, filename)
            file.save(file_path)
            factura.comprobante = filename

    try:
        db.session.commit()
        flash('Factura actualizada correctamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al actualizar la factura: {str(e)}', 'danger')

    return redirect(url_for('providers_bp.detail', id=provider_id))

@providers_bp.route('/payment/editar/<int:payment_id>', methods=['POST'])
@login_required
@admin_required
def edit_payment(payment_id):
    pago = ProviderPayment.query.get_or_404(payment_id)
    provider_id = pago.provider_id

    try:
        monto_abonado = float(request.form.get('monto_abonado', 0))
    except ValueError:
        monto_abonado = 0.0

    if monto_abonado <= 0:
        flash('El monto del abono debe ser mayor a 0.', 'danger')
        return redirect(url_for('providers_bp.detail', id=provider_id))

    pago.monto_abonado = monto_abonado
    pago.observacion = request.form.get('observacion', '').strip()

    try:
        db.session.commit()
        flash('Abono actualizado correctamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al actualizar el abono: {str(e)}', 'danger')

    return redirect(url_for('providers_bp.detail', id=provider_id))


@providers_bp.route('/factura_rapida_equipos', methods=['POST'])
@login_required
@admin_required
def factura_rapida_equipos():
    """Registra una factura de proveedor e ingresa opcionalmente equipos al inventario de tecnología."""
    from models import Product, DeviceReference
    from services.provider_service import asegurar_proveedor

    provider_id = request.form.get('provider_id', type=int)
    nuevo_prov_nombre = request.form.get('nuevo_proveedor_nombre', '').strip()
    if not provider_id and nuevo_prov_nombre:
        prov_obj = asegurar_proveedor(nuevo_prov_nombre)
        if prov_obj:
            provider_id = prov_obj.id

    proveedor = Provider.query.get(provider_id) if provider_id else None
    if not proveedor:
        flash('Debes seleccionar o escribir un proveedor válido.', 'danger')
        return redirect(request.referrer or url_for('admin_bp.dashboard'))


@providers_bp.route('/api/resumen/<int:id>', methods=['GET'])
@login_required
@admin_required
def api_resumen_proveedor(id):
    """Devuelve resumen de facturas, deuda total y abonos realizados para el modal rápido."""
    proveedor = Provider.query.get_or_404(id)
    facturas_count = ProviderInvoice.query.filter_by(provider_id=id).count()
    pagos = ProviderPayment.query.filter_by(provider_id=id).order_by(ProviderPayment.fecha_pago.desc()).all()

    abonos_data = []
    for p in pagos:
        abonos_data.append({
            'id': p.id,
            'fecha': p.fecha_pago.strftime('%d/%m/%Y') if p.fecha_pago else '-',
            'hora': p.fecha_pago.strftime('%I:%M %p') if p.fecha_pago else '-',
            'metodo_pago': 'Efectivo Caja Mayor' if (p.metodo_pago == 'efectivo' or not p.metodo_pago) else p.metodo_pago.replace('_', ' ').title(),
            'monto': float(p.monto_abonado or 0),
            'observacion': p.observacion or '-',
        })

    return jsonify({
        'success': True,
        'facturas_count': facturas_count,
        'total_facturado': float(proveedor.total_facturado or 0),
        'total_abonado': float(proveedor.total_abonado or 0),
        'saldo_pendiente': float(proveedor.saldo_pendiente or 0),
        'abonos': abonos_data,
    })

    numero_factura = request.form.get('numero_factura', '').strip()
    descripcion = request.form.get('descripcion', '').strip()

    def _clean_num(val):
        s = str(val or '').replace('$', '').replace(',', '').replace('.', '').strip()
        try:
            return float(s) if s else 0.0
        except ValueError:
            return 0.0

    marcas = request.form.getlist('eq_marca[]')
    modelos = request.form.getlist('eq_modelo[]')
    memorias = request.form.getlist('eq_memoria[]')
    colores = request.form.getlist('eq_color[]')
    baterias = request.form.getlist('eq_bateria[]')
    imeis1 = request.form.getlist('eq_imei1[]')
    imeis2 = request.form.getlist('eq_imei2[]')
    inventarios = request.form.getlist('eq_inventario[]')
    costos = request.form.getlist('eq_costo[]')
    minimos = request.form.getlist('eq_minimo[]')
    sugeridos = request.form.getlist('eq_sugerido[]')

    equipos_creados = 0
    suma_costos = 0.0

    try:
        for i in range(len(marcas)):
            marca = (marcas[i] or '').strip()
            modelo = (modelos[i] if i < len(modelos) else '').strip()
            imei1 = (imeis1[i] if i < len(imeis1) else '').strip() or None
            if not marca and not modelo and not imei1:
                continue

            if imei1 and Product.query.filter_by(imei=imei1).first():
                raise ValueError(f'El IMEI "{imei1}" ya existe en el inventario.')

            memoria = (memorias[i] if i < len(memorias) else '').strip()
            color = (colores[i] if i < len(colores) else '').strip()
            bateria = (baterias[i] if i < len(baterias) else '').strip()
            imei2 = (imeis2[i] if i < len(imeis2) else '').strip() or None
            inventario = (inventarios[i] if i < len(inventarios) else '').strip()
            costo = _clean_num(costos[i] if i < len(costos) else 0)
            minimo = _clean_num(minimos[i] if i < len(minimos) else 0)
            sugerido = _clean_num(sugeridos[i] if i < len(sugeridos) else 0)
            if minimo <= 0 and sugerido > 0:
                minimo = sugerido

            img_ref = None
            if marca and modelo:
                ref = DeviceReference.query.filter(
                    DeviceReference.marca.ilike(marca),
                    DeviceReference.nombre.ilike(modelo),
                    DeviceReference.imagen.isnot(None),
                    DeviceReference.imagen != '',
                ).first()
                if ref:
                    img_ref = ref.imagen

            nombre_completo = ' '.join(x for x in ['Celular', marca, modelo, color, memoria] if x).strip()
            sku_base = f"CEL-{datetime.now().strftime('%Y%m%d%H%M%S%f')}-{i}"

            nuevo_eq = Product(
                nombre=nombre_completo,
                sku=sku_base,
                tipo_inventario='celulares',
                cantidad_stock=1,
                precio_costo=costo,
                precio_minimo=minimo,
                precio_sugerido=sugerido,
                marca=marca,
                modelo_celular=modelo,
                color=color,
                bateria=bateria,
                memoria=memoria,
                imei=imei1,
                imei2=imei2,
                proveedor=proveedor.nombre,
                inventario=inventario,
                imagen=img_ref,
            )
            db.session.add(nuevo_eq)
            equipos_creados += 1
            suma_costos += costo

        monto_total = _clean_num(request.form.get('monto_total', 0))
        if monto_total <= 0:
            monto_total = suma_costos
        if monto_total <= 0:
            raise ValueError('El monto total de la factura debe ser mayor a 0.')

        filename = None
        if 'comprobante' in request.files:
            file = request.files['comprobante']
            if file and file.filename != '' and allowed_file(file.filename):
                ext = file.filename.rsplit('.', 1)[1].lower()
                timestamp = datetime.now(pytz.timezone('America/Bogota')).strftime('%Y%m%d%H%M%S')
                filename = f"prov_{proveedor.id}_{timestamp}.{ext}"
                upload_folder = os.path.join(current_app.static_folder, 'uploads', 'providers')
                os.makedirs(upload_folder, exist_ok=True)
                file.save(os.path.join(upload_folder, filename))

        nueva_factura = ProviderInvoice(
            provider_id=proveedor.id,
            monto_total=monto_total,
            numero_factura=numero_factura,
            descripcion=descripcion or (f"Ingreso de {equipos_creados} equipo(s)" if equipos_creados else ''),
            comprobante=filename,
        )
        db.session.add(nueva_factura)
        db.session.commit()

        flash(
            f'Factura registrada a {proveedor.nombre} por ${monto_total:,.0f}'
            + (f' y {equipos_creados} equipo(s) ingresados al inventario.' if equipos_creados else '.'),
            'success',
        )
    except Exception as e:
        db.session.rollback()
        flash(f'No se pudo registrar la factura: {str(e)}', 'danger')

    return redirect(request.referrer or url_for('admin_bp.dashboard'))


@providers_bp.route('/api/resumen/<int:id>', methods=['GET'])
@login_required
@admin_required
def api_resumen_proveedor(id):
    """Devuelve resumen de facturas, deuda total y abonos realizados para el modal rápido."""
    proveedor = Provider.query.get_or_404(id)
    facturas_count = ProviderInvoice.query.filter_by(provider_id=id).count()
    pagos = ProviderPayment.query.filter_by(provider_id=id).order_by(ProviderPayment.fecha_pago.desc()).all()

    abonos_data = []
    for p in pagos:
        abonos_data.append({
            'id': p.id,
            'fecha': p.fecha_pago.strftime('%d/%m/%Y') if p.fecha_pago else '-',
            'hora': p.fecha_pago.strftime('%I:%M %p') if p.fecha_pago else '-',
            'metodo_pago': 'Efectivo Caja Mayor' if (p.metodo_pago == 'efectivo' or not p.metodo_pago) else p.metodo_pago.replace('_', ' ').title(),
            'monto': float(p.monto_abonado or 0),
            'observacion': p.observacion or '-',
        })

    return jsonify({
        'success': True,
        'facturas_count': facturas_count,
        'total_facturado': float(proveedor.total_facturado or 0),
        'total_abonado': float(proveedor.total_abonado or 0),
        'saldo_pendiente': float(proveedor.saldo_pendiente or 0),
        'abonos': abonos_data,
    })


@providers_bp.route('/abono_rapido', methods=['POST'])
@login_required
@admin_required
def abono_rapido():
    """Registra un abono rápido a proveedor desde el Dashboard descontando de Bancos."""
    provider_id = request.form.get('provider_id', type=int)
    proveedor = Provider.query.get(provider_id) if provider_id else None
    if not proveedor:
        flash('Debes seleccionar un proveedor válido.', 'danger')
        return redirect(request.referrer or url_for('admin_bp.dashboard'))


@providers_bp.route('/api/resumen/<int:id>', methods=['GET'])
@login_required
@admin_required
def api_resumen_proveedor(id):
    """Devuelve resumen de facturas, deuda total y abonos realizados para el modal rápido."""
    proveedor = Provider.query.get_or_404(id)
    facturas_count = ProviderInvoice.query.filter_by(provider_id=id).count()
    pagos = ProviderPayment.query.filter_by(provider_id=id).order_by(ProviderPayment.fecha_pago.desc()).all()

    abonos_data = []
    for p in pagos:
        abonos_data.append({
            'id': p.id,
            'fecha': p.fecha_pago.strftime('%d/%m/%Y') if p.fecha_pago else '-',
            'hora': p.fecha_pago.strftime('%I:%M %p') if p.fecha_pago else '-',
            'metodo_pago': 'Efectivo Caja Mayor' if (p.metodo_pago == 'efectivo' or not p.metodo_pago) else p.metodo_pago.replace('_', ' ').title(),
            'monto': float(p.monto_abonado or 0),
            'observacion': p.observacion or '-',
        })

    return jsonify({
        'success': True,
        'facturas_count': facturas_count,
        'total_facturado': float(proveedor.total_facturado or 0),
        'total_abonado': float(proveedor.total_abonado or 0),
        'saldo_pendiente': float(proveedor.saldo_pendiente or 0),
        'abonos': abonos_data,
    })

    raw_monto = str(request.form.get('monto_abonado', '0')).replace('$', '').replace(',', '').replace('.', '').strip()
    try:
        monto_abonado = float(raw_monto) if raw_monto else 0.0
    except ValueError:
        monto_abonado = 0.0

    if monto_abonado <= 0:
        flash('El monto del abono debe ser mayor a 0.', 'danger')
        return redirect(request.referrer or url_for('admin_bp.dashboard'))


@providers_bp.route('/api/resumen/<int:id>', methods=['GET'])
@login_required
@admin_required
def api_resumen_proveedor(id):
    """Devuelve resumen de facturas, deuda total y abonos realizados para el modal rápido."""
    proveedor = Provider.query.get_or_404(id)
    facturas_count = ProviderInvoice.query.filter_by(provider_id=id).count()
    pagos = ProviderPayment.query.filter_by(provider_id=id).order_by(ProviderPayment.fecha_pago.desc()).all()

    abonos_data = []
    for p in pagos:
        abonos_data.append({
            'id': p.id,
            'fecha': p.fecha_pago.strftime('%d/%m/%Y') if p.fecha_pago else '-',
            'hora': p.fecha_pago.strftime('%I:%M %p') if p.fecha_pago else '-',
            'metodo_pago': 'Efectivo Caja Mayor' if (p.metodo_pago == 'efectivo' or not p.metodo_pago) else p.metodo_pago.replace('_', ' ').title(),
            'monto': float(p.monto_abonado or 0),
            'observacion': p.observacion or '-',
        })

    return jsonify({
        'success': True,
        'facturas_count': facturas_count,
        'total_facturado': float(proveedor.total_facturado or 0),
        'total_abonado': float(proveedor.total_abonado or 0),
        'saldo_pendiente': float(proveedor.saldo_pendiente or 0),
        'abonos': abonos_data,
    })

    metodo_pago = request.form.get('metodo_pago', 'bancolombia').strip()
    observacion = request.form.get('observacion', '').strip()

    try:
        nuevo_pago = ProviderPayment(
            provider_id=proveedor.id,
            monto_abonado=monto_abonado,
            metodo_pago=metodo_pago,
            observacion=observacion,
        )
        db.session.add(nuevo_pago)
        db.session.flush()

        from services.bank_service import registrar_movimiento_banco
        registrar_movimiento_banco(
            codigo_metodo=metodo_pago,
            monto=monto_abonado,
            tipo_movimiento='EGRESO',
            origen='ABONO_PROVEEDOR',
            descripcion=f'Abono a Proveedor: {proveedor.nombre} (Abono #{nuevo_pago.id})',
            referencia_id=nuevo_pago.id,
            usuario_id=current_user.id,
        )
        db.session.commit()
        flash(f'Abono de ${monto_abonado:,.0f} registrado a {proveedor.nombre} ({metodo_pago.capitalize()}).', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar el abono: {str(e)}', 'danger')

    return redirect(request.referrer or url_for('admin_bp.dashboard'))


@providers_bp.route('/api/resumen/<int:id>', methods=['GET'])
@login_required
@admin_required
def api_resumen_proveedor(id):
    """Devuelve resumen de facturas, deuda total y abonos realizados para el modal rápido."""
    proveedor = Provider.query.get_or_404(id)
    facturas_count = ProviderInvoice.query.filter_by(provider_id=id).count()
    pagos = ProviderPayment.query.filter_by(provider_id=id).order_by(ProviderPayment.fecha_pago.desc()).all()

    abonos_data = []
    for p in pagos:
        abonos_data.append({
            'id': p.id,
            'fecha': p.fecha_pago.strftime('%d/%m/%Y') if p.fecha_pago else '-',
            'hora': p.fecha_pago.strftime('%I:%M %p') if p.fecha_pago else '-',
            'metodo_pago': 'Efectivo Caja Mayor' if (p.metodo_pago == 'efectivo' or not p.metodo_pago) else p.metodo_pago.replace('_', ' ').title(),
            'monto': float(p.monto_abonado or 0),
            'observacion': p.observacion or '-',
        })

    return jsonify({
        'success': True,
        'facturas_count': facturas_count,
        'total_facturado': float(proveedor.total_facturado or 0),
        'total_abonado': float(proveedor.total_abonado or 0),
        'saldo_pendiente': float(proveedor.saldo_pendiente or 0),
        'abonos': abonos_data,
    })
