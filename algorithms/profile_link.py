"""Algoritmo Processing para generar hasta diez perfiles bajo demanda."""

from __future__ import annotations

from pathlib import Path
import re

from qgis.PyQt.QtGui import QIcon
from qgis.core import (
    QgsProcessingAlgorithm,
    QgsProcessingContext,
    QgsProcessingException,
    QgsProcessingOutputFile,
    QgsProcessingOutputNumber,
    QgsProcessingOutputString,
    QgsProcessingOutputVectorLayer,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterString,
    QgsProcessingParameterVectorLayer,
)

from ..core.ldv_core import ConfiguracionPerfiles, ejecutar_perfiles_seleccionados


class GenerarPerfilEnlaceAlgorithm(QgsProcessingAlgorithm):
    DEM = "DEM"
    ENLACES = "ENLACES"
    ESCENARIOS = "ESCENARIOS"
    CARPETA_SALIDA = "CARPETA_SALIDA"

    PERFIL = "PERFIL"
    CRITICOS = "CRITICOS"
    GPKG = "GPKG"
    CARPETA_RESULTADOS = "CARPETA_RESULTADOS"
    CANTIDAD = "CANTIDAD"

    def name(self):
        return "generar_perfil_enlace"

    def displayName(self):
        return "Perfiles por escenarios (avanzado)"

    def group(self):
        return "Línea de vista y Fresnel"

    def groupId(self):
        return "linea_vista_fresnel"

    def createInstance(self):
        return GenerarPerfilEnlaceAlgorithm()

    def icon(self):
        return QIcon(str(Path(__file__).resolve().parents[1] / "icons" / "profile.svg"))

    def flags(self):
        return super().flags() | QgsProcessingAlgorithm.FlagNoThreading

    def shortHelpString(self):
        return (
            "Interfaz Processing avanzada. Reconstruye el perfil completo de hasta diez escenarios elegidos bajo "
            "demanda. El flujo normal se realiza desde el panel integrado LDV Radioenlaces. "
            "La entrada es LDV_Enlaces_total o su vista de cumplimiento geométrico. "
            "Los escenarios se indican como link_id|altura_origen|altura_destino, "
            "separados por punto y coma. Si el texto queda vacío, utiliza para cada "
            "enlace seleccionado la alternativa de menor altura total que cumple el criterio geométrico; "
            "si ninguna cumple, utiliza la de mayor margen. Se generan CSV, PNG y "
            "capas detalladas de muestras y puntos críticos."
        )

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer(self.DEM, "Modelo de elevación usado en la corrida"))
        self.addParameter(QgsProcessingParameterVectorLayer(
            self.ENLACES, "Capa LDV de enlaces físicos",
        ))
        self.addParameter(QgsProcessingParameterString(
            self.ESCENARIOS,
            "Escenarios link_id|h_origen|h_destino; ... (vacío = selección y escenario de referencia)",
            optional=True,
        ))
        carpeta = QgsProcessingParameterFolderDestination(
            self.CARPETA_SALIDA, "Carpeta de salida (obligatoria)", optional=False,
        )
        carpeta.setCreateByDefault(False)
        self.addParameter(carpeta)
        self.addOutput(QgsProcessingOutputVectorLayer(self.PERFIL, "Muestras de perfiles"))
        self.addOutput(QgsProcessingOutputVectorLayer(self.CRITICOS, "Puntos críticos"))
        self.addOutput(QgsProcessingOutputFile(self.GPKG, "GeoPackage de perfiles"))
        self.addOutput(QgsProcessingOutputString(self.CARPETA_RESULTADOS, "Carpeta de archivos CSV y PNG"))
        self.addOutput(QgsProcessingOutputNumber(self.CANTIDAD, "Cantidad de perfiles generados"))

    @staticmethod
    def _parsear_escenarios(texto):
        escenarios = []
        for bloque in [b.strip() for b in re.split(r"[;\n]+", texto or "") if b.strip()]:
            partes = [p.strip() for p in bloque.split("|")]
            if len(partes) != 3:
                raise QgsProcessingException(
                    f"Escenario inválido: {bloque!r}. Use link_id|h_origen|h_destino."
                )
            try:
                h_o = float(partes[1]); h_d = float(partes[2])
            except ValueError as error:
                raise QgsProcessingException(f"Alturas inválidas en {bloque!r}.") from error
            if h_o < 0 or h_d < 0:
                raise QgsProcessingException("Las alturas no pueden ser negativas.")
            escenarios.append((partes[0], h_o, h_d))
        if len(escenarios) > 10:
            raise QgsProcessingException("Solo se permiten hasta 10 escenarios por operación.")
        return tuple(escenarios)

    def processAlgorithm(self, parameters, context, feedback):
        dem = self.parameterAsRasterLayer(parameters, self.DEM, context)
        enlaces = self.parameterAsVectorLayer(parameters, self.ENLACES, context)
        if dem is None or enlaces is None:
            raise QgsProcessingException("No se pudieron resolver las capas de entrada.")
        if enlaces.fields().indexFromName("link_id") < 0:
            raise QgsProcessingException("La capa no contiene el campo link_id.")
        texto = self.parameterAsString(parameters, self.ESCENARIOS, context).strip()
        escenarios = self._parsear_escenarios(texto)
        carpeta = self.parameterAsString(parameters, self.CARPETA_SALIDA, context).strip()
        if not carpeta:
            raise QgsProcessingException("Debe seleccionar una carpeta de salida.")
        config = ConfiguracionPerfiles(
            nombre_dem=dem.name(), nombre_capa_enlaces=enlaces.name(),
            escenarios_solicitados=escenarios,
            usar_seleccion_qgis=not bool(escenarios), maximo_enlaces=10,
            carpeta_salida=carpeta, generar_csv=True, generar_png=True,
            mostrar_graficos=True, nombre_gpkg="ldv_perfiles_seleccionados.gpkg",
            nombre_capa_perfil="LDV_Perfiles_detallados",
            nombre_capa_criticos="LDV_Puntos_criticos_detallados",
            usar_cache_perfil=False,
        )
        try:
            resultado = ejecutar_perfiles_seleccionados(
                config, dem=dem, capa_enlaces=enlaces,
                cargar_resultados=False, feedback=feedback,
            )
        except Exception as error:
            raise QgsProcessingException(str(error)) from error
        perfil_uri = f"{resultado['gpkg']}|layername={config.nombre_capa_perfil}"
        criticos_uri = f"{resultado['gpkg']}|layername={config.nombre_capa_criticos}"
        if context.project() is not None:
            d1 = QgsProcessingContext.LayerDetails("LDV_Perfiles_detallados", context.project(), self.PERFIL)
            d1.groupName = "LDV - perfiles seleccionados"
            context.addLayerToLoadOnCompletion(perfil_uri, d1)
            d2 = QgsProcessingContext.LayerDetails("LDV_Puntos_criticos_detallados", context.project(), self.CRITICOS)
            d2.groupName = "LDV - perfiles seleccionados"
            context.addLayerToLoadOnCompletion(criticos_uri, d2)
        return {
            self.PERFIL: perfil_uri,
            self.CRITICOS: criticos_uri,
            self.GPKG: resultado["gpkg"],
            self.CARPETA_RESULTADOS: carpeta,
            self.CANTIDAD: len(resultado["resultados"]),
        }
