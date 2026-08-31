"""Proveedor de algoritmos Processing del plugin LDV."""

from pathlib import Path

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from .algorithms.mass_analysis import AnalizarEnlacesMasivosAlgorithm
from .algorithms.profile_link import GenerarPerfilEnlaceAlgorithm


class LDVProcessingProvider(QgsProcessingProvider):
    def loadAlgorithms(self):
        self.addAlgorithm(AnalizarEnlacesMasivosAlgorithm())
        self.addAlgorithm(GenerarPerfilEnlaceAlgorithm())

    def id(self):
        return "ldv"

    def name(self):
        return "LDV - Radioenlaces"

    def longName(self):
        return self.name()

    def icon(self):
        return QIcon(
            str(Path(__file__).resolve().parent / "icons" / "analysis.svg")
        )
