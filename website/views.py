from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages


# Create your views here.
import datetime
import json
import mercadopago
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, logout, authenticate
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.core.mail import send_mail
from django.conf import settings
from .models import (Servicio, Usuario, Cita, CitaServicio, Pago,
Disponibilidad, BloqueoHorario, ConfiguracionSistema)
from .forms import RegistroClienteForm, LoginForm, FiltroReporteForm, CitaForm, EditarPerfilForm
from decimal import Decimal
from django.utils import timezone
#imports para la cuenta del usuario/cliente 
from django.contrib.auth.views import PasswordChangeView
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.urls import reverse_lazy, reverse
from .forms import CitaForm, EditarPerfilForm
from django.db.models import Sum
from django.core.paginator import Paginator
from django.db.models.functions import TruncMonth
from django.db.models import Q, Count
from collections import defaultdict
from openpyxl import Workbook
from openpyxl.styles import Font, Alignment, PatternFill
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph
from reportlab.lib.styles import getSampleStyleSheet

import os
import mercadopago
from django.conf import settings
import json
from django.views.decorators.csrf import csrf_exempt
from django.http import HttpResponse
from mercadopago.webhook import WebhookSignatureValidator, InvalidWebhookSignatureError
from transbank.webpay.webpay_plus.transaction import Transaction
from transbank.common.integration_type import IntegrationType

from .models import (
    Servicio, Usuario, Cita, CitaServicio, Pago, Disponibilidad, BloqueoHorario, ConfiguracionSistema
)

from .forms import (
    RegistroClienteForm, LoginForm, FiltroReporteForm, CitaForm, EditarPerfilForm, ServicioForm, ProfesionalForm, DisponibilidadForm, BloqueoForm, ConfiguracionForm
)

def home_view(request):
    return render(request, 'home.html')   


def login_view(request): 
    if request.method == 'POST': 
        form = LoginForm(request, data=request.POST) 
        if form.is_valid(): 
            user = form.get_user() 
            login(request, user) 
            if user.rol in ['admin', 'profesional']: 
                return redirect('admin_dashboard') 
            return redirect('reserva_paso1') 
    else: 
        form = LoginForm() 
    return render(request, 'login.html', {'form': form}) 

def logout_view(request): 
    logout(request) 
    return redirect('login') 

def registro_view(request): 
    if request.method == 'POST': 
        form = RegistroClienteForm(request.POST) 
        if form.is_valid(): 
            user = form.save() 
            login(request, user) 
            return redirect('reserva_paso1') 
    else: 
        form = RegistroClienteForm() 
    return render(request, 'registro.html', {'form': form}) 

# Liberar citas expiradas
def liberar_citas_expiradas():
    """
    Cancela automaticamente las citas en estado 'pendiente' que tengan
    mas de 10 minutos sin confirmar. Asi el horario vuelve a estar libre.
    """
    limite = timezone.now() - datetime.timedelta(minutes=10)
    Cita.objects.filter(
        estado='pendiente',
        estado_abono='pendiente',
        fecha_creacion__lt=limite
    ).update(estado='cancelada')

# --------------------------------------------------
# FUNCIÓN REUTILIZABLE (para no repetir lógica)
# --------------------------------------------------
def calcular_horarios_disponibles(servicio, empleado, fecha_obj):
    """Devuelve la lista de horarios libres para un empleado, servicio y fecha."""
    liberar_citas_expiradas()  # Liberar citas expiradas antes de calcular
    dias_semana = ['Lunes', 'Martes', 'Miercoles', 'Jueves', 'Viernes', 'Sabado', 'Domingo']
    nombre_dia = dias_semana[fecha_obj.weekday()]
    
    disponibilidad = Disponibilidad.objects.filter(
        empleado=empleado, 
        dia_semana=nombre_dia
    ).first()
    
    horarios_libres = []
    
    if disponibilidad:
        hora_inicio_dia = datetime.datetime.combine(fecha_obj, disponibilidad.hora_inicio)
        hora_fin_dia = datetime.datetime.combine(fecha_obj, disponibilidad.hora_fin)
        
        hay_bloqueo = BloqueoHorario.objects.filter(
            empleado=empleado,
            fecha_inicio__lte=fecha_obj,
            fecha_fin__gte=fecha_obj
        ).exists()
        
        if not hay_bloqueo:
            citas_existentes = Cita.objects.filter(
                empleado=empleado,
                estado__in=['pendiente', 'confirmada', 'completada','no_asistio'],
            )
            
            rangos_ocupados = []
            for cita in citas_existentes:
                cita_inicio_local = timezone.localtime(cita.fecha_hora_cita).replace(tzinfo=None)
                if cita_inicio_local.date() == fecha_obj:
                    servicios_de_cita = cita.citaservicio_set.all()
                    if servicios_de_cita.exists():
                        duracion_cita = sum([cs.servicio.duracion_minutos for cs in servicios_de_cita])
                    else:
                        duracion_cita = 60
                    
                    cita_fin_local = cita_inicio_local + datetime.timedelta(minutes=duracion_cita)
                    rangos_ocupados.append((cita_inicio_local, cita_fin_local))
            
            duracion_servicio = datetime.timedelta(minutes=servicio.duracion_minutos)
            intervalo = datetime.timedelta(minutes=30)
            hora_candidata = hora_inicio_dia
            
            while hora_candidata + duracion_servicio <= hora_fin_dia:
                fin_candidato = hora_candidata + duracion_servicio
                solapa = False
                
                for inicio_ocupado, fin_ocupado in rangos_ocupados:
                    if hora_candidata < fin_ocupado and fin_candidato > inicio_ocupado:
                        solapa = True
                        break
                
                if not solapa:
                    horarios_libres.append(hora_candidata.strftime('%H:%M'))
                
                hora_candidata += intervalo
    
    return horarios_libres



