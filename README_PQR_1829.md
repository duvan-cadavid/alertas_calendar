# PQR 1829 — «Finalizar» no genera el acta y «continúa grabando» (v1.5.32)

## Evidencia disponible
Solo un video de celular (no disponible) y un `recorder.log` con una grabación de 3 s
que terminó bien (`rc=0 stopping=True`). La causa exacta del caso real NO se pudo
confirmar; se investigaron y reprodujeron hipótesis con dobles.

## Hipótesis y veredicto
| # | Hipótesis | Veredicto |
|---|-----------|-----------|
| H1 | `_watch_mute` (comando `c` por stdin) hace que FFmpeg ignore la `q` de stop | **Descartada** con FFmpeg 6.1.1 real: línea `c...\n` completa + `q` (inmediata, 0.5 s, dos comandos) sale en <0.7 s. Solo se traga la `q` si la línea `c` llega SIN `\n` (FFmpeg sigue leyendo hasta el salto de línea). El código escribe línea completa en un solo `write` bajo `_stdin_lock`, así que no ocurre. No verificado contra FFmpeg 9.0.2 de Windows. |
| H2 | ⏹ en estado `pausing` antes de que llegue el `done` encolado: `stop()` llamaba `_finish()` sin el último segmento (y luego un 2.º `_finish()` con `_tmp=None`) | **Reproducida y corregida** (se perdía la grabación o error «No se grabó ningún segmento» / `'NoneType' has no attribute 'name'`). |
| H3 | FFmpeg muere solo (rc≠0/255, sin stop): no se emitía ninguna señal, estado `recording` para siempre | **Reproducida y corregida.** |
| H4 | Error de segmento estando en `stopping`/`recording`: la señal `error` solo cerraba la UI, el estado quedaba `stopping` y `start()` se ignoraba para siempre | **Reproducida y corregida** (`_on_segment_error`; conserva segmentos previos si los hay). |
| H5 | ⏹ antes de que el hilo haya creado el proceso FFmpeg (`_proc is None`): la `q` se perdía y FFmpeg grababa indefinidamente | **Reproducida y corregida** (el hilo envía la `q` tras el `Popen` si `_stopping`). |
| H6 | Sin feedback al pulsar ⏹: `stop()` bloquea la UI hasta 30 s, el reloj se congelaba mostrando «● GRABANDO», el borde seguía, la ventana principal oculta durante transcripción/resumen | **Confirmada por lectura de código** (explica la percepción «continúa grabando / no genera acta»); corregida con `RecordingIndicator.set_stopping()` (texto «FINALIZANDO…», botones deshabilitados, repaint previo al bloqueo), guard de doble clic y `self.show()` en `_on_rec_finished`. Probada solo offscreen. |

## Cambios
- `core/recorder.py`: `_SegmentThread.run` (señal de error si FFmpeg muere solo; `q` tardía si `stop()` llegó antes del `Popen`), `ScreenRecorder.stop` (en `pausing` no finaliza directo), `_on_segment_error` nuevo, `_finish` idempotente (`_finishing`). No se tocó `_SegmentThread.stop()` (lo rehace PQR 1363).
- `ui/recording_indicator.py`: `set_stopping()`.
- `ui/recorder_window.py`: `_on_indicator_stop` (guard + feedback), `_on_rec_finished` (`self.show()`).
- `tests/test_recorder_stop_state.py`: 12 pruebas con Popen/stdin falsos (sin FFmpeg ni producción). Con el código anterior fallan 7; con el arreglo pasan las 12.

## Pruebas
`QT_QPA_PLATFORM=offscreen python -m unittest tests.test_recorder_stop_state -v` (requiere PyQt6). `py_compile` OK.

## Pendiente
- QA en Windows real (UI, dshow, FFmpeg 9.0.2, cabeza Logi USB): no posible aquí.
- La causa del caso reportado no está confirmada; si reaparece, `recorder.log` ahora registra «stop() arrived before FFmpeg was spawned», «Segment error in state=…», «FFmpeg exited unexpectedly» y «_finish() called twice». Pedir el log completo de esa reunión.
- Desincronización menor no tocada: el botón pausa del indicador alterna su estado antes de que el recorder responda (si está `pausing`/`stopping`, `resume()` se ignora).

## Actualización: causa raíz confirmada con el log completo adjunto al PQR

El `recorder.log` completo sí estaba adjunto al PQR (la descripción solo traía la cola). En él:

- `10:00:28` — «Recording start» de la reunión real. **Nunca** aparece su «FFmpeg segment finished».
- `10:44:42` — se vuelve a cargar la lista de pantallas (se construyó una ventana de grabación nueva).
- `10:44:45` — segundo «Recording start»; termina a los 3 s con `rc=0 stopping=True` (74 KiB de video).

Mientras se graba, `RecorderWindow` está **oculta** (`_on_rec_started` → `hide()`). `TrayApp.show_recorder()` solo
comprobaba `isVisible()`, así que al pulsar «Grabar» creaba una `RecorderWindow` nueva con su propio `ScreenRecorder`
y soltaba la referencia a la anterior: su botón ⏹ quedaba sin efecto y su FFmpeg seguía grabando en segundo plano
(«continúa grabando», sin acta).

Corrección: `show_recorder()` ahora detecta una grabación en curso (`RecorderWindow.is_recording()`) y solo trae al
frente los controles flotantes (`focus_recording()`); también tolera un objeto Qt ya eliminado. Prueba:
`tests/test_logs_and_tray.py`.

## Logs en los reportes de problemas

- El reporte adjunta **todos** los logs completos, un comentario por archivo: `recorder.log` (+ `.1`, `.2` rotados) y `crash.log`.
  Un adjunto que falle no tumba el reporte ya creado.
- La descripción trae ahora 20.000 caracteres de cola (antes 6.000 / 4.000).
- `recorder.log` rota a 20 MB (2 respaldos) y las líneas de progreso de FFmpeg se muestrean al registrarlas: el log real
  de una reunión de 21 min pasó de 68 MB a ~2 MB sin perder la tendencia `speed=`/`fps=`.
- Se corrigió el `RuntimeError: DashboardWindow has been deleted` que se repetía en `crash.log` tras cada alerta.
