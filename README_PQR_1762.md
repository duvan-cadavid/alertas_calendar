# PQR 1762 — La reunión no generó el PQR/acta automáticamente (v1.5.32)

## Síntoma
Reunión del 26/11 (20 min, FFmpeg cerró bien) no creó el PQR; el usuario lo guardó a mano.
El recorder.log del reporte termina en el cierre de FFmpeg: no había ninguna línea de
transcripción, resumen ni PQR, por lo que no se puede saber qué paso falló.

## Causa raíz (verificada en el código; el paso exacto que falló en esa reunión NO se pudo confirmar)
1. `_create_pqr()` solo se invocaba desde `_on_sum_done`. Si la transcripción o el resumen
   fallaban (Groq 401/429, timeout de extracción de audio de 120 s, etc.), `_on_trans_error` y
   `_on_sum_error` no creaban PQR ni ofrecían reintento: la reunión quedaba sin acta.
2. Ningún paso de transcripción/resumen/PQR escribía en recorder.log (diagnóstico imposible).
3. `_selected_customer`, `_pqr_pending`, `_pqr_id`, `_results_win` no se reiniciaban entre
   grabaciones (la 2ª reunión podía ir al cliente anterior o actualizar la ventana vieja).
4. Si el PQR se creaba pero la subida de la grabación fallaba, se perdía el id: no había forma
   de reintentar sin duplicar.
5. Extracción de audio con `timeout=120` fijo: insuficiente para reuniones largas / discos lentos.

## Cambios
- `ui/recorder_window.py`: logs en recorder.log de cada paso (grabación terminada, transcripción,
  resumen, PQR: inicio/fin/error con tipo de excepción); `_on_trans_error` y `_on_sum_error` ahora
  llaman a `_create_pqr()`, que crea el PQR igualmente (estado "En proceso", prioridad alta, título
  "(incompleta)", aviso del error, grabación adjunta); `_reset_meeting_state()` al iniciar cada
  grabación (el cliente elegido ANTES de la primera grabación se conserva; se limpia solo tras una
  reunión terminada); `_PQRCreationThread` conserva el id del PQR creado para que "Reintentar"
  solo reenvíe el adjunto; mensaje de fallo incluye la ruta de la grabación.
- `ui/recording_results.py`: botón "Reintentar crear el PQR" (visible solo si falló).
- `core/pqr_client.py`: errores HTTP con código y cuerpo (y en el log); timeout de subida
  proporcional al tamaño (mín. 600 s, ~20 s/MB); aviso en log si falta el adjunto.
- `core/transcriber.py`: timeout de extracción = max(300 s, ~3 s/MB); troceo 60→180 s; logs;
  mensaje claro para `TimeoutExpired`.
- `core/summarizer.py`: log del error con tipo de excepción.

## Pruebas
- `python -m py_compile` de `ui/` y `core/`: OK.
- Prueba con dobles en memoria (PyQt6 y PQRClient simulados, sin tocar producción): transcripción
  fallida -> PQR incompleto con estado 2; fallo de subida -> id parcial conservado y reintento solo
  reenvía el comentario (sin PQR duplicado); resumen fallido -> PQR con la transcripción; ruta sana
  sin overrides; sin cliente -> queda pendiente; reinicio de estado entre reuniones. Todo OK.
- PENDIENTE de verificar en Windows con la UI real (no es posible aquí): botón de reintento,
  ventana de resultados en la 2ª grabación, reinicio del selector de cita/cliente, reunión larga.
