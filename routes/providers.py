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
