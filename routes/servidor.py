from flask import Blueprint, render_template, request, current_app
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from models import db, ServerPayment, obtener_hora_bogota

servidor_bp = Blueprint('servidor_bp', __name__)

MESES_ES = {
    1: 'Enero', 2: 'Febrero', 3: 'Marzo', 4: 'Abril',
    5: 'Mayo', 6: 'Junio', 7: 'Julio', 8: 'Agosto',
    9: 'Septiembre', 10: 'Octubre', 11: 'Noviembre', 12: 'Diciembre'
}


@servidor_bp.route('/confirmar-pago', methods=['GET', 'POST'])
def confirmar_pago():
    token = (request.args.get('token') or request.form.get('token') or '').strip()
    if not token:
        return render_template('servidor/confirmar_pago.html', status='invalid')

    serializer = URLSafeTimedSerializer(current_app.config['SECRET_KEY'])
    try:
        payload = serializer.loads(token, salt='server-payment-salt', max_age=60 * 60 * 24 * 60)
        anio = int(payload['anio'])
        mes = int(payload['mes'])
    except (BadSignature, SignatureExpired, KeyError, ValueError, TypeError):
        return render_template('servidor/confirmar_pago.html', status='invalid')

    mes_nombre = MESES_ES.get(mes, str(mes))
    monto = current_app.config.get('VALOR_MENSUALIDAD_SERVIDOR', '100.000')

    existente = ServerPayment.query.filter_by(anio=anio, mes=mes, estado='pagado').first()
    if existente:
        return render_template(
            'servidor/confirmar_pago.html',
            status='already_paid',
            anio=anio,
            mes_nombre=mes_nombre,
            monto=monto,
            fecha_pago=existente.fecha_pago,
        )

    error_msg = None
    if request.method == 'POST':
        pin_ingresado = (request.form.get('pin') or '').strip()
        pin_correcto = str(current_app.config.get('PIN_CONFIRMACION_SERVIDOR', '9876'))

        if pin_ingresado == pin_correcto:
            pago = ServerPayment.query.filter_by(anio=anio, mes=mes).first()
            if not pago:
                pago = ServerPayment(anio=anio, mes=mes)
                db.session.add(pago)
            pago.estado = 'pagado'
            pago.fecha_pago = obtener_hora_bogota()
            pago.observacion = 'Confirmación automática vía WhatsApp con PIN del Proveedor'
            db.session.commit()

            return render_template(
                'servidor/confirmar_pago.html',
                status='success',
                anio=anio,
                mes_nombre=mes_nombre,
                monto=monto,
                fecha_pago=pago.fecha_pago,
            )
        else:
            error_msg = "🚨 PIN de confirmación incorrecto. Inténtalo nuevamente."

    return render_template(
        'servidor/confirmar_pago.html',
        status='form',
        token=token,
        anio=anio,
        mes_nombre=mes_nombre,
        monto=monto,
        error_msg=error_msg,
    )
