# LDV Radioenlaces 0.6.0

Plugin de QGIS 3.40–3.99 para **preingeniería geométrica de radioenlaces terrestres LoS/Fresnel**. La versión 0.6 reorganiza la experiencia de usuario sin cambiar las ecuaciones fundamentales validadas en la rama 0.5.

## Idea de diseño

La interfaz principal es ahora un único panel:

**Analizar → Resultados → Perfil**

Internamente siguen existiendo motores separados para el análisis masivo y la reconstrucción detallada de perfiles. Esto evita generar miles de perfiles innecesarios y mantiene los algoritmos disponibles en Processing para Model Builder, scripts y automatización.

## Alcance técnico

LDV evalúa geometría de línea de vista y despejamiento de la primera zona de Fresnel respecto de **un único modelo de elevación** por corrida.

El modelo debe representar la superficie que el usuario desea comprobar. Un MDT/DTM de terreno desnudo no incorpora necesariamente edificios ni copas de árboles. Si esos obstáculos deben formar parte del análisis, use un MDS/DSM u otro producto de superficie que ya los represente. LDV 0.6 no combina automáticamente varios modelos de elevación.

`Cumple` significa que existe al menos una combinación de alturas que satisface el **criterio geométrico LoS/Fresnel configurado** para la frecuencia, porcentaje de F1 y factor k seleccionados. No significa por sí solo que el radioenlace cumpla disponibilidad, interferencia, lluvia, gases, multipath u otros componentes del diseño integral.

## Cálculos que se preservan

### Primera zona de Fresnel

El radio local de F1 se calcula como:

`F1 = sqrt(lambda * d1 * d2 / D)`

con `lambda = c/f` y todas las distancias internas en SI.

### Radio terrestre efectivo

Cuando se activa curvatura:

`R_ef = k * R`

La corrección del perfil equivalente es:

`h_c = d1 * d2 / (2 * k * R)`

La superficie equivalente usada para la prueba es:

`z_ef = z_modelo + h_c`

`k = 1` representa el radio terrestre real. `k ≈ 4/3` representa la condición estándar de radio terrestre efectivo. Un valor finito de k no equivale a una Tierra completamente plana.

### Despejamiento normalizado

LDV calcula la separación entre el eje del enlace y la superficie equivalente y la normaliza por F1:

`despejamiento_F1_pct = 100 * h / F1`

El porcentaje requerido se aplica después de calcular F1 completa. No existe un 60 % oculto en la fórmula.

## Geodesia y CRS

Las distancias del enlace y la cadena del perfil se calculan geodésicamente sobre WGS84. Las coordenadas de consulta se transforman al CRS nativo del ráster para muestrearlo. Por ello el modelo de elevación no necesita estar físicamente reproyectado a UTM para que el motor obtenga distancias métricas.

El CRS del modelo debe estar correctamente definido. Las elevaciones se asumen en **metros**. Si la banda ráster declara otra unidad, LDV genera una advertencia; si no declara unidad, registra `NO_DECLARADA` y mantiene la hipótesis de metros.

## NoData

La interpolación bilineal es **estricta**. Una muestra se considera válida sólo si todos los vecinos que aportan peso tienen elevación válida. LDV no renormaliza los pesos restantes para rellenar huecos NoData de forma silenciosa.

Si un perfil cruza un hueco, borde sin soporte o zona fuera de cobertura, el enlace se marca `ERROR_PERFIL`.

## Interfaz integrada

### 1. Analizar

Permite seleccionar:

- modelo de elevación;
- capas de origen y destino;
- campos ID/nombre opcionales;
- distancia máxima;
- frecuencia;
- despejamiento requerido (% de F1);
- curvatura y factor k;
- alturas mediante rango `desde / hasta / paso` o lista personalizada;
- carpeta de salida.

Cada corrida conserva un GeoPackage, CSV, metadatos JSON y, opcionalmente, Shapefile.

### 2. Resultados

Presenta una tabla resumida de enlaces y permite:

- filtrar `Todos / Cumple / No cumple / Errores`;
- buscar por ID, nombre o estado;
- seleccionar y hacer zoom en el mapa;
- enviar un enlace directamente a la pestaña Perfil;
- abrir la carpeta de la corrida.

La tabla limita la visualización a 5000 filas para no convertir la interfaz en el cuello de botella; la capa QGIS conserva todos los resultados.

### 3. Perfil

El perfil recupera automáticamente:

- el modelo de elevación de la corrida;
- frecuencia;
- k;
- porcentaje de F1;
- combinaciones de altura evaluadas.

No se vuelven a pedir estos parámetros al usuario. El gráfico se genera bajo demanda y se muestra dentro del mismo panel. También se exportan PNG y CSV.

Las leyendas distinguen explícitamente:

- **Perfil de elevación del modelo**;
- **Perfil equivalente (curvatura + refracción, k=...)**;
- **Eje del enlace**;
- **F1 completa (100%)**;
- **Límite de despejamiento requerido**;
- **Punto crítico**.

## Control de calidad registrado

Cada enlace procesado incluye, además de la configuración de radio:

- CRS del modelo;
- unidad vertical declarada por la banda;
- tamaño físico local de píxel X/Y;
- intervalo real de muestreo;
- número de muestras;
- bandera `samp_warn` cuando el perfil resulta más grueso que aproximadamente media celda.

La carpeta de la corrida incluye `ldv_corrida.json` con la configuración, contadores, salidas y tiempos para facilitar reproducibilidad.

## Processing avanzado

Se mantienen:

- **Análisis masivo LoS/Fresnel (avanzado)**
- **Perfiles por escenarios (avanzado)**

Su finalidad principal es Model Builder, scripts, automatización y depuración. La experiencia recomendada es el panel integrado.

## Base metodológica

La implementación geométrica se contrastó con:

- Harvey Lehpamer, *Microwave Transmission Networks: Planning, Design, and Deployment*, 2nd ed., especialmente las secciones sobre LoS, radio terrestre efectivo, factor k y zonas de Fresnel.
- ITU-R P.530-19 (09/2025), vigente: datos y métodos de predicción para diseño de sistemas terrenales con visibilidad directa.
- ITU-R P.526-16 (11/2025), vigente: propagación por difracción. LDV 0.6 no implementa todavía pérdida por difracción; P.526 se mantiene como referencia para una futura extensión.

Véase `METHODOLOGY.md` para las premisas y límites de interpretación.

## Límites deliberados

LDV 0.6 no calcula:

- pérdida por difracción;
- reflexión y multipath;
- lluvia, gases o hidrometeoros;
- interferencia y coordinación de frecuencia;
- disponibilidad integral;
- variación estadística/temporal del factor k.

Cada corrida evalúa un **único escenario de k**. Esto no es un error de fórmula; es una delimitación explícita del alcance.