# --------------------------------------------------
# API PARA QUE EL PASO 2 VERIFIQUE ANTES DE AVANZAR
# --------------------------------------------------
@login_required
def api_verificar_disponibilidad(request, servicio_id, empleado_id):
    """Devuelve JSON diciendo si hay horarios disponibles o no."""
    servicio = get_object_or_404(Servicio, pk=servicio_id)
    empleado = get_object_or_404(Usuario, pk=empleado_id)
    fecha_str = request.GET.get('fecha')
    
    if not fecha_str:
        return JsonResponse({'disponible': False, 'count': 0, 'error': 'Fecha no proporcionada'})
    
    try:
        fecha_obj = datetime.datetime.strptime(fecha_str, '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'disponible': False, 'count': 0, 'error': 'Formato de fecha inválido'})
    
    hoy = timezone.localdate()
    if fecha_obj <= hoy:
        return JsonResponse({'disponible': False, 'count': 0, 'error': 'Fecha no permitida'})
    
    horarios = calcular_horarios_disponibles(servicio, empleado, fecha_obj)
    return JsonResponse({'disponible': len(horarios) > 0, 'count': len(horarios)})

@login_required
def reserva_paso1_servicios(request): 
    servicios = Servicio.objects.all() 
    return render(request, 'reserva_paso1_servicios.html', {'servicios': servicios}) 

@login_required
def reserva_paso2_fecha(request, servicio_id): 
    servicio = get_object_or_404(Servicio, pk=servicio_id) 
    
    profesionales = Usuario.objects.filter(
        rol__in=['admin', 'profesional'],
        servicios_asignados=servicio
    ).distinct()
    
    dias_map = {'Domingo': 0, 'Lunes': 1, 'Martes': 2, 'Miercoles': 3, 'Jueves': 4, 'Viernes': 5, 'Sabado': 6}
    dias_nombres_es = ['Domingo', 'Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado']
    
    hoy = timezone.localdate()
    fecha_limite = hoy + datetime.timedelta(days=60)
    
    profesionales_data = []
    for prof in profesionales:
        # 1. Días base en los que trabaja
        disponibilidades = Disponibilidad.objects.filter(empleado=prof)
        dias_disponibles_index = [dias_map[d.dia_semana] for d in disponibilidades]
        dias_disponibles_index = list(set(dias_disponibles_index))
        
        # 2. Bloqueos de horario
        bloqueos = BloqueoHorario.objects.filter(
            empleado=prof,
            fecha_inicio__lte=fecha_limite,
            fecha_fin__gte=hoy
        )
        
        fechas_bloqueadas = []
        for b in bloqueos:
            delta = b.fecha_fin - b.fecha_inicio
            for i in range(delta.days + 1):
                dia = b.fecha_inicio + datetime.timedelta(days=i)
                if dia >= hoy:
                    fechas_bloqueadas.append(dia.strftime('%Y-%m-%d'))

        # 3. Revisar si hay días 100% ocupados (Llenos)
        fechas_llenas = []
        # Revisamos los próximos 60 días para ver cuáles están llenos
        for i in range(60):
            fecha_evaluar = hoy + datetime.timedelta(days=i)
            # Si el profesional trabaja ese día y no es un bloqueo, verificamos sus horas
            if dias_map.get(next((d[0] for d in Disponibilidad.DIAS_SEMANA if d[0] == fecha_evaluar.strftime('%A')), ''), -1) != -1:
                pass # (La línea de arriba es un poco compleja, mejor hacemos la validación directa)
            
            # Convertimos el día de la semana al nombre en español
            nombre_dia_es = dias_nombres_es[fecha_evaluar.weekday()] # weekday() devuelve 0 para Lunes, etc.
            # Ajuste por si acaso: en Python weekday 0=Lunes, 6=Domingo.
            # En nuestro sistema guardamos los nombres.
            dia_semana_str = ['Lunes', 'Martes', 'Miercoles', 'Jueves', 'Viernes', 'Sabado', 'Domingo'][fecha_evaluar.weekday()]
            
            if dia_semana_str in [d.dia_semana for d in disponibilidades]:
                # Si trabaja este día, calculamos sus horas libres
                horarios = calcular_horarios_disponibles(servicio, prof, fecha_evaluar)
                if len(horarios) == 0:
                    # Si no hay horarios, el día está lleno
                    fechas_llenas.append(fecha_evaluar.strftime('%Y-%m-%d'))
        
        profesionales_data.append({
            'id': prof.id,
            'nombre': prof.get_full_name() or prof.username,
            'dias_js': dias_disponibles_index,
            'dias_texto': ", ".join([dias_nombres_es[i] for i in sorted(dias_disponibles_index)]),
            'fechas_bloqueadas': fechas_bloqueadas,
            'fechas_llenas': fechas_llenas # <-- NUEVO: Enviamos los días llenos
        })
    
    fecha_minima = hoy + datetime.timedelta(days=1)
    
    return render(request, 'reserva_paso2_fecha.html', {
        'servicio': servicio, 
        'profesionales': profesionales,
        'profesionales_json': json.dumps(profesionales_data),
        'fecha_minima': fecha_minima.strftime('%Y-%m-%d')
    })

@login_required
def reserva_paso3_horarios(request, servicio_id, empleado_id): 
    servicio = get_object_or_404(Servicio, pk=servicio_id) 
    empleado = get_object_or_404(Usuario, pk=empleado_id) 
    
    # Validación de seguridad: comprobar que el empleado realmente ofrece este servicio
    if not empleado.servicios_asignados.filter(id=servicio.id).exists():
        messages.error(request, f'El profesional {empleado.get_full_name()} no ofrece el servicio "{servicio.nombre_serv}". Por favor, elige otro profesional.')
        return redirect('reserva_paso2', servicio_id=servicio_id)

    # 1. Validar que la fecha venga en la URL
    fecha_str = request.GET.get('fecha')
    if not fecha_str:
        messages.error(request, 'Debes seleccionar una fecha antes de ver los horarios.')
        return redirect('reserva_paso2', servicio_id=servicio_id)
    
    # 2. Convertir la fecha a objeto date
    fecha_obj = datetime.datetime.strptime(fecha_str, '%Y-%m-%d').date()
    
    # 3. Validación de seguridad: bloquear fechas pasadas o de hoy
    hoy = timezone.localdate()
    if fecha_obj <= hoy:
        messages.error(request, 'Debes seleccionar una fecha a partir de mañana.')
        return redirect('reserva_paso2', servicio_id=servicio_id)
    
    # 4. Calcular horarios usando la función reutilizable
    horarios_libres = calcular_horarios_disponibles(servicio, empleado, fecha_obj)

    # 5. Renderizar el template
    return render(request, 'reserva_paso3_horarios.html', {
        'servicio': servicio, 
        'empleado': empleado, 
        'fecha': fecha_str, 
        'horarios': horarios_libres
    })

@login_required 
def reserva_paso4_resumen(request): 
    servicio_id = request.POST.get('servicio_id') 
    empleado_id = request.POST.get('empleado_id') 
    fecha_hora_str = request.POST.get('fecha_hora') 
     
    # VALIDACIÓN: Si no hay fecha o es "None", devolver al paso 3
    if not fecha_hora_str or fecha_hora_str == 'None':
        messages.error(request, 'Debes seleccionar un horario válido antes de continuar.')
        return redirect('reserva_paso3', servicio_id=servicio_id, empleado_id=empleado_id)

    servicio = get_object_or_404(Servicio, pk=servicio_id) 
    empleado = get_object_or_404(Usuario, pk=empleado_id) 
     
    config = ConfiguracionSistema.objects.first() 
    porcentaje = config.porcentaje_abono if config else Decimal('50.00') 
     
    monto_total = servicio.precio_serv 
    if config and config.permite_monto_fijo: 
        monto_abono = config.monto_fijo_abono 
    else: 
        monto_abono = (monto_total * (porcentaje / Decimal('100'))) 
         
    saldo_salon = monto_total - monto_abono 
     
    return render(request, 'reserva_paso4_resumen.html', { 
        'servicio': servicio, 'empleado': empleado, 'fecha_hora': fecha_hora_str, 
        'monto_total': monto_total, 'monto_abono': monto_abono, 
        'saldo_salon': saldo_salon, 'porcentaje': porcentaje 
    }) 

@login_required 
def reserva_paso5_procesar_pago(request): 
    if request.method == 'POST': 
        servicio_id = request.POST.get('servicio_id') 
        empleado_id = request.POST.get('empleado_id') 
        fecha_hora_str = request.POST.get('fecha_hora')
        metodo_pago = request.POST.get('metodo_pago', 'webpay') 
         
        if not fecha_hora_str or fecha_hora_str == 'None':
            messages.error(request, 'Hubo un problema con la fecha. Por favor, selecciona tu horario nuevamente.')
            return redirect('reserva_paso3', servicio_id=servicio_id, empleado_id=empleado_id)

        servicio = get_object_or_404(Servicio, pk=servicio_id)
        empleado = get_object_or_404(Usuario, pk=empleado_id)
         
        fecha_hora_naive = datetime.datetime.strptime(fecha_hora_str, '%Y-%m-%d %H:%M') 
        fecha_hora = timezone.make_aware(fecha_hora_naive, timezone.get_current_timezone())
        fecha_obj = fecha_hora.date()
        
        # VALIDACIÓN EXTRA: Verificar que el horario sigue libre
        horarios_actuales = calcular_horarios_disponibles(servicio, empleado, fecha_obj)
        hora_solicitada = fecha_hora.strftime('%H:%M')
        
        if hora_solicitada not in horarios_actuales:
            messages.error(request, 'Lo sentimos, el horario ya fue reservado. Por favor elige otro.')
            url = reverse('reserva_paso3', kwargs={'servicio_id': servicio_id, 'empleado_id': empleado_id})
            return redirect(f'{url}?fecha={fecha_obj.isoformat()}')
         
        try: 
            with transaction.atomic(): 
                # 1. Verificar que no exista otra cita exacta en ese momento
                cita_existente = Cita.objects.select_for_update().filter( 
                    empleado_id=empleado_id, fecha_hora_cita=fecha_hora, estado__in=['confirmada', 'pendiente'] 
                ).exists() 
                 
                if cita_existente: 
                    messages.error(request, 'El horario acaba de ser reservado por otra persona.')
                    url = reverse('reserva_paso3', kwargs={'servicio_id': servicio_id, 'empleado_id': empleado_id})
                    return redirect(f'{url}?fecha={fecha_obj.isoformat()}')

                # Recalcular monto por seguridad
                config = ConfiguracionSistema.objects.first()
                porcentaje = config.porcentaje_abono if config else Decimal('50.00')
                monto_total = servicio.precio_serv
                if config and config.permite_monto_fijo:
                    monto_abono_calculado = config.monto_fijo_abono
                else:
                    monto_abono_calculado = (monto_total * (porcentaje / Decimal('100')))
                
                monto_abono = monto_abono_calculado
                 
                # Crear la cita en estado PENDIENTE
                nueva_cita = Cita.objects.create( 
                    cliente=request.user, empleado_id=empleado_id, fecha_hora_cita=fecha_hora, 
                    estado='pendiente', monto_abono=monto_abono, estado_abono='pendiente' 
                ) 
                CitaServicio.objects.create(cita=nueva_cita, servicio=servicio) 
                 
                # 3. Configurar Mercado Pago
                sdk = mercadopago.SDK(settings.MERCADOPAGO_ACCESS_TOKEN)
                
                # FORZAMOS LA URL DE NGROK AQUÍ PARA EVITAR QUE FALLE EL .env
                # ⚠️ REEMPLAZA ESTA URL POR LA TUYA DE NGROK ACTUAL
                base_url =  os.environ.get('BASE_URL')
                
                # Si por alguna razón la URL de arriba no está, intentamos usar la del .env
                if not base_url or base_url == "https://florist-rebound-shrill.ngrok-free.dev":
                    base_url = os.environ.get('BASE_URL', 'https://florist-rebound-shrill.ngrok-free.dev')

                preference_data = {
                    "items": [{
                        "title": f"Abono Cita RG Beauty - {servicio.nombre_serv}",
                        "quantity": 1,
                        "unit_price": float(monto_abono),
                    }],
                    "back_urls": {
                        "success": f"{base_url}/pago/exito/",
                        "failure": f"{base_url}/pago/fallo/",
                        "pending": f"{base_url}/pago/pendiente/",
                    },
                    "auto_return": "approved",
                    "notification_url": f"{base_url}/webhooks/mercadopago/",
                    "external_reference": str(nueva_cita.id), # ID vital para el webhook
                }

                # Crear la preferencia y capturar la respuesta
                preference_response = sdk.preference().create(preference_data)
                
                # --- DEBUG: Imprimir la respuesta completa en la terminal ---
                print("\n=== RESPUESTA COMPLETA DE MERCADO PAGO ===")
                print(preference_response)
                print("==========================================\n")
                
                # Extraer la respuesta de forma segura
                preference = preference_response.get("response", {})
                init_point = preference.get('init_point')
                
                print(f"URL de pago obtenida: {init_point}")
                
                if not init_point:
                    messages.error(request, 'No se pudo generar el enlace de pago. Revisa la terminal para más detalles.')
                    return redirect('reserva_paso1')
                    
                return redirect(init_point)
                 
        except Exception as e: 
            # AGREGA ESTA LÍNEA PARA VER EL ERROR EN LA TERMINAL:
            print(f"🔥 ERROR DE MERCADO PAGO: {str(e)}") 
            
            messages.error(request, f'Ocurrió un error al procesar tu pago: {str(e)}')
            return redirect('reserva_paso1')

    return redirect('reserva_paso1')

@login_required
def reserva_paso6_exito(request, cita_id): 
    cita = get_object_or_404(Cita, pk=cita_id) 
    return render(request, 'reserva_paso6_exito.html', {'cita': cita}) 


def despachar_notificacion_cita(cita):
    """
    Envía la confirmación de la cita al cliente, y envía una copia 
    al salón y al profesional.
    """
    from django.core.mail import send_mail
    from django.conf import settings
    from django.utils import timezone

    asunto = f"Confirmación de Reserva #RGB-{cita.id} - RG Beauty Spa"
    
    cuerpo = (
        f"Hola {cita.cliente.first_name or cita.cliente.username},\n\n"
        f"Tu cita ha sido confirmada con éxito.\n\n"
        f"Detalles de tu reserva:\n"
        f"  - Número de reserva: #RGB-{cita.id}\n"
        f"  - Profesional: {cita.empleado.get_full_name() or cita.empleado.username}\n"
        f"  - Fecha y hora: {timezone.localtime(cita.fecha_hora_cita).strftime('%d/%m/%Y a las %H:%M')} hrs\n"
        f"  - Abono pagado: ${cita.monto_abono:,.0f} CLP\n\n"
        f"¡Te esperamos!\n"
        f"RG Beauty Spa - Copiapó, Chile"
    )

    log_evento = {
        'timestamp': timezone.now().isoformat(),
        'canal': 'Correo SMTP',
        'estado': 'Pendiente',
    }

    if not cita.cliente.email:
        log_evento['estado'] = 'Fallido'
        log_evento['error'] = 'El cliente no tiene correo registrado.'
        cita.historial_notificaciones.append(log_evento)
        cita.save(update_fields=['historial_notificaciones'])
        print(f"[NOTIF] Cita #{cita.id}: cliente sin email.")
        return

    # 1. Enviar al cliente
    try:
        send_mail(
            subject=asunto,
            message=cuerpo,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[cita.cliente.email],
            fail_silently=False,
        )
        print(f"[NOTIF] Cita #{cita.id}: correo enviado al CLIENTE ({cita.cliente.email}).")
        log_evento['cliente'] = 'Enviado'
    except Exception as e:
        print(f"[ERROR NOTIF] Falló envío al CLIENTE: {e}")
        log_evento['cliente'] = f'Fallido: {e}'

    # 2. Enviar copia al Salón (EMAIL_HOST_USER)
    email_salon = settings.EMAIL_HOST_USER
    if email_salon and email_salon != cita.cliente.email:
        try:
            send_mail(
                subject=f"🔔 NUEVA RESERVA #{cita.id} - {cita.cliente.get_full_name()}",
                message=f"Se ha registrado una nueva reserva.\n\nCliente: {cita.cliente.get_full_name()}\nFecha: {timezone.localtime(cita.fecha_hora_cita).strftime('%d/%m/%Y %H:%M')}\nProfesional: {cita.empleado.get_full_name()}",
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[email_salon],
                fail_silently=False,
            )
            print(f"[NOTIF] Cita #{cita.id}: correo enviado al SALÓN ({email_salon}).")
            log_evento['salon'] = 'Enviado'
        except Exception as e:
            print(f"[ERROR NOTIF] Falló envío al SALÓN: {e}")
            log_evento['salon'] = f'Fallido: {e}'

    # 3. Enviar copia al Profesional (si tiene correo)
    if cita.empleado.email and cita.empleado.email != cita.cliente.email and cita.empleado.email != email_salon:
        try:
            send_mail(
                subject=f"🔔 NUEVA RESERVA #{cita.id} - {cita.cliente.get_full_name()}",
                message=f"Tienes una nueva reserva.\n\nCliente: {cita.cliente.get_full_name()} (Tel: {cita.cliente.telefono})\nFecha: {timezone.localtime(cita.fecha_hora_cita).strftime('%d/%m/%Y %H:%M')}",
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[cita.empleado.email],
                fail_silently=False,
            )
            print(f"[NOTIF] Cita #{cita.id}: correo enviado al PROFESIONAL ({cita.empleado.email}).")
            log_evento['profesional'] = 'Enviado'
        except Exception as e:
            print(f"[ERROR NOTIF] Falló envío al PROFESIONAL: {e}")
            log_evento['profesional'] = f'Fallido: {e}'

    cita.historial_notificaciones.append(log_evento)
    cita.save(update_fields=['historial_notificaciones'])

@login_required
def admin_cambiar_estado(request, pk):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para realizar esta acción.')
        return redirect('reserva_paso1')

    cita = get_object_or_404(Cita, pk=pk)
    
    if request.method == 'POST':
        nuevo_estado = request.POST.get('estado')
        
        # Si el estado es "eliminada", ocultamos la cita del dashboard sin borrarla
        if nuevo_estado == 'eliminada':
            cita.oculta_dashboard = True
            cita.save()
            messages.success(request, f'Cita #{cita.id} ocultada del panel rápido (sigue disponible en la gestión de Citas).')
            return redirect(request.META.get('HTTP_REFERER', 'admin_dashboard'))
            
        estados_validos = [opcion[0] for opcion in Cita.ESTADOS_CITA]
        if nuevo_estado in estados_validos:
            cita.estado = nuevo_estado
            cita.save()
            messages.success(request, f'Cita #{cita.id} actualizada a: {cita.get_estado_display()}.')
        else:
            messages.error(request, 'El estado enviado no es válido.')
            
    return redirect(request.META.get('HTTP_REFERER', 'admin_dashboard'))

def registro(request):
    if request.method == 'POST':
        form = RegistroClienteForm(request.POST)
        if form.is_valid():
            Usuario = form.save()
            login(request, Usuario)
            messages.success(request, f'Bienvenido, {Usuario.username}.')
            return redirect('home')
    else:
        form = RegistroClienteForm()
    return render(request, 'registro.html', {'form': form})

# MIS CITAS (listado, edición, eliminación del cliente)

@login_required
def mis_citas(request):
    liberar_citas_expiradas()  # Liberar citas expiradas antes de mostrar
    qs = (
        Cita.objects
        .filter(cliente=request.user)
        .select_related('empleado')
        .prefetch_related('servicios', 'pagos')
        .order_by('-id')
    )

    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(
            Q(empleado__first_name__icontains=q)
            | Q(empleado__last_name__icontains=q)
            | Q(servicios__nombre_serv__icontains=q)
        ).distinct()

    estado = request.GET.get('estado', '').strip()
    if estado:
        qs = qs.filter(estado=estado)

    paginator = Paginator(qs, 5)
    page_obj = paginator.get_page(request.GET.get('page'))

    for cita in page_obj:
        total_servicios = sum(s.precio_serv for s in cita.servicios.all())
        total_pagado = sum(p.monto for p in cita.pagos.all() if p.estado == 'completado')
        cita.total_servicios = total_servicios
        cita.total_pagado = total_pagado
        cita.saldo_pendiente = total_servicios - total_pagado

    params = request.GET.copy()
    params.pop('page', None)
    querystring = params.urlencode()

    return render(request, 'mis_citas.html', {
        'page_obj': page_obj,
        'querystring': querystring,
        'q': q,
        'estado': estado,
        'estados': Cita.ESTADOS_CITA,
    })

# detalle de citas, editar y eliminar citas del cliente
@login_required
def detalle_cita(request, pk):
    cita = get_object_or_404(
        Cita.objects.select_related('empleado').prefetch_related('servicios'),
        pk=pk
    )
    if cita.cliente != request.user:
        raise PermissionDenied('No tienes permiso para ver esta cita.')
    return render(request, 'detalle_cita.html', {'cita': cita})


@login_required
def editar_cita(request, pk):
    cita = get_object_or_404(Cita, pk=pk)
    
    if cita.cliente != request.user:
        raise PermissionDenied('Solo puedes editar tus propias citas.')

    # Si la cita ya está en un estado final, no se puede editar
    if cita.estado in ['cancelada', 'no_asistio', 'completada']:
        messages.error(request, 'No puedes modificar una cita que ya fue cancelada, completada o marcada como inasistencia.')
        return redirect('detalle_cita', pk=cita.pk)

    if request.method == 'POST':
        form = CitaForm(request.POST, instance=cita)
        if form.is_valid():
            form.save()
            messages.success(request, 'Cita actualizada correctamente.')
            return redirect('detalle_cita', pk=cita.pk)
        else:
            messages.error(request, 'Revisa los datos del formulario.')
    else:
        form = CitaForm(instance=cita)

    return render(request, 'editar_cita.html', {'form': form, 'cita': cita})

@login_required
def eliminar_cita(request, pk):
    cita = get_object_or_404(Cita, pk=pk)
    
    if cita.cliente != request.user:
        raise PermissionDenied('Solo puedes cancelar tus propias citas.')

    if request.method == 'POST':
        cita.estado = 'cancelada'
        cita.save()
        messages.success(request, f'Cita #{pk} cancelada correctamente.')
        return redirect('mis_citas')

    return render(request, 'confirmar_eliminar_cita.html', {'cita': cita})

# Mi cuenta (perfil, edición, cambio de contraseña)

@login_required
def cuenta(request):
    total_citas = Cita.objects.filter(cliente=request.user).count()
    return render(request, 'cuenta.html', {'total_citas': total_citas})


@login_required
def editar_perfil(request):
    if request.method == 'POST':
        form = EditarPerfilForm(request.POST, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, 'Perfil actualizado correctamente.')
            return redirect('cuenta')
        else:
            messages.error(request, 'Revisa los datos del formulario.')
    else:
        form = EditarPerfilForm(instance=request.user)

    return render(request, 'editar_perfil.html', {'form': form})

#cambiar contraseña de cliente
class CambiarPasswordView(LoginRequiredMixin, PasswordChangeView):
    template_name = 'cambiar_password.html'
    success_url = reverse_lazy('cuenta')

    def form_valid(self, form):
        messages.success(self.request, 'Tu contraseña fue actualizada correctamente.')
        return super().form_valid(form)

@login_required
def admin_dashboard(request):
    liberar_citas_expiradas()
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder al panel de administración.')
        return redirect('reserva_paso1')

    citas_qs = (
        Cita.objects
        .filter(oculta_dashboard=False)
        .select_related('cliente', 'empleado')
        .prefetch_related('servicios')
        .order_by('-id')
    )

    if not request.user.is_superuser and request.user.rol in ['profesional', 'admin']:
        citas_qs = citas_qs.filter(empleado=request.user)
        base_count = Cita.objects.filter(oculta_dashboard=False, empleado=request.user)
    else:
        base_count = Cita.objects.filter(oculta_dashboard=False)

    total_citas = base_count.count()
    citas_confirmadas = base_count.filter(estado='confirmada').count()
    citas_completadas = base_count.filter(estado='completada').count()
    citas_canceladas = base_count.filter(estado='cancelada').count()
    citas_no_asistio = base_count.filter(estado='no_asistio').count()
    citas_hoy = base_count.filter(fecha_hora_cita__date=timezone.localdate()).count()

    chart_data = obtener_datos_grafico(agrupacion='mes')

    return render(request, 'gestion/dashboard.html', {
        'citas': citas_qs[:10],
        'config': ConfiguracionSistema.objects.first(),
        'total_citas': total_citas,
        'citas_confirmadas': citas_confirmadas,
        'citas_completadas': citas_completadas,
        'citas_canceladas': citas_canceladas,
        'citas_no_asistio': citas_no_asistio,
        'citas_hoy': citas_hoy,
        'chart_data': chart_data,
    })

# ---------- Citas: listado con filtros ----------
@login_required
def gestion_citas(request):
    liberar_citas_expiradas()  # Liberar citas expiradas antes de mostrar
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    qs = (
        Cita.objects
        .select_related('cliente', 'empleado')
        .prefetch_related('servicios', 'pagos')
    )

    if not request.user.is_superuser and request.user.rol == 'profesional':
        qs = qs.filter(empleado=request.user)

    q = request.GET.get('q', '').strip()
    if q:
        qs = qs.filter(
            Q(cliente__first_name__icontains=q) | Q(cliente__last_name__icontains=q)
            | Q(empleado__first_name__icontains=q) | Q(empleado__last_name__icontains=q)
            | Q(id__icontains=q)
        )

    estado = request.GET.get('estado', '').strip()
    if estado:
        qs = qs.filter(estado=estado)

    orden = request.GET.get('orden', 'id_desc')
    if orden == 'id_asc':
        qs = qs.order_by('id')
    elif orden == 'fecha_cercana':
        qs = qs.order_by('fecha_hora_cita')
    elif orden == 'fecha_lejana':
        qs = qs.order_by('-fecha_hora_cita')
    else:
        qs = qs.order_by('-id')

    page_obj = Paginator(qs, 20).get_page(request.GET.get('page'))

    # Calcular pagos por cita
    for cita in page_obj:
        total_servicios = sum(s.precio_serv for s in cita.servicios.all())
        total_pagado = sum(p.monto for p in cita.pagos.all() if p.estado == 'completado')
        cita.total_servicios = total_servicios
        cita.total_pagado = total_pagado
        cita.saldo_pendiente = total_servicios - total_pagado

    return render(request, 'gestion/citas.html', {
        'page_obj': page_obj,
        'q': q,
        'estado': estado,
        'orden': orden,
        'estados': Cita.ESTADOS_CITA,
        'config': ConfiguracionSistema.objects.first(),
    })

# ---------- Servicios ----------
@login_required
def gestion_servicios(request):
    if not (request.user.is_superuser or request.user.rol == 'admin'):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('admin_dashboard')
    servicios = Servicio.objects.all().order_by('nombre_serv')
    return render(request, 'gestion/servicios.html', {
        'servicios': servicios,
        'config': ConfiguracionSistema.objects.first(),
    })

@login_required
def gestion_servicio_form(request, pk=None):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    inst = get_object_or_404(Servicio, pk=pk) if pk else None
    form = ServicioForm(request.POST or None, request.FILES or None, instance=inst)

    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Servicio guardado correctamente.')
        return redirect('gestion_servicios')
    
    if request.method == 'POST':
        messages.error(request, 'Revisa los datos del formulario.')

    return render(request, 'gestion/servicio_form.html', {
        'form': form, 
        'inst': inst,
        'config': ConfiguracionSistema.objects.first(),
    })

@login_required
def gestion_servicio_eliminar(request, pk):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    servicio = get_object_or_404(Servicio, pk=pk)

    if request.method == 'POST':
        servicio.delete()
        messages.success(request, 'Servicio eliminado.')
        return redirect('gestion_servicios')

    return render(request, 'gestion/confirmar_eliminar.html', {
        'obj': servicio,
        'titulo': f'Eliminar servicio: {servicio.nombre_serv}',
        'cancel_url': 'gestion_servicios',
        'config': ConfiguracionSistema.objects.first(),
    })


# ---------- Profesionales ----------
@login_required
def gestion_profesionales(request):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    profesionales = (
        Usuario.objects
        .filter(rol__in=['profesional', 'admin'])
        .order_by('first_name')
    )
    
    return render(request, 'gestion/profesionales.html', {
        'profesionales': profesionales,
        'config': ConfiguracionSistema.objects.first(),
    })

@login_required
def gestion_profesional_form(request, pk=None):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    inst = get_object_or_404(Usuario, pk=pk) if pk else None
    form = ProfesionalForm(request.POST or None, instance=inst)

    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Profesional guardado correctamente.')
        return redirect('gestion_profesionales')

    if request.method == 'POST':
        messages.error(request, 'Revisa los datos del formulario.')

    return render(request, 'gestion/profesional_form.html', {
        'form': form, 
        'inst': inst,
        'config': ConfiguracionSistema.objects.first(),
    })

# ---------- Disponibilidad ----------
@login_required
def gestion_disponibilidad(request):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    items = (
        Disponibilidad.objects
        .select_related('empleado')
        .order_by('empleado__first_name', 'dia_semana', 'hora_inicio')
    )
    return render(request, 'gestion/disponibilidad.html', {
        'items': items,
        'config': ConfiguracionSistema.objects.first(),
    })

@login_required
def gestion_disponibilidad_form(request, pk=None):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    inst = get_object_or_404(Disponibilidad, pk=pk) if pk else None
    form = DisponibilidadForm(request.POST or None, instance=inst)

    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Disponibilidad guardada correctamente.')
        return redirect('gestion_disponibilidad')

    if request.method == 'POST':
        messages.error(request, 'Revisa los datos del formulario.')

    return render(request, 'gestion/disponibilidad_form.html', {
        'form': form, 
        'inst': inst,
        'config': ConfiguracionSistema.objects.first(),
    })

@login_required
def gestion_disponibilidad_eliminar(request, pk):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    item = get_object_or_404(Disponibilidad, pk=pk)

    if request.method == 'POST':
        item.delete()
        messages.success(request, 'Disponibilidad eliminada.')
        return redirect('gestion_disponibilidad')

    return render(request, 'gestion/confirmar_eliminar.html', {
        'obj': item,
        'titulo': 'Eliminar disponibilidad',
        'cancel_url': 'gestion_disponibilidad',
        'config': ConfiguracionSistema.objects.first(),
    })


# ---------- Bloqueos ----------
@login_required
def gestion_bloqueos(request):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    items = (
        BloqueoHorario.objects
        .select_related('empleado')
        .order_by('-fecha_inicio')
    )
    return render(request, 'gestion/bloqueos.html', {
        'items': items,
        'config': ConfiguracionSistema.objects.first(),
    })

@login_required
def gestion_bloqueo_form(request, pk=None):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    inst = get_object_or_404(BloqueoHorario, pk=pk) if pk else None
    form = BloqueoForm(request.POST or None, instance=inst)

    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Bloqueo guardado correctamente.')
        return redirect('gestion_bloqueos')

    if request.method == 'POST':
        messages.error(request, 'Revisa los datos del formulario.')

    return render(request, 'gestion/bloqueo_form.html', {
        'form': form, 
        'inst': inst,
        'config': ConfiguracionSistema.objects.first(),
    })

@login_required
def gestion_bloqueo_eliminar(request, pk):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    item = get_object_or_404(BloqueoHorario, pk=pk)

    if request.method == 'POST':
        item.delete()
        messages.success(request, 'Bloqueo eliminado.')
        return redirect('gestion_bloqueos')

    return render(request, 'gestion/confirmar_eliminar.html', {
        'obj': item,
        'titulo': 'Eliminar bloqueo',
        'cancel_url': 'gestion_bloqueos',
        'config': ConfiguracionSistema.objects.first(),
    })


# ---------- Pagos ----------
@login_required
def gestion_pagos(request):
    if not (request.user.is_superuser or request.user.rol == 'admin'):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('admin_dashboard')

    # Citas que tengan al menos un pago registrado (una fila por cita)
    citas = (
        Cita.objects
        .filter(pagos__isnull=False)
        .distinct()
        .select_related('cliente')
        .prefetch_related('servicios', 'pagos')
        .order_by('-id')
    )

    page_obj = Paginator(citas, 30).get_page(request.GET.get('page'))

    for cita in page_obj:
        total_servicios = sum(s.precio_serv for s in cita.servicios.all())
        pagos_completados = cita.pagos.filter(estado='completado')
        total_pagado = sum(p.monto for p in pagos_completados)

        cita.total_servicio = total_servicios
        cita.abono_pagado = cita.monto_abono if cita.estado_abono == 'pagado' else 0
        cita.saldo_pendiente = max(total_servicios - total_pagado, 0)

        # Último pago completado para mostrar método/estado/transacción/fecha
        cita.ultimo_pago = pagos_completados.order_by('-fecha_pago').first()

    total_abonos = (
        Pago.objects
        .filter(estado='completado', tipo_pago='abono')
        .aggregate(t=Sum('monto'))['t'] or 0
    )
    total_general = (
        Pago.objects
        .filter(estado='completado')
        .aggregate(t=Sum('monto'))['t'] or 0
    )

    return render(request, 'gestion/pagos.html', {
        'page_obj': page_obj,
        'total_abonos': total_abonos,
        'total_general': total_general,
        'config': ConfiguracionSistema.objects.first(),
    })

# ---------- Configuración ----------
@login_required
def gestion_configuracion(request):
    if not (request.user.is_superuser or request.user.rol == 'admin'):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('reserva_paso1')

    config = ConfiguracionSistema.objects.first()
    if not config:
        config = ConfiguracionSistema.objects.create()

    form = ConfiguracionForm(request.POST or None, instance=config)

    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Configuración actualizada.')
        return redirect('gestion_configuracion')

    if request.method == 'POST':
        messages.error(request, 'Revisa los datos del formulario.')

    return render(request, 'gestion/configuracion.html', {'form': form, 'config': config})

def obtener_datos_grafico(fecha_inicio=None, fecha_fin=None, agrupacion='mes'):
    citas = Cita.objects.all()

    if fecha_inicio and fecha_fin:
        inicio_dt = datetime.datetime.combine(fecha_inicio, datetime.time.min)
        fin_dt = datetime.datetime.combine(fecha_fin, datetime.time.max)
        citas = citas.filter(fecha_hora_cita__range=[inicio_dt, fin_dt])

    datos_agrupados = defaultdict(lambda: {
        'confirmadas': 0,
        'completadas': 0,
        'canceladas': 0,
        'no_asistio': 0,
    })

    for c in citas.values('fecha_hora_cita', 'estado'):
        if not c['fecha_hora_cita']:
            continue

        fecha_obj = c['fecha_hora_cita']
        if agrupacion == 'dia':
            clave = fecha_obj.date()
        else:
            clave = fecha_obj.date().replace(day=1)

        if c['estado'] == 'confirmada':
            datos_agrupados[clave]['confirmadas'] += 1
        elif c['estado'] == 'completada':
            datos_agrupados[clave]['completadas'] += 1
        elif c['estado'] == 'cancelada':
            datos_agrupados[clave]['canceladas'] += 1
        elif c['estado'] == 'no_asistio':
            datos_agrupados[clave]['no_asistio'] += 1

    claves_ordenadas = sorted(datos_agrupados.keys())

    labels = []
    for k in claves_ordenadas:
        if agrupacion == 'dia':
            labels.append(k.strftime('%d %b').capitalize())
        else:
            labels.append(k.strftime('%b %Y').capitalize())

    return {
        'labels': labels,
        'confirmadas': [datos_agrupados[k]['confirmadas'] for k in claves_ordenadas],
        'completadas': [datos_agrupados[k]['completadas'] for k in claves_ordenadas],
        'canceladas': [datos_agrupados[k]['canceladas'] for k in claves_ordenadas],
        'no_asistio': [datos_agrupados[k]['no_asistio'] for k in claves_ordenadas],
    }


@login_required
def api_datos_grafico(request):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        return JsonResponse({'error': 'No autorizado'}, status=403)

    periodo = request.GET.get('periodo', 'mes')
    desde_str = request.GET.get('desde')
    hasta_str = request.GET.get('hasta')

    hoy = timezone.localdate()

    if periodo == 'semana':
        fecha_inicio = hoy - datetime.timedelta(days=6)
        fecha_fin = hoy
        agrupacion = 'dia'
    elif periodo == 'mes':
        fecha_inicio = hoy.replace(day=1)
        if hoy.month == 12:
            fecha_fin = hoy.replace(month=12, day=31)
        else:
            fecha_fin = (hoy.replace(month=hoy.month + 1, day=1) - datetime.timedelta(days=1))
        agrupacion = 'dia'
    elif periodo == 'rango' and desde_str and hasta_str:
        fecha_inicio = datetime.datetime.strptime(desde_str, '%Y-%m-%d').date()
        fecha_fin = datetime.datetime.strptime(hasta_str, '%Y-%m-%d').date()
        agrupacion = 'mes' if (fecha_fin - fecha_inicio).days > 60 else 'dia'
    elif periodo == 'global':
        fecha_inicio = None
        fecha_fin = None
        agrupacion = 'mes'
    else:
        fecha_inicio = None
        fecha_fin = None
        agrupacion = 'mes'

    data = obtener_datos_grafico(fecha_inicio, fecha_fin, agrupacion)
    return JsonResponse(data)


def _filtrar_citas_por_periodo(request):
    """Devuelve un queryset de Citas filtrado según periodo/desde/hasta."""
    periodo = request.GET.get('periodo', 'mes')
    desde_str = request.GET.get('desde')
    hasta_str = request.GET.get('hasta')
    hoy = timezone.localdate()
    citas = Cita.objects.all()

    if periodo == 'semana':
        fecha_inicio = hoy - datetime.timedelta(days=6)
        fecha_fin = hoy
        inicio_dt = datetime.datetime.combine(fecha_inicio, datetime.time.min)
        fin_dt = datetime.datetime.combine(fecha_fin, datetime.time.max)
        citas = citas.filter(fecha_hora_cita__range=[inicio_dt, fin_dt])
    elif periodo == 'mes':
        fecha_inicio = hoy.replace(day=1)
        if hoy.month == 12:
            fecha_fin = hoy.replace(month=12, day=31)
        else:
            fecha_fin = (hoy.replace(month=hoy.month + 1, day=1) - datetime.timedelta(days=1))
        inicio_dt = datetime.datetime.combine(fecha_inicio, datetime.time.min)
        fin_dt = datetime.datetime.combine(fecha_fin, datetime.time.max)
        citas = citas.filter(fecha_hora_cita__range=[inicio_dt, fin_dt])
    elif periodo == 'rango' and desde_str and hasta_str:
        fecha_inicio = datetime.datetime.strptime(desde_str, '%Y-%m-%d').date()
        fecha_fin = datetime.datetime.strptime(hasta_str, '%Y-%m-%d').date()
        inicio_dt = datetime.datetime.combine(fecha_inicio, datetime.time.min)
        fin_dt = datetime.datetime.combine(fecha_fin, datetime.time.max)
        citas = citas.filter(fecha_hora_cita__range=[inicio_dt, fin_dt])
    elif periodo == 'global':
        pass  # sin filtro, todas las citas

    return citas


@login_required
def descargar_reporte_excel(request):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        return redirect('reserva_paso1')

    citas = _filtrar_citas_por_periodo(request).select_related('cliente', 'empleado').order_by('-id')

    wb = Workbook()
    ws = wb.active
    ws.title = "Reporte de Citas"

    headers = ['ID', 'Cliente', 'Profesional', 'Fecha y Hora', 'Estado', 'Monto Abono']
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill(start_color="D98F96", end_color="D98F96", fill_type="solid")
        cell.alignment = Alignment(horizontal="center")

    for c in citas:
        ws.append([
            c.id,
            c.cliente.get_full_name() or c.cliente.username,
            c.empleado.get_full_name() or c.empleado.username,
            timezone.localtime(c.fecha_hora_cita).strftime('%d/%m/%Y %H:%M'),
            c.get_estado_display(),
            float(c.monto_abono)
        ])

    for col in ws.columns:
        max_length = 0
        column = col[0].column_letter
        for cell in col:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        ws.column_dimensions[column].width = (max_length + 2)

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="reporte_citas.xlsx"'
    wb.save(response)
    return response


@login_required
def descargar_reporte_pdf(request):
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        return redirect('reserva_paso1')

    citas = _filtrar_citas_por_periodo(request).select_related('cliente', 'empleado').order_by('-id')

    response = HttpResponse(content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="reporte_citas.pdf"'

    doc = SimpleDocTemplate(response, pagesize=letter)
    elements = []
    styles = getSampleStyleSheet()

    titulo = Paragraph("Reporte de Citas - RG Beauty Spa", styles['Title'])
    elements.append(titulo)
    elements.append(Paragraph(f"Generado el: {timezone.localtime(timezone.now()).strftime('%d/%m/%Y %H:%M')}", styles['Normal']))
    elements.append(Paragraph("<br/><br/>", styles['Normal']))

    data = [['ID', 'Cliente', 'Profesional', 'Fecha/Hora', 'Estado', 'Abono']]
    for c in citas:
        data.append([
            str(c.id),
            c.cliente.get_full_name() or c.cliente.username,
            c.empleado.get_full_name() or c.empleado.username,
            timezone.localtime(c.fecha_hora_cita).strftime('%d/%m/%Y %H:%M'),
            c.get_estado_display(),
            f"${c.monto_abono:,.0f}"
        ])

    table = Table(data)
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor("#D98F96")),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -1), colors.HexColor("#FFF4F4")),
        ('GRID', (0, 0), (-1, -1), 1, colors.HexColor("#EBE7E8")),
    ]))

    elements.append(table)
    doc.build(elements)
    return response

