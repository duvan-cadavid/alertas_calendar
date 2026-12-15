"""Crea el PQR de la reunión (crm_s.requestscomplaints) y adjunta la grabación.

Sigue las instrucciones del proyecto hermano base_sofisis
(.claude/skills/requerimiento/create_pqr.py y
support_chat_s/data/docs/api-escritura-registros.md) para escribir en el ERP
de producción vía su API v1:

- El PQR SIEMPRE se crea en el tenant 6155 / ``company`` 56529
  (GOUJANA SOFTWARE ERP SAS), sin importar en qué compañía esté la sesión del
  token del profesional — de ahí el ``?_company=56529`` explícito en cada
  llamada y el ``"company": 56529`` repetido en el body (gotchas 1 y 2 del
  script hermano).
- ``date``/``end_date`` van explícitos: el default del modelo es un datetime,
  y la API rechaza eso donde espera un date (gotcha 3).
- Autenticación por header ``X-Api-Token`` (gotcha 4), el mismo token que ya
  usa GoujanaClient para leer la agenda del profesional.
- El adjunto de la grabación va como comentario sobre el PQR, no en el propio
  registro: los adjuntos de este ERP son ``django_comments.Comment`` con un
  campo ``image`` (ver app_s/services/health/video_consultation/services/
  consent.py del proyecto hermano) — la API expone ese modelo en
  ``/api/v1/django_comments/comment/`` y resuelve el ``content_type`` a partir
  de ``content_type_app_label``/``content_type_model`` para no tener que
  conocer el pk interno del ContentType.
"""
import logging
import os

import requests

_log = logging.getLogger('recorder')


COMPANY = 56529          # GOUJANA SOFTWARE ERP SAS (tenant 6155). Nunca 10852.
BRANCH = 1640             # Cabañas
CONCEPT_ACTA_REUNION = 62      # crm_s.Concept "Acta de reunión"
CONCEPT_SOPORTE_TECNICO = 63   # crm_s.Concept "Soporte técnico Alertas" (reportes de bug de la app)
PRIORITY_MEDIA = '2'
PRIORITY_ALTA = '3'
STATE_EN_PROCESO = '2'   # "En proceso" — para lo que aún necesita revisión
STATE_CLOSED = '4'       # "Caso cerrado con éxito"

# Cliente al que se asignan los reportes de error de la app misma (no son de
# un cliente de un profesional, son bugs de Alertas — ver core/bug_report.py):
# Duván Cadavid, el mismo customer ya usado para probar el flujo de PQR.
BUG_REPORT_CUSTOMER = 79442

_PQR_ENDPOINT = '/api/v1/crm_s/requestscomplaints/'
_COMMENT_ENDPOINT = '/api/v1/django_comments/comment/'


def _raise_for_status(resp: requests.Response, what: str) -> None:
    """Like ``raise_for_status`` but keeps the HTTP status and the start of the
    body in the message (and in recorder.log), so a failed PQR is diagnosable."""
    if resp.ok:
        return
    body = (resp.text or '')[:300].replace('\n', ' ')
    _log.error('PQR: %s failed: HTTP %s %s', what, resp.status_code, body)
    raise requests.HTTPError(f'{what}: HTTP {resp.status_code} {body}', response=resp)


