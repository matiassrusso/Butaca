# Rediseño chico: propuesta guardada (2026-12-29)

**Estado: en pausa por decisión de Matías. No hay nada implementado.**

Maqueta (privada, 7 pantallas): https://claude.ai/artifact/Uu1xRgss6H6mmKdUQokUbm

## La idea

La identidad (papel, tinta, terracota, Inter Black + Playfair + JetBrains Mono)
queda igual. El problema es de claridad: la explicación de cada pick, que es lo que
distingue a Butaca, solo se ve al abrir el póster.

1. **Resultados.** Dos opciones:
   - **A, un pick destacado** (la recomendada): el primero en grande con explicación,
     dónde verlo y botones; tocar otro póster lo pone en ese lugar.
   - **B, cuaderno**: las seis en lista, todas con su explicación.
   Cambia la decisión de julio de esconder el texto hasta abrir el póster.
2. **Home.** En vez de las esferas, un ejemplo: "si puntuaste esto, te decimos esto".
3. **Paso 1.** Dos caminos, "Uso Letterboxd" y "No uso Letterboxd". Hoy tiene seis
   textos de ayuda en letra de 9 a 10 px.
4. **Celular.** Barra fija abajo: Picks, Puntuar, Buscar, Archivo, Perfil. Hoy no hay
   buscador en el celular.
5. **Idioma.** Sinopsis y etiquetas en español (hoy salen en inglés).

## Falta antes de implementar

- Que Matías elija A o B.
- Modo oscuro y pasos 2 y 3: no están dibujados.
- La sinopsis en español necesita backend: hoy TMDb se consulta en `en-US`.