# ==========================================
# VISTAS DE RETORNO DE MERCADO PAGO
# ==========================================
@login_required
def pago_exito(request):
    status = request.GET.get('status')
    payment_id = request.GET.get('payment_id')
    external_reference = request.GET.get('external_reference')

    if status == 'approved' and external_reference:
        try:
            partes = external_reference.split('|')
            cita_id = partes[0]
            tipo = partes[1] if len(partes) > 1 else 'abono'

            cita = Cita.objects.get(pk=cita_id)

            with transaction.atomic():
                # Calcular monto real según el tipo
                total_servicios = sum(s.precio_serv for s in cita.servicios.all())
                total_pagado_previo = sum(
                    p.monto for p in cita.pagos.all()
                    if p.estado == 'completado' and str(p.transaccion_id) != str(payment_id)
                )

                if tipo == 'abono':
                    monto_pago = cita.monto_abono
                    cita.estado = 'confirmada'
                    cita.estado_abono = 'pagado'
                else:
                    monto_pago = total_servicios - total_pagado_previo
                    cita.estado = 'completada'

                cita.save()

                Pago.objects.get_or_create(
                    transaccion_id=str(payment_id),
                    defaults={
                        'cita': cita,
                        'cliente': cita.cliente,
                        'monto': monto_pago,
                        'metodo_pago': 'mercadopago',
                        'tipo_pago': tipo,
                        'estado': 'completado',
                    }
                )
                despachar_notificacion_cita(cita)

            # Redirigir según el tipo de pago
            if tipo == 'saldo':
                messages.success(request, '¡Pago del saldo registrado correctamente!')
                return redirect('mis_citas')
            else:
                return redirect('reserva_paso6_exito', cita_id=cita.id)

        except Cita.DoesNotExist:
            messages.error(request, 'No se encontró la cita asociada.')
            return redirect('mis_citas')

    messages.warning(request, 'El pago no fue aprobado o está pendiente.')
    return redirect('mis_citas')


