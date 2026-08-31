"""Panel de trabajo integrado para LDV Radioenlaces.

La interfaz unifica el flujo operativo (analizar -> revisar -> perfilar) pero
mantiene separados los motores de cálculo masivo y de perfiles detallados.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Optional, Sequence

from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QDesktopServices, QPixmap
from qgis.PyQt.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
    QAbstractItemView,
    QHeaderView,
)
from qgis.core import (
    Qgis,
    QgsFeatureRequest,
    QgsProject,
    QgsRasterLayer,
    QgsVectorLayer,
    QgsWkbTypes,
)

from ..core.ldv_core import (
    ConfiguracionLDV,
    ConfiguracionPerfiles,
    combinacion_admisible_desde_frontera,
    ejecutar_lote,
    ejecutar_perfiles_seleccionados,
)


class LDVWorkbench(QDockWidget):
    """Interfaz principal de LDV.

    No duplica los algoritmos: los orquesta. El análisis masivo continúa
    escribiendo una sola geometría por enlace y los perfiles se reconstruyen
    únicamente bajo demanda.
    """

    MAX_FILAS_TABLA = 5000

    def __init__(self, iface, parent=None):
        super().__init__("LDV Radioenlaces", parent or iface.mainWindow())
        self.iface = iface
        self.setObjectName("LDVRadioenlacesWorkbench")
        self.setMinimumWidth(520)
        self.resize(720, 760)
        self._profile_layer_id: Optional[str] = None
        self._profile_fid: Optional[int] = None
        self._last_png: Optional[str] = None
        self._last_output_folder: Optional[str] = None
        self._build_ui()
        self.refresh_layers()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QWidget(self)
        layout = QVBoxLayout(root)
        self.tabs = QTabWidget(root)
        self.tabs.addTab(self._build_analysis_tab(), "1. Analizar")
        self.tabs.addTab(self._build_results_tab(), "2. Resultados")
        self.tabs.addTab(self._build_profile_tab(), "3. Perfil")
        layout.addWidget(self.tabs)
        self.setWidget(root)

    @staticmethod
    def _spin(minimo, maximo, valor, decimales=3, paso=1.0):
        w = QDoubleSpinBox()
        w.setRange(minimo, maximo)
        w.setDecimals(decimales)
        w.setSingleStep(paso)
        w.setValue(valor)
        w.setKeyboardTracking(False)
        return w

    def _build_analysis_tab(self):
        tab = QWidget()
        outer = QVBoxLayout(tab)

        nota = QLabel(
            "<b>Alcance:</b> preingeniería geométrica LoS/Fresnel sobre un único "
            "modelo de elevación. Use una superficie que represente los obstáculos "
            "que desea evaluar. El resultado corresponde a la frecuencia, al "
            "despejamiento y al factor k seleccionados; no sustituye un path survey "
            "ni un cálculo integral de disponibilidad."
        )
        nota.setWordWrap(True)
        outer.addWidget(nota)

        entradas = QGroupBox("Datos de entrada")
        form = QFormLayout(entradas)
        self.dem_combo = QComboBox()
        self.origin_combo = QComboBox()
        self.dest_combo = QComboBox()
        self.id_o_combo = QComboBox()
        self.name_o_combo = QComboBox()
        self.id_d_combo = QComboBox()
        self.name_d_combo = QComboBox()
        refresh = QPushButton("Actualizar capas")
        refresh.clicked.connect(self.refresh_layers)
        form.addRow("Modelo de elevación:", self.dem_combo)
        form.addRow("Puntos de origen:", self.origin_combo)
        form.addRow("ID de origen:", self.id_o_combo)
        form.addRow("Nombre de origen:", self.name_o_combo)
        form.addRow("Puntos de destino:", self.dest_combo)
        form.addRow("ID de destino:", self.id_d_combo)
        form.addRow("Nombre de destino:", self.name_d_combo)
        form.addRow("", refresh)
        self.only_selected = QCheckBox("Usar solo entidades seleccionadas, si existen")
        self.same_set = QCheckBox("Origen y destino representan el mismo conjunto lógico")
        form.addRow("", self.only_selected)
        form.addRow("", self.same_set)
        outer.addWidget(entradas)

        radio = QGroupBox("Criterio radio-geométrico")
        rf = QFormLayout(radio)
        self.distance_km = self._spin(0.001, 10000.0, 30.0, 3, 1.0)
        self.frequency_mhz = self._spin(0.001, 300000.0, 7000.0, 3, 100.0)
        self.clearance_pc = self._spin(0.0, 500.0, 100.0, 1, 5.0)
        self.curvature_check = QCheckBox("Aplicar radio terrestre efectivo k·R")
        self.curvature_check.setChecked(True)
        self.k_factor = self._spin(0.001, 1000.0, 4.0 / 3.0, 4, 0.05)
        rf.addRow("Distancia máxima (km):", self.distance_km)
        rf.addRow("Frecuencia de evaluación (MHz):", self.frequency_mhz)
        rf.addRow("Despejamiento requerido (% de F1):", self.clearance_pc)
        rf.addRow("", self.curvature_check)
        rf.addRow("Factor k:", self.k_factor)
        k_help = QLabel(
            "k=1 usa el radio terrestre real; k≈1.333 representa la condición "
            "estándar de radio terrestre efectivo. Un k finito no significa Tierra plana."
        )
        k_help.setWordWrap(True)
        rf.addRow("", k_help)
        self.curvature_check.toggled.connect(self.k_factor.setEnabled)
        outer.addWidget(radio)

        alturas = QGroupBox("Alturas sobre la superficie del modelo")
        hg = QGridLayout(alturas)
        hg.addWidget(QLabel(""), 0, 0)
        hg.addWidget(QLabel("Origen"), 0, 1)
        hg.addWidget(QLabel("Destino"), 0, 2)
        self.ho_min = self._spin(0.0, 10000.0, 10.0, 2, 1.0)
        self.ho_max = self._spin(0.0, 10000.0, 30.0, 2, 1.0)
        self.ho_step = self._spin(0.001, 10000.0, 10.0, 2, 1.0)
        self.hd_min = self._spin(0.0, 10000.0, 10.0, 2, 1.0)
        self.hd_max = self._spin(0.0, 10000.0, 30.0, 2, 1.0)
        self.hd_step = self._spin(0.001, 10000.0, 10.0, 2, 1.0)
        for row, label, wo, wd in (
            (1, "Desde (m):", self.ho_min, self.hd_min),
            (2, "Hasta (m):", self.ho_max, self.hd_max),
            (3, "Paso (m):", self.ho_step, self.hd_step),
        ):
            hg.addWidget(QLabel(label), row, 0)
            hg.addWidget(wo, row, 1)
            hg.addWidget(wd, row, 2)
        self.ho_custom = QLineEdit()
        self.hd_custom = QLineEdit()
        self.ho_custom.setPlaceholderText("opcional: 10,15,22.5,30")
        self.hd_custom.setPlaceholderText("opcional: 10,15,22.5,30")
        hg.addWidget(QLabel("Lista personalizada:"), 4, 0)
        hg.addWidget(self.ho_custom, 4, 1)
        hg.addWidget(self.hd_custom, 4, 2)
        h_help = QLabel("Si se escribe una lista personalizada, ésta reemplaza el rango correspondiente.")
        h_help.setWordWrap(True)
        hg.addWidget(h_help, 5, 0, 1, 3)
        outer.addWidget(alturas)

        salida = QGroupBox("Salida")
        sf = QFormLayout(salida)
        self.output_edit = QLineEdit()
        browse = QPushButton("Elegir…")
        browse.clicked.connect(self._choose_output_folder)
        row = QHBoxLayout(); row.addWidget(self.output_edit); row.addWidget(browse)
        rw = QWidget(); rw.setLayout(row)
        self.export_shp = QCheckBox("Exportar también Shapefile")
        sf.addRow("Carpeta base:", rw)
        sf.addRow("", self.export_shp)
        outer.addWidget(salida)

        self.run_button = QPushButton("Analizar enlaces")
        self.run_button.clicked.connect(self.run_analysis)
        outer.addWidget(self.run_button)
        self.analysis_status = QLabel("Listo.")
        self.analysis_status.setWordWrap(True)
        outer.addWidget(self.analysis_status)
        outer.addStretch(1)

        self.origin_combo.currentIndexChanged.connect(self._origin_layer_changed)
        self.dest_combo.currentIndexChanged.connect(self._dest_layer_changed)
        return tab

    def _build_results_tab(self):
        tab = QWidget(); outer = QVBoxLayout(tab)
        top = QHBoxLayout()
        self.results_layer_combo = QComboBox()
        self.results_filter = QComboBox()
        self.results_filter.addItems(["Todos", "Cumple", "No cumple", "Errores"])
        refresh = QPushButton("Actualizar")
        refresh.clicked.connect(self.refresh_results_layers)
        top.addWidget(QLabel("Capa LDV:")); top.addWidget(self.results_layer_combo, 1)
        top.addWidget(self.results_filter); top.addWidget(refresh)
        outer.addLayout(top)

        self.results_search = QLineEdit()
        self.results_search.setPlaceholderText("Filtrar por ID, nombre, estado…")
        outer.addWidget(self.results_search)

        cols = [
            "Enlace", "Origen", "Destino", "km", "Estado", "Esc. cumple",
            "h origen", "h destino", "Margen m", "k", "% F1", "Error"
        ]
        self.results_table = QTableWidget(0, len(cols))
        self.results_table.setHorizontalHeaderLabels(cols)
        self.results_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.results_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.results_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.results_table.verticalHeader().setVisible(False)
        self.results_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.results_table.horizontalHeader().setStretchLastSection(True)
        outer.addWidget(self.results_table, 1)
        self.results_note = QLabel("")
        outer.addWidget(self.results_note)
        buttons = QHBoxLayout()
        zoom = QPushButton("Seleccionar / zoom")
        profile = QPushButton("Abrir en Perfil")
        folder = QPushButton("Abrir carpeta de corrida")
        zoom.clicked.connect(self.zoom_selected_result)
        profile.clicked.connect(self.open_selected_in_profile)
        folder.clicked.connect(self.open_run_folder)
        buttons.addWidget(zoom); buttons.addWidget(profile); buttons.addWidget(folder)
        outer.addLayout(buttons)

        self.results_layer_combo.currentIndexChanged.connect(self.populate_results)
        self.results_filter.currentIndexChanged.connect(self.populate_results)
        self.results_search.textChanged.connect(self.populate_results)
        self.results_table.cellDoubleClicked.connect(lambda *_: self.open_selected_in_profile())
        return tab

    def _build_profile_tab(self):
        tab = QWidget(); outer = QVBoxLayout(tab)
        self.profile_link_label = QLabel(
            "Seleccione un enlace en la pestaña Resultados y pulse “Abrir en Perfil”."
        )
        self.profile_link_label.setWordWrap(True)
        outer.addWidget(self.profile_link_label)

        scenario = QGroupBox("Escenario de alturas")
        form = QFormLayout(scenario)
        self.profile_ho = QComboBox(); self.profile_hd = QComboBox()
        self.profile_state = QLabel("—"); self.profile_state.setWordWrap(True)
        form.addRow("Altura origen (m):", self.profile_ho)
        form.addRow("Altura destino (m):", self.profile_hd)
        form.addRow("Estado según frontera masiva:", self.profile_state)
        row = QHBoxLayout()
        ref = QPushButton("Usar escenario de referencia")
        gen = QPushButton("Generar / actualizar perfil")
        ref.clicked.connect(self.use_reference_scenario)
        gen.clicked.connect(self.generate_profile)
        row.addWidget(ref); row.addWidget(gen)
        rw = QWidget(); rw.setLayout(row)
        form.addRow("", rw)
        outer.addWidget(scenario)

        self.profile_summary = QLabel("")
        self.profile_summary.setWordWrap(True)
        outer.addWidget(self.profile_summary)

        self.profile_image = QLabel("El gráfico aparecerá aquí.")
        self.profile_image.setAlignment(Qt.AlignCenter)
        self.profile_image.setMinimumSize(420, 260)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); scroll.setWidget(self.profile_image)
        outer.addWidget(scroll, 1)

        bottom = QHBoxLayout()
        open_png = QPushButton("Abrir PNG")
        open_folder = QPushButton("Abrir carpeta")
        open_png.clicked.connect(self.open_last_png)
        open_folder.clicked.connect(self.open_profile_folder)
        bottom.addWidget(open_png); bottom.addWidget(open_folder)
        outer.addLayout(bottom)

        self.profile_ho.currentIndexChanged.connect(self._update_profile_frontier_state)
        self.profile_hd.currentIndexChanged.connect(self._update_profile_frontier_state)
        return tab

    # ------------------------------------------------------------ layer utils
    def _layer_from_combo(self, combo: QComboBox):
        layer_id = combo.currentData()
        return QgsProject.instance().mapLayer(layer_id) if layer_id else None

    @staticmethod
    def _set_combo_layer(combo: QComboBox, layer_id: Optional[str]):
        if not layer_id:
            return
        idx = combo.findData(layer_id)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def refresh_layers(self):
        previous = {
            "dem": self.dem_combo.currentData() if self.dem_combo.count() else None,
            "o": self.origin_combo.currentData() if self.origin_combo.count() else None,
            "d": self.dest_combo.currentData() if self.dest_combo.count() else None,
        }
        self.dem_combo.clear(); self.origin_combo.clear(); self.dest_combo.clear()
        for layer in QgsProject.instance().mapLayers().values():
            if isinstance(layer, QgsRasterLayer) and layer.isValid():
                self.dem_combo.addItem(layer.name(), layer.id())
            elif (
                isinstance(layer, QgsVectorLayer) and layer.isValid()
                and layer.geometryType() == QgsWkbTypes.PointGeometry
            ):
                self.origin_combo.addItem(layer.name(), layer.id())
                self.dest_combo.addItem(layer.name(), layer.id())
        self._set_combo_layer(self.dem_combo, previous["dem"])
        self._set_combo_layer(self.origin_combo, previous["o"])
        self._set_combo_layer(self.dest_combo, previous["d"])
        self._origin_layer_changed(); self._dest_layer_changed()
        self.refresh_results_layers()

    def _fill_fields(self, combo: QComboBox, layer: Optional[QgsVectorLayer], first_text: str):
        old = combo.currentData()
        combo.clear(); combo.addItem(first_text, "")
        if layer is not None:
            for field in layer.fields():
                combo.addItem(field.name(), field.name())
        idx = combo.findData(old)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def _origin_layer_changed(self):
        layer = self._layer_from_combo(self.origin_combo)
        self._fill_fields(self.id_o_combo, layer, "(FID)")
        self._fill_fields(self.name_o_combo, layer, "(usar ID)")
        if layer is not None and self._layer_from_combo(self.dest_combo) is layer:
            self.same_set.setChecked(True)

    def _dest_layer_changed(self):
        layer = self._layer_from_combo(self.dest_combo)
        self._fill_fields(self.id_d_combo, layer, "(FID)")
        self._fill_fields(self.name_d_combo, layer, "(usar ID)")
        if layer is not None and self._layer_from_combo(self.origin_combo) is layer:
            self.same_set.setChecked(True)

    # --------------------------------------------------------------- analysis
    def _choose_output_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Carpeta base para resultados LDV", self.output_edit.text() or ""
        )
        if folder:
            self.output_edit.setText(folder)

    @staticmethod
    def _parse_custom_heights(text: str) -> Sequence[float]:
        parts = [p for p in re.split(r"[;,\s]+", str(text).strip()) if p]
        values = sorted({float(p) for p in parts})
        if any(v < 0 for v in values):
            raise ValueError("Las alturas no pueden ser negativas.")
        return tuple(values)

    @staticmethod
    def _range_heights(start: float, stop: float, step: float) -> Sequence[float]:
        if step <= 0:
            raise ValueError("El paso de alturas debe ser positivo.")
        if stop < start:
            raise ValueError("La altura final no puede ser menor que la inicial.")
        n = int(math.floor((stop - start) / step + 1e-9))
        values = [start + i * step for i in range(n + 1)]
        if not values or values[-1] < stop - 1e-8:
            values.append(stop)
        return tuple(sorted({round(v, 9) for v in values}))

    def _heights(self, custom, start, stop, step):
        if custom.text().strip():
            vals = self._parse_custom_heights(custom.text())
            if not vals:
                raise ValueError("La lista personalizada de alturas está vacía.")
            return vals
        return self._range_heights(start.value(), stop.value(), step.value())

    def run_analysis(self):
        dem = self._layer_from_combo(self.dem_combo)
        origin = self._layer_from_combo(self.origin_combo)
        dest = self._layer_from_combo(self.dest_combo)
        folder = self.output_edit.text().strip()
        if dem is None or origin is None or dest is None:
            QMessageBox.warning(self, "LDV Radioenlaces", "Seleccione modelo de elevación, origen y destino.")
            return
        if not folder:
            QMessageBox.warning(self, "LDV Radioenlaces", "Seleccione una carpeta base de salida.")
            return
        try:
            ho = self._heights(self.ho_custom, self.ho_min, self.ho_max, self.ho_step)
            hd = self._heights(self.hd_custom, self.hd_min, self.hd_max, self.hd_step)
        except ValueError as error:
            QMessageBox.warning(self, "LDV Radioenlaces", str(error)); return
        config = ConfiguracionLDV(
            nombre_dem=dem.name(), nombre_origen=origin.name(), nombre_destino=dest.name(),
            campo_id_origen=self.id_o_combo.currentData() or None,
            campo_nombre_origen=self.name_o_combo.currentData() or None,
            campo_id_destino=self.id_d_combo.currentData() or None,
            campo_nombre_destino=self.name_d_combo.currentData() or None,
            usar_solo_seleccionados=self.only_selected.isChecked(),
            capas_representan_mismo_conjunto=self.same_set.isChecked(),
            omitir_pares_simetricos=True,
            alturas_origen_m=ho, alturas_destino_m=hd,
            frecuencia_mhz=self.frequency_mhz.value(),
            porcentaje_fresnel_requerido=self.clearance_pc.value(),
            distancia_maxima_m=self.distance_km.value() * 1000.0,
            usar_curvatura_terrestre=self.curvature_check.isChecked(),
            factor_k=self.k_factor.value(),
            exportar_shapefile=self.export_shp.isChecked(),
            carpeta_salida=folder,
        )
        self.run_button.setEnabled(False)
        QApplication.setOverrideCursor(Qt.WaitCursor)
        self.analysis_status.setText("Analizando… QGIS puede tardar según el número de enlaces y muestras DEM.")
        QApplication.processEvents()
        try:
            result = ejecutar_lote(
                config, dem=dem, capa_origen=origin, capa_destino=dest,
                cargar_resultados=True, feedback=None,
            )
            layer = result["capa_enlaces"]
            meta = result["metadatos"]
            c = meta["contadores"]
            self.analysis_status.setText(
                f"Finalizado: {c['enlaces_fisicos']:,} enlaces físicos; "
                f"{c['enlaces_claridad']:,} con alguna combinación que cumple; "
                f"{c['enlaces_error']:,} con error. Corrida {meta['run_id']}."
            )
            self.refresh_results_layers(preferred_layer_id=layer.id())
            self.tabs.setCurrentIndex(1)
        except Exception as error:
            QMessageBox.critical(self, "Error LDV", str(error))
            self.analysis_status.setText(f"Error: {error}")
        finally:
            QApplication.restoreOverrideCursor()
            self.run_button.setEnabled(True)

    # --------------------------------------------------------------- results
    @staticmethod
    def _is_ldv_layer(layer):
        return (
            isinstance(layer, QgsVectorLayer) and layer.isValid()
            and layer.fields().indexFromName("link_id") >= 0
            and layer.fields().indexFromName("freq_mhz") >= 0
            and layer.fields().indexFromName("factor_k") >= 0
        )

    def refresh_results_layers(self, preferred_layer_id=None):
        current = preferred_layer_id or (
            self.results_layer_combo.currentData() if self.results_layer_combo.count() else None
        )
        self.results_layer_combo.blockSignals(True)
        self.results_layer_combo.clear()
        for layer in QgsProject.instance().mapLayers().values():
            if self._is_ldv_layer(layer):
                self.results_layer_combo.addItem(layer.name(), layer.id())
        self.results_layer_combo.blockSignals(False)
        self._set_combo_layer(self.results_layer_combo, current)
        self.populate_results()

    @staticmethod
    def _value(feature, name, default=None):
        idx = feature.fields().indexFromName(name)
        if idx < 0:
            return default
        v = feature[name]
        return default if v is None else v

    def _result_matches(self, f, mode: str, text: str):
        processed = int(self._value(f, "procesado", 0) or 0)
        n_ok = int(self._value(f, "n_clar", 0) or 0)
        if mode == "Cumple" and not (processed == 1 and n_ok > 0): return False
        if mode == "No cumple" and not (processed == 1 and n_ok <= 0): return False
        if mode == "Errores" and not (processed != 1): return False
        if text:
            hay = " ".join(str(self._value(f, n, "")) for n in (
                "link_id", "origen_id", "origen_nombre", "destino_id", "destino_nombre", "estado", "error"
            )).lower()
            if text not in hay: return False
        return True

    def populate_results(self):
        if not hasattr(self, "results_table"):
            return
        layer = self._layer_from_combo(self.results_layer_combo)
        self.results_table.setRowCount(0)
        if not self._is_ldv_layer(layer):
            self.results_note.setText("No hay una capa LDV disponible.")
            return
        mode = self.results_filter.currentText()
        text = self.results_search.text().strip().lower()
        shown = 0; matched = 0
        self.results_table.setSortingEnabled(False)
        for f in layer.getFeatures():
            if not self._result_matches(f, mode, text):
                continue
            matched += 1
            if shown >= self.MAX_FILAS_TABLA:
                continue
            row = self.results_table.rowCount(); self.results_table.insertRow(row)
            n_ok = int(self._value(f, "n_clar", 0) or 0)
            values = [
                self._value(f, "link_id", ""),
                self._value(f, "origen_nombre", self._value(f, "origen_id", "")),
                self._value(f, "destino_nombre", self._value(f, "destino_id", "")),
                f"{float(self._value(f, 'dist_km', 0.0) or 0.0):.3f}",
                self._value(f, "estado", ""),
                n_ok,
                self._value(f, "h_o_min_cl", "") if n_ok > 0 else self._value(f, "h_o_max_cl", ""),
                self._value(f, "h_d_min_cl", "") if n_ok > 0 else self._value(f, "h_d_max_cl", ""),
                self._value(f, "max_marg_m", ""),
                self._value(f, "factor_k", ""),
                self._value(f, "clar_req_pc", ""),
                self._value(f, "error", ""),
            ]
            for col, val in enumerate(values):
                item = QTableWidgetItem("" if val is None else str(val))
                if col == 0:
                    item.setData(Qt.UserRole, int(f.id()))
                    item.setData(Qt.UserRole + 1, layer.id())
                self.results_table.setItem(row, col, item)
            shown += 1
        self.results_table.setSortingEnabled(True)
        extra = "" if matched <= shown else f"; se limita la tabla a {shown:,} filas"
        self.results_note.setText(f"Coincidencias: {matched:,}{extra}.")

    def _selected_result(self):
        row = self.results_table.currentRow()
        if row < 0:
            return None, None
        item = self.results_table.item(row, 0)
        if item is None:
            return None, None
        layer = QgsProject.instance().mapLayer(item.data(Qt.UserRole + 1))
        fid = item.data(Qt.UserRole)
        if layer is None or fid is None:
            return None, None
        feature = next(layer.getFeatures(QgsFeatureRequest().setFilterFid(int(fid))), None)
        return layer, feature

    def zoom_selected_result(self):
        layer, feature = self._selected_result()
        if layer is None or feature is None: return
        layer.removeSelection(); layer.selectByIds([feature.id()])
        self.iface.setActiveLayer(layer)
        self.iface.mapCanvas().zoomToSelected(layer)

    def open_selected_in_profile(self):
        layer, feature = self._selected_result()
        if layer is None or feature is None:
            QMessageBox.information(self, "LDV Radioenlaces", "Seleccione un enlace en la tabla.")
            return
        if int(self._value(feature, "procesado", 0) or 0) != 1:
            QMessageBox.warning(self, "LDV Radioenlaces", "El enlace no tiene un perfil masivo válido.")
            return
        self._profile_layer_id = layer.id(); self._profile_fid = int(feature.id())
        self._populate_profile_feature(layer, feature)
        self.tabs.setCurrentIndex(2)

    def _run_folder(self, layer):
        folder = str(layer.customProperty("ldv/output_folder", "") or "")
        if folder: return folder
        src = str(layer.source() or "").split("|", 1)[0]
        return str(Path(src).resolve().parent) if src else ""

    def open_run_folder(self):
        layer = self._layer_from_combo(self.results_layer_combo)
        if layer is None: return
        folder = self._run_folder(layer)
        if folder: QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    # --------------------------------------------------------------- profile
    @staticmethod
    def _parse_height_string(value) -> Sequence[float]:
        out = []
        for part in str(value or "").split(","):
            try: out.append(float(part.strip()))
            except ValueError: pass
        return tuple(sorted(set(out)))

    def _profile_feature(self):
        if self._profile_layer_id is None or self._profile_fid is None:
            return None, None
        layer = QgsProject.instance().mapLayer(self._profile_layer_id)
        if layer is None: return None, None
        feature = next(layer.getFeatures(QgsFeatureRequest().setFilterFid(self._profile_fid)), None)
        return layer, feature

    def _populate_profile_feature(self, layer, f):
        self.profile_link_label.setText(
            f"<b>{self._value(f, 'origen_nombre', self._value(f, 'origen_id', ''))}</b> → "
            f"<b>{self._value(f, 'destino_nombre', self._value(f, 'destino_id', ''))}</b> | "
            f"{float(self._value(f, 'dist_km', 0.0) or 0.0):.3f} km | "
            f"{self._value(f, 'link_id', '')}"
        )
        ho = self._parse_height_string(self._value(f, "alt_o_cfg", ""))
        hd = self._parse_height_string(self._value(f, "alt_d_cfg", ""))
        self.profile_ho.blockSignals(True); self.profile_hd.blockSignals(True)
        self.profile_ho.clear(); self.profile_hd.clear()
        for x in ho: self.profile_ho.addItem(f"{x:g}", x)
        for x in hd: self.profile_hd.addItem(f"{x:g}", x)
        self.profile_ho.blockSignals(False); self.profile_hd.blockSignals(False)
        self.use_reference_scenario()
        self._update_profile_frontier_state()
        self.profile_summary.setText(
            f"Modelo: {self._value(f, 'dem_name', '')} | f={self._value(f, 'freq_mhz', '')} MHz | "
            f"k={self._value(f, 'factor_k', '')} | requisito={self._value(f, 'clar_req_pc', '')}% F1. "
            "La línea de superficie equivalente del gráfico incorpora la corrección de "
            "curvatura/refracción; no representa una segunda medición del terreno."
        )

    def use_reference_scenario(self):
        layer, f = self._profile_feature()
        if f is None: return
        ok = int(self._value(f, "n_clar", 0) or 0) > 0
        ho = self._value(f, "h_o_min_cl" if ok else "h_o_max_cl", None)
        hd = self._value(f, "h_d_min_cl" if ok else "h_d_max_cl", None)
        for combo, value in ((self.profile_ho, ho), (self.profile_hd, hd)):
            if value is None: continue
            idx = combo.findData(float(value))
            if idx >= 0: combo.setCurrentIndex(idx)
        self._update_profile_frontier_state()

    def _update_profile_frontier_state(self):
        layer, f = self._profile_feature()
        if f is None or self.profile_ho.currentData() is None or self.profile_hd.currentData() is None:
            self.profile_state.setText("—"); return
        try:
            state = combinacion_admisible_desde_frontera(
                self._value(f, "alt_o_cfg", ""), self._value(f, "alt_d_cfg", ""),
                self._value(f, "fr_clar_i", ""),
                float(self.profile_ho.currentData()), float(self.profile_hd.currentData()),
            )
        except Exception:
            state = None
        if state is True:
            self.profile_state.setText("Cumple el criterio geométrico LoS/Fresnel configurado.")
        elif state is False:
            self.profile_state.setText("No cumple el despejamiento requerido.")
        else:
            self.profile_state.setText("No disponible; se evaluará al generar el perfil.")

    @staticmethod
    def _normalize_source(path):
        text = str(path or "").split("|", 1)[0]
        return os.path.normcase(os.path.normpath(text)) if text and not text.startswith("/vsi") else text

    def _resolve_dem_for_feature(self, f):
        source = str(self._value(f, "dem_src", "") or "")
        wanted = self._normalize_source(source)
        for layer in QgsProject.instance().mapLayers().values():
            if isinstance(layer, QgsRasterLayer) and wanted and self._normalize_source(layer.source()) == wanted:
                return layer
        if source:
            layer = QgsRasterLayer(source, str(self._value(f, "dem_name", "Modelo_LDV")))
            if layer.isValid(): return layer
        return None

    def generate_profile(self):
        layer, f = self._profile_feature()
        if layer is None or f is None:
            QMessageBox.information(self, "LDV Radioenlaces", "Primero abra un enlace desde Resultados.")
            return
        ho = self.profile_ho.currentData(); hd = self.profile_hd.currentData()
        if ho is None or hd is None: return
        dem = self._resolve_dem_for_feature(f)
        if dem is None:
            QMessageBox.critical(self, "LDV Radioenlaces", "No se pudo localizar el modelo de elevación usado en la corrida.")
            return
        folder = self._run_folder(layer)
        if not folder:
            QMessageBox.critical(self, "LDV Radioenlaces", "No se pudo determinar la carpeta de la corrida.")
            return
        cfg = ConfiguracionPerfiles(
            nombre_dem=dem.name(), nombre_capa_enlaces=layer.name(),
            escenarios_solicitados=((str(self._value(f, "link_id", "")), float(ho), float(hd)),),
            usar_seleccion_qgis=False, maximo_enlaces=1,
            carpeta_salida=folder, generar_csv=True, generar_png=True,
            mostrar_graficos=False, usar_cache_perfil=False,
        )
        QApplication.setOverrideCursor(Qt.WaitCursor)
        self.profile_summary.setText("Reconstruyendo perfil desde el modelo de elevación…")
        QApplication.processEvents()
        try:
            result = ejecutar_perfiles_seleccionados(
                cfg, dem=dem, capa_enlaces=layer, cargar_resultados=True, feedback=None
            )
            if not result["resultados"]:
                raise RuntimeError("No se generó ningún perfil.")
            item = result["resultados"][0]
            self._last_png = item.get("png")
            self._last_output_folder = folder
            margin = item.get("margen_claridad_min_m")
            pct = item.get("despejamiento_f1_min_pct")
            self.profile_summary.setText(
                f"Estado: <b>{item.get('estado', '')}</b> | despejamiento mínimo normalizado: "
                f"{float(pct):.2f}% de F1 | margen mínimo respecto del criterio: "
                f"{float(margin):.3f} m. CSV y PNG guardados en la carpeta de la corrida."
            )
            if self._last_png and Path(self._last_png).exists():
                pix = QPixmap(self._last_png)
                if not pix.isNull():
                    self.profile_image.setPixmap(
                        pix.scaled(1100, 700, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    )
        except Exception as error:
            QMessageBox.critical(self, "Error al generar perfil", str(error))
            self.profile_summary.setText(f"Error: {error}")
        finally:
            QApplication.restoreOverrideCursor()

    def open_last_png(self):
        if self._last_png and Path(self._last_png).exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(self._last_png))

    def open_profile_folder(self):
        folder = self._last_output_folder
        if not folder:
            layer, _ = self._profile_feature()
            folder = self._run_folder(layer) if layer else ""
        if folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))
