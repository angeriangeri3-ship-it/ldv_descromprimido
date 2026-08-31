# Changelog

## 0.6.0

- Rediseño completo de la experiencia principal como panel integrado **Analizar → Resultados → Perfil**.
- Se mantienen separados los motores de análisis masivo y perfil detallado para conservar rendimiento y auditabilidad.
- Los algoritmos Processing siguen disponibles como interfaz avanzada.
- Alturas configurables mediante rango desde/hasta/paso o listas personalizadas.
- Tabla integrada de resultados con filtro, búsqueda, selección/zoom y envío directo al perfil.
- Reconstrucción de perfil sin volver a pedir DEM, frecuencia, k o porcentaje F1 de la corrida.
- Vista previa del PNG del perfil dentro del panel.
- Leyendas de perfil aclaradas para distinguir elevación original del modelo y perfil equivalente con curvatura/refracción.
- Se conserva sin cambios la matemática de Fresnel F1, radio terrestre efectivo k·R y despejamiento h/F1 validada en 0.5.x.
- Se añaden trazas de calidad: CRS, unidad vertical declarada, tamaño local de píxel, intervalo y número de muestras, advertencia de submuestreo.
- Cada corrida genera `ldv_corrida.json` con configuración y metadatos reproducibles.
- Se mantiene interpolación bilineal estricta ante NoData.
- Documentación metodológica separada en `METHODOLOGY.md`.

## 0.5.3

- Interpolación bilineal estricta: no se rellenan NoData silenciosamente.
- Terminología visible de “despejamiento”.
- Alcance de `cumple` explicitado como criterio geométrico LoS/Fresnel.
- Alturas definidas respecto de la superficie representada por el modelo de elevación.

## 0.5.2

- Rama optimizada de análisis masivo y perfiles bajo demanda.