class PQRClient:
    """Cliente mínimo para crear el PQR y su comentario con adjunto.

    Usa el token del profesional (``Config.api_token``) — ya verificado que
    puede leer/escribir en company 56529 vía ``?_company`` aunque su sesión
    por defecto sea otra compañía.
    """

    def __init__(self, server_url: str, api_token: str):
        self.server_url = server_url.rstrip('/')
        self._session = requests.Session()
        self._session.headers.update({'X-Api-Token': api_token})
        self._session.verify = False
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def create_pqr(self, customer_id: int, title: str, description_html: str,
                    concept: int = CONCEPT_ACTA_REUNION, priority: str = PRIORITY_MEDIA,
                    state: str = STATE_CLOSED, causing_by: int = None) -> int:
        """Crea el PQR y devuelve su id.

        ``causing_by`` ("Causado por" en crm_s.RequestsComplaints) es el
        responsable del PQR — el campo que dispara el correo de notificación
        cuando el ticket cambia (ver crm_s/admin.py,
        send_email_to_causing_by_on_change_ticket). Para las actas de
        reunión que crea esta app, el responsable es el dueño del calendario
        (el asesor que grabó), no el cliente."""
        from datetime import date
        today = date.today().isoformat()
        payload = {
            'company': COMPANY,          # gotcha 2
            'customer': customer_id,
            'branch': BRANCH,
            'concept': concept,
            'priority': priority,
            'state': state,
            'date': today,               # gotcha 3
            'end_date': today,
            'title': title,
            'description': description_html,
        }
        if causing_by:
            payload['causing_by'] = causing_by
        url = f'{self.server_url}{_PQR_ENDPOINT}?_company={COMPANY}'  # gotcha 1
        resp = self._session.post(url, json=payload, timeout=60)
        _raise_for_status(resp, 'create PQR')
        return resp.json()['id']

    def add_comment(self, pqr_id: int, text: str, attach_path: str = None) -> None:
        """Agrega un comentario al PQR, opcionalmente con un archivo adjunto.

        ``attach_path`` va como multipart en el campo ``image`` (el nombre que
        usa el modelo Comment de este ERP para cualquier tipo de adjunto, no
        solo imágenes — ver el docstring del módulo). ``content_type_model``
        debe ser el del modelo CONCRETO (nunca el de un proxy: un adjunto bajo
        el ContentType de un proxy se crea sin error pero queda huérfano, no
        aparece nunca en la ficha — gotcha verificado en
        .claude/skills/causador_de_bancos_duvan_y_whatsapp/SKILL.md §3.2 del
        proyecto hermano). ``RequestsComplaints`` no es proxy de nada
        (verificado: ``_meta.proxy is False``), así que ``crm_s`` /
        ``requestscomplaints`` es correcto tal cual.
        """
        url = f'{self.server_url}{_COMMENT_ENDPOINT}?_company={COMPANY}'
        data = {
            'content_type_app_label': 'crm_s',
            'content_type_model': 'requestscomplaints',
            'object_pk': str(pqr_id),
            'comment': text,
            'is_public': 'True',
        }
        if attach_path and os.path.exists(attach_path):
            # Long meetings mean big recordings: scale the upload timeout with
            # the file size (>= 10 min, ~20 s per MB) instead of a fixed 600 s.
            size_mb = os.path.getsize(attach_path) / (1024 * 1024)
            timeout = max(600, int(size_mb * 20))
            _log.info('PQR: uploading attachment %s (%.1f MB, timeout %ss)',
                      attach_path, size_mb, timeout)
            with open(attach_path, 'rb') as f:
                files = {'image': (os.path.basename(attach_path), f)}
                resp = self._session.post(url, data=data, files=files, timeout=timeout)
        else:
            if attach_path:
                _log.warning('PQR: attachment not found, comment sent without it: %s', attach_path)
            resp = self._session.post(url, data=data, timeout=60)
        _raise_for_status(resp, 'add comment')


def summary_to_html(summary_text: str) -> str:
    """Convierte el resumen (markdown con ##, **, listas) a HTML para la descripción."""
    try:
        import markdown
        return markdown.markdown(summary_text, extensions=['nl2br'])
    except ImportError:
        return _plain_text_to_html(summary_text)


def transcript_to_html(transcript_text: str) -> str:
    """Envuelve la transcripción (texto plano con timestamps) en HTML simple."""
    return '<h2>Transcripción completa</h2>\n' + _plain_text_to_html(transcript_text)


def _plain_text_to_html(text: str) -> str:
    from html import escape
    paragraphs = [p.strip() for p in (text or '').split('\n') if p.strip()]
    return '\n'.join(f'<p>{escape(p)}</p>' for p in paragraphs) or '<p>(vacío)</p>'


def build_pqr_description(summary_text: str, transcript_text: str) -> str:
    """Primera parte: resumen en HTML. Segunda parte: transcripción en HTML."""
    return summary_to_html(summary_text) + '\n<hr />\n' + transcript_to_html(transcript_text)
