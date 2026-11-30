# -*- coding: utf-8 -*-
"""Aplicación: une motor, historial, ventana, bandeja e IPC."""

from __future__ import annotations

import logging
import os
import sys

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from .engine import ErrorCopia, Motor  # noqa: E402
from .destinations import DialogoDestinos  # noqa: E402
from . import __version__  # noqa: E402
from .ipc import ServidorIpc  # noqa: E402
from .menu import (  # noqa: E402
    cambiar_idioma as guardar_idioma,
    formato,
    idioma_actual,
    texto,
)
from .sound import reproducir  # noqa: E402
from .logs import configurar_registro  # noqa: E402
from .store import Store  # noqa: E402
from .tray import Bandeja  # noqa: E402
from .util import (  # noqa: E402
    APP_ID,
    APP_NAME,
    ICONO_APP,
    icono_disponible,
    socket_path,
    uri_to_path,
)
from .watcher import Vigilante  # noqa: E402
from .window import VentanaCopias  # noqa: E402

log = logging.getLogger(__name__)

# Tope de copias recordadas para no repetir la alerta sonora. Al superarlo se
# descarta la más antigua: en la práctica nadie completa 500 copias en una
# sesión, pero así el conjunto tiene un tamaño máximo conocido.
TOPE_SONADAS = 500


