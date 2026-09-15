import os
import subprocess
import sys

import requests
from PyQt6.QtCore import QThread, pyqtSignal

from core.version import __version__

_API_URL = "https://api.github.com/repos/duvan-cadavid/alertas_calendar/releases/latest"
_REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _parse(v: str) -> tuple:
    try:
        return tuple(int(x) for x in v.lstrip("v").split(".")[:3])
    except ValueError:
        return (0,)


def _read_version() -> str:
    """Lee core/version.py del disco en vez de usar el __version__ ya
    importado: tras un `git pull` ese archivo puede haber cambiado y el
    módulo en memoria sigue con el valor viejo hasta que la app reinicie."""
    try:
        with open(os.path.join(_REPO_DIR, 'core', 'version.py'), encoding='utf-8') as f:
            for line in f:
                if line.startswith('__version__'):
                    return line.split('=', 1)[1].strip().strip('"\'')
    except OSError:
        pass
    return __version__


class UpdateChecker(QThread):
    update_available = pyqtSignal(str, str)  # latest_version, html_url (Windows: instalador .exe)
    git_updated       = pyqtSignal(str)       # Linux: `git pull` trajo commits nuevos, version — hay que reiniciar
    check_done       = pyqtSignal()          # emitido siempre al terminar
    check_failed     = pyqtSignal(str)       # la verificación no se pudo completar (no es "no hay actualización")

    def run(self) -> None:
        # GitHub Releases only ships a Windows .exe. On Linux the app is
        # updated with `git pull` on its own checkout (see install.sh) — this
        # used to skip entirely and leave the "Actualizar" button doing
        # nothing at all. Now it runs the pull itself and reports back
        # whether new commits landed, instead of silently no-op'ing.
        if sys.platform != 'win32':
            self._run_git_pull()
            self.check_done.emit()
            return
        try:
            resp = requests.get(
                _API_URL,
                timeout=10,
                headers={"Accept": "application/vnd.github+json"},
            )
            if resp.status_code != 200:
                # Antes esto caía silenciosamente al "no hay actualización"
                # de más abajo — un cliente reportó "le doy Actualizar y no
                # encuentra la versión nueva" sin ningún error visible, y
                # resultó indistinguible de estar realmente al día. La causa
                # más probable en Windows es rate-limit de la API de GitHub
                # sin autenticar (60 req/hora por IP — se comparte entre
                # todos los que salen por la misma IP de oficina) u otro 4xx
                # de un proxy/firewall corporativo. Sea cual sea, se avisa en
                # vez de fingir que no hay nada nuevo.
                self.check_failed.emit(
                    f'GitHub respondió {resp.status_code} al buscar la última versión.'
                )
                return
            data = resp.json()
            latest_tag = data.get("tag_name", "")
            latest_ver = latest_tag.lstrip("v")
            if _parse(latest_ver) > _parse(__version__):
                assets = data.get("assets", [])
                exe = next((a for a in assets if a["name"].endswith(".exe")), None)
                download_url = exe["browser_download_url"] if exe else data.get("html_url", "")
                self.update_available.emit(latest_ver, download_url)
        except Exception as e:
            self.check_failed.emit(f'No se pudo verificar actualizaciones: {e}')
        finally:
            self.check_done.emit()

    def _run_git_pull(self) -> None:
        if not os.path.isdir(os.path.join(_REPO_DIR, '.git')):
            self.check_failed.emit('No se encontró el repositorio git de la app.')
            return
        try:
            before = subprocess.run(
                ['git', '-C', _REPO_DIR, 'rev-parse', 'HEAD'],
                capture_output=True, text=True, timeout=15,
            ).stdout.strip()
            pull = subprocess.run(
                ['git', '-C', _REPO_DIR, 'pull', '--ff-only'],
                capture_output=True, text=True, timeout=60,
            )
            if pull.returncode != 0:
                # Lo más probable: cambios locales sin commitear que chocan
                # con lo que trae el pull, o sin red. No se intenta resolver
                # solo — se avisa con el stderr de git tal cual.
                self.check_failed.emit(f'git pull falló: {(pull.stderr or pull.stdout).strip()[:200]}')
                return
            after = subprocess.run(
                ['git', '-C', _REPO_DIR, 'rev-parse', 'HEAD'],
                capture_output=True, text=True, timeout=15,
            ).stdout.strip()
            if after and after != before:
                self.git_updated.emit(_read_version())
        except subprocess.TimeoutExpired:
            self.check_failed.emit('git pull no respondió a tiempo (¿sin red?).')
        except Exception as e:
            self.check_failed.emit(f'No se pudo actualizar por git: {e}')