@login_required
def pago_fallo(request):
    """Mercado Pago redirige aquí si el pago falla o el usuario cancela."""
    messages.error(request, 'El pago fue rechazado o cancelado. Por favor, intenta de nuevo.')
    return redirect('reserva_paso1')


@login_required
def pago_pendiente(request):
    """Mercado Pago redirige aquí si el pago queda pendiente (ej. transferencia)."""
    messages.warning(request, 'Tu pago está pendiente de confirmación. Te notificaremos cuando se acredite.')
    return redirect('reserva_paso1')


# ==========================================
# WEBHOOK DE MERCADO PAGO (Confirmación real)
# ==========================================
@csrf_exempt
def webhook_mercadopago(request):
    """
    Recibe las notificaciones asíncronas de Mercado Pago.
    Es la FUENTE DE VERDAD para confirmar el pago.
    """
    if request.method != 'POST':
        return HttpResponse(status=405)

    try:
        data = json.loads(request.body)
        tipo_evento = data.get('type') or data.get('topic')

        if tipo_evento != 'payment':
            return HttpResponse(status=200)

        payment_id = data.get('data', {}).get('id') or data.get('id')

        sdk = mercadopago.SDK(settings.MERCADOPAGO_ACCESS_TOKEN)
        payment_info = sdk.payment().get(payment_id)
        response = payment_info.get('response', {})
        status = response.get('status')

        if status != 'approved':
            return HttpResponse(status=200)

        external_ref = response.get('external_reference')
        if not external_ref:
            return HttpResponse(status=200)

        partes = str(external_ref).split('|')
        cita_id = partes[0]
        tipo = partes[1] if len(partes) > 1 else 'abono'

        try:
            cita = Cita.objects.get(pk=cita_id)

            # Si ya existe este pago (porque ya lo procesó pago_exito), no duplicar
            if Pago.objects.filter(transaccion_id=str(payment_id)).exists():
                return HttpResponse(status=200)

            with transaction.atomic():
                total_servicios = sum(s.precio_serv for s in cita.servicios.all())
                total_pagado_previo = sum(
                    p.monto for p in cita.pagos.all()
                    if p.estado == 'completado' and str(p.transaccion_id) != str(payment_id)
                )

                if tipo == 'abono':
                    monto_pago = cita.monto_abono
                    cita.estado = 'confirmada'
                    cita.estado_abono = 'pagado'
                else:
                    monto_pago = total_servicios - total_pagado_previo
                    cita.estado = 'completada'

                cita.save()

                Pago.objects.get_or_create(
                    transaccion_id=str(payment_id),
                    defaults={
                        'cita': cita,
                        'cliente': cita.cliente,
                        'monto': monto_pago,
                        'metodo_pago': 'mercadopago',
                        'tipo_pago': tipo,
                        'estado': 'completado',
                    }
                )
                despachar_notificacion_cita(cita)

        except Cita.DoesNotExist:
            pass
        except Exception as e:
            print(f"[WEBHOOK] Error procesando cita: {e}")

    except Exception as e:
        print(f"[WEBHOOK] Error general: {e}")

    return HttpResponse(status=200)

