"""Integración del plugin LDV Radioenlaces.

La experiencia principal es un único panel de trabajo. Los algoritmos Processing
se conservan como interfaz avanzada y para automatización/modelos.
"""

from __future__ import annotations

from pathlib import Path

import processing
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QAction
from qgis.core import QgsApplication

from .provider import LDVProcessingProvider
from .ui.workbench import LDVWorkbench


class LDVRadioPlugin:
    MENU = "&LDV Radioenlaces"

    def __init__(self, iface):
        self.iface = iface
        self.provider = None
        self.toolbar = None
        self.action_workbench = None
        self.action_mass_advanced = None
        self.action_profile_advanced = None
        self.workbench = None
        icons = Path(__file__).resolve().parent / "icons"
        self.icon_mass_path = str(icons / "analysis.svg")
        self.icon_profile_path = str(icons / "profile.svg")

    def initProcessing(self):
        self.provider = LDVProcessingProvider()
        QgsApplication.processingRegistry().addProvider(self.provider)

    def initGui(self):
        self.initProcessing()
        self.toolbar = self.iface.addToolBar("LDV Radioenlaces")
        self.toolbar.setObjectName("LDVRadioenlacesToolbar")

        self.action_workbench = QAction(
            QIcon(self.icon_mass_path), "LDV Radioenlaces…", self.iface.mainWindow()
        )
        self.action_workbench.setObjectName("LDVWorkbench")
        self.action_workbench.setStatusTip(
            "Abrir el flujo integrado Analizar → Resultados → Perfil"
        )
        self.action_workbench.triggered.connect(self.open_workbench)
        self.iface.addPluginToMenu(self.MENU, self.action_workbench)
        self.toolbar.addAction(self.action_workbench)

        # Accesos avanzados: se mantienen para usuarios de Processing, scripts
        # y depuración, pero no son el flujo principal del complemento.
        self.action_mass_advanced = QAction(
            QIcon(self.icon_mass_path), "Análisis masivo (Processing)…",
            self.iface.mainWindow(),
        )
        self.action_mass_advanced.triggered.connect(
            lambda: processing.execAlgorithmDialog("ldv:analizar_enlaces_masivos", {})
        )
        self.iface.addPluginToMenu(self.MENU, self.action_mass_advanced)

        self.action_profile_advanced = QAction(
            QIcon(self.icon_profile_path), "Perfiles por escenarios (Processing)…",
            self.iface.mainWindow(),
        )
        self.action_profile_advanced.triggered.connect(
            lambda: processing.execAlgorithmDialog("ldv:generar_perfil_enlace", {})
        )
        self.iface.addPluginToMenu(self.MENU, self.action_profile_advanced)

    def open_workbench(self):
        if self.workbench is None:
            self.workbench = LDVWorkbench(self.iface, self.iface.mainWindow())
            self.iface.addDockWidget(Qt.RightDockWidgetArea, self.workbench)
        self.workbench.refresh_layers()
        self.workbench.show()
        self.workbench.raise_()

    def unload(self):
        for action in (
            self.action_workbench,
            self.action_mass_advanced,
            self.action_profile_advanced,
        ):
            if action is not None:
                self.iface.removePluginMenu(self.MENU, action)
                try:
                    self.iface.removeToolBarIcon(action)
                except Exception:
                    pass
        if self.workbench is not None:
            self.workbench.close()
            self.workbench.deleteLater()
            self.workbench = None
        if self.toolbar is not None:
            self.toolbar.deleteLater()
            self.toolbar = None
        if self.provider is not None:
            QgsApplication.processingRegistry().removeProvider(self.provider)
            self.provider = None
