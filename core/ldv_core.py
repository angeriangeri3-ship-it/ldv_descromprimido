"""
Núcleo común para análisis masivo de línea de vista/Fresnel en QGIS.

Pensado para QGIS 3.x. No reproyecta físicamente el DEM: transforma las
coordenadas de consulta al CRS nativo del ráster y aplica interpolación
bilineal estricta de cuatro vecinos con caché LRU de bloques. Si un vecino
con peso efectivo es NoData o no está disponible, la muestra se considera
inválida: el motor no rellena silenciosamente huecos del modelo de elevación.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from itertools import product
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
import csv
import hashlib
import io
import json
import math
import re
import time
import sqlite3
import zipfile

import numpy as np
from osgeo import gdal

try:
    from pyproj import CRS as PyprojCRS
    from pyproj import Geod, Transformer
except Exception:  # pyproj es opcional; QGIS provee un camino alternativo.
    PyprojCRS = None
    Geod = None
    Transformer = None

from qgis.PyQt.QtCore import QVariant
from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsFeature,
    QgsFeatureRequest,
    QgsFeatureSink,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
    QgsRelation,
    QgsRasterLayer,
    QgsRectangle,
    QgsSpatialIndex,
    QgsVectorFileWriter,
    QgsVectorLayer,
    QgsWkbTypes,
)


gdal.UseExceptions()

VELOCIDAD_LUZ_M_S = 299_792_458.0
RADIO_TIERRA_M_DEFECTO = 6_371_008.8
CRS_WGS84_AUTHID = "EPSG:4326"


# =============================================================================
# CONFIGURACIÓN
# =============================================================================

@dataclass
class ConfiguracionLDV:
    # Capas y campos descriptivos.
    nombre_dem: str = "DEM"
    nombre_origen: str = "origen"
    nombre_destino: str = "destino"
    campo_id_origen: Optional[str] = None
    campo_nombre_origen: Optional[str] = None
    campo_id_destino: Optional[str] = None
    campo_nombre_destino: Optional[str] = None
    usar_solo_seleccionados: bool = False

    # Manejo de pares. Se fijan internamente para simplificar la interfaz.
    omitir_autoenlaces: bool = True
    autoenlace_por_id_logico: bool = False
    omitir_pares_simetricos: bool = True
    capas_representan_mismo_conjunto: bool = False
    tolerancia_coincidencia_m: float = 0.01

    # Radio y alturas.
    alturas_origen_m: Sequence[float] = field(
        default_factory=lambda: (10.0, 20.0, 30.0)
    )
    alturas_destino_m: Sequence[float] = field(
        default_factory=lambda: (10.0, 20.0, 30.0)
    )
    frecuencia_mhz: float = 7000.0
    porcentaje_fresnel_requerido: float = 100.0
    margen_adicional_m: float = 0.0

    # Distancia y prefiltro internos.
    distancia_maxima_m: float = 30_000.0
    margen_prefiltro_m: float = 250.0
    tolerancia_distancia_m: float = 0.05

    # Curvatura.
    usar_curvatura_terrestre: bool = True
    factor_k: float = 4.0 / 3.0
    radio_tierra_m: float = RADIO_TIERRA_M_DEFECTO

    # Muestreo interno del DEM.
    intervalo_muestreo_m: Optional[float] = None
    max_muestras: int = 20_000
    banda_dem: int = 1
    tamano_bloque_cache: int = 256
    max_bloques_cache: int = 128
    tolerancia_despeje_m: float = 1e-6

    # Salidas optimizadas: una sola tabla espacial y dos vistas/CSV.
    carpeta_salida: Optional[str] = None
    grupo_salida: str = "LDV - análisis masivo"
    nombre_capa_enlaces: str = "LDV_Enlaces"
    nombre_capa_viables: str = "LDV_Enlaces_cumplen_criterio_geometrico"
    nombre_gpkg: str = "ldv_resultados.gpkg"
    nombre_csv_enlaces: str = "LDV_Enlaces_total.csv"
    nombre_csv_viables: str = "LDV_Enlaces_cumplen_criterio_geometrico.csv"
    exportar_shapefile: bool = False
    nombre_shp_enlaces: str = "LDV_Enlaces_total.shp"
    nombre_shp_viables: str = "LDV_Enlaces_criterio_geometrico.shp"
    mostrar_progreso_cada_origenes: int = 25
    procesar_eventos_cada_origenes: int = 10

    def validar(self) -> None:
        self.alturas_origen_m = normalizar_alturas(
            self.alturas_origen_m, "alturas_origen_m"
        )
        self.alturas_destino_m = normalizar_alturas(
            self.alturas_destino_m, "alturas_destino_m"
        )
        validar_positivo(self.frecuencia_mhz, "frecuencia_mhz")
        validar_positivo(
            self.porcentaje_fresnel_requerido,
            "porcentaje_fresnel_requerido",
            permitir_cero=True,
        )
        validar_positivo(self.distancia_maxima_m, "distancia_maxima_m")
        validar_positivo(
            self.margen_prefiltro_m, "margen_prefiltro_m", permitir_cero=True
        )
        validar_positivo(
            self.tolerancia_coincidencia_m,
            "tolerancia_coincidencia_m",
            permitir_cero=True,
        )
        validar_positivo(
            self.tolerancia_distancia_m,
            "tolerancia_distancia_m",
            permitir_cero=True,
        )
        if self.usar_curvatura_terrestre:
            validar_positivo(self.factor_k, "factor_k")
            validar_positivo(self.radio_tierra_m, "radio_tierra_m")
        if self.intervalo_muestreo_m is not None:
            validar_positivo(self.intervalo_muestreo_m, "intervalo_muestreo_m")
        if int(self.max_muestras) < 3:
            raise ValueError("max_muestras debe ser al menos 3.")
        if not str(self.carpeta_salida or "").strip():
            raise ValueError("La carpeta base de salida es obligatoria.")


@dataclass
class ConfiguracionPerfiles:
    nombre_dem: str = "DEM"
    nombre_capa_enlaces: str = "LDV_Enlaces_total"
    escenarios_solicitados: Sequence[Tuple[str, float, float]] = field(default_factory=tuple)
    usar_seleccion_qgis: bool = True
    maximo_enlaces: int = 10
    carpeta_salida: Optional[str] = None
    grupo_salida: str = "LDV - perfiles seleccionados"
    nombre_capa_perfil: str = "LDV_Perfiles_detallados"
    nombre_capa_criticos: str = "LDV_Puntos_criticos_detallados"
    nombre_gpkg: str = "ldv_perfiles_seleccionados.gpkg"
    generar_csv: bool = True
    generar_png: bool = True
    mostrar_graficos: bool = True
    banda_dem: int = 1
    tamano_bloque_cache: int = 256
    max_bloques_cache: int = 128
    tolerancia_despeje_m: float = 1e-6
    usar_cache_perfil: bool = False


@dataclass
class PuntoPreparado:
    rol: str
    fid: int
    uid: str
    nombre: str
    token: str
    punto_ll: QgsPointXY
    punto_raster: QgsPointXY
    elevacion_dsm_m: float
    valido: bool
    error: str = ""
    orden: int = 0


@dataclass
class PerfilBase:
    distancias_m: np.ndarray
    longitudes: np.ndarray
    latitudes: np.ndarray
    xs_raster: np.ndarray
    ys_raster: np.ndarray
    terreno_m: np.ndarray
    intervalo_real_m: float
    pixel_x_m: float
    pixel_y_m: float


# =============================================================================
# VALIDACIÓN Y UTILIDADES
# =============================================================================

def validar_positivo(valor, nombre: str, permitir_cero: bool = False) -> float:
    numero = float(valor)
    valido = numero >= 0 if permitir_cero else numero > 0
    if not math.isfinite(numero) or not valido:
        condicion = "no negativo" if permitir_cero else "mayor que cero"
        raise ValueError(f"{nombre} debe ser finito y {condicion}.")
    return numero


def normalizar_alturas(valores: Sequence[float], nombre: str) -> Tuple[float, ...]:
    if valores is None:
        raise ValueError(f"{nombre} no puede ser None.")
    resultado = sorted(
        {
            validar_positivo(v, f"valor de {nombre}", permitir_cero=True)
            for v in valores
        }
    )
    if not resultado:
        raise ValueError(f"{nombre} debe contener al menos una altura.")
    return tuple(float(v) for v in resultado)


def parsear_alturas_configuradas(texto) -> Tuple[float, ...]:
    """Convierte el campo compacto de alturas en una serie ordenada."""
    if texto is None:
        return tuple()
    if isinstance(texto, (list, tuple, np.ndarray)):
        valores = texto
    else:
        cadena = str(texto).strip()
        if not cadena:
            return tuple()
        if cadena.startswith("["):
            valores = json.loads(cadena)
        else:
            valores = [p.strip() for p in cadena.split(",") if p.strip()]
    return tuple(float(v) for v in valores)


def decodificar_frontera_claridad(
    alturas_origen,
    alturas_destino,
    frontera_indices,
) -> Tuple[Tuple[float, ...], Tuple[float, ...], Tuple[int, ...]]:
    """Valida y devuelve la codificación exacta de claridad de un enlace.

    ``frontera_indices[i]`` es el índice mínimo admisible de destino para la
    altura de origen ``i``. El valor -1 significa que ninguna altura de destino
    configurada cumple. La matriz completa se reconstruye con ``j >= índice``.
    """
    alt_o = parsear_alturas_configuradas(alturas_origen)
    alt_d = parsear_alturas_configuradas(alturas_destino)
    if frontera_indices is None or str(frontera_indices).strip() == "":
        frontera = tuple()
    elif isinstance(frontera_indices, (list, tuple, np.ndarray)):
        frontera = tuple(int(v) for v in frontera_indices)
    else:
        frontera = tuple(int(v) for v in json.loads(str(frontera_indices)))

    if len(frontera) != len(alt_o):
        raise ValueError(
            "La frontera de claridad no tiene una entrada por altura de origen."
        )
    for indice in frontera:
        if indice < -1 or indice >= len(alt_d):
            raise ValueError("La frontera contiene un índice de destino inválido.")
    return alt_o, alt_d, frontera


def combinaciones_admisibles_desde_frontera(
    alturas_origen,
    alturas_destino,
    frontera_indices,
) -> List[Tuple[float, float]]:
    """Reconstruye exactamente las combinaciones discretas que cumplen claridad."""
    alt_o, alt_d, frontera = decodificar_frontera_claridad(
        alturas_origen, alturas_destino, frontera_indices
    )
    return [
        (h_o, alt_d[j])
        for i, h_o in enumerate(alt_o)
        if frontera[i] >= 0
        for j in range(frontera[i], len(alt_d))
    ]


def combinacion_admisible_desde_frontera(
    alturas_origen,
    alturas_destino,
    frontera_indices,
    h_origen: float,
    h_destino: float,
    tolerancia: float = 1e-9,
) -> bool:
    """Consulta una combinación configurada sin recalcular el perfil."""
    alt_o, alt_d, frontera = decodificar_frontera_claridad(
        alturas_origen, alturas_destino, frontera_indices
    )

    def buscar(valores, objetivo):
        for indice, valor in enumerate(valores):
            if math.isclose(valor, float(objetivo), rel_tol=0.0, abs_tol=tolerancia):
                return indice
        raise ValueError(f"La altura {objetivo:g} no pertenece a la serie configurada.")

    i = buscar(alt_o, h_origen)
    j = buscar(alt_d, h_destino)
    minimo = frontera[i]
    return minimo >= 0 and j >= minimo


def obtener_capa(nombre: str, tipo):
    coincidencias = QgsProject.instance().mapLayersByName(nombre)
    capas = [c for c in coincidencias if isinstance(c, tipo)]
    if not capas:
        raise ValueError(f"No se encontró una capa válida llamada {nombre!r}.")
    if len(capas) > 1:
        print(
            f"[ADVERTENCIA] Hay {len(capas)} capas llamadas {nombre!r}; "
            "se usará la primera."
        )
    capa = capas[0]
    if not capa.isValid():
        raise RuntimeError(f"La capa {nombre!r} no es válida.")
    return capa


def verificar_capa_puntos(capa: QgsVectorLayer, rol: str) -> None:
    if QgsWkbTypes.geometryType(capa.wkbType()) != QgsWkbTypes.PointGeometry:
        raise TypeError(f"La capa de {rol} debe ser puntual.")
    if not capa.crs().isValid():
        raise ValueError(f"La capa de {rol} no tiene un CRS válido.")


def fuente_gdal(capa_raster: QgsRasterLayer) -> str:
    if capa_raster.providerType() != "gdal":
        raise ValueError("El DEM debe ser accesible mediante el proveedor GDAL.")
    return capa_raster.source().split("|", 1)[0]


def transformar_punto(
    punto: QgsPointXY,
    crs_origen: QgsCoordinateReferenceSystem,
    crs_destino: QgsCoordinateReferenceSystem,
) -> QgsPointXY:
    if crs_origen == crs_destino:
        return QgsPointXY(punto)
    transformacion = QgsCoordinateTransform(
        crs_origen,
        crs_destino,
        QgsProject.instance().transformContext(),
    )
    return QgsPointXY(transformacion.transform(punto))


def extraer_punto(geometria: QgsGeometry) -> QgsPointXY:
    if geometria is None or geometria.isEmpty():
        raise ValueError("geometría vacía")
    if geometria.isMultipart():
        puntos = geometria.asMultiPoint()
        if len(puntos) != 1:
            raise ValueError("geometría multipunto con más de un punto")
        return QgsPointXY(puntos[0])
    return QgsPointXY(geometria.asPoint())


def resolver_uid(feature: QgsFeature, campo_id: Optional[str]) -> str:
    if campo_id:
        if feature.fields().indexFromName(campo_id) < 0:
            raise ValueError(f"No existe el campo identificador {campo_id!r}.")
        valor = feature[campo_id]
        if valor is None or str(valor).strip() == "":
            return f"FID_{int(feature.id())}"
        return str(valor)
    return str(int(feature.id()))


def resolver_nombre(
    feature: QgsFeature, campo_nombre: Optional[str], uid: str
) -> str:
    if campo_nombre:
        if feature.fields().indexFromName(campo_nombre) < 0:
            raise ValueError(f"No existe el campo de nombre {campo_nombre!r}.")
        valor = feature[campo_nombre]
        if valor is not None and str(valor).strip():
            return str(valor)
    return str(uid)


def nombre_seguro(texto: str, maximo: int = 100) -> str:
    limpio = re.sub(r"[^\w\-]+", "_", str(texto), flags=re.UNICODE).strip("_")
    return (limpio or "sin_id")[:maximo]


def carpeta_salida(proyecto: QgsProject, ruta_dem: str, configurada: Optional[str]) -> Path:
    if configurada:
        carpeta = Path(configurada)
    elif proyecto.homePath():
        carpeta = Path(proyecto.homePath()) / "LDV_resultados_lote"
    else:
        carpeta = Path(ruta_dem).resolve().parent / "LDV_resultados_lote"
    carpeta.mkdir(parents=True, exist_ok=True)
    return carpeta


def valor_json(valor):
    if isinstance(valor, (np.integer,)):
        return int(valor)
    if isinstance(valor, (np.floating,)):
        return float(valor)
    if isinstance(valor, (np.bool_,)):
        return bool(valor)
    if isinstance(valor, Path):
        return str(valor)
    if isinstance(valor, QgsPointXY):
        return [valor.x(), valor.y()]
    return valor


def eliminar_capas_por_nombre(nombre: str) -> None:
    proyecto = QgsProject.instance()
    for capa in proyecto.mapLayersByName(nombre):
        proyecto.removeMapLayer(capa.id())


def agregar_a_grupo(capa: QgsVectorLayer, nombre_grupo: str) -> None:
    proyecto = QgsProject.instance()
    raiz = proyecto.layerTreeRoot()
    grupo = raiz.findGroup(nombre_grupo) or raiz.addGroup(nombre_grupo)
    proyecto.addMapLayer(capa, False)
    grupo.addLayer(capa)


def crear_medidor_wgs84() -> QgsDistanceArea:
    medidor = QgsDistanceArea()
    medidor.setSourceCrs(
        QgsCoordinateReferenceSystem(CRS_WGS84_AUTHID),
        QgsProject.instance().transformContext(),
    )
    medidor.setEllipsoid("WGS84")
    return medidor


# =============================================================================
# MUESTREADOR BILINEAL VECTORIAL CON CACHÉ LRU
# =============================================================================

class MuestreadorRasterBilineal:
    """Interpolación bilineal estricta de cuatro vecinos.

    Una muestra solo se considera válida cuando todos los vecinos que aportan
    peso distinto de cero contienen elevaciones válidas. No se renormalizan
    pesos para rellenar NoData ni huecos fuera de cobertura.
    """

    def __init__(
        self,
        dataset,
        numero_banda: int = 1,
        tamano_bloque: int = 256,
        max_bloques: int = 128,
    ):
        self.dataset = dataset
        self.band = dataset.GetRasterBand(int(numero_banda))
        if self.band is None:
            raise ValueError(f"No existe la banda {numero_banda} en el DEM.")

        self.columnas = int(dataset.RasterXSize)
        self.filas = int(dataset.RasterYSize)
        self.gt = dataset.GetGeoTransform()
        inversa = gdal.InvGeoTransform(self.gt)
        if (
            isinstance(inversa, tuple)
            and len(inversa) == 2
            and isinstance(inversa[0], (bool, int))
        ):
            exito, inv_gt = inversa
            if not exito:
                raise RuntimeError("No se pudo invertir la geotransformación.")
            self.inv_gt = inv_gt
        else:
            self.inv_gt = inversa

        self.nodata = self.band.GetNoDataValue()
        self.tamano_bloque = int(tamano_bloque)
        self.max_bloques = int(max_bloques)
        self.cache: OrderedDict[Tuple[int, int], np.ndarray] = OrderedDict()
        self.bloques_leidos = 0
        self.consultas = 0
        self.muestras_invalidas = 0

    def _leer_bloque(self, bloque_x: int, bloque_y: int) -> Optional[np.ndarray]:
        clave = (int(bloque_x), int(bloque_y))
        if clave in self.cache:
            arreglo = self.cache.pop(clave)
            self.cache[clave] = arreglo
            return arreglo

        xoff = clave[0] * self.tamano_bloque
        yoff = clave[1] * self.tamano_bloque
        xsize = min(self.tamano_bloque, self.columnas - xoff)
        ysize = min(self.tamano_bloque, self.filas - yoff)
        if xsize <= 0 or ysize <= 0:
            return None

        arreglo = self.band.ReadAsArray(xoff, yoff, xsize, ysize)
        if arreglo is None:
            raise RuntimeError(f"No se pudo leer el bloque ráster {clave}.")

        self.bloques_leidos += 1
        if len(self.cache) >= self.max_bloques:
            self.cache.popitem(last=False)
        self.cache[clave] = arreglo
        return arreglo

    def _valores_celdas(self, columnas: np.ndarray, filas: np.ndarray) -> np.ndarray:
        columnas = np.asarray(columnas, dtype=np.int64)
        filas = np.asarray(filas, dtype=np.int64)
        salida = np.full(columnas.shape, np.nan, dtype=np.float64)

        mascara = (
            (columnas >= 0)
            & (filas >= 0)
            & (columnas < self.columnas)
            & (filas < self.filas)
        )
        if not np.any(mascara):
            return salida

        indices_globales = np.flatnonzero(mascara)
        cols = columnas[mascara]
        rows = filas[mascara]
        bloques_x = cols // self.tamano_bloque
        bloques_y = rows // self.tamano_bloque
        claves = np.column_stack((bloques_x, bloques_y))
        unicas, inversa = np.unique(claves, axis=0, return_inverse=True)

        for numero, (bloque_x, bloque_y) in enumerate(unicas):
            seleccion_local = np.flatnonzero(inversa == numero)
            indices_salida = indices_globales[seleccion_local]
            arreglo = self._leer_bloque(int(bloque_x), int(bloque_y))
            if arreglo is None:
                continue

            cols_local = cols[seleccion_local] - int(bloque_x) * self.tamano_bloque
            rows_local = rows[seleccion_local] - int(bloque_y) * self.tamano_bloque
            valores = np.asarray(arreglo[rows_local, cols_local], dtype=np.float64)

            validos = np.isfinite(valores)
            if self.nodata is not None:
                validos &= ~np.isclose(
                    valores, float(self.nodata), rtol=0.0, atol=1e-8
                )
            salida[indices_salida[validos]] = valores[validos]

        return salida

    def muestras_bilineales(self, xs, ys) -> np.ndarray:
        xs = np.asarray(xs, dtype=np.float64)
        ys = np.asarray(ys, dtype=np.float64)
        if xs.shape != ys.shape:
            raise ValueError("xs e ys deben tener la misma forma.")

        self.consultas += int(xs.size)
        pixel = self.inv_gt[0] + self.inv_gt[1] * xs + self.inv_gt[2] * ys
        linea = self.inv_gt[3] + self.inv_gt[4] * xs + self.inv_gt[5] * ys

        columna_f = pixel - 0.5
        fila_f = linea - 0.5
        c0 = np.floor(columna_f).astype(np.int64)
        r0 = np.floor(fila_f).astype(np.int64)
        c1 = c0 + 1
        r1 = r0 + 1
        dx = columna_f - c0
        dy = fila_f - r0

        especificaciones = (
            (c0, r0, (1.0 - dx) * (1.0 - dy)),
            (c1, r0, dx * (1.0 - dy)),
            (c0, r1, (1.0 - dx) * dy),
            (c1, r1, dx * dy),
        )

        # Bilinear estricta: un vecino requerido que sea NoData/fuera de
        # cobertura invalida la muestra. No se renormalizan los pesos restantes.
        suma = np.zeros(xs.shape, dtype=np.float64)
        todos_validos = np.ones(xs.shape, dtype=bool)
        eps_peso = 1e-15
        for columnas, filas, pesos in especificaciones:
            valores = self._valores_celdas(columnas, filas)
            requeridos = pesos > eps_peso
            validos = np.isfinite(valores)
            todos_validos &= (~requeridos) | validos
            usar = requeridos & validos
            suma[usar] += valores[usar] * pesos[usar]

        salida = np.full(xs.shape, np.nan, dtype=np.float64)
        salida[todos_validos] = suma[todos_validos]
        self.muestras_invalidas += int(np.count_nonzero(~todos_validos))
        return salida

    def muestra_bilineal(self, x: float, y: float) -> float:
        return float(self.muestras_bilineales([x], [y])[0])


# =============================================================================
# GEODESIA, TRANSFORMACIÓN VECTORIAL Y RESOLUCIÓN LOCAL
# =============================================================================

class MotorGeodesico:
    def __init__(self, crs_raster: QgsCoordinateReferenceSystem):
        self.medidor = crear_medidor_wgs84()
        self.geod = Geod(ellps="WGS84") if Geod is not None else None
        self.transformador_raster = None
        if Transformer is not None and PyprojCRS is not None:
            try:
                crs_destino = PyprojCRS.from_wkt(crs_raster.toWkt())
                self.transformador_raster = Transformer.from_crs(
                    "EPSG:4326", crs_destino, always_xy=True
                )
            except Exception:
                self.transformador_raster = None

        self.qgis_ll_raster = QgsCoordinateTransform(
            QgsCoordinateReferenceSystem(CRS_WGS84_AUTHID),
            crs_raster,
            QgsProject.instance().transformContext(),
        )

    def inversa(self, p1: QgsPointXY, p2: QgsPointXY) -> Tuple[float, float]:
        """Devuelve azimut inicial en grados y distancia en metros."""
        if self.geod is not None:
            azimut, _, distancia = self.geod.inv(
                p1.x(), p1.y(), p2.x(), p2.y()
            )
            return float(azimut), float(distancia)
        distancia = float(self.medidor.measureLine(p1, p2))
        azimut_rad = float(self.medidor.bearing(p1, p2))
        return math.degrees(azimut_rad), distancia

    def puntos_perfil(
        self,
        p1: QgsPointXY,
        p2: QgsPointXY,
        distancias_m: np.ndarray,
        azimut_grados: Optional[float] = None,
    ) -> Tuple[np.ndarray, np.ndarray]:
        if azimut_grados is None:
            azimut_grados, _ = self.inversa(p1, p2)

        if self.geod is not None:
            n = len(distancias_m)
            lons, lats, _ = self.geod.fwd(
                np.full(n, p1.x(), dtype=np.float64),
                np.full(n, p1.y(), dtype=np.float64),
                np.full(n, azimut_grados, dtype=np.float64),
                np.asarray(distancias_m, dtype=np.float64),
            )
            lons = np.asarray(lons, dtype=np.float64)
            lats = np.asarray(lats, dtype=np.float64)
        else:
            azimut_rad = math.radians(azimut_grados)
            puntos = [
                self.medidor.computeSpheroidProject(p1, float(d), azimut_rad)
                for d in distancias_m
            ]
            lons = np.fromiter((p.x() for p in puntos), dtype=np.float64)
            lats = np.fromiter((p.y() for p in puntos), dtype=np.float64)

        lons[0], lats[0] = p1.x(), p1.y()
        lons[-1], lats[-1] = p2.x(), p2.y()
        return lons, lats

    def transformar_a_raster(
        self, lons: np.ndarray, lats: np.ndarray
    ) -> Tuple[np.ndarray, np.ndarray]:
        if self.transformador_raster is not None:
            xs, ys = self.transformador_raster.transform(lons, lats)
            return np.asarray(xs, dtype=np.float64), np.asarray(ys, dtype=np.float64)

        puntos = [
            self.qgis_ll_raster.transform(QgsPointXY(float(lon), float(lat)))
            for lon, lat in zip(lons, lats)
        ]
        xs = np.fromiter((p.x() for p in puntos), dtype=np.float64)
        ys = np.fromiter((p.y() for p in puntos), dtype=np.float64)
        return xs, ys


def estimar_pixel_metros(
    dataset,
    punto_medio_raster: QgsPointXY,
    crs_raster: QgsCoordinateReferenceSystem,
) -> Tuple[float, float, float]:
    gt = dataset.GetGeoTransform()
    punto_col = QgsPointXY(
        punto_medio_raster.x() + gt[1], punto_medio_raster.y() + gt[4]
    )
    punto_fil = QgsPointXY(
        punto_medio_raster.x() + gt[2], punto_medio_raster.y() + gt[5]
    )
    crs_ll = QgsCoordinateReferenceSystem(CRS_WGS84_AUTHID)
    centro_ll = transformar_punto(punto_medio_raster, crs_raster, crs_ll)
    col_ll = transformar_punto(punto_col, crs_raster, crs_ll)
    fil_ll = transformar_punto(punto_fil, crs_raster, crs_ll)
    medidor = crear_medidor_wgs84()
    pixel_x = float(medidor.measureLine(centro_ll, col_ll))
    pixel_y = float(medidor.measureLine(centro_ll, fil_ll))
    validos = [v for v in (pixel_x, pixel_y) if math.isfinite(v) and v > 0]
    if not validos:
        raise RuntimeError("No se pudo estimar la resolución métrica local del DEM.")
    return min(validos), pixel_x, pixel_y


def rectangulo_prefiltro_geodesico(
    punto_ll: QgsPointXY,
    radio_m: float,
    medidor: QgsDistanceArea,
    numero_rumbos: int = 16,
) -> QgsRectangle:
    puntos = [
        medidor.computeSpheroidProject(
            punto_ll,
            float(radio_m),
            2.0 * math.pi * i / numero_rumbos,
        )
        for i in range(numero_rumbos)
    ]
    xs = [p.x() for p in puntos]
    ys = [p.y() for p in puntos]
    # Relleno minúsculo para absorber redondeos del índice/transformación.
    relleno = 1e-10
    return QgsRectangle(
        min(xs) - relleno,
        min(ys) - relleno,
        max(xs) + relleno,
        max(ys) + relleno,
    )


# =============================================================================
# PREPARACIÓN DE PUNTOS E ÍNDICE ESPACIAL
# =============================================================================

def preparar_capa_puntos(
    capa: QgsVectorLayer,
    rol: str,
    campo_id: Optional[str],
    campo_nombre: Optional[str],
    crs_raster: QgsCoordinateReferenceSystem,
    muestreador: MuestreadorRasterBilineal,
    usar_solo_seleccionados: bool = False,
) -> List[PuntoPreparado]:
    verificar_capa_puntos(capa, rol)
    crs_ll = QgsCoordinateReferenceSystem(CRS_WGS84_AUTHID)
    transformacion_ll = QgsCoordinateTransform(
        capa.crs(), crs_ll, QgsProject.instance().transformContext()
    )
    transformacion_raster = QgsCoordinateTransform(
        capa.crs(), crs_raster, QgsProject.instance().transformContext()
    )
    registros: List[PuntoPreparado] = []
    posiciones_validas: List[int] = []
    xs: List[float] = []
    ys: List[float] = []
    features = (
        capa.selectedFeatures()
        if usar_solo_seleccionados and capa.selectedFeatureCount() > 0
        else capa.getFeatures()
    )
    for orden, feature in enumerate(features):
        uid = resolver_uid(feature, campo_id)
        nombre = resolver_nombre(feature, campo_nombre, uid)
        token = f"{capa.name()}|{int(feature.id())}|{uid}"
        try:
            punto = extraer_punto(feature.geometry())
            punto_ll = QgsPointXY(transformacion_ll.transform(punto))
            punto_raster = QgsPointXY(transformacion_raster.transform(punto))
            registro = PuntoPreparado(
                rol=rol, fid=int(feature.id()), uid=uid, nombre=nombre,
                token=token, punto_ll=punto_ll, punto_raster=punto_raster,
                elevacion_dsm_m=float("nan"), valido=True, orden=orden,
            )
            posiciones_validas.append(len(registros))
            xs.append(punto_raster.x())
            ys.append(punto_raster.y())
        except Exception as error:
            registro = PuntoPreparado(
                rol=rol, fid=int(feature.id()), uid=uid, nombre=nombre,
                token=token, punto_ll=QgsPointXY(), punto_raster=QgsPointXY(),
                elevacion_dsm_m=float("nan"), valido=False,
                error=str(error), orden=orden,
            )
        registros.append(registro)
    if posiciones_validas:
        elevaciones = muestreador.muestras_bilineales(xs, ys)
        for posicion, z in zip(posiciones_validas, elevaciones):
            registro = registros[posicion]
            registro.elevacion_dsm_m = float(z)
            if not math.isfinite(float(z)):
                registro.valido = False
                registro.error = "sin elevación DEM válida (NoData, borde o fuera de cobertura)"
    return registros


def construir_indice_objetivos(
    objetivos: Sequence[PuntoPreparado],
) -> Tuple[QgsSpatialIndex, Dict[int, PuntoPreparado]]:
    indice = QgsSpatialIndex()
    mapa: Dict[int, PuntoPreparado] = {}
    siguiente_id = 1
    for registro in objetivos:
        if not registro.valido:
            continue
        feature = QgsFeature()
        feature.setId(siguiente_id)
        feature.setGeometry(QgsGeometry.fromPointXY(registro.punto_ll))
        indice.addFeature(feature)
        mapa[siguiente_id] = registro
        siguiente_id += 1
    return indice, mapa


def escribir_puntos_preparados_csv(
    ruta: Path,
    origenes: Sequence[PuntoPreparado],
    objetivos: Sequence[PuntoPreparado],
) -> None:
    campos = [
        "rol",
        "fid",
        "id_logico",
        "longitud",
        "latitud",
        "x_raster",
        "y_raster",
        "elevacion_dem_m",
        "valido",
        "error",
    ]
    with ruta.open("w", newline="", encoding="utf-8-sig") as archivo:
        escritor = csv.DictWriter(archivo, fieldnames=campos, delimiter=";")
        escritor.writeheader()
        for r in list(origenes) + list(objetivos):
            escritor.writerow(
                {
                    "rol": r.rol,
                    "fid": r.fid,
                    "id_logico": r.uid,
                    "longitud": f"{r.punto_ll.x():.10f}" if r.valido else "",
                    "latitud": f"{r.punto_ll.y():.10f}" if r.valido else "",
                    "x_raster": f"{r.punto_raster.x():.6f}" if r.valido else "",
                    "y_raster": f"{r.punto_raster.y():.6f}" if r.valido else "",
                    "elevacion_dem_m": (
                        f"{r.elevacion_dsm_m:.6f}"
                        if math.isfinite(r.elevacion_dsm_m)
                        else ""
                    ),
                    "valido": int(r.valido),
                    "error": r.error,
                }
            )


# =============================================================================
# PERFIL Y EVALUACIÓN DE ALTURAS
# =============================================================================

def construir_perfil_base(
    origen: PuntoPreparado,
    objetivo: PuntoPreparado,
    distancia_total_m: float,
    azimut_grados: float,
    dataset,
    crs_raster: QgsCoordinateReferenceSystem,
    motor_geodesico: MotorGeodesico,
    muestreador: MuestreadorRasterBilineal,
    configuracion: ConfiguracionLDV,
    numero_muestras_forzado: Optional[int] = None,
) -> PerfilBase:
    if numero_muestras_forzado is not None:
        numero_muestras = max(3, int(numero_muestras_forzado))
        numero_segmentos = numero_muestras - 1
    else:
        punto_medio_ll = motor_geodesico.medidor.computeSpheroidProject(
            origen.punto_ll,
            distancia_total_m / 2.0,
            math.radians(azimut_grados),
        )
        punto_medio_raster = QgsPointXY(
            motor_geodesico.qgis_ll_raster.transform(punto_medio_ll)
        )
        pixel_min_m, pixel_x_m, pixel_y_m = estimar_pixel_metros(
            dataset, punto_medio_raster, crs_raster
        )
        intervalo = (
            pixel_min_m / 2.0
            if configuracion.intervalo_muestreo_m is None
            else float(configuracion.intervalo_muestreo_m)
        )
        numero_segmentos = max(2, int(math.ceil(distancia_total_m / intervalo)))
        numero_segmentos = min(numero_segmentos, int(configuracion.max_muestras) - 1)
        numero_muestras = numero_segmentos + 1

    distancias = np.linspace(
        0.0, distancia_total_m, numero_segmentos + 1, dtype=np.float64
    )
    intervalo_real = float(distancia_total_m / numero_segmentos)
    lons, lats = motor_geodesico.puntos_perfil(
        origen.punto_ll,
        objetivo.punto_ll,
        distancias,
        azimut_grados,
    )
    xs, ys = motor_geodesico.transformar_a_raster(lons, lats)
    terreno = np.empty(len(xs), dtype=np.float64)
    terreno[0] = origen.elevacion_dsm_m
    terreno[-1] = objetivo.elevacion_dsm_m
    if len(xs) > 2:
        # Los extremos ya se muestrearon durante la preparación de las capas.
        terreno[1:-1] = muestreador.muestras_bilineales(xs[1:-1], ys[1:-1])

    # NoData estricto: ningún perfil se evalúa ni se grafica si contiene
    # muestras sin soporte completo de elevación. Esto evita convertir huecos
    # del ráster en superficies interpoladas artificialmente optimistas.
    if np.any(~np.isfinite(terreno)):
        posiciones = np.flatnonzero(~np.isfinite(terreno))
        muestra = ", ".join(
            f"{distancias[i] / 1000.0:.3f} km" for i in posiciones[:8]
        )
        raise RuntimeError(
            f"{len(posiciones)} muestras del perfil no tienen elevación válida "
            f"(NoData, borde o fuera de cobertura). La interpolación bilineal "
            f"estricta no rellena huecos; primeras posiciones: {muestra}"
        )

    # Si se forzó el número de muestras, igualmente se informa resolución local.
    punto_medio = QgsPointXY(float(xs[len(xs) // 2]), float(ys[len(ys) // 2]))
    _, pixel_x_m, pixel_y_m = estimar_pixel_metros(dataset, punto_medio, crs_raster)

    return PerfilBase(
        distancias_m=distancias,
        longitudes=lons,
        latitudes=lats,
        xs_raster=xs,
        ys_raster=ys,
        terreno_m=terreno,
        intervalo_real_m=intervalo_real,
        pixel_x_m=float(pixel_x_m),
        pixel_y_m=float(pixel_y_m),
    )


def calcular_radio_fresnel(
    distancias_m: np.ndarray, distancia_total_m: float, frecuencia_hz: float
) -> np.ndarray:
    d1 = distancias_m
    d2 = distancia_total_m - distancias_m
    termino = (
        (VELOCIDAD_LUZ_M_S / frecuencia_hz)
        * d1
        * d2
        / distancia_total_m
    )
    return np.sqrt(np.maximum(termino, 0.0)).astype(np.float64, copy=False)


def clasificar_escenario(
    cumple_los: bool, cumple_requerido: bool, cumple_f100: bool, porcentaje: float
) -> str:
    if not cumple_los:
        return "EJE_DIRECTO_OBSTRUIDO"
    if not cumple_requerido:
        return "EJE_DIRECTO_LIBRE_SIN_DESPEJAMIENTO_REQUERIDO"
    if cumple_f100 and porcentaje < 100.0 - 1e-9:
        return "CUMPLE_CRITERIO_GEOMETRICO_100_F1"
    texto = f"{porcentaje:g}".replace(".", "p")
    return f"CUMPLE_CRITERIO_GEOMETRICO_{texto}_F1"


def evaluar_combinaciones_enlace(
    perfil: PerfilBase,
    distancia_total_m: float,
    configuracion: ConfiguracionLDV,
) -> Tuple[List[Dict[str, object]], Dict[str, object]]:
    """Evalúa todas las alturas con vectorización por altura de origen.

    El perfil, la curvatura y Fresnel se calculan una sola vez. Para cada altura
    de origen se evalúan simultáneamente todas las alturas de destino mediante
    matrices NumPy. Durante esa misma evaluación se obtiene la frontera exacta
    de claridad: para cada altura de origen se registra el índice de la menor
    altura de destino que cumple el requisito. No se realiza una segunda
    evaluación ni un recorrido adicional del DEM.
    """
    terreno = perfil.terreno_m
    if np.any(~np.isfinite(terreno)):
        posiciones = np.flatnonzero(~np.isfinite(terreno))
        muestra = ", ".join(
            f"{perfil.distancias_m[i] / 1000.0:.3f} km" for i in posiciones[:8]
        )
        raise RuntimeError(
            f"{len(posiciones)} muestras del perfil no tienen elevación válida "
            f"(NoData, borde o fuera de cobertura). La interpolación bilineal "
            f"estricta no rellena huecos; primeras posiciones: {muestra}"
        )

    d = perfil.distancias_m
    curvatura = (
        d * (distancia_total_m - d)
        / (2.0 * configuracion.factor_k * configuracion.radio_tierra_m)
        if configuracion.usar_curvatura_terrestre
        else np.zeros_like(d)
    )
    terreno_efectivo = terreno + curvatura
    radio_f1 = calcular_radio_fresnel(
        d, distancia_total_m, configuracion.frecuencia_mhz * 1_000_000.0
    )
    fraccion_req = configuracion.porcentaje_fresnel_requerido / 100.0
    fraccion_d = d / distancia_total_m
    coef_o = 1.0 - fraccion_d
    coef_d = fraccion_d
    linea_base = terreno[0] + (terreno[-1] - terreno[0]) * fraccion_d

    # Solo las muestras interiores participan en el criterio de obstrucción.
    dist_i = d[1:-1]
    base_los_i = linea_base[1:-1] - terreno_efectivo[1:-1]
    coef_o_i = coef_o[1:-1]
    coef_d_i = coef_d[1:-1]
    radio_i = radio_f1[1:-1]
    req_radio_i = fraccion_req * radio_i + configuracion.margen_adicional_m
    alturas_d = np.asarray(configuracion.alturas_destino_m, dtype=np.float64)
    tol = float(configuracion.tolerancia_despeje_m)
    mascara_radio = radio_i > 1e-9

    resultados: List[Dict[str, object]] = []
    frontera_claridad_idx: List[int] = []
    numero = 0

    for h_o in configuracion.alturas_origen_m:
        # Filas = alturas de destino; columnas = muestras interiores.
        los = (
            base_los_i[None, :]
            + float(h_o) * coef_o_i[None, :]
            + alturas_d[:, None] * coef_d_i[None, :]
        )
        req = los - req_radio_i[None, :]
        f100 = los - radio_i[None, :]

        idx_los_rel = np.argmin(los, axis=1)
        idx_req_rel = np.argmin(req, axis=1)
        idx_f100_rel = np.argmin(f100, axis=1)
        filas = np.arange(len(alturas_d))
        min_los = los[filas, idx_los_rel]
        min_req = req[filas, idx_req_rel]
        min_f100 = f100[filas, idx_f100_rel]

        cumple_los_vector = min_los >= -tol
        cumple_req_vector = min_req >= -tol
        cumple_f100_vector = min_f100 >= -tol

        # Por monotonía, desde el primer destino que cumple todos los destinos
        # de mayor altura también cumplen. -1 indica que ninguno es admisible.
        if np.any(cumple_req_vector):
            frontera_claridad_idx.append(int(np.argmax(cumple_req_vector)))
        else:
            frontera_claridad_idx.append(-1)

        if np.any(mascara_radio):
            claridad = np.min(
                los[:, mascara_radio] / radio_i[mascara_radio][None, :] * 100.0,
                axis=1,
            )
        else:
            claridad = np.full(len(alturas_d), np.inf, dtype=np.float64)

        for j, h_d in enumerate(alturas_d):
            numero += 1
            cumple_los = bool(cumple_los_vector[j])
            cumple_req = bool(cumple_req_vector[j])
            cumple_f100 = bool(cumple_f100_vector[j])
            i_los = int(idx_los_rel[j]) + 1
            i_req = int(idx_req_rel[j]) + 1
            i_f100 = int(idx_f100_rel[j]) + 1
            escenario = f"H{float(h_o):g}m_H{float(h_d):g}m"
            resultados.append({
                "numero_escenario": numero,
                "escenario": escenario,
                "h_origen_m": float(h_o),
                "h_destino_m": float(h_d),
                "cota_antena_origen_m": float(terreno[0] + h_o),
                "cota_antena_destino_m": float(terreno[-1] + h_d),
                "estado": clasificar_escenario(
                    cumple_los,
                    cumple_req,
                    cumple_f100,
                    configuracion.porcentaje_fresnel_requerido,
                ),
                "cumple_los": cumple_los,
                "cumple_claridad": cumple_req,
                "cumple_f100": cumple_f100,
                "claridad_min_pct": float(claridad[j]),
                "margen_los_min_m": float(min_los[j]),
                "margen_claridad_min_m": float(min_req[j]),
                "margen_f100_min_m": float(min_f100[j]),
                "critico_los_km": float(dist_i[idx_los_rel[j]] / 1000.0),
                "critico_claridad_km": float(dist_i[idx_req_rel[j]] / 1000.0),
                "critico_f100_km": float(dist_i[idx_f100_rel[j]] / 1000.0),
                "indice_critico_los": i_los,
                "indice_critico_claridad": i_req,
                "indice_critico_f100": i_f100,
            })

    comunes: Dict[str, object] = {
        "f1max_m": float(np.max(radio_f1)),
        "curvatura_max_m": float(np.max(curvatura)),
        "frontera_claridad_idx": tuple(frontera_claridad_idx),
    }
    return resultados, comunes

def serializar_perfil_cache(perfil: PerfilBase) -> bytes:
    buffer = io.BytesIO()
    np.savez_compressed(
        buffer,
        distancias_m=perfil.distancias_m,
        longitudes=perfil.longitudes,
        latitudes=perfil.latitudes,
        terreno_m=perfil.terreno_m,
        intervalo_real_m=np.asarray([perfil.intervalo_real_m]),
        pixel_x_m=np.asarray([perfil.pixel_x_m]),
        pixel_y_m=np.asarray([perfil.pixel_y_m]),
    )
    return buffer.getvalue()


def cargar_perfil_cache(ruta_cache: Path, link_id: str, motor: MotorGeodesico) -> PerfilBase:
    with zipfile.ZipFile(ruta_cache, "r") as archivo:
        contenido = archivo.read(f"{link_id}.npz")
    with np.load(io.BytesIO(contenido), allow_pickle=False) as datos:
        distancias = np.asarray(datos["distancias_m"], dtype=np.float64)
        lons = np.asarray(datos["longitudes"], dtype=np.float64)
        lats = np.asarray(datos["latitudes"], dtype=np.float64)
        terreno = np.asarray(datos["terreno_m"], dtype=np.float64)
        intervalo = float(datos["intervalo_real_m"][0])
        pixel_x = float(datos["pixel_x_m"][0])
        pixel_y = float(datos["pixel_y_m"][0])
    xs, ys = motor.transformar_a_raster(lons, lats)
    return PerfilBase(distancias, lons, lats, xs, ys, terreno, intervalo, pixel_x, pixel_y)


def arreglos_escenario_detallado(
    perfil: PerfilBase,
    distancia_total_m: float,
    h_origen_m: float,
    h_objetivo_m: float,
    frecuencia_mhz: float,
    porcentaje_fresnel: float,
    margen_adicional_m: float,
    usar_curvatura: bool,
    factor_k: float,
    radio_tierra_m: float = RADIO_TIERRA_M_DEFECTO,
) -> Dict[str, np.ndarray]:
    d = perfil.distancias_m
    terreno = perfil.terreno_m
    curvatura = (
        d * (distancia_total_m - d) / (2.0 * factor_k * radio_tierra_m)
        if usar_curvatura else np.zeros_like(d)
    )
    terreno_efectivo = terreno + curvatura
    radio_f1 = calcular_radio_fresnel(d, distancia_total_m, frecuencia_mhz * 1_000_000.0)
    radio_req = porcentaje_fresnel / 100.0 * radio_f1
    cota_o, cota_d = terreno[0] + h_origen_m, terreno[-1] + h_objetivo_m
    linea = cota_o + (cota_d - cota_o) * (d / distancia_total_m)
    despeje_los = linea - terreno_efectivo
    limite_inf = linea - radio_req - margen_adicional_m
    limite_sup = linea + radio_req + margen_adicional_m
    return {
        "curvatura": curvatura,
        "terreno_efectivo": terreno_efectivo,
        "radio_f1": radio_f1,
        "radio_req": radio_req,
        "linea_vista": linea,
        "fresnel_inf": linea - radio_f1,
        "fresnel_sup": linea + radio_f1,
        "limite_req_inf": limite_inf,
        "limite_req_sup": limite_sup,
        "despeje_los": despeje_los,
        "despeje_req": despeje_los - radio_req - margen_adicional_m,
        "despeje_f100": despeje_los - radio_f1,
    }


# =============================================================================
# SALIDAS MASIVAS OPTIMIZADAS: UNA GEOMETRÍA POR ENLACE FÍSICO
# =============================================================================

CAMPOS_ENLACES = [
    # Identificación y lectura operativa.
    ("run_id", QVariant.String, 24),
    ("link_id", QVariant.String, 24),
    ("origen_id", QVariant.String, 120),
    ("origen_nombre", QVariant.String, 180),
    ("destino_id", QVariant.String, 120),
    ("destino_nombre", QVariant.String, 180),
    ("dist_km", QVariant.Double, 0),
    ("azimut_deg", QVariant.Double, 0),

    # Estado agregado del enlace físico.
    ("procesado", QVariant.Int, 0),
    ("estado", QVariant.String, 64),
    ("n_esc", QVariant.Int, 0),
    ("n_clar", QVariant.Int, 0),
    ("pct_esc_clar", QVariant.Double, 0),
    ("max_marg_m", QVariant.Double, 0),

    # Frontera discreta exacta. Para cada índice de alt_o_cfg, fr_clar_i
    # contiene el índice mínimo admisible en alt_d_cfg; -1 = ninguno.
    ("fr_clar_v", QVariant.Int, 0),
    ("alt_o_cfg", QVariant.String, 254),
    ("alt_d_cfg", QVariant.String, 254),
    ("fr_clar_i", QVariant.String, 254),

    # Referencias compactas para análisis posterior de alturas.
    ("h_o_extmin", QVariant.Double, 0),
    ("h_d_con_omin", QVariant.Double, 0),
    ("h_d_extmin", QVariant.Double, 0),
    ("h_o_con_dmin", QVariant.Double, 0),
    ("h_o_min_cl", QVariant.Double, 0),
    ("h_d_min_cl", QVariant.Double, 0),
    ("sum_alt_min", QVariant.Double, 0),
    ("h_o_minmax", QVariant.Double, 0),
    ("h_d_minmax", QVariant.Double, 0),
    ("alt_max_min", QVariant.Double, 0),
    ("h_o_max_cl", QVariant.Double, 0),
    ("h_d_max_cl", QVariant.Double, 0),

    # Configuración mínima para reproducir/explorar perfiles.
    ("clar_req_pc", QVariant.Double, 0),
    ("freq_mhz", QVariant.Double, 0),
    ("usar_curv", QVariant.Int, 0),
    ("factor_k", QVariant.Double, 0),
    ("dem_name", QVariant.String, 120),
    ("dem_src", QVariant.String, 254),
    ("dem_crs", QVariant.String, 120),
    ("dem_unit", QVariant.String, 32),

    # Calidad y resolución del perfil reconstruible.
    ("px_x_m", QVariant.Double, 0),
    ("px_y_m", QVariant.Double, 0),
    ("samp_m", QVariant.Double, 0),
    ("n_samp", QVariant.Int, 0),
    ("samp_warn", QVariant.Int, 0),

    # Rendimiento y control de errores.
    ("proc_ms", QVariant.Double, 0),
    ("error", QVariant.String, 254),
]


def _campos(definiciones) -> QgsFields:
    campos = QgsFields()
    for nombre, tipo, longitud in definiciones:
        campo = QgsField(nombre, tipo)
        if longitud:
            campo.setLength(longitud)
        campos.append(campo)
    return campos


def campos_qgis_resumen() -> QgsFields:
    return _campos(CAMPOS_ENLACES)


ALIASES_ENLACES = {
    # Se mantienen los nombres físicos históricos para compatibilidad con 0.5.x.
    "n_clar": "Escenarios que cumplen despejamiento",
    "pct_esc_clar": "Escenarios que cumplen despejamiento (%)",
    "max_marg_m": "Margen máximo respecto del criterio (m)",
    "fr_clar_v": "Versión de frontera de despejamiento",
    "fr_clar_i": "Frontera de despejamiento (índices)",
    "h_o_min_cl": "Altura origen - menor suma que cumple (m)",
    "h_d_min_cl": "Altura destino - menor suma que cumple (m)",
    "h_o_max_cl": "Altura origen - mayor margen (m)",
    "h_d_max_cl": "Altura destino - mayor margen (m)",
    "clar_req_pc": "Despejamiento requerido (% de F1)",
    "factor_k": "Factor k evaluado",
    "dem_crs": "CRS del modelo de elevación",
    "dem_unit": "Unidad vertical declarada por el ráster",
    "px_x_m": "Tamaño local de píxel X (m)",
    "px_y_m": "Tamaño local de píxel Y (m)",
    "samp_m": "Intervalo real del perfil (m)",
    "n_samp": "Número de muestras del perfil",
    "samp_warn": "Advertencia de muestreo más grueso que media celda",
}


def aplicar_aliases_enlaces(capa: QgsVectorLayer) -> None:
    """Aplica terminología visible actual sin romper el esquema histórico."""
    if capa is None or not capa.isValid():
        return
    for nombre, alias in ALIASES_ENLACES.items():
        indice = capa.fields().indexFromName(nombre)
        if indice >= 0:
            try:
                capa.setFieldAlias(indice, alias)
            except Exception:
                pass


def identificador_enlace(origen: PuntoPreparado, destino: PuntoPreparado) -> str:
    texto = f"{origen.token}\x1f{destino.token}".encode("utf-8")
    return "L" + hashlib.sha1(texto).hexdigest()[:14].upper()


def identificador_opcion(link_id: str, h_o: float, h_d: float) -> str:
    return f"{link_id}_H{h_o:g}_H{h_d:g}"


def crear_writer_gpkg(
    ruta: Path, nombre_capa: str, campos: QgsFields, wkb_type,
    crs: QgsCoordinateReferenceSystem, sobrescribir_archivo: bool,
):
    opciones = QgsVectorFileWriter.SaveVectorOptions()
    opciones.driverName = "GPKG"
    opciones.fileEncoding = "UTF-8"
    opciones.layerName = nombre_capa
    opciones.actionOnExistingFile = (
        QgsVectorFileWriter.CreateOrOverwriteFile if sobrescribir_archivo
        else QgsVectorFileWriter.CreateOrOverwriteLayer
    )
    writer = QgsVectorFileWriter.create(
        str(ruta), campos, wkb_type, crs,
        QgsProject.instance().transformContext(), opciones,
    )
    if writer.hasError() != QgsVectorFileWriter.NoError:
        mensaje = writer.errorMessage(); del writer
        raise RuntimeError(f"No se pudo crear {ruta}: {mensaje}")
    return writer


def cargar_capa_gpkg(ruta: Path, nombre_capa: str) -> QgsVectorLayer:
    capa = QgsVectorLayer(f"{ruta}|layername={nombre_capa}", nombre_capa, "ogr")
    if not capa.isValid():
        raise RuntimeError(f"No se pudo cargar {nombre_capa} desde {ruta}.")
    aplicar_aliases_enlaces(capa)
    return capa


def exportar_shapefiles_enlaces(
    ruta_gpkg: Path, nombre_capa: str, ruta_total: Path, ruta_claridad: Path
) -> Tuple[str, str]:
    """Exporta las dos visualizaciones a Shapefile cuando se solicita.

    El Shapefile conserva la geometría y los campos críticos de frontera. Por
    limitaciones del formato, los nombres mayores de diez caracteres pueden ser
    abreviados por OGR y los textos se limitan a 254 caracteres.
    """
    total = QgsVectorLayer(
        f"{ruta_gpkg}|layername={nombre_capa}", "LDV_Enlaces_total", "ogr"
    )
    claridad = QgsVectorLayer(
        f"{ruta_gpkg}|layername={nombre_capa}",
        "LDV_Enlaces_cumplen_criterio_geometrico",
        "ogr",
    )
    if not total.isValid() or not claridad.isValid():
        raise RuntimeError("No se pudo abrir la capa para exportar Shapefile.")
    claridad.setSubsetString('"n_clar" > 0')

    def guardar(capa, ruta):
        opciones = QgsVectorFileWriter.SaveVectorOptions()
        opciones.driverName = "ESRI Shapefile"
        opciones.fileEncoding = "UTF-8"
        opciones.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteFile
        resultado = QgsVectorFileWriter.writeAsVectorFormatV3(
            capa, str(ruta), QgsProject.instance().transformContext(), opciones
        )
        codigo = resultado[0] if isinstance(resultado, tuple) else resultado
        mensaje = resultado[1] if isinstance(resultado, tuple) and len(resultado) > 1 else ""
        if codigo != QgsVectorFileWriter.NoError:
            raise RuntimeError(f"No se pudo exportar {ruta.name}: {mensaje}")

    guardar(total, ruta_total)
    guardar(claridad, ruta_claridad)
    return str(ruta_total), str(ruta_claridad)


def _valor_csv(valor):
    if isinstance(valor, float):
        return "" if not math.isfinite(valor) else f"{valor:.10f}"
    return "" if valor is None else valor


def _crear_indices(ruta_gpkg: Path, enlaces: str) -> None:
    try:
        with sqlite3.connect(str(ruta_gpkg)) as con:
            for campo in ("link_id", "origen_id", "destino_id", "n_clar", "estado"):
                con.execute(
                    f'CREATE INDEX IF NOT EXISTS "idx_{enlaces}_{campo}" '
                    f'ON "{enlaces}" ("{campo}")'
                )
    except Exception as error:
        print(f"[ADVERTENCIA] No se pudieron crear índices auxiliares: {error}")


def _estado_resumen(resultados: Sequence[dict]) -> str:
    if not resultados:
        return "SIN_ESCENARIOS"
    if any(r["cumple_claridad"] for r in resultados):
        return "CUMPLE_CRITERIO_GEOMETRICO_LOS_FRESNEL"
    if any(r["cumple_los"] for r in resultados):
        return "EJE_DIRECTO_LIBRE_SIN_DESPEJAMIENTO_REQUERIDO"
    return "EJE_DIRECTO_OBSTRUIDO_EN_TODOS_LOS_ESCENARIOS"


def _resumen_resultados(
    resultados: Sequence[dict],
    perfil: PerfilBase,
    link_id: str,
    configuracion: ConfiguracionLDV,
    frontera_claridad_idx: Sequence[int],
):
    """Resume los escenarios ya evaluados sin otra pasada radioeléctrica.

    La frontera exacta y los escenarios de referencia se obtienen en el mismo
    recorrido de los resultados en memoria. No se vuelve a muestrear el DEM ni
    se construye otra matriz de escenarios.
    """
    n = len(resultados)
    n_clar = 0
    marg_max = -math.inf
    max_r = None
    min_suma_r = None
    min_max_r = None
    origen_min_r = None
    destino_min_r = None

    for r in resultados:
        margen = float(r["margen_claridad_min_m"])
        if max_r is None or margen > float(max_r["margen_claridad_min_m"]):
            max_r = r
            marg_max = margen

        if not r["cumple_claridad"]:
            continue

        n_clar += 1
        h_o = float(r["h_origen_m"])
        h_d = float(r["h_destino_m"])

        clave_suma = (h_o + h_d, max(h_o, h_d), h_o, h_d, -margen)
        if min_suma_r is None or clave_suma < min_suma_r[0]:
            min_suma_r = (clave_suma, r)

        clave_max = (max(h_o, h_d), h_o + h_d, h_o, h_d, -margen)
        if min_max_r is None or clave_max < min_max_r[0]:
            min_max_r = (clave_max, r)

        clave_o = (h_o, h_d, -margen)
        if origen_min_r is None or clave_o < origen_min_r[0]:
            origen_min_r = (clave_o, r)

        clave_d = (h_d, h_o, -margen)
        if destino_min_r is None or clave_d < destino_min_r[0]:
            destino_min_r = (clave_d, r)

    if max_r is None:
        raise ValueError("No existen escenarios para resumir.")

    salida = {
        "estado": _estado_resumen(resultados),
        "n_esc": n,
        "n_clar": n_clar,
        "pct_esc_clar": (100.0 * n_clar / n) if n else 0.0,
        "max_marg_m": marg_max if marg_max != -math.inf else None,
        "fr_clar_v": 1,
        "fr_clar_i": json.dumps(
            [int(v) for v in frontera_claridad_idx], separators=(",", ":")
        ),
        "h_o_extmin": None,
        "h_d_con_omin": None,
        "h_d_extmin": None,
        "h_o_con_dmin": None,
        "h_o_min_cl": None,
        "h_d_min_cl": None,
        "sum_alt_min": None,
        "h_o_minmax": None,
        "h_d_minmax": None,
        "alt_max_min": None,
        "h_o_max_cl": float(max_r["h_origen_m"]),
        "h_d_max_cl": float(max_r["h_destino_m"]),
    }

    if origen_min_r is not None:
        r = origen_min_r[1]
        salida.update({
            "h_o_extmin": float(r["h_origen_m"]),
            "h_d_con_omin": float(r["h_destino_m"]),
        })

    if destino_min_r is not None:
        r = destino_min_r[1]
        salida.update({
            "h_d_extmin": float(r["h_destino_m"]),
            "h_o_con_dmin": float(r["h_origen_m"]),
        })

    if min_suma_r is not None:
        r = min_suma_r[1]
        h_o = float(r["h_origen_m"])
        h_d = float(r["h_destino_m"])
        salida.update({
            "h_o_min_cl": h_o,
            "h_d_min_cl": h_d,
            "sum_alt_min": h_o + h_d,
        })

    if min_max_r is not None:
        r = min_max_r[1]
        h_o = float(r["h_origen_m"])
        h_d = float(r["h_destino_m"])
        salida.update({
            "h_o_minmax": h_o,
            "h_d_minmax": h_d,
            "alt_max_min": max(h_o, h_d),
        })

    n_destinos = len(configuracion.alturas_destino_m)
    n_deducido = sum(
        n_destinos - int(indice)
        for indice in frontera_claridad_idx
        if int(indice) >= 0
    )
    if n_deducido != n_clar:
        raise RuntimeError(
            "La frontera de claridad no coincide con los escenarios evaluados."
        )

    return salida


def _agregar_resultados_al_proyecto(
    proyecto: QgsProject, ruta_gpkg: Path, nombre_enlaces: str,
    nombre_visible_total: str, nombre_visible_claridad: str,
    grupo_nombre: str, run_id: str, ruta_dem: str, carpeta: Path,
):
    total = QgsVectorLayer(
        f"{ruta_gpkg}|layername={nombre_enlaces}", nombre_visible_total, "ogr"
    )
    claridad = QgsVectorLayer(
        f"{ruta_gpkg}|layername={nombre_enlaces}", nombre_visible_claridad, "ogr"
    )
    if not total.isValid() or not claridad.isValid():
        raise RuntimeError("No se pudieron cargar las salidas del GeoPackage.")
    claridad.setSubsetString('"n_clar" > 0')
    total.setDisplayExpression("link_id")
    claridad.setDisplayExpression("link_id")
    aplicar_aliases_enlaces(total)
    aplicar_aliases_enlaces(claridad)
    for capa in (total, claridad):
        capa.setCustomProperty("ldv/run_id", run_id)
        capa.setCustomProperty("ldv/dem_source", ruta_dem)
        capa.setCustomProperty("ldv/output_folder", str(carpeta))
        capa.setCustomProperty("ldv/link_layer", nombre_enlaces)
    raiz = proyecto.layerTreeRoot()
    grupo = raiz.findGroup(grupo_nombre) or raiz.addGroup(grupo_nombre)
    for capa in (total, claridad):
        proyecto.addMapLayer(capa, False)
        grupo.addLayer(capa)
    return total, claridad


def ejecutar_lote(
    configuracion: ConfiguracionLDV,
    dem: Optional[QgsRasterLayer] = None,
    capa_origen: Optional[QgsVectorLayer] = None,
    capa_destino: Optional[QgsVectorLayer] = None,
    cargar_resultados: bool = True,
    feedback=None,
):
    configuracion.validar()
    inicio_total = time.perf_counter()
    proyecto = QgsProject.instance()
    dem = dem or obtener_capa(configuracion.nombre_dem, QgsRasterLayer)
    capa_origen = capa_origen or obtener_capa(configuracion.nombre_origen, QgsVectorLayer)
    capa_destino = capa_destino or obtener_capa(configuracion.nombre_destino, QgsVectorLayer)
    verificar_capa_puntos(capa_origen, "origen")
    verificar_capa_puntos(capa_destino, "destino")
    crs_raster = dem.crs()
    if not crs_raster.isValid():
        raise RuntimeError("El DEM no tiene un CRS válido.")
    ruta_dem = fuente_gdal(dem)
    run_id = "R" + hashlib.sha1(f"{time.time_ns()}|{ruta_dem}".encode()).hexdigest()[:14].upper()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    carpeta_base = Path(str(configuracion.carpeta_salida)).expanduser()
    carpeta = carpeta_base / f"LDV_{timestamp}_{run_id[-6:]}"
    carpeta.mkdir(parents=True, exist_ok=False)
    ruta_gpkg = carpeta / configuracion.nombre_gpkg
    ruta_csv_total = carpeta / configuracion.nombre_csv_enlaces
    ruta_csv_claridad = carpeta / configuracion.nombre_csv_viables
    ruta_shp_total = carpeta / configuracion.nombre_shp_enlaces
    ruta_shp_claridad = carpeta / configuracion.nombre_shp_viables

    tiempos = {
        "preparacion": 0.0,
        "perfiles_dem": 0.0,
        "evaluacion_alturas": 0.0,
        "resumen_frontera": 0.0,
        "serializacion_csv": 0.0,
        "escritura_gpkg": 0.0,
        "finalizacion_gpkg": 0.0,
        "indices": 0.0,
        "shapefile": 0.0,
        "carga_capas": 0.0,
    }

    def informar(mensaje):
        print(mensaje)
        if feedback is not None:
            try:
                feedback.pushInfo(mensaje)
            except Exception:
                pass

    t_preparacion = time.perf_counter()
    dataset = gdal.Open(ruta_dem, gdal.GA_ReadOnly)
    if dataset is None:
        raise RuntimeError(f"GDAL no pudo abrir el DEM: {ruta_dem}")
    muestreador = MuestreadorRasterBilineal(
        dataset, configuracion.banda_dem,
        configuracion.tamano_bloque_cache, configuracion.max_bloques_cache,
    )
    motor = MotorGeodesico(crs_raster)
    banda_dem = dataset.GetRasterBand(int(configuracion.banda_dem))
    unidad_vertical_dem = str(banda_dem.GetUnitType() or "").strip() if banda_dem else ""
    crs_dem_texto = str(crs_raster.authid() or crs_raster.description() or "CRS válido sin AUTHID")
    unidades_metro = {"m", "meter", "meters", "metre", "metres", "metro", "metros"}
    if unidad_vertical_dem and unidad_vertical_dem.lower() not in unidades_metro:
        informar(
            f"ADVERTENCIA: la banda DEM declara unidad vertical '{unidad_vertical_dem}'. "
            "LDV combina las elevaciones con alturas y Fresnel en metros; verifique la unidad."
        )
    elif not unidad_vertical_dem:
        informar(
            "ADVERTENCIA: el ráster no declara unidad vertical en la banda. "
            "LDV asume que las elevaciones están expresadas en metros."
        )

    informar("[1/4] Preparando puntos de origen y destino...")
    origenes = preparar_capa_puntos(
        capa_origen, "origen", configuracion.campo_id_origen,
        configuracion.campo_nombre_origen, crs_raster, muestreador,
        configuracion.usar_solo_seleccionados,
    )
    reutilizar = (
        capa_origen.id() == capa_destino.id()
        and configuracion.campo_id_origen == configuracion.campo_id_destino
        and configuracion.campo_nombre_origen == configuracion.campo_nombre_destino
    )
    destinos = (
        [replace(r, rol="destino") for r in origenes]
        if reutilizar else preparar_capa_puntos(
            capa_destino, "destino", configuracion.campo_id_destino,
            configuracion.campo_nombre_destino, crs_raster, muestreador,
            configuracion.usar_solo_seleccionados,
        )
    )
    validos_o = [r for r in origenes if r.valido]
    validos_d = [r for r in destinos if r.valido]
    if not validos_o or not validos_d:
        raise RuntimeError("No hay suficientes puntos válidos dentro del DEM.")
    indice, mapa = construir_indice_objetivos(validos_d)

    for nombre in (configuracion.nombre_capa_enlaces, "LDV_Enlaces_total", configuracion.nombre_capa_viables):
        eliminar_capas_por_nombre(nombre)
    campos_enlaces = campos_qgis_resumen()
    writer_enlaces = crear_writer_gpkg(
        ruta_gpkg, configuracion.nombre_capa_enlaces, campos_enlaces,
        QgsWkbTypes.LineString, QgsCoordinateReferenceSystem(CRS_WGS84_AUTHID), True,
    )
    csv_total = ruta_csv_total.open("w", newline="", encoding="utf-8-sig")
    csv_clar = ruta_csv_claridad.open("w", newline="", encoding="utf-8-sig")
    escritor_total = csv.DictWriter(csv_total, [n for n,_,_ in CAMPOS_ENLACES], delimiter=";")
    escritor_clar = csv.DictWriter(csv_clar, [n for n,_,_ in CAMPOS_ENLACES], delimiter=";")
    escritor_total.writeheader(); escritor_clar.writeheader()

    cont = {
        "enlaces_fisicos": 0, "enlaces_claridad": 0,
        "escenarios_evaluados": 0, "enlaces_error": 0,
        "descartados_distancia": 0,
    }
    misma_capa = capa_origen.id() == capa_destino.id()
    usar_simetria = configuracion.omitir_pares_simetricos and (
        misma_capa or configuracion.capas_representan_mismo_conjunto
    )
    vistos = set()
    radio_prefiltro = configuracion.distancia_maxima_m + configuracion.margen_prefiltro_m
    n_combinaciones = len(configuracion.alturas_origen_m) * len(configuracion.alturas_destino_m)
    alt_o_cfg = ",".join(f"{v:g}" for v in configuracion.alturas_origen_m)
    alt_d_cfg = ",".join(f"{v:g}" for v in configuracion.alturas_destino_m)
    buffer_enlaces: List[QgsFeature] = []

    def vaciar_enlaces():
        if not buffer_enlaces:
            return
        t = time.perf_counter()
        if not writer_enlaces.addFeatures(buffer_enlaces, QgsFeatureSink.FastInsert):
            raise RuntimeError(writer_enlaces.lastError())
        tiempos["escritura_gpkg"] += time.perf_counter() - t
        buffer_enlaces.clear()

    def fila_enlace_base(link_id, origen, destino, distancia, azimut):
        return {
            "run_id": run_id,
            "link_id": link_id,
            "origen_id": origen.uid,
            "origen_nombre": origen.nombre,
            "destino_id": destino.uid,
            "destino_nombre": destino.nombre,
            "dist_km": distancia / 1000.0,
            "azimut_deg": azimut,
            "procesado": 0,
            "estado": "",
            "n_esc": n_combinaciones,
            "n_clar": 0,
            "pct_esc_clar": 0.0,
            "max_marg_m": None,
            "fr_clar_v": 0,
            "alt_o_cfg": alt_o_cfg,
            "alt_d_cfg": alt_d_cfg,
            "fr_clar_i": "",
            "h_o_extmin": None,
            "h_d_con_omin": None,
            "h_d_extmin": None,
            "h_o_con_dmin": None,
            "h_o_min_cl": None,
            "h_d_min_cl": None,
            "sum_alt_min": None,
            "h_o_minmax": None,
            "h_d_minmax": None,
            "alt_max_min": None,
            "h_o_max_cl": None,
            "h_d_max_cl": None,
            "clar_req_pc": configuracion.porcentaje_fresnel_requerido,
            "freq_mhz": configuracion.frecuencia_mhz,
            "usar_curv": int(configuracion.usar_curvatura_terrestre),
            "factor_k": (
                configuracion.factor_k
                if configuracion.usar_curvatura_terrestre else 0.0
            ),
            "dem_name": dem.name(),
            "dem_src": ruta_dem,
            "dem_crs": crs_dem_texto,
            "dem_unit": unidad_vertical_dem or "NO_DECLARADA",
            "px_x_m": None,
            "px_y_m": None,
            "samp_m": None,
            "n_samp": None,
            "samp_warn": 0,
            "proc_ms": None,
            "error": "",
        }


    def escribir_enlace(fila, geom):
        t = time.perf_counter()
        f = QgsFeature(campos_enlaces)
        f.setGeometry(geom)
        f.setAttributes([fila.get(n) for n, _, _ in CAMPOS_ENLACES])
        buffer_enlaces.append(f)
        csv_fila = {n: _valor_csv(fila.get(n)) for n,_,_ in CAMPOS_ENLACES}
        escritor_total.writerow(csv_fila)
        if int(fila.get("n_clar") or 0) > 0:
            escritor_clar.writerow(csv_fila)
        tiempos["serializacion_csv"] += time.perf_counter() - t
        if len(buffer_enlaces) >= 500:
            vaciar_enlaces()

    tiempos["preparacion"] = time.perf_counter() - t_preparacion
    informar("[2/4] Evaluando enlaces y escenarios en memoria...")
    try:
        for numero_o, origen in enumerate(validos_o, start=1):
            if feedback is not None:
                if feedback.isCanceled():
                    raise RuntimeError("Ejecución cancelada por el usuario.")
                feedback.setProgress(95.0 * (numero_o - 1) / max(len(validos_o), 1))
            rect = rectangulo_prefiltro_geodesico(origen.punto_ll, radio_prefiltro, motor.medidor)
            for idx in indice.intersects(rect):
                destino = mapa[idx]
                if configuracion.omitir_autoenlaces:
                    es_mismo_fid = misma_capa and origen.fid == destino.fid
                    es_mismo_id = (
                        configuracion.capas_representan_mismo_conjunto
                        and origen.uid == destino.uid
                    )
                    if es_mismo_fid or es_mismo_id:
                        continue
                if usar_simetria:
                    if misma_capa and destino.orden <= origen.orden:
                        continue
                    if not misma_capa:
                        clave = tuple(sorted((origen.uid, destino.uid)))
                        if clave in vistos:
                            continue
                        vistos.add(clave)
                azimut, distancia = motor.inversa(origen.punto_ll, destino.punto_ll)
                if not math.isfinite(distancia) or distancia <= configuracion.tolerancia_coincidencia_m:
                    continue
                if distancia > configuracion.distancia_maxima_m + configuracion.tolerancia_distancia_m:
                    cont["descartados_distancia"] += 1
                    continue
                cont["enlaces_fisicos"] += 1
                link_id = identificador_enlace(origen, destino)
                geom = QgsGeometry.fromPolylineXY([origen.punto_ll, destino.punto_ll])
                fila_link = fila_enlace_base(link_id, origen, destino, distancia, azimut)
                t0 = time.perf_counter()
                try:
                    t = time.perf_counter()
                    perfil = construir_perfil_base(
                        origen, destino, distancia, azimut, dataset, crs_raster,
                        motor, muestreador, configuracion,
                    )
                    tiempos["perfiles_dem"] += time.perf_counter() - t
                    pixel_min = min(float(perfil.pixel_x_m), float(perfil.pixel_y_m))
                    objetivo_medio_pixel = pixel_min / 2.0 if pixel_min > 0 else float("nan")
                    fila_link.update({
                        "px_x_m": float(perfil.pixel_x_m),
                        "px_y_m": float(perfil.pixel_y_m),
                        "samp_m": float(perfil.intervalo_real_m),
                        "n_samp": int(len(perfil.distancias_m)),
                        "samp_warn": int(
                            math.isfinite(objetivo_medio_pixel)
                            and perfil.intervalo_real_m > objetivo_medio_pixel * 1.001
                        ),
                    })

                    t = time.perf_counter()
                    resultados, comunes = evaluar_combinaciones_enlace(
                        perfil, distancia, configuracion
                    )
                    tiempos["evaluacion_alturas"] += time.perf_counter() - t
                    cont["escenarios_evaluados"] += len(resultados)

                    t = time.perf_counter()
                    resumen = _resumen_resultados(
                        resultados, perfil, link_id, configuracion,
                        comunes["frontera_claridad_idx"],
                    )
                    tiempos["resumen_frontera"] += time.perf_counter() - t
                    fila_link.update(resumen)
                    if resumen["n_clar"] > 0:
                        cont["enlaces_claridad"] += 1
                    fila_link.update({
                        "procesado": 1,
                        "proc_ms": (time.perf_counter() - t0) * 1000.0,
                    })
                except Exception as error:
                    cont["enlaces_error"] += 1
                    fila_link.update({
                        "estado": "ERROR_PERFIL",
                        "proc_ms": (time.perf_counter() - t0) * 1000.0,
                        "error": str(error)[:500],
                    })
                escribir_enlace(fila_link, geom)
            if configuracion.procesar_eventos_cada_origenes and numero_o % configuracion.procesar_eventos_cada_origenes == 0:
                QgsApplication.processEvents()
            if configuracion.mostrar_progreso_cada_origenes and numero_o % configuracion.mostrar_progreso_cada_origenes == 0:
                informar(
                    f"  Orígenes {numero_o:,}/{len(validos_o):,}; "
                    f"enlaces {cont['enlaces_fisicos']:,}; "
                    f"escenarios {cont['escenarios_evaluados']:,}; "
                    f"transcurrido {time.perf_counter() - inicio_total:.1f} s"
                )
    finally:
        vaciar_enlaces()
        t = time.perf_counter()
        try:
            writer_enlaces.finalize()
        except Exception:
            pass
        del writer_enlaces
        csv_total.close(); csv_clar.close()
        tiempos["finalizacion_gpkg"] += time.perf_counter() - t

    t = time.perf_counter()
    _crear_indices(ruta_gpkg, configuracion.nombre_capa_enlaces)
    tiempos["indices"] = time.perf_counter() - t

    shp_total = shp_claridad = None
    if configuracion.exportar_shapefile:
        informar("[2b/4] Exportando Shapefile opcional...")
        t = time.perf_counter()
        shp_total, shp_claridad = exportar_shapefiles_enlaces(
            ruta_gpkg, configuracion.nombre_capa_enlaces,
            ruta_shp_total, ruta_shp_claridad,
        )
        tiempos["shapefile"] = time.perf_counter() - t
        informar(
            "  Nota Shapefile: los nombres de campos mayores de 10 caracteres "
            "pueden abreviarse por limitación del formato."
        )
    informar("[3/4] Cargando capas de resultados...")
    t_carga = time.perf_counter()
    capa_enlaces = cargar_capa_gpkg(ruta_gpkg, configuracion.nombre_capa_enlaces)
    capa_claridad = QgsVectorLayer(
        f"{ruta_gpkg}|layername={configuracion.nombre_capa_enlaces}",
        configuracion.nombre_capa_viables, "ogr",
    )
    capa_claridad.setSubsetString('"n_clar" > 0')
    for capa in (capa_enlaces, capa_claridad):
        capa.setCustomProperty("ldv/run_id", run_id)
        capa.setCustomProperty("ldv/dem_source", ruta_dem)
        capa.setCustomProperty("ldv/output_folder", str(carpeta))
        capa.setCustomProperty("ldv/link_layer", configuracion.nombre_capa_enlaces)
    capa_enlaces.setDisplayExpression("link_id")
    capa_claridad.setDisplayExpression("link_id")
    aplicar_aliases_enlaces(capa_enlaces)
    aplicar_aliases_enlaces(capa_claridad)
    if cargar_resultados:
        capa_enlaces, capa_claridad = _agregar_resultados_al_proyecto(
            proyecto, ruta_gpkg, configuracion.nombre_capa_enlaces,
            "LDV_Enlaces_total", configuracion.nombre_capa_viables,
            configuracion.grupo_salida, run_id, ruta_dem, carpeta,
        )
    tiempos["carga_capas"] = time.perf_counter() - t_carga
    duracion = time.perf_counter() - inicio_total
    metadatos = {
        "run_id": run_id, "configuracion": asdict(configuracion),
        "contadores": cont,
        "salidas": {
            "carpeta": str(carpeta), "gpkg": str(ruta_gpkg),
            "capa_enlaces": configuracion.nombre_capa_enlaces,
            "capa_total": configuracion.nombre_capa_enlaces,
            "capa_viables": configuracion.nombre_capa_enlaces,
            "filtro_viables": '"n_clar" > 0',
            "csv_enlaces": str(ruta_csv_total),
            "csv_viables": str(ruta_csv_claridad),
            "shp_enlaces": shp_total,
            "shp_viables": shp_claridad,
            "run_json": str(carpeta / "ldv_corrida.json"),
        },
        "tiempos_segundos": tiempos,
        "duracion_segundos": duracion,
    }
    ruta_run_json = carpeta / "ldv_corrida.json"
    try:
        with ruta_run_json.open("w", encoding="utf-8") as archivo_meta:
            json.dump(metadatos, archivo_meta, ensure_ascii=False, indent=2, default=valor_json)
    except Exception as error:
        informar(f"ADVERTENCIA: no se pudo escribir ldv_corrida.json: {error}")
    dataset = None
    informar("[4/4] Finalizado.")
    informar(f"Carpeta de corrida: {carpeta}")
    informar(f"Enlaces físicos: {cont['enlaces_fisicos']:,}")
    informar(
        f"Enlaces con alguna alternativa que cumple el criterio geométrico "
        f"LoS/Fresnel: {cont['enlaces_claridad']:,}"
    )
    informar(
        f"Muestras DEM inválidas detectadas por interpolación estricta: "
        f"{muestreador.muestras_invalidas:,}"
    )
    informar(
        f"Escenarios evaluados solo en memoria: "
        f"{cont['escenarios_evaluados']:,}"
    )
    informar("--- TIEMPOS DE EJECUCIÓN ---")
    informar(f"Preparación de puntos e índice : {tiempos['preparacion']:.3f} s")
    informar(f"Construcción de perfiles DEM   : {tiempos['perfiles_dem']:.3f} s")
    informar(f"Evaluación de alturas          : {tiempos['evaluacion_alturas']:.3f} s")
    informar(f"Resumen y frontera exacta      : {tiempos['resumen_frontera']:.3f} s")
    informar(f"Serialización y CSV            : {tiempos['serializacion_csv']:.3f} s")
    informar(f"Inserción por lotes GeoPackage : {tiempos['escritura_gpkg']:.3f} s")
    informar(f"Finalización GeoPackage        : {tiempos['finalizacion_gpkg']:.3f} s")
    informar(f"Creación de índices            : {tiempos['indices']:.3f} s")
    if configuracion.exportar_shapefile:
        informar(f"Exportación Shapefile          : {tiempos['shapefile']:.3f} s")
    informar(f"Carga de capas en el proyecto  : {tiempos['carga_capas']:.3f} s")
    informar(f"TIEMPO TOTAL                   : {duracion:.3f} s")
    if feedback is not None:
        feedback.setProgress(100.0)
    return {
        "capa_enlaces": capa_enlaces, "capa_viables": capa_claridad,
        "metadatos": metadatos, "rutas": metadatos["salidas"],
    }


# =============================================================================
# GENERACIÓN DIFERIDA DE PERFILES SELECCIONADOS
# =============================================================================

def valor_feature(feature, *nombres, defecto=None, requerido=True):
    if isinstance(feature, dict):
        for nombre in nombres:
            if nombre in feature and feature[nombre] is not None:
                return feature[nombre]
    else:
        for nombre in nombres:
            if feature.fields().indexFromName(nombre) >= 0:
                valor = feature[nombre]
                if valor is not None:
                    return valor
    if requerido:
        raise KeyError(
            "No se encontró ninguno de los campos requeridos: "
            + ", ".join(nombres)
        )
    return defecto


def _feature_a_dict(feature: QgsFeature, capa: Optional[QgsVectorLayer] = None) -> dict:
    fila = {campo.name(): feature[campo.name()] for campo in feature.fields()}
    if feature.hasGeometry():
        fila["__geometry_wkt"] = feature.geometry().asWkt()
    if capa is not None and capa.crs().isValid():
        fila["__crs_wkt"] = capa.crs().toWkt()
    return fila


def _literal_qgis(texto: str) -> str:
    return "'" + str(texto).replace("'", "''") + "'"


def seleccionar_features_enlace(
    capa: QgsVectorLayer, configuracion: ConfiguracionPerfiles
) -> List[dict]:
    """Combina enlaces físicos con pares de alturas solicitados bajo demanda."""
    if capa.fields().indexFromName("link_id") < 0:
        raise ValueError("La capa de entrada debe contener el campo link_id.")
    solicitudes = list(configuracion.escenarios_solicitados)
    resultado = []
    if solicitudes:
        if len(solicitudes) > configuracion.maximo_enlaces:
            solicitudes = solicitudes[: configuracion.maximo_enlaces]
        ids = {str(link_id) for link_id, _, _ in solicitudes}
        expresion = '"link_id" IN ({})'.format(
            ",".join(_literal_qgis(v) for v in sorted(ids))
        )
        padres = {
            str(f["link_id"]): f
            for f in capa.getFeatures(QgsFeatureRequest().setFilterExpression(expresion))
        }
        for link_id, h_o, h_d in solicitudes:
            padre = padres.get(str(link_id))
            if padre is None or int(padre["procesado"] or 0) != 1:
                continue
            fila = _feature_a_dict(padre, capa)
            fila.update({
                "h_origen_m": float(h_o),
                "h_destino_m": float(h_d),
                "option_id": identificador_opcion(str(link_id), float(h_o), float(h_d)),
                "escenario": f"H{float(h_o):g}m_H{float(h_d):g}m",
                "estado": "PENDIENTE_EVALUACION",
            })
            resultado.append(fila)
    else:
        candidatos = capa.selectedFeatures() if configuracion.usar_seleccion_qgis else []
        if not candidatos:
            raise ValueError("Seleccione al menos un enlace o indique escenarios explícitos.")
        for padre in candidatos[: configuracion.maximo_enlaces]:
            if int(padre["procesado"] or 0) != 1:
                continue
            tiene_clar = int(padre["n_clar"] or 0) > 0
            h_o = valor_feature(
                padre, "h_o_min_cl" if tiene_clar else "h_o_max_cl",
                defecto=None, requerido=False,
            )
            h_d = valor_feature(
                padre, "h_d_min_cl" if tiene_clar else "h_d_max_cl",
                defecto=None, requerido=False,
            )
            if h_o is None or h_d is None:
                continue
            link_id = str(padre["link_id"])
            fila = _feature_a_dict(padre, capa)
            fila.update({
                "h_origen_m": float(h_o), "h_destino_m": float(h_d),
                "option_id": identificador_opcion(link_id, float(h_o), float(h_d)),
                "escenario": f"H{float(h_o):g}m_H{float(h_d):g}m",
                "estado": "PENDIENTE_EVALUACION",
            })
            resultado.append(fila)
    if not resultado:
        raise ValueError("No se encontraron enlaces procesados para los escenarios solicitados.")
    return resultado[: configuracion.maximo_enlaces]


def campos_perfil_detallado() -> QgsFields:
    campos = QgsFields()
    definiciones = [
        ("link_id", QVariant.String),
        ("option_id", QVariant.String),
        ("muestra", QVariant.Int),
        ("dist_m", QVariant.Double),
        ("dist_km", QVariant.Double),
        ("terreno_m", QVariant.Double),
        ("curvat_m", QVariant.Double),
        ("terr_ef_m", QVariant.Double),
        ("f1_m", QVariant.Double),
        ("f_req_m", QVariant.Double),
        ("los_m", QVariant.Double),
        ("f1_inf_m", QVariant.Double),
        ("f1_sup_m", QVariant.Double),
        ("lim_req_i", QVariant.Double),
        ("lim_req_s", QVariant.Double),
        ("desp_los", QVariant.Double),
        ("desp_req", QVariant.Double),
        ("desp_f100", QVariant.Double),
    ]
    for nombre, tipo in definiciones:
        campos.append(QgsField(nombre, tipo))
    return campos


def campos_criticos_detallado() -> QgsFields:
    campos = QgsFields()
    for nombre, tipo in [
        ("link_id", QVariant.String),
        ("option_id", QVariant.String),
        ("tipo", QVariant.String),
        ("dist_km", QVariant.Double),
        ("terreno_m", QVariant.Double),
        ("los_m", QVariant.Double),
        ("f1_m", QVariant.Double),
        ("despeje_m", QVariant.Double),
    ]:
        campos.append(QgsField(nombre, tipo))
    return campos


def escribir_csv_perfil(
    ruta: Path, link_id: str, option_id: str,
    perfil: PerfilBase, arreglos: Dict[str, np.ndarray],
) -> None:
    with ruta.open("w", newline="", encoding="utf-8-sig") as archivo:
        escritor = csv.writer(archivo, delimiter=";")
        escritor.writerow([
            "link_id", "option_id", "muestra", "distancia_m", "distancia_km",
            "longitud", "latitud", "elevacion_dem_m", "curvatura_m",
            "terreno_efectivo_m", "radio_fresnel_1_m", "radio_requerido_m",
            "linea_vista_m", "fresnel_inferior_m", "fresnel_superior_m",
            "limite_requerido_inferior_m", "limite_requerido_superior_m",
            "despeje_los_m", "despeje_requerido_m", "despeje_fresnel_100_m",
        ])
        for i in range(len(perfil.distancias_m)):
            escritor.writerow([
                link_id, option_id, i, f"{perfil.distancias_m[i]:.3f}",
                f"{perfil.distancias_m[i]/1000.0:.6f}",
                f"{perfil.longitudes[i]:.10f}", f"{perfil.latitudes[i]:.10f}",
                f"{perfil.terreno_m[i]:.6f}", f"{arreglos['curvatura'][i]:.6f}",
                f"{arreglos['terreno_efectivo'][i]:.6f}", f"{arreglos['radio_f1'][i]:.6f}",
                f"{arreglos['radio_req'][i]:.6f}", f"{arreglos['linea_vista'][i]:.6f}",
                f"{arreglos['fresnel_inf'][i]:.6f}", f"{arreglos['fresnel_sup'][i]:.6f}",
                f"{arreglos['limite_req_inf'][i]:.6f}", f"{arreglos['limite_req_sup'][i]:.6f}",
                f"{arreglos['despeje_los'][i]:.6f}", f"{arreglos['despeje_req'][i]:.6f}",
                f"{arreglos['despeje_f100'][i]:.6f}",
            ])


def generar_png_perfil(
    ruta: Path, link_id: str, option_id: str, perfil: PerfilBase,
    arreglos: Dict[str, np.ndarray], estado: str, mostrar: bool,
    origen_id: str, origen_nombre: str, destino_id: str, destino_nombre: str,
    distancia_km: float, frecuencia_mhz: float, h_origen_m: float,
    h_destino_m: float, usar_curvatura: bool, factor_k: float, fresnel_pc: float,
) -> Optional[str]:
    try:
        import matplotlib.pyplot as plt
        x = perfil.distancias_m / 1000.0
        fig = plt.figure(figsize=(13, 7.2)); ax = fig.add_subplot(111)
        ax.plot(x, perfil.terreno_m, label="Perfil de elevación del modelo", linewidth=1.5)
        if usar_curvatura:
            ax.plot(x, arreglos["terreno_efectivo"], label=f"Perfil equivalente (curvatura + refracción, k={factor_k:.4g})", linestyle="--", linewidth=1.2)
        ax.plot(x, arreglos["linea_vista"], label="Eje del enlace", linewidth=1.4)
        linea_f1, = ax.plot(x, arreglos["fresnel_sup"], label="Primera zona de Fresnel F1 (100%)", linestyle=":", linewidth=1.0)
        color_f1 = linea_f1.get_color()
        ax.plot(x, arreglos["fresnel_inf"], label="_nolegend_", linestyle=":", linewidth=1.0, color=color_f1)
        ax.fill_between(x, arreglos["fresnel_inf"], arreglos["fresnel_sup"], alpha=0.08, color=color_f1, label="_nolegend_")
        linea_lim, = ax.plot(x, arreglos["limite_req_sup"], label=f"Límite de despejamiento requerido ({fresnel_pc:g}% F1)", linestyle="-.", linewidth=1.0)
        color_lim = linea_lim.get_color()
        ax.plot(x, arreglos["limite_req_inf"], label="_nolegend_", linestyle="-.", linewidth=1.0, color=color_lim)
        idx = int(np.argmin(arreglos["despeje_req"][1:-1])) + 1
        ax.scatter([x[idx]], [arreglos["terreno_efectivo"][idx]], label="Punto crítico", zorder=5)
        ax.set_xlabel("Distancia desde el origen (km)"); ax.set_ylabel("Elevación (m)")
        k_texto = f"{factor_k:.4g}" if usar_curvatura else "no aplicado"
        origen_txt = f"{origen_nombre} [{origen_id}]" if origen_nombre != origen_id else origen_id
        destino_txt = f"{destino_nombre} [{destino_id}]" if destino_nombre != destino_id else destino_id
        ax.set_title(
            f"{origen_txt} → {destino_txt} | {option_id} | {estado}\n"
            f"D={distancia_km:.3f} km | f={frecuencia_mhz:g} MHz | "
            f"h origen={h_origen_m:g} m | h destino={h_destino_m:g} m | k={k_texto}"
        )
        ax.grid(True, alpha=0.3); ax.legend(loc="best", fontsize=8); fig.tight_layout()
        fig.savefig(ruta, dpi=180, bbox_inches="tight")
        if mostrar: plt.show(block=False)
        else: plt.close(fig)
        return None
    except Exception as error:
        return str(error)


def ejecutar_perfiles_seleccionados(
    configuracion: ConfiguracionPerfiles,
    dem: Optional[QgsRasterLayer] = None,
    capa_enlaces: Optional[QgsVectorLayer] = None,
    cargar_resultados: bool = True,
    feedback=None,
):
    proyecto = QgsProject.instance()
    dem = dem or obtener_capa(configuracion.nombre_dem, QgsRasterLayer)
    capa_enlaces = capa_enlaces or obtener_capa(
        configuracion.nombre_capa_enlaces, QgsVectorLayer
    )
    features = seleccionar_features_enlace(capa_enlaces, configuracion)
    ruta_dem = fuente_gdal(dem)
    dataset = gdal.Open(ruta_dem, gdal.GA_ReadOnly)
    if dataset is None:
        raise RuntimeError(f"GDAL no pudo abrir el DEM: {ruta_dem}")
    crs_raster = dem.crs()
    motor = MotorGeodesico(crs_raster)
    muestreador = MuestreadorRasterBilineal(
        dataset, configuracion.banda_dem,
        configuracion.tamano_bloque_cache, configuracion.max_bloques_cache,
    )
    carpeta = carpeta_salida(proyecto, ruta_dem, configuracion.carpeta_salida)
    ruta_gpkg = carpeta / configuracion.nombre_gpkg
    eliminar_capas_por_nombre(configuracion.nombre_capa_perfil)
    eliminar_capas_por_nombre(configuracion.nombre_capa_criticos)
    campos_p = campos_perfil_detallado()
    campos_c = campos_criticos_detallado()
    writer_p = crear_writer_gpkg(
        ruta_gpkg, configuracion.nombre_capa_perfil, campos_p,
        QgsWkbTypes.Point, crs_raster, True,
    )
    criticos = []
    resultados = []
    perfiles_memoria = {}
    try:
        for numero, feature in enumerate(features, start=1):
            if feedback is not None:
                if feedback.isCanceled():
                    raise RuntimeError("Ejecución cancelada por el usuario.")
                feedback.setProgress(90.0 * (numero - 1) / max(len(features), 1))
            link_id = str(valor_feature(feature, "link_id"))
            option_id = str(
                valor_feature(feature, "option_id", defecto=link_id, requerido=False)
            )
            origen_id = str(valor_feature(feature, "origen_id", "orig_id"))
            destino_id = str(valor_feature(feature, "destino_id", "tgt_id"))
            origen_nombre = str(
                valor_feature(
                    feature, "origen_nombre", "origen_nom",
                    defecto=origen_id, requerido=False,
                )
            )
            destino_nombre = str(
                valor_feature(
                    feature, "destino_nombre", "destino_no",
                    defecto=destino_id, requerido=False,
                )
            )
            geometria_wkt = valor_feature(
                feature, "__geometry_wkt", defecto=None, requerido=False
            )
            if not geometria_wkt:
                raise RuntimeError(
                    f"El enlace {link_id} no contiene una geometría utilizable."
                )
            geometria = QgsGeometry.fromWkt(str(geometria_wkt))
            if geometria.isEmpty():
                raise RuntimeError(f"Geometría vacía para {link_id}.")
            if geometria.isMultipart():
                partes = geometria.asMultiPolyline()
                puntos_linea = partes[0] if partes else []
            else:
                puntos_linea = geometria.asPolyline()
            if len(puntos_linea) < 2:
                raise RuntimeError(f"La geometría de {link_id} no es una línea válida.")

            punto_o_capa = QgsPointXY(puntos_linea[0])
            punto_d_capa = QgsPointXY(puntos_linea[-1])
            crs_capa_wkt = valor_feature(
                feature, "__crs_wkt", defecto="", requerido=False
            )
            crs_capa = QgsCoordinateReferenceSystem()
            if crs_capa_wkt:
                crs_capa.createFromWkt(str(crs_capa_wkt))
            if not crs_capa.isValid():
                crs_capa = QgsCoordinateReferenceSystem(CRS_WGS84_AUTHID)
            crs_ll = QgsCoordinateReferenceSystem(CRS_WGS84_AUTHID)
            contexto = QgsProject.instance().transformContext()
            tr_ll = QgsCoordinateTransform(crs_capa, crs_ll, contexto)
            tr_raster = QgsCoordinateTransform(crs_capa, crs_raster, contexto)
            punto_o_ll = QgsPointXY(tr_ll.transform(punto_o_capa))
            punto_d_ll = QgsPointXY(tr_ll.transform(punto_d_capa))
            punto_o_r = QgsPointXY(tr_raster.transform(punto_o_capa))
            punto_d_r = QgsPointXY(tr_raster.transform(punto_d_capa))
            z_o = muestreador.muestra_bilineal(punto_o_r.x(), punto_o_r.y())
            z_d = muestreador.muestra_bilineal(punto_d_r.x(), punto_d_r.y())
            if not math.isfinite(z_o) or not math.isfinite(z_d):
                raise RuntimeError(
                    f"No se pudo recuperar la elevación de los extremos de {link_id}."
                )
            origen = PuntoPreparado(
                "origen", -1, origen_id, origen_nombre, "",
                punto_o_ll, punto_o_r, float(z_o), True,
            )
            destino = PuntoPreparado(
                "destino", -1, destino_id, destino_nombre, "",
                punto_d_ll, punto_d_r, float(z_d), True,
            )
            azimut, distancia = motor.inversa(origen.punto_ll, destino.punto_ll)
            perfil = perfiles_memoria.get(link_id)
            fuente_perfil = "MEMORIA" if perfil is not None else "DEM"
            if perfil is None:
                config_lote = ConfiguracionLDV(carpeta_salida=str(carpeta))
                perfil = construir_perfil_base(
                    origen, destino, distancia, azimut, dataset, crs_raster,
                    motor, muestreador, config_lote,
                )
                perfiles_memoria[link_id] = perfil
            usar_curv = bool(valor_feature(feature, "usar_curv"))
            factor_k = (
                float(valor_feature(feature, "factor_k")) if usar_curv else 1.0
            )
            if usar_curv and (not math.isfinite(factor_k) or factor_k <= 0):
                raise RuntimeError(f"Factor k inválido para {option_id}.")
            h_o = float(valor_feature(feature, "h_origen_m", "h_o_m"))
            h_d = float(valor_feature(feature, "h_destino_m", "h_t_m"))
            frecuencia = float(valor_feature(feature, "freq_mhz"))
            fresnel_pc = float(
                valor_feature(feature, "clar_req_pc", "clar_req_p", "fresnel_pc")
            )
            margen_adicional = float(
                valor_feature(feature, "margen_m", defecto=0.0, requerido=False) or 0.0
            )
            arreglos = arreglos_escenario_detallado(
                perfil, distancia, h_o, h_d, frecuencia, fresnel_pc,
                margen_adicional, usar_curv, factor_k,
            )
            min_los = float(np.min(arreglos["despeje_los"][1:-1]))
            min_req = float(np.min(arreglos["despeje_req"][1:-1]))
            min_f100 = float(np.min(arreglos["despeje_f100"][1:-1]))
            mascara_f1 = arreglos["radio_f1"] > 1e-12
            despeje_f1_min_pct = float(np.min(
                arreglos["despeje_los"][mascara_f1] / arreglos["radio_f1"][mascara_f1] * 100.0
            ))
            tol = configuracion.tolerancia_despeje_m
            estado_escenario = clasificar_escenario(
                min_los >= -tol, min_req >= -tol, min_f100 >= -tol, fresnel_pc
            )
            for i in range(len(perfil.distancias_m)):
                f = QgsFeature(campos_p)
                f.setGeometry(
                    QgsGeometry.fromPointXY(
                        QgsPointXY(
                            float(perfil.xs_raster[i]),
                            float(perfil.ys_raster[i]),
                        )
                    )
                )
                f.setAttributes([
                    link_id, option_id, i,
                    float(perfil.distancias_m[i]),
                    float(perfil.distancias_m[i] / 1000.0),
                    float(perfil.terreno_m[i]),
                    float(arreglos["curvatura"][i]),
                    float(arreglos["terreno_efectivo"][i]),
                    float(arreglos["radio_f1"][i]),
                    float(arreglos["radio_req"][i]),
                    float(arreglos["linea_vista"][i]),
                    float(arreglos["fresnel_inf"][i]),
                    float(arreglos["fresnel_sup"][i]),
                    float(arreglos["limite_req_inf"][i]),
                    float(arreglos["limite_req_sup"][i]),
                    float(arreglos["despeje_los"][i]),
                    float(arreglos["despeje_req"][i]),
                    float(arreglos["despeje_f100"][i]),
                ])
                if not writer_p.addFeature(f, QgsFeatureSink.FastInsert):
                    raise RuntimeError(writer_p.lastError())
            idx_req = int(np.argmin(arreglos["despeje_req"][1:-1])) + 1
            idx_los = int(np.argmin(arreglos["despeje_los"][1:-1])) + 1
            for tipo, idx, clave in (
                ("DESPEJAMIENTO_REQUERIDO", idx_req, "despeje_req"),
                ("EJE_DIRECTO_GEOMETRICO", idx_los, "despeje_los"),
            ):
                criticos.append({
                    "link_id": link_id,
                    "option_id": option_id,
                    "tipo": tipo,
                    "x": float(perfil.xs_raster[idx]),
                    "y": float(perfil.ys_raster[idx]),
                    "dist_km": float(perfil.distancias_m[idx] / 1000.0),
                    "terreno_m": float(perfil.terreno_m[idx]),
                    "los_m": float(arreglos["linea_vista"][idx]),
                    "f1_m": float(arreglos["radio_f1"][idx]),
                    "despeje_m": float(arreglos[clave][idx]),
                })
            base = nombre_seguro(option_id)
            ruta_csv = carpeta / f"perfil_{base}.csv"
            ruta_png = carpeta / f"perfil_{base}.png"
            if configuracion.generar_csv:
                escribir_csv_perfil(
                    ruta_csv, link_id, option_id, perfil, arreglos
                )
            error_png = None
            if configuracion.generar_png:
                error_png = generar_png_perfil(
                    ruta_png, link_id, option_id, perfil, arreglos,
                    estado_escenario,
                    configuracion.mostrar_graficos,
                    origen_id, origen_nombre, destino_id, destino_nombre,
                    distancia / 1000.0, frecuencia, h_o, h_d,
                    usar_curv, factor_k, fresnel_pc,
                )
            resultados.append({
                "link_id": link_id,
                "option_id": option_id,
                "fuente_perfil": fuente_perfil,
                "csv": str(ruta_csv) if configuracion.generar_csv else None,
                "png": (
                    str(ruta_png)
                    if configuracion.generar_png and not error_png else None
                ),
                "estado": estado_escenario,
                "margen_claridad_min_m": min_req,  # nombre interno histórico
                "despejamiento_f1_min_pct": despeje_f1_min_pct,
                "error_png": error_png,
            })
    finally:
        try:
            writer_p.finalize()
        except Exception:
            pass
        del writer_p

    writer_c = crear_writer_gpkg(
        ruta_gpkg, configuracion.nombre_capa_criticos, campos_c,
        QgsWkbTypes.Point, crs_raster, False,
    )
    try:
        for r in criticos:
            f = QgsFeature(campos_c)
            f.setGeometry(
                QgsGeometry.fromPointXY(QgsPointXY(r["x"], r["y"]))
            )
            f.setAttributes([
                r["link_id"], r["option_id"], r["tipo"], r["dist_km"],
                r["terreno_m"], r["los_m"], r["f1_m"], r["despeje_m"],
            ])
            if not writer_c.addFeature(f, QgsFeatureSink.FastInsert):
                raise RuntimeError(writer_c.lastError())
    finally:
        try:
            writer_c.finalize()
        except Exception:
            pass
        del writer_c
    capa_p = cargar_capa_gpkg(ruta_gpkg, configuracion.nombre_capa_perfil)
    capa_c = cargar_capa_gpkg(ruta_gpkg, configuracion.nombre_capa_criticos)
    if cargar_resultados:
        agregar_a_grupo(capa_p, configuracion.grupo_salida)
        agregar_a_grupo(capa_c, configuracion.grupo_salida)
    dataset = None
    if feedback is not None:
        feedback.setProgress(100.0)
    return {
        "gpkg": str(ruta_gpkg),
        "capa_perfil": capa_p,
        "capa_criticos": capa_c,
        "resultados": resultados,
    }