class Aplicacion(Adw.Application):
    def __init__(self, *, application_id=APP_ID, db_ruta=None,
                 activar_bandeja=True, activar_ipc=True, iniciar_oculto=False):
        super().__init__(
            application_id=application_id, flags=Gio.ApplicationFlags.DEFAULT_FLAGS
        )
        self.db_ruta = db_ruta
        self.activar_bandeja = activar_bandeja
        self.activar_ipc = activar_ipc
        # Arranque pedido desde Nautilus: solo bandeja, sin ventana delante.
        self._iniciar_oculto = iniciar_oculto
        self.store = None
        self.motor = None
        self.ventana = None
        self.ipc = None
        self.bandeja = None
        self.vigilante = None
        # dict en vez de set: en Python 3.7+ conserva el orden de inserción,
        # así el más antiguo es `next(iter(...))` y se puede descartar en O(1)
        # sin que el conjunto crezca sin límite.
        self._sonadas: dict[int, None] = {}
        # Idempotencia del cierre: si la acción «Salir» se activa dos veces,
        # la segunda no vuelve a tocar recursos ya cerrados.
        self._saliendo = False

    # ------------------------------------------------------------------
    def do_startup(self):
        Adw.Application.do_startup(self)
        self.hold()  # la app sigue viva con la ventana oculta

        self.store = Store(self.db_ruta)
        self.motor = Motor(self.store)
        self.motor.agregar_oyente(self._cambio_en_hilo_motor)
        recuperadas = self.motor.cargar_historial()
        if recuperadas:
            log.info("%d copia(s) en pausa recuperadas del historial", len(recuperadas))

        # Reanuda sola las copias que quedaron a medias o fallaron por un
        # dispositivo ausente (nunca las que el usuario pausó a mano).
        self.vigilante = Vigilante(
            self.motor, lambda op: GLib.idle_add(self._aplicar_reanudacion, op.id)
        )
        self.vigilante.start()

        for nombre, metodo in (
            ("nueva", self.pedir_nueva_copia),
            ("ocultar", self.ocultar_ventana),
            ("idioma_es", lambda: self.cambiar_idioma("es")),
            ("idioma_en", lambda: self.cambiar_idioma("en")),
            ("acerca", self.acerca),
            ("salir", self.salir),
        ):
            accion = Gio.SimpleAction.new(nombre, None)
            accion.connect("activate", lambda _a, _p, m=metodo: m())
            self.add_action(accion)

        if self.activar_ipc:
            self.ipc = ServidorIpc(socket_path(), self._mensaje_ipc)
            self.ipc.start()
            log.info("IPC escuchando en %s", socket_path())

        if self.activar_bandeja:
            try:
                self.bandeja = Bandeja(
                    al_pulsar=self.alternar_ventana,
                    al_ocultar=self.alternar_ventana,
                    al_salir=self.salir,
                    al_idioma=self.cambiar_idioma,
                )
                self._visibilidad_cambiada()  # aún sin ventana: «Mostrar ventana»
            except Exception:
                # Sin bandeja la app sigue siendo útil (ventana + historial)
                log.exception("No se pudo crear el icono de bandeja")
                self.bandeja = None

    def do_activate(self, *_args):
        if self._iniciar_oculto:
            self._iniciar_oculto = False
            log.info("Arranque en bandeja (sin ventana)")
            return
        if self.ventana is None:
            self.ventana = VentanaCopias(self)
            self.ventana.connect("notify::visible", self._visibilidad_cambiada)
            self.ventana.sincronizar(self.motor.todas())
        log.debug("ventana mostrada")
        self.ventana.present()
        self._visibilidad_cambiada()

    # ------------------------------------------------------------------
    # copias
    # ------------------------------------------------------------------
    def crear_copia(self, origenes, destinos, mostrar=True, mover=False):
        """Crea una copia a una o varias carpetas de destino.

        Con varios destinos se lee el origen una sola vez y se escribe en todos
        a la vez. Con `mover=True` (un «Cortar» de Nautilus) los orígenes se
        borran cuando todos los destinos están completos. Se llama siempre desde
        el hilo principal.
        """
        if isinstance(destinos, str):
            destinos = [destinos]
        try:
            op = self.motor.crear(origenes, destinos, mover=mover)
        except ErrorCopia as exc:
            log.warning("No se pudo crear la copia: %s", exc)
            if self.ventana is not None:
                self.ventana.aviso(str(exc))
            return None
        log.info(
            "%s id=%s creada en la cola: %s -> %s",
            "Movimiento" if mover else "Copia",
            op.id,
            origenes,
            destinos,
        )
        if mostrar and self.ventana is None:
            self.do_activate()  # la tarea tiene que verse: se abre la ventana
        if self.ventana is not None:
            self.ventana.sincronizar(self.motor.todas())
            if mostrar:
                # Si estaba oculta se vuelve a mostrar; en Wayland el foco lo
                # decide el compositor, pero la ventana queda delante y visible.
                if not self.ventana.get_visible():
                    self.ventana.show()
                self.ventana.present()
                log.debug("ventana al frente para la copia %s", op.id)
        return op

    def pedir_nueva_copia(self):
        if self.ventana is None:
            self.do_activate()
        dialogo = Gtk.FileDialog(title=texto("dialogos.origen_titulo"))
        dialogo.open_multiple(self.ventana, None, self._origenes_elegidos)

    def _origenes_elegidos(self, dialogo, resultado, *_):
        try:
            lista = dialogo.open_multiple_finish(resultado)
        except GLib.Error:
            return  # cancelado por el usuario
        origenes = []
        for i in range(lista.get_n_items()):
            fichero = lista.get_item(i)
            ruta = fichero.get_path() if fichero is not None else None
            if ruta:
                origenes.append(ruta)
        if not origenes:
            return
        dialogo2 = Gtk.FileDialog(title=texto("dialogos.destino_titulo"))
        dialogo2.select_folder(
            self.ventana, None, lambda d, r, o=origenes: self._destino_elegido(o, d, r)
        )

    def _destino_elegido(self, origenes, dialogo, resultado, *_):
        try:
            carpeta = dialogo.select_folder_finish(resultado)
        except GLib.Error:
            return
        if carpeta is None or carpeta.get_path() is None:
            return
        # Mismo ciclo que «Pegar con Copiex N destinos» de Nautilus: la carpeta
        # elegida es el primer destino y desde ahí se añaden más o se empieza.
        DialogoDestinos(
            self.ventana, origenes, self.crear_copia, carpeta.get_path()
        ).present()

    # ------------------------------------------------------------------
    def _cambio_en_hilo_motor(self, op):
        """Se ejecuta en un hilo del motor: se traslada al hilo de GTK."""
        GLib.idle_add(self._aplicar_cambio, op)

    def _aplicar_cambio(self, op):
        # Una sola alerta por copia, y solo al completarse (requerimiento 9).
        # `_sonadas` está acotado: al superar TOPE_SONADAS se descarta la más
        # antigua, así que no crece sin límite durante sesiones largas.
        if op.estado == "done" and op.id not in self._sonadas:
            self._sonadas[op.id] = None
            if len(self._sonadas) > TOPE_SONADAS:
                del self._sonadas[next(iter(self._sonadas))]
            reproducir()
        if self.ventana is not None:
            self.ventana.actualizar(op)
        return False  # no volver a invocar

    # ------------------------------------------------------------------
    # IPC con la extensión de Nautilus (se ejecuta en el hilo del socket)
    # ------------------------------------------------------------------
    def _mensaje_ipc(self, mensaje):
        comando = mensaje.get("cmd")
        if comando == "log":
            # La extensión de Nautilus no tiene dónde escribir: sus trazas se
            # recogen aquí para que todo quede en el mismo copiex.log.
            # La local se llama `texto_log` (no `texto`) para no sombrear la
            # función `texto` importada arriba; de lo contrario, la rama `copy`
            # caería en UnboundLocalError al construir el mensaje de error.
            texto_log = str(mensaje.get("texto") or "").strip()[:1000]
            if texto_log:
                log.info("Nautilus: %s", texto_log)
            return {"ok": True}
        log.debug("IPC: %s", mensaje)
        if comando == "ping":
            return {"ok": True, "pid": os.getpid()}
        if comando == "show":
            GLib.idle_add(self.mostrar_ventana)
            return {"ok": True}
        if comando == "copy":
            log.info("Petición de copia desde Nautilus: %s", mensaje.get("sources"))
            try:
                origenes = [uri_to_path(u) for u in (mensaje.get("sources") or [])]
                uris_destino = mensaje.get("dests") or [mensaje.get("dest") or ""]
                destinos = [uri_to_path(u) for u in uris_destino if u]
                mover = bool(mensaje.get("move"))
                if not origenes:
                    raise ValueError(texto("errores.no_origenes"))
                if not destinos:
                    raise ValueError(texto("errores.no_destinos"))
                for origen in origenes:
                    if not os.path.exists(origen):
                        raise ValueError(
                            formato("errores.no_existe", ruta=origen)
                        )
                for destino in destinos:
                    if not os.path.isdir(destino):
                        raise ValueError(
                            formato("errores.destino_no_carpeta", ruta=destino)
                        )
            except Exception as exc:  # respuesta de error a la extensión
                log.warning("IPC copy rechazado: %s", exc)
                return {"ok": False, "error": str(exc)}
            GLib.idle_add(self._crear_copia_desde_ipc, origenes, destinos, mover)
            return {"ok": True}
        return {
            "ok": False,
            "error": formato("errores.comando_desconocido", comando=comando),
        }

    def _crear_copia_desde_ipc(self, origenes, destinos, mover=False):
        """Crea la copia pedida por la extensión. Devuelve False porque
        GLib.idle_add repetiría la llamada mientras el callback sea verdadero."""
        self.crear_copia(origenes, destinos, mover=mover)
        return False

    # ------------------------------------------------------------------
    # reanudación automática
    # ------------------------------------------------------------------
    def _aplicar_reanudacion(self, op_id):
        """Reanuda en el hilo de GTK la copia que pide el vigilante."""
        if self.motor.reanudar(op_id):
            log.info("Copia %s reanudada automáticamente", op_id)
            if self.ventana is not None:
                self.ventana.sincronizar(self.motor.todas())
        return False

    # ------------------------------------------------------------------
    # ventana y bandeja
    # ------------------------------------------------------------------
    def mostrar_ventana(self):
        self.do_activate()
        return False

    def ocultar_ventana(self, *_args):
        if self.ventana is not None:
            self.ventana.hide()
        return False

    def acerca(self, *_args):
        """«Acerca de»: descripción corta y versión (requerimiento 10)."""
        dialogo = Adw.AboutDialog(
            application_name=APP_NAME,
            application_icon=icono_disponible(ICONO_APP),
            version=__version__,
            comments=texto("aplicacion.descripcion"),
        )
        dialogo.present(self.ventana)
        log.debug("mostrado «Acerca de» (versión %s)", __version__)

    def cambiar_idioma(self, codigo):
        """Cambia los textos de toda la aplicación y lo guarda para Nautilus."""
        codigo = (codigo or "").strip().lower()
        if codigo not in ("es", "en") or codigo == idioma_actual():
            return False
        if not guardar_idioma(codigo):
            return False
        # Cerrar y reconstruir la ventana desde el callback del menú puede
        # reentrar en GTK; se deja para el siguiente ciclo del bucle principal.
        GLib.idle_add(self._aplicar_cambio_idioma, codigo)
        return False

    def _aplicar_cambio_idioma(self, codigo):
        if self.bandeja is not None:
            self._visibilidad_cambiada()
            self.bandeja.refrescar()
        if self.ventana is not None:
            visible = self.ventana.get_visible()
            ventana = self.ventana
            self.ventana = None
            # También se descarta si estaba oculta: al volver a abrirla debe
            # nacer con los textos nuevos, no con los de la sesión anterior.
            ventana.destroy()
            if visible:
                self.do_activate()
        log.info("textos de la interfaz cambiados a %s", codigo)
        return False

    def alternar_ventana(self):
        if self.ventana is None or not self.ventana.get_visible():
            self.mostrar_ventana()
        else:
            self.ocultar_ventana()

    def _visibilidad_cambiada(self, *_args):
        # Sin ventana creada (arranque en bandeja) la opción correcta es
        # «Mostrar ventana»: la ventana no existe, así que no hay nada que ocultar.
        if self.bandeja is None:
            return
        visible = self.ventana is not None and self.ventana.get_visible()
        self.bandeja.cambiar_etiqueta(
            texto("menu.ocultar") if visible else texto("menu.mostrar")
        )

    # ------------------------------------------------------------------
    def salir(self, *_args):
        # Idempotente: la acción «Salir» puede activarse más de una vez en el
        # mismo cierre. La primera limpieza es la buena; las siguientes salen.
        if self._saliendo:
            return False
        self._saliendo = True
        log.info("Saliendo: se pausan las copias en curso")
        try:
            if self.vigilante is not None:
                self.vigilante.detener()
            if self.motor is not None:
                self.motor.apagar(2.0)
            if self.ipc is not None:
                self.ipc.cerrar()
            if self.bandeja is not None:
                self.bandeja.destruir()
                # La bandeja ya desregistró sus objetos D-Bus; se suelta la
                # referencia para que _visibilidad_cambiada() salga por su
                # guarda `if self.bandeja is None: return` cuando GTK destruya
                # la ventana y emita notify::visible. Sin esto, cambiar_etiqueta
                # intentaría emit_signal sobre un path D-Bus ya inexistente y
                # dejaría una traza en el log al cerrar.
                self.bandeja = None
            if self.store is not None:
                self.store.cerrar()
        finally:
            self.quit()
        return False


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv)
    iniciar_oculto = "--bandeja" in argv
    argv = [a for a in argv if a != "--bandeja"]
    # Un único copiex.log en DEBUG con una semana de historial: es el fichero
    # que hay que enviar si algo va mal (poda y tamaño se cuidan en logs.py).
    try:
        ruta_log = configurar_registro()
    except Exception:  # sin registro se sigue funcionando igual
        logging.getLogger(__name__).warning("No se pudo abrir el registro en disco")
        ruta_log = "(sin fichero)"
    log.info(
        "Copiex %s arranca (pid %s, %s) — registro en %s",
        __version__,
        os.getpid(),
        "bandeja" if iniciar_oculto else "ventana",
        ruta_log,
    )
    app = Aplicacion(iniciar_oculto=iniciar_oculto)
    return app.run(argv or sys.argv)
