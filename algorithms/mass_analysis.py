"""Algoritmo Processing para el análisis masivo optimizado de enlaces."""

from __future__ import annotations

from pathlib import Path
import re

from qgis.PyQt.QtGui import QIcon
from qgis.core import (
    Qgis,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingOutputFile,
    QgsProcessingOutputString,
    QgsProcessingOutputVectorLayer,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterField,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterString,
    QgsProcessingParameterVectorLayer,
)

from ..core.ldv_core import ConfiguracionLDV, ejecutar_lote


class AnalizarEnlacesMasivosAlgorithm(QgsProcessingAlgorithm):
    DEM = "DEM"
    ORIGEN = "ORIGEN"
    DESTINO = "DESTINO"
    ID_ORIGEN = "ID_ORIGEN"
    NOMBRE_ORIGEN = "NOMBRE_ORIGEN"
    ID_DESTINO = "ID_DESTINO"
    NOMBRE_DESTINO = "NOMBRE_DESTINO"
    SOLO_SELECCIONADOS = "SOLO_SELECCIONADOS"
    MISMO_CONJUNTO = "MISMO_CONJUNTO"
    DISTANCIA_KM = "DISTANCIA_KM"
    FRECUENCIA_MHZ = "FRECUENCIA_MHZ"
    FRESNEL_PC = "FRESNEL_PC"
    ALTURAS_ORIGEN = "ALTURAS_ORIGEN"
    ALTURAS_DESTINO = "ALTURAS_DESTINO"
    USAR_CURVATURA = "USAR_CURVATURA"
    FACTOR_K = "FACTOR_K"
    EXPORTAR_SHP = "EXPORTAR_SHP"
    CARPETA_SALIDA = "CARPETA_SALIDA"

    TOTAL = "TOTAL"
    CLARIDAD = "CLARIDAD"
    GPKG = "GPKG"
    CSV_TOTAL = "CSV_TOTAL"
    CSV_CLARIDAD = "CSV_CLARIDAD"
    SHP_TOTAL = "SHP_TOTAL"
    SHP_CLARIDAD = "SHP_CLARIDAD"
    CARPETA_CORRIDA = "CARPETA_CORRIDA"
    RUN_ID = "RUN_ID"
    RUN_JSON = "RUN_JSON"

    def name(self):
        return "analizar_enlaces_masivos"

    def displayName(self):
        return "Análisis masivo LoS/Fresnel (avanzado)"

    def group(self):
        return "Línea de vista y Fresnel"

    def groupId(self):
        return "linea_vista_fresnel"

    def createInstance(self):
        return AnalizarEnlacesMasivosAlgorithm()

    def icon(self):
        return QIcon(str(Path(__file__).resolve().parents[1] / "icons" / "analysis.svg"))

    def flags(self):
        return super().flags() | QgsProcessingAlgorithm.FlagNoThreading

    def shortHelpString(self):
        return """
        <h3>Análisis masivo LoS/Fresnel — interfaz Processing avanzada</h3>
        <p>Forma enlaces entre puntos de <b>origen</b> y <b>destino</b>, aplica
        un prefiltro espacial conservador, verifica la distancia geodésica y
        muestrea el modelo de elevación mediante <b>interpolación bilineal estricta</b>.
        Si una muestra necesita un vecino NoData o fuera de cobertura, el enlace se
        marca con error de perfil; no se rellenan huecos silenciosamente.</p>

        <h4>Entradas</h4>
        <ul>
          <li><b>Modelo de elevación:</b> use un único ráster compatible con GDAL
          que represente la superficie frente a la cual desea comprobar el enlace.
          Un modelo de terreno desnudo no incorpora edificios ni copas de árboles;
          si esos obstáculos deben formar parte del análisis, use un modelo de
          superficie que ya los represente. LDV no combina varios modelos en esta versión.</li>
          <li><b>Origen y destino:</b> capas puntuales usadas para formar enlaces.</li>
          <li><b>ID y nombre:</b> campos opcionales. Si no se define ID se usa el
          FID; si no se define nombre se usa el ID.</li>
          <li><b>Mismo conjunto lógico:</b> omite autoenlaces y pares simétricos.</li>
          <li><b>Distancia máxima:</b> límite geodésico exacto admitido.</li>
          <li><b>Frecuencia y despejamiento:</b> determinan la primera zona de
          Fresnel y el despejamiento requerido expresado como porcentaje de F1.</li>
          <li><b>Alturas de antena:</b> series separadas por coma, expresadas en
          metros <b>sobre la superficie representada por el ráster en cada extremo</b>.
          Todas las combinaciones se evalúan en memoria, pero no se materializan
          como filas masivas.</li>
          <li><b>Curvatura k·R:</b> k=1 usa el radio terrestre real; k≈1.333
          representa la condición estándar de radio terrestre efectivo. El resultado
          corresponde únicamente al valor k seleccionado para la corrida.</li>
          <li><b>Exportar Shapefile:</b> opción desmarcada por defecto. Cuando se
          activa, genera un Shapefile total y otro filtrado por cumplimiento del criterio geométrico. El
          GeoPackage sigue siendo la salida principal por no tener las
          restricciones de nombres y tamaños de campo del Shapefile.</li>
          <li><b>Carpeta base:</b> cada corrida crea una subcarpeta con timestamp.</li>
        </ul>

        <h4>Optimización</h4>
        <p>Se escribe una sola geometría por enlace físico. Las combinaciones de
        alturas se evalúan temporalmente para obtener conteos, despejamiento y márgenes.
        La misma evaluación genera una <b>frontera discreta exacta</b>: para cada
        altura de origen se almacena el índice de la menor altura de destino que
        cumple. Con las series <code>alt_o_cfg</code>, <code>alt_d_cfg</code> y el
        campo <code>fr_clar_i</code> pueden reconstruirse exactamente todas las
        combinaciones admisibles sin volver a procesar el DEM.</p>
        <p>También se guardan referencias de mínimo origen, mínimo destino, menor
        suma, menor altura máxima y mayor margen. La selección y visualización de combinaciones se realiza normalmente desde el panel integrado <i>LDV Radioenlaces</i>.</p>

        <h4>Interpretación</h4>
        <p><b>Cumple</b> significa que existe al menos una combinación de alturas
        que satisface el criterio geométrico LoS/Fresnel para la frecuencia, el
        porcentaje de F1 y el valor de k seleccionados, usando únicamente la
        superficie representada por el modelo de elevación. No equivale por sí
        solo a viabilidad integral del radioenlace.</p>

        <h4>Salidas</h4>
        <ul>
          <li><b>LDV_Enlaces_total:</b> todos los enlaces computados, una geometría
          por enlace, trazabilidad completa y frontera de despejamiento codificada en
          la misma fila.</li>
          <li><b>LDV_Enlaces_cumplen_criterio_geometrico:</b> segunda visualización de la misma
          tabla, filtrada por <code>n_clar &gt; 0</code>; no duplica geometrías.</li>
          <li>Dos CSV resumidos, uno total y otro de enlaces con al menos una
          combinación que cumple el criterio geométrico LoS/Fresnel configurado.</li>
          <li>Dos Shapefile opcionales cuando se activa el checkbox correspondiente.</li>
          <li>La consola y el registro de Processing muestran tiempos desglosados
          de preparación, DEM, alturas, escritura, índices y exportación.</li>
        </ul>
        """

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer(self.DEM, "Modelo de elevación"))
        self.addParameter(QgsProcessingParameterVectorLayer(
            self.ORIGEN, "Capa de puntos origen",
            types=[Qgis.ProcessingSourceType.VectorPoint],
        ))
        self.addParameter(QgsProcessingParameterVectorLayer(
            self.DESTINO, "Capa de puntos destino",
            types=[Qgis.ProcessingSourceType.VectorPoint],
        ))
        self.addParameter(QgsProcessingParameterField(
            self.ID_ORIGEN, "Campo ID de origen (vacío = FID)",
            parentLayerParameterName=self.ORIGEN, optional=True,
        ))
        self.addParameter(QgsProcessingParameterField(
            self.NOMBRE_ORIGEN, "Campo nombre de origen (vacío = ID)",
            parentLayerParameterName=self.ORIGEN, optional=True,
        ))
        self.addParameter(QgsProcessingParameterField(
            self.ID_DESTINO, "Campo ID de destino (vacío = FID)",
            parentLayerParameterName=self.DESTINO, optional=True,
        ))
        self.addParameter(QgsProcessingParameterField(
            self.NOMBRE_DESTINO, "Campo nombre de destino (vacío = ID)",
            parentLayerParameterName=self.DESTINO, optional=True,
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.SOLO_SELECCIONADOS,
            "Usar solo entidades seleccionadas, cuando exista selección",
            defaultValue=False,
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.MISMO_CONJUNTO,
            "Las dos capas representan el mismo conjunto lógico",
            defaultValue=False,
        ))
        self.addParameter(QgsProcessingParameterNumber(
            self.DISTANCIA_KM, "Distancia máxima del enlace (km)",
            type=Qgis.ProcessingNumberParameterType.Double,
            defaultValue=30.0, minValue=0.001,
        ))
        self.addParameter(QgsProcessingParameterNumber(
            self.FRECUENCIA_MHZ, "Frecuencia (MHz)",
            type=Qgis.ProcessingNumberParameterType.Double,
            defaultValue=7000.0, minValue=0.001,
        ))
        self.addParameter(QgsProcessingParameterNumber(
            self.FRESNEL_PC, "Despejamiento requerido respecto de la primera zona de Fresnel (% de F1)",
            type=Qgis.ProcessingNumberParameterType.Double,
            defaultValue=100.0, minValue=0.0,
        ))
        self.addParameter(QgsProcessingParameterString(
            self.ALTURAS_ORIGEN, "Alturas de origen sobre la superficie del modelo (m), separadas por coma",
            defaultValue="10, 20, 30",
        ))
        self.addParameter(QgsProcessingParameterString(
            self.ALTURAS_DESTINO, "Alturas de destino sobre la superficie del modelo (m), separadas por coma",
            defaultValue="10, 20, 30",
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.USAR_CURVATURA,
            "Aplicar curvatura con radio terrestre efectivo (k·R)",
            defaultValue=True,
        ))
        self.addParameter(QgsProcessingParameterNumber(
            self.FACTOR_K,
            "Factor k del radio terrestre efectivo (1 = radio terrestre real; 1.333 = condición estándar)",
            type=Qgis.ProcessingNumberParameterType.Double,
            defaultValue=4.0 / 3.0, minValue=0.001,
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.EXPORTAR_SHP,
            "Exportar también Shapefile",
            defaultValue=False,
        ))
        carpeta = QgsProcessingParameterFolderDestination(
            self.CARPETA_SALIDA, "Carpeta base de salida (obligatoria)", optional=False,
        )
        carpeta.setCreateByDefault(False)
        self.addParameter(carpeta)

        self.addOutput(QgsProcessingOutputVectorLayer(self.TOTAL, "Todos los enlaces físicos computados"))
        self.addOutput(QgsProcessingOutputVectorLayer(self.CLARIDAD, "Enlaces con al menos una combinación que cumple el criterio geométrico LoS/Fresnel"))
        self.addOutput(QgsProcessingOutputFile(self.GPKG, "GeoPackage de resultados"))
        self.addOutput(QgsProcessingOutputFile(self.CSV_TOTAL, "CSV de todos los enlaces físicos"))
        self.addOutput(QgsProcessingOutputFile(self.CSV_CLARIDAD, "CSV de enlaces que cumplen el criterio geométrico LoS/Fresnel"))
        self.addOutput(QgsProcessingOutputFile(self.SHP_TOTAL, "Shapefile total opcional"))
        self.addOutput(QgsProcessingOutputFile(self.SHP_CLARIDAD, "Shapefile de cumplimiento geométrico opcional"))
        self.addOutput(QgsProcessingOutputString(self.CARPETA_CORRIDA, "Carpeta creada para la corrida"))
        self.addOutput(QgsProcessingOutputString(self.RUN_ID, "Identificador de corrida"))
        self.addOutput(QgsProcessingOutputFile(self.RUN_JSON, "Metadatos reproducibles de la corrida (JSON)"))

    @staticmethod
    def _alturas(texto):
        partes = [p for p in re.split(r"[;,\s]+", str(texto).strip()) if p]
        if not partes:
            raise QgsProcessingException("Debe indicar al menos una altura.")
        try:
            valores = tuple(sorted({float(p) for p in partes}))
        except ValueError as error:
            raise QgsProcessingException("Las alturas deben ser números separados por coma.") from error
        if any(v < 0 for v in valores):
            raise QgsProcessingException("Las alturas sobre la superficie del modelo no pueden ser negativas.")
        return valores

    def processAlgorithm(self, parameters, context, feedback):
        dem = self.parameterAsRasterLayer(parameters, self.DEM, context)
        origen = self.parameterAsVectorLayer(parameters, self.ORIGEN, context)
        destino = self.parameterAsVectorLayer(parameters, self.DESTINO, context)
        if dem is None or origen is None or destino is None:
            raise QgsProcessingException("No se pudieron resolver las capas de entrada.")
        carpeta = self.parameterAsString(parameters, self.CARPETA_SALIDA, context).strip()
        if not carpeta:
            raise QgsProcessingException("Debe seleccionar una carpeta base de salida.")

        def campo(nombre):
            return self.parameterAsString(parameters, nombre, context).strip() or None

        config = ConfiguracionLDV(
            nombre_dem=dem.name(), nombre_origen=origen.name(), nombre_destino=destino.name(),
            campo_id_origen=campo(self.ID_ORIGEN),
            campo_nombre_origen=campo(self.NOMBRE_ORIGEN),
            campo_id_destino=campo(self.ID_DESTINO),
            campo_nombre_destino=campo(self.NOMBRE_DESTINO),
            usar_solo_seleccionados=self.parameterAsBool(parameters, self.SOLO_SELECCIONADOS, context),
            capas_representan_mismo_conjunto=self.parameterAsBool(parameters, self.MISMO_CONJUNTO, context),
            omitir_pares_simetricos=True,
            alturas_origen_m=self._alturas(self.parameterAsString(parameters, self.ALTURAS_ORIGEN, context)),
            alturas_destino_m=self._alturas(self.parameterAsString(parameters, self.ALTURAS_DESTINO, context)),
            frecuencia_mhz=self.parameterAsDouble(parameters, self.FRECUENCIA_MHZ, context),
            porcentaje_fresnel_requerido=self.parameterAsDouble(parameters, self.FRESNEL_PC, context),
            distancia_maxima_m=self.parameterAsDouble(parameters, self.DISTANCIA_KM, context) * 1000.0,
            usar_curvatura_terrestre=self.parameterAsBool(parameters, self.USAR_CURVATURA, context),
            factor_k=self.parameterAsDouble(parameters, self.FACTOR_K, context),
            exportar_shapefile=self.parameterAsBool(parameters, self.EXPORTAR_SHP, context),
            carpeta_salida=carpeta,
        )
        try:
            resultado = ejecutar_lote(
                config, dem=dem, capa_origen=origen, capa_destino=destino,
                cargar_resultados=context.project() is not None, feedback=feedback,
            )
        except Exception as error:
            raise QgsProcessingException(str(error)) from error

        rutas = resultado["rutas"]
        total_uri = f"{rutas['gpkg']}|layername={rutas['capa_enlaces']}"
        claridad_uri = total_uri + '|subset="n_clar" > 0'
        return {
            self.TOTAL: total_uri,
            self.CLARIDAD: claridad_uri,
            self.GPKG: rutas["gpkg"],
            self.CSV_TOTAL: rutas["csv_enlaces"],
            self.CSV_CLARIDAD: rutas["csv_viables"],
            self.SHP_TOTAL: rutas.get("shp_enlaces") or "",
            self.SHP_CLARIDAD: rutas.get("shp_viables") or "",
            self.CARPETA_CORRIDA: rutas["carpeta"],
            self.RUN_ID: resultado["metadatos"]["run_id"],
            self.RUN_JSON: rutas.get("run_json") or "",
        }
