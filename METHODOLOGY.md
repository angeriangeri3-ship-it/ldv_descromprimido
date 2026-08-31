# Metodología y premisas de LDV 0.6

## Qué representa el resultado

LDV es un evaluador geométrico LoS/Fresnel. Su resultado es válido bajo las premisas de la corrida: modelo de elevación, frecuencia, alturas, porcentaje de F1 y factor k.

## Premisas mínimas

- El modelo de elevación tiene CRS válido y correctamente asignado.
- Las elevaciones están en metros o se han convertido previamente a metros.
- El modelo cubre completamente el trayecto; NoData no se rellena silenciosamente.
- La resolución del modelo es suficiente para los obstáculos que se pretende estudiar.
- Las alturas de antena se interpretan sobre la superficie representada por el modelo en cada extremo.
- k se considera constante dentro de cada corrida.
- El modelo de radio terrestre efectivo es apropiado para el trayecto terrestre analizado.
- F1 se calcula completa; el porcentaje configurado es un criterio de despejamiento posterior.
- `Cumple` es cumplimiento geométrico del escenario, no certificación integral del radioenlace.

## Fórmulas

### Fresnel

`F1 = sqrt((c/f) * d1*d2/D)`

### Curvatura equivalente

`R_ef = kR`

`h_c = d1*d2/(2kR)`

### Despejamiento

`h = z_eje - (z_modelo + h_c)`

`C_F1 = 100*h/F1`

La convención de signo permite `C_F1 < 0` cuando la superficie equivalente sobrepasa el eje del enlace.

## Interpretación de 60 % y 100 %

60 % y 100 % no forman parte de la ecuación de Fresnel. Son criterios de despejamiento expresados respecto del radio F1. LDV permite seleccionar el criterio deseado y calcula además F1 completa como referencia diagnóstica.

La literatura de Lehpamer y los procedimientos de ITU-R contemplan escenarios de refracción distintos. LDV 0.6 no automatiza un criterio estadístico compuesto de varios k: una corrida representa un valor k explícito. Para un estudio robusto pueden ejecutarse corridas separadas con distintos k o incorporarse posteriormente un modo avanzado específico.

## Modelo de elevación

LDV usa una sola superficie por corrida. No intenta inferir si el producto es DTM/MDT, DSM/MDS o una superficie compuesta. Esa semántica pertenece al producto de entrada y debe ser conocida por el usuario.

## CRS

El almacenamiento horizontal en grados no impide calcular distancias métricas. LDV calcula geodesia sobre WGS84 y transforma los puntos de consulta al CRS nativo del ráster. Reproyectar físicamente el ráster a UTM no es un requisito del algoritmo LoS/Fresnel.

## Salvedad de campo

El modelo digital no sustituye un reconocimiento de trayecto para diseño final, especialmente cuando edificios, vegetación, estructuras estrechas, superficies reflectantes o cambios futuros pueden ser relevantes.
