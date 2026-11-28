from django.shortcuts import render, get_object_or_404
from django.http import HttpResponse, JsonResponse, HttpResponseForbidden, Http404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache
from django.utils.text import slugify
from django.db.models import Q
from .forms import CertificateVerificationForm
from .models import Certificate
from .utils import (
    generate_certificate_pdf,
    get_certificate_verify_url,
    generate_qr_data_uri,
)


@csrf_exempt
@never_cache
def verify(request, certificate_id=None):
    """
    Public Certificate Verification Endpoint.
    Supports:
    1. Direct URL access from QR code scans: /verify-certificate/<certificate_id>/ or /verify/<certificate_id>/
    2. URL query parameter: /verify-certificate/?certificate_id=<certificate_id>
    3. Form submission via POST / GET search
    4. JSON responses when requested via format=json or AJAX
    """
    cert_id = None
    certificate = None
    error_message = None

    if certificate_id:
        cert_id = str(certificate_id).strip().rstrip('/')
    elif request.method == 'POST':
        form = CertificateVerificationForm(request.POST)
        if form.is_valid():
            cert_id = form.cleaned_data['certificate_id']
        else:
            cert_id = request.POST.get('certificate_id', '').strip()
    else:
        # Check GET parameter if passed from dashboard link or search form
        cert_id = request.GET.get('certificate_id', '').strip()

    if cert_id:
        form = CertificateVerificationForm(initial={'certificate_id': cert_id})
    else:
        form = CertificateVerificationForm()

    is_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest' or
        request.GET.get('format') == 'json'
    )

    if cert_id:
        # Rate limit lookups: max 25 requests per minute per IP to prevent scraping
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        client_ip = x_forwarded_for.split(',')[0].strip() if x_forwarded_for else request.META.get('REMOTE_ADDR', '')
        rate_key = f"cert_verify_rate_{client_ip}"
        try:
            from django.core.cache import cache
            attempts = cache.get(rate_key, 0)
            if attempts >= 25:
                if is_json:
                    return JsonResponse({
                        'error': "Too many verification requests. Please wait a minute before trying again."
                    }, status=429)
                return render(request, 'certificates/verify.html', {
                    'form': form,
                    'error_message': "Too many verification requests. Please wait a minute before trying again."
                }, status=429)
            cache.set(rate_key, attempts + 1, timeout=60)
        except Exception:
            pass

        # Rule 9: Exact match lookup ONLY (case-insensitive)
        # Supports both Certificate ID and CITI Registration Number
        try:
            certificate = Certificate.objects.select_related('course', 'student').filter(
                Q(certificate_id__iexact=cert_id) | Q(registration_number__iexact=cert_id)
            ).first()
            if not certificate:
                parts = cert_id.split('-')
                if len(parts) == 6 and parts[0].upper() in ('RAS', 'CITI') and len(parts[4]) == 6:
                    stripped_id = '-'.join(parts[:5])
                    certificate = Certificate.objects.select_related('course', 'student').filter(
                        Q(certificate_id__iexact=stripped_id) | Q(registration_number__iexact=stripped_id)
                    ).first()
                elif len(parts) == 5 and parts[0].upper() in ('RAS', 'CITI') and len(parts[4]) == 6:
                    certificate = Certificate.objects.select_related('course', 'student').filter(
                        certificate_id__istartswith=f"{cert_id}-"
                    ).first()
            if not certificate:
                raise Certificate.DoesNotExist
        except Certificate.DoesNotExist:
            error_message = f"No valid certificate found matching Certificate ID / Registration No '{cert_id}'."

    if certificate:
        qr_verify_url = get_certificate_verify_url(cert=certificate, request=request)
        qr_data_uri = generate_qr_data_uri(qr_verify_url)
        status_label = 'Revoked' if certificate.is_revoked else 'Valid'

        if is_json:
            return JsonResponse({
                'status': status_label,
                'is_valid': not certificate.is_revoked,
                'is_revoked': certificate.is_revoked,
                'certificate_id': certificate.certificate_id,
                'student_name': certificate.student_name,
                'course_name': certificate.course.name if certificate.course else 'N/A',
                'issue_date': certificate.issue_date.strftime('%Y-%m-%d') if certificate.issue_date else 'N/A',
                'grade': certificate.grade or 'N/A',
                'verification_url': qr_verify_url,
                'revoked_at': certificate.revoked_at.strftime('%Y-%m-%d %H:%M:%S') if certificate.revoked_at else None,
                'revocation_message': "This certificate has been revoked by the administrator and is no longer valid." if certificate.is_revoked else None,
            })

        return render(request, 'certificates/result.html', {
            'certificate': certificate,
            'form': form,
            'certificate_verify_url': get_certificate_verify_url(),
            'qr_verify_url': qr_verify_url,
            'qr_data_uri': qr_data_uri,
            'status_label': status_label,
            'is_revoked': certificate.is_revoked,
        })

    if cert_id and is_json:
        return JsonResponse({
            'status': 'Invalid/Not Found',
            'is_valid': False,
            'is_revoked': False,
            'error': error_message or f"No certificate record found matching '{cert_id}'."
        }, status=404)

    return render(request, 'certificates/verify.html', {
        'form': form,
        'error_message': error_message,
        'searched_id': cert_id or ''
    })