@login_required
def gestion_pagos_completados(request):
    """
    Vista para el administrador: Muestra las citas y permite registrar el pago del saldo.
    """
    if not (request.user.is_superuser or request.user.rol == 'admin'):
        messages.error(request, 'No tienes permiso para acceder a esta sección.')
        return redirect('admin_dashboard')

    # Mostramos citas confirmadas o completadas que tengan abono pagado
    citas = Cita.objects.filter(
        estado__in=['confirmada', 'completada'],
        estado_abono='pagado'
    ).select_related('cliente', 'empleado').prefetch_related('servicios').order_by('-fecha_hora_cita')

    # Calculamos el saldo pendiente para cada cita
    for cita in citas:
        total_servicios = sum([s.precio_serv for s in cita.servicios.all()])
        total_pagado = sum([p.monto for p in cita.pagos.filter(estado='completado')])
        cita.saldo_pendiente = total_servicios - total_pagado

    return render(request, 'gestion/pagos_completados.html', {
        'citas': citas,
        'config': ConfiguracionSistema.objects.first(),
    })


@login_required
def registrar_pago_saldo(request, cita_id):
    """
    Procesa el pago del saldo restante en el local.
    """
    if not (request.user.is_superuser or request.user.rol == 'admin'):
        return redirect('admin_dashboard')

    cita = get_object_or_404(Cita, pk=cita_id)
    
    if request.method == 'POST':
        metodo_pago = request.POST.get('metodo_pago', 'efectivo')
        
        # Calcular saldo real
        total_servicios = sum([s.precio_serv for s in cita.servicios.all()])
        total_pagado = sum([p.monto for p in cita.pagos.filter(estado='completado')])
        saldo = total_servicios - total_pagado

        if saldo > 0:
            # Registrar el pago del saldo
            Pago.objects.create(
                cita=cita,
                cliente=cita.cliente,
                monto=saldo,
                metodo_pago=metodo_pago,
                tipo_pago='saldo',
                estado='completado'
            )
            # Marcar cita como completada
            cita.estado = 'completada'
            cita.save()
            messages.success(request, f'Saldo de ${saldo:,.0f} CLP registrado correctamente.')
        else:
            messages.warning(request, 'Esta cita no tiene saldo pendiente.')

    return redirect('gestion_pagos_completados')

