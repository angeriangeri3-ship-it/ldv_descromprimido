"""Punto de entrada del plugin QGIS."""


def classFactory(iface):
    from .plugin import LDVRadioPlugin

    return LDVRadioPlugin(iface)