@never_cache
def download_certificate_pdf(request, certificate_id):
    """
    Public download endpoint for verified certificate PDF.
    Generates authentic vector PDF in memory (ReportLab) with zero browser headers/footers.
    Revoked certificates cannot be downloaded.
    """
    clean_id = str(certificate_id).strip().rstrip('/')
    cert = Certificate.objects.select_related('course', 'student').filter(
        Q(certificate_id__iexact=clean_id) | Q(registration_number__iexact=clean_id)
    ).first()
    if not cert:
        parts = clean_id.split('-')
        if len(parts) == 6 and parts[0].upper() in ('RAS', 'CITI') and len(parts[4]) == 6:
            stripped_id = '-'.join(parts[:5])
            cert = Certificate.objects.select_related('course', 'student').filter(
                Q(certificate_id__iexact=stripped_id) | Q(registration_number__iexact=stripped_id)
            ).first()
        elif len(parts) == 5 and parts[0].upper() in ('RAS', 'CITI') and len(parts[4]) == 6:
            cert = Certificate.objects.select_related('course', 'student').filter(
                certificate_id__istartswith=f"{clean_id}-"
            ).first()
    if not cert:
        raise Http404("Certificate not found.")
    if cert.is_revoked:
        return HttpResponseForbidden("This certificate has been revoked by the issuing authority and cannot be downloaded.")

    pdf_bytes = generate_certificate_pdf(cert, request=request)
    filename = f"{cert.certificate_id}_{slugify(cert.student_name or 'student')}.pdf"
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


def certificate_debug_view(request):
    """
    DEBUG-only view for calibration and inspection of RAS certificates.
    Supports ?template=computer (default) and ?template=spoken_english.
    Supports ?format=pdf to download or preview the rendered PDF.
    """
    from django.conf import settings
    if not settings.DEBUG:
        raise Http404("Debug view only available when DEBUG=True")

    import datetime
    from courses.models import Course
    from .utils import format_period_wording

    tpl_type = request.GET.get('template', 'computer').lower()
    if tpl_type == 'spoken_english':
        dummy_course = Course(name="SPOKEN ENGLISH")
        dummy_cert = Certificate(
            certificate_id="RAS-2026-10-SP-100000-1002",
            student_name="SHIVAM PATEL",
            course=dummy_course,
            course_start_date=datetime.date(2026, 10, 1),
            course_end_date=datetime.date(2026, 10, 30),
            issue_date=datetime.date(2026, 11, 1),
            grade="A",
        )
    else:
        dummy_course = Course(name="ENGLISH TYPE")
        dummy_cert = Certificate(
            certificate_id="RAS-2024-06-TY-100000-1001",
            student_name="THAKOR YASH BALDEVJI",
            course=dummy_course,
            course_start_date=datetime.date(2024, 5, 4),
            course_end_date=datetime.date(2024, 6, 3),
            issue_date=datetime.date(2024, 6, 12),
            typing_speed_wpm=28,
            typing_speed_kph=6800,
            grade="A+",
        )

    if request.GET.get('format') == 'pdf':
        pdf_bytes = generate_certificate_pdf(dummy_cert, request=request)
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        filename = "ras_spoken_english_debug.pdf" if tpl_type == 'spoken_english' else "ras_computer_debug.pdf"
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response

    from_str, to_str, year_str = format_period_wording(
        dummy_cert.course_start_date,
        dummy_cert.course_end_date,
        dummy_cert.issue_date
    )
    verification_url = get_certificate_verify_url(dummy_cert, request=request)
    qr_data_uri = generate_qr_data_uri(verification_url)

    context = {
        'certificate': dummy_cert,
        'template_type': tpl_type,
        'from_str': from_str,
        'to_str': to_str,
        'year_str': year_str,
        'qr_data_uri': qr_data_uri,
        'verification_url': verification_url,
    }
    return render(request, 'dashboard/certificate_debug.html', context)