@login_required
def admin_ocultar_citas_masivo(request):
    """
    Oculta múltiples citas del dashboard de una sola vez.
    No las elimina de la BD, solo las marca con oculta_dashboard=True.
    """
    if not (request.user.is_superuser or request.user.rol in ['admin', 'profesional']):
        messages.error(request, 'No tienes permiso para realizar esta acción.')
        return redirect('reserva_paso1')

    if request.method == 'POST':
        ids = request.POST.getlist('citas_seleccionadas')
        
        if not ids:
            messages.warning(request, 'No seleccionaste ninguna cita.')
            return redirect('admin_dashboard')

        # Filtramos para que un profesional solo pueda ocultar sus propias citas
        qs = Cita.objects.filter(id__in=ids, oculta_dashboard=False)
        if not request.user.is_superuser and request.user.rol == 'profesional':
            qs = qs.filter(empleado=request.user)

        cantidad = qs.update(oculta_dashboard=True)
        messages.success(request, f'Se ocultaron {cantidad} cita(s) del dashboard.')

    return redirect('admin_dashboard')

@login_required
def pagar_saldo_cita(request, pk):
    """
    Permite al cliente pagar desde 'Mis Citas' lo que debe de una cita:
    - Si estado_abono == 'pendiente': paga el abono.
    - Si estado_abono == 'pagado' y hay saldo: paga el saldo restante.
    Redirige a Mercado Pago.
    """
    liberar_citas_expiradas()
    cita = get_object_or_404(Cita, pk=pk)

    if cita.cliente != request.user:
        raise PermissionDenied('Solo puedes pagar tus propias citas.')

    if cita.estado in ['cancelada', 'no_asistio', 'completada']:
        messages.error(request, 'Esta cita ya no admite pagos.')
        return redirect('mis_citas')

    # Calcular totales
    total_servicios = sum(s.precio_serv for s in cita.servicios.all())
    total_pagado = sum(p.monto for p in cita.pagos.all() if p.estado == 'completado')

    if cita.estado_abono == 'pendiente':
        monto_a_pagar = cita.monto_abono
        tipo = 'abono'
    else:
        monto_a_pagar = total_servicios - total_pagado
        tipo = 'saldo'

    if monto_a_pagar <= 0:
        messages.info(request, 'Esta cita ya está pagada al 100%.')
        return redirect('mis_citas')

    # Calcular título de forma segura (evita el error de f-string)
    nombre_servicio = "RG Beauty"
    if cita.servicios.exists():
        nombre_servicio = cita.servicios.all().first().nombre_serv

    if tipo == 'abono':
        titulo_item = "Abono Cita - " + nombre_servicio
    else:
        titulo_item = "Saldo Cita - " + nombre_servicio

    # Crear preferencia en Mercado Pago
    try:
        sdk = mercadopago.SDK(settings.MERCADOPAGO_ACCESS_TOKEN)
        base_url = os.environ.get('BASE_URL', 'http://127.0.0.1:8000')

        preference_data = {
            "items": [{
                "title": titulo_item,
                "quantity": 1,
                "unit_price": float(monto_a_pagar),
            }],
            "payer": {"email": request.user.email},
            "back_urls": {
                "success": f"{base_url}/pago/exito/",
                "failure": f"{base_url}/pago/fallo/",
                "pending": f"{base_url}/pago/pendiente/",
            },
            "auto_return": "approved",
            "notification_url": f"{base_url}/webhooks/mercadopago/",
            "external_reference": f"{cita.id}|{tipo}",
        }

        preference_response = sdk.preference().create(preference_data)
        preference = preference_response.get("response", {})
        init_point = preference.get('init_point') or preference.get('sandbox_init_point')

        if not init_point:
            messages.error(request, 'No se pudo generar el enlace de pago.')
            return redirect('mis_citas')

        return redirect(init_point)

    except Exception as e:
        print(f"[ERROR PAGO MIS CITAS] {e}")
        messages.error(request, f'Error al conectar con Mercado Pago: {str(e)}')
        return redirect('mis_citas')

def redirect_404(request, exception):
    """
    Redirige al inicio cuando se accede a una URL que no existe.
    """
    return redirect('login')