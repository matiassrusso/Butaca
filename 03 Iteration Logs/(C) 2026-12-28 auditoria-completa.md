# Auditoría completa — 2026-12-28

Pedida por Matías: revisar todo, probar, y cambiar lo que haga falta. Tres
auditorías en paralelo (backend, motor con TMDb real, frontend en navegador real)
más la de LLM y embeddings. Todo lo de "Arreglado" está en `main` y verificado en
producción, salvo donde dice lo contrario.

## Lo más grave que había (arreglado)

| Qué pasaba | Prueba | Ahora |
|---|---|---|
| El zip de Letterboxd importaba **solo las películas con reseña** (leía `reviews.csv` en lugar de `ratings.csv`) | prod: zip de 14 puntajes y 1 reseña → 1 importada | 14 de 14 |
| **Login con Google roto para todos**: el front mandaba `id_token`, el back pide `access_token` | 422 reproducido, mismo código en el bundle de prod | corregido; falta probar el popup real |
| Cualquier corte o 5xx **borraba la sesión**; un invitado perdía la cuenta | 503 en `/auth/me` → token borrado | solo un 401 la cierra; si no, reintenta |
| Con "reducir movimiento" el menú **tapaba la app entera** | panel en x=0 a 375px | fuera de pantalla |
| **Embeddings apagados** desde el 23/11: NVIDIA dio de baja el modelo (410) | llamada directa | usa los vectores guardados (entre 27% y 94% del pool, según el perfil) |
| Series resueltas como la película con el mismo número de id | The Sopranos → Stalker | tipo correcto, perfiles viejos marcados para recalcular |
| Lo que no te gustó contaba como gusto (tres 1,5★ → "tu actor favorito") | perfil de terror → Furious 7 | resta |
| "Ya la viste" en títulos que no viste (Blade Runner 2049, 1917, todo lo coreano) | reproducido | compara bien |
| Con más de 10 consultas a la vez, Postgres daba 500 | 111 de 300 fallaban | 300 de 300 |
| Importar un zip congelaba el servidor entero | `/health` 3,6s | corre aparte |

## Calidad de las recomendaciones

Medida escondiendo un tercio de lo amado en 9 perfiles armados a mano y mirando
cuánto aparece (192 títulos escondidos):

| | Antes | Ahora |
|---|---|---|
| En las primeras 3 tandas (18 picks) | 38 (20%) | 73 (38%) |
| Está en el pool de candidatos | 35% | 75% |

Por perfil: autor 2→10, guerra 1→~10, terror 3→~9, romcom 1→~4. **El de A24 pasó
de 2 a 0**: le sigue saliendo cine "de premios" genérico. Los perfiles son
inventados y los pesos se eligieron mirando estos mismos números, así que el
porcentaje sirve para comparar versiones, no como promesa.

El pool general sigue en 3.000 votos. Las fuentes nuevas usan pisos más bajos
(300 directores amados, 200 "parecidas a X") porque parten de algo que la persona
ya amó: con 3.000 quedaba 1 película de Bergman.

## Modelos de LLM

Los tres de Groq siguen siendo la mejor opción gratis (números en
`docs/groq-setup.md`). Se agregó `nemotron-3.5-super-vl-120b` como última red.
**Groq bajó el cupo gratis de 1.000 a 100 requests por día por modelo** (~300 en
total, para todo el sitio). Si se queda corto, al precio que publica su API el
"why" de una tanda cuesta ~USD 0,004 con qwen y ~0,001 con gpt-oss-120b.

## Tiempos en producción

| | Septiembre | Ahora |
|---|---|---|
| Perfil nuevo, servidor caliente | 13,1s | 5,8-6,6s |
| Perfil nuevo, recién deployado | — | 12-16s |
| Tandas siguientes | 1,0s | ~1,0-1,3s |
| JS inicial (gzip) | 212 kB | 130 kB |

## Para Matías

1. **Volvé a subir tu zip de Letterboxd.** Lo que se perdió no se puede recuperar
   desde acá, y vale para cualquiera que haya importado teniendo reseñas.
2. **Probá entrar con Google.** Es lo único crítico que no pude probar de punta a punta.
3. Rotar `BUTACA_ADMIN_TOKEN` (pendiente desde septiembre).
4. Quedó un invitado de prueba en la base: `invitado-d11fa174`.

Decisión tuya:

- Cuenta local con el mismo mail que Google: hoy se unen y la contraseña vieja
  sigue sirviendo. Si alguien registró tu mail y vos confirmaste el correo, conserva
  acceso. Cerrarlo implica anular la contraseña al unir.

## Encontrado y no arreglado

- Embeddings: el modelo nuevo (`nemotron-3.5-embed-1b`) da `DEGRADED`. Cuando ande
  arranca solo; ahí re-medir `SIMILARITY_SPREAD` y correr el recompute del mapa.
- Los movimientos ("Cine mudo romántico") siguen en español en la versión en inglés.
- El motor lee solo palabras en inglés de las reseñas; las escritas en español no
  suman al puntaje (el LLM sí las lee).
- Carrera en el tope diario de `/recommend`; usuarios invitados y tokens vencidos
  no se purgan; historial sin paginar.
- Accesibilidad: las estrellas no se manejan con flechas; History, Wrapped y Perfil
  no tienen "Reintentar" en todos sus errores; el mapa mete 1.201 puntos en el tab.
- No se probó en un iPhone ni en Safari.

## Después de la nota

- **Piso de votos de series:** Matías eligió bajarlo a 1.000. Aplicado desde la
  segunda vuelta del pool, no desde el arranque: con 1.000 de entrada, un fan de
  Seinfeld recibía Big Time Rush en la primera tanda. En 24 tandas seguidas de solo
  series: 106 → 135 distintas (perfil de crimen) y 48 → 74 (comedia). Las animadas
  suben de 8% a 19% y de 21% a 27%.
- **Regresión propia, arreglada:** el cambio que resolvía bien las series daba 500
  en `/recommend`, la home y el buscador a quien hubiera amado una serie guardada
  sin id de TMDb. Los logs de Render no muestran ningún caso real. Se escapó porque
  el test mockeaba la función y no la respuesta de TMDb.
- **El lugar de "exploración", arreglado (2026-12-29).** El sexto pick estaba reservado
  para lo mejor del top histórico de TMDb, igual para todos: El Padrino II a un fan de
  Superbad. Escondiendo un tercio de lo amado en 9 perfiles, tres tandas de 6: acertó 0
  de 81 veces y usó 13 títulos para 27 lugares. Ahora sale de lo que TMDb recomienda a
  partir de un título amado, buscando géneros que los otros cinco no tienen: 68 → 74 de
  192 aciertos y ningún título repetido. (Los 73 de arriba miraban el ranking puro, sin
  pasar por ese lugar.)
- **Explicaciones en contra, arregladas (2026-12-29).** `/recommend` usaba la consigna de
  la home ("¿le va a gustar o no?") y mostraba "76%" al lado de "no creo que te cierre".
  15 de 48 textos salían así; con la consigna nueva, 0 de 96. La home y el buscador
  siguen pudiendo decir que no.
- **`POST /recommend`, borrado (2026-12-29).** No lo usaba nadie y no pedía login.
- **Directores inventados, arreglado (2026-12-29).** El LLM escribió que "DeSantis" dirigió
  Enemy: no recibía el director y lo completaba de memoria. Ahora lo recibe, y tiene
  prohibido nombrar a alguien que no figure en los datos.
