@AGENTS.md

# Butaca

Motor de recomendaciones de pelis y series basado en el gusto real de una persona (import completo del export de Letterboxd), no en promedios genéricos.

## Claude's Role

Avanzar el MVP siguiendo la regla práctica del proyecto: cada iteración debería mover calidad real de recomendación o claridad real del flujo de uso — si no, probablemente es complejidad de más. Coordinar con otros agentes vía `TASKS.md` cuando corresponda.

If a session is drifting without moving hacia calidad de recomendación o claridad de flujo, nudge me back: "¿Esto mejora la calidad del pick o la claridad del flujo? Si no, ¿vale la pena ahora?"

## Process

1. Definición corta del alcance (ver `docs/product-mvp.md`)
2. Implementación en `backend` (FastAPI + SQLite) y/o `frontend` (React + Vite + Tailwind)
3. Si hay varios agentes en paralelo: coordinación por `TASKS.md` (worktrees separados, marcar In Progress → Done, nunca mergear a `main` solo)
4. Tests de backend en verde antes de cerrar (576 tests a la fecha; correrlos desde un worktree fuera de OneDrive, ver Estado actual)
5. Deployeado: frontend [butaca.xyz](https://butaca.xyz/) (Vercel), backend [api.butaca.xyz](https://api.butaca.xyz) (Render, free tier — cold start en la primera request)

## Key People

Solo yo (Matías), con posible coordinación multi-agente (Claude, Codex) documentada en `TASKS.md`.

## Folder Structure

- `backend/` — FastAPI + SQLite/Postgres: auth (con mail de recuperación vía Resend), catálogo TMDb, agente NVIDIA NIM, import de Letterboxd
- `frontend/` — React + Vite + Tailwind, tema "Hybrid critic notebook" (papel/tinta/terracota, dark mode real, portado desde una iteración en Lovable — ver `DESIGN.md`)
- `docs/` — `product-mvp.md`, `design-directions.md`, `architecture.md`, `mvp-status.md`, `api.md`, `tmdb-setup.md`, `nvidia-setup.md`, `letterboxd-zip-format.md`, `letterboxd-username-import.md`, `build-log.md`
- `00 System/` — scripts/config reusables de este proyecto (vacío por ahora)
- `01 Skills/` — skills en markdown de este proyecto (vacío por ahora)
- `02 Attachments/` — imágenes/screenshots (vacío por ahora)
- `03 Iteration Logs/` — notas de qué mejorar entre iteraciones (arranca con el feedback de amigos pre-lanzamiento del 2026-07-23)

## Rules & Conventions

- **`(C)` prefix** — Archivos creados por Claude llevan prefijo `(C)`
- **Editing rule** — Antes de editar un archivo sin el prefijo `(C)`, pedir permiso primero
- **Skills** — Automatizaciones reusables de este proyecto van en `01 Skills/` como markdown, no como Claude Code skills
- **Workflow multi-agente:** leer `TASKS.md` antes de tocar código; marcar tarea In Progress con nombre de agente; al terminar, mover a Done y resumir archivos tocados; nunca mergear a `main` sin avisar
- Requiere `TMDB_API_KEY` y `NVIDIA_API_KEY` en `backend/.env` (ver `docs/tmdb-setup.md` y `docs/nvidia-setup.md`); `RESEND_API_KEY` opcional para mail real de recuperación
- Recuperación de contraseña: manda mail real vía Resend si `RESEND_API_KEY` está seteada; si no, el token solo sale de la respuesta con `BUTACA_DEBUG=1`

## Current Status

<!-- SESSION_STATE:START -->
## Estado actual
_Última actualización: 2026-12-29_

**Qué se hizo:** auditoría completa (backend, motor, frontend, LLM), con todo lo arreglado en `main` y verificado en producción. Detalle, números y pendientes en `03 Iteration Logs/(C) 2026-12-28 auditoria-completa.md`. Lo principal: el zip de Letterboxd importaba solo lo reseñado; el login con Google no andaba para nadie; un 5xx borraba la sesión; las series se resolvían como películas; lo que no gustó contaba como gusto; los embeddings llevaban un mes apagados. El motor arma el pool con lo que cada persona amó: 38 → 73 de 192 títulos escondidos aparecen en las primeras tres tandas. 576 tests.

**2026-12-29:** el sexto pick dejó de ser un clásico genérico igual para todos y las explicaciones de `/recommend` ya no van en contra del pick (números en la misma nota). El **rediseño chico quedó guardado sin implementar**: maqueta y decisiones pendientes en `03 Iteration Logs/(C) 2026-12-29 rediseno-guardado.md`.

**Dónde retomar:** que Matías re-suba su zip y pruebe el login con Google. Después, la decisión sobre cuentas con el mismo mail y la lista de "no arreglado" de la nota.

**Contexto que no es obvio del código:**
- **Groq da 100 requests/día por modelo** (~300 en total) desde mediados de diciembre, y el cupo es de la organización: probar con otra key gasta del de producción.
- **NVIDIA da de baja modelos sin aviso** (410 Gone). El de embeddings murió el 2026-11-23 y nadie lo vio. Mirar `emb=X/Y` en el log `recommend done`: si X es 0, está apagado.
- Los tests no salen a la red (`no_real_network` en conftest): el que necesite una respuesta mockea `urlopen`.
- Los pesos del motor se eligieron midiendo (comentario en `recommender.recommend`). No tocarlos a ojo.
- El primer pedido después de un deploy tarda el doble: Render free da un décimo de CPU.

<details>
<summary>Estado detallado anterior (2026-09-09)</summary>

## Estado actual
_Última actualización: 2026-09-09_

**Qué se hizo:**
- **Auditoría completa del proyecto** a pedido de Matías, anotada en `03 Iteration Logs/(C) 2026-09-09 auditoria-completa.md` (severidad + confianza por hallazgo, y al final la ruta de soluciones ejecutada con números).
- **`/recommend` lento y siempre heurístico, resuelto de raíz.** El 403 de Groq que tres sesiones atribuyeron a "Cloudflare filtra la IP de Render" era el header `User-Agent`: `urllib` manda `Python-urllib/3.x` y Groq lo bloquea desde cualquier IP (verificado con curl: UA default → 200, `-A Python-urllib/3.14` → 403). Además `llama-3.3-70b-versatile` ya no existe en Groq, `lightning-30b` (el único de NVIDIA en prod) timeoutea siempre y `super-120b` tarda 18-20s. Cadena nueva: Groq `qwen3.8-27b → gpt-oss-120b → gpt-oss-20b` (medidos con el prompt real, 3 corridas c/u; cada modelo es un bucket de cuota independiente, ~190 refines/día gratis contra 30-50 de uso), NVIDIA fuera de la cadena sync (la key queda para embeddings), timeout 6s, UA propio. Log de prod tras el deploy: `LLM qwen/qwen3.8-27b respondió en 1.7s` desde Render.
- **Render progresivo cableado en el frontend** (nunca lo había estado: `Recommend.tsx` mandaba siempre `refine: true` y no había ninguna referencia a `/refine` en todo el git). Ahora `refine: false` + `POST /recommend/sessions/{id}/refine`, chip "escribiendo…" mientras tanto. Cambio semántico explícito: el LLM opina sobre los 6 del motor en vez de elegir 6 de 12.
- **Columna `refined` en `recommendations_served`** (migración idempotente): la bitácora y "Current picks" marcaban HEURÍSTICO en todo porque el flag no existía.
- **CI estaba roja desde el 2026-08-29** (6 pushes): `Recommendation` usado en anotaciones sin importar; local pasaba por anotaciones diferidas de 3.14, CI en 3.12 explotaba. Import + matriz 3.12/3.14. Render corre 3.14.3 default (visto en build log), no se pinea.
- **Perf backend**: enriquecimiento de candidatos en paralelo (8 workers; ~210ms/llamada desde Render), bloque duplicado de `_finish_recommend` borrado, headers HSTS/nosniff/referrer-policy, `--no-server-header` (vía API de Render: `render.yaml` NO se sincroniza con el servicio), fixtures de conftest para la suite. 537 tests.
- **Medido en prod, antes → después:** perfil cacheado 9,0s heurístico → **1,1s** picks + 1,7-2,1s el why del LLM (6/6); perfil frío 28,2s → **13,1s con 8 workers (timeline por logs: ~5s de perfil+discover secuencial, ~6s de enriquecimiento, ~2s scoring/DB; se paga una vez por usuario, cache 24h)**; `/history` con flags reales; CI verde.
- **Picker "Mi perfil / Letterboxd / A mano" + marco "cómo funciona" + estrellas arrastrables en touch, mergeados** (`2b45626`): era el trabajo de la sesión del 2026-09-02 que había quedado sin commitear en main; Matías lo reconoció ("que el usuario apriete siempre lo mismo, pero que englobe todo") y pidió rebasarlo y mergearlo. Único ajuste: `refine: false` en `/recommend/profile`. Los puntos 2-6 de "aspectos explicativos" de esa sesión también se hicieron (solo texto en `/recommend`, ES/EN: salida "A mano" para quien no tiene Letterboxd, qué es cada grupo del paso 2, cómo leer el % y S/D, que el feedback entrena la próxima tanda, y un "siguiente paso" con links a `/rate` y `/games`). Fuera de alcance, visto de paso: las opciones de género/vibra/movimiento llegan del backend en español aunque la página esté en inglés.
- **Menú lateral sin animación desde el 2026-08-25** (fix de a11y de la auditoría nocturna montaba el panel solo con `open`, y `playOpen()` corría antes de que existiera): arreglado con el panel siempre montado + `inert` (`2789b2e`), verificado en Chrome real forzando `progress()` de los tweens de GSAP.
- Limpieza: 10 worktrees viejos y 16 branches mergeadas borrados.

**Dónde retomar:** que Matías pruebe `/recommend` en butaca.xyz y confirme (picks al toque, why en ~2s). Lo que quedó para él está en la nota, sección "Para Matías": rotar `BUTACA_ADMIN_TOKEN` (lo pasé por query string en un `/admin/stats` y quedó en un access log de Render — error mío), y si encaro los tests que salen a la red real (hallazgo nuevo: `taste_profile.match_titles` pega a TMDb con la key falsa y el 401 se traga; un test hace 82 llamadas HTTPS, por eso la suite oscila 37-100s). Siguiente palanca de perf si el frío molesta: la fase de discover sigue secuencial (~6 `search/person` + ~10 `discover`, ~2-3s).

**Bloqueos / decisiones pendientes:**
- Cuota de Groq free tier: hoy sobra (30-50 refines/día contra ~190), pero el tope teórico del producto (20/día × usuarios) no entra. Si aprieta: Groq Dev Tier (~USD 4/mes estimado), no OpenAI.
- El worktree `.claude/worktrees/nifty-margulis-b14e64` (julio, mergeado) tiene 2 archivos sin commitear; no se borró. `backup-before-history-rewrite` y la remota `claude/recommendations-slow-heuristic-9m0huf` quedaron.

**Contexto que no es obvio del código:**
- **Cualquier cliente HTTP nuevo con `urllib` en este proyecto tiene que setear `User-Agent`**, y antes de decir que un proveedor "bloquea a Render" hay que reproducir desde local con el MISMO cliente, no con curl.
- Los gpt-oss de Groq razonan: `reasoning_effort: low` y sin `max_tokens` chico, si no `json_object` falla con 400. `qwen3.8-27b` tiene 1.000 tokens de salida por minuto (no documentado): un refine por minuto, el segundo da 429 y cae al siguiente bucket en 0,1s. `_call_nvidia_with_fallback` loguea a INFO qué modelo respondió y en cuánto.
- **La suite tarda 4x más desde el repo principal (OneDrive) que desde un worktree en `C:\Users\matia\butaca-wt`** (403s vs 93s). Correrla desde ahí.
- **`git worktree remove --force` sigue los junctions de `node_modules`** y vació el del repo principal en esta sesión (se regeneró con `npm ci`, nada trackeado se perdió): soltar el junction con `rmdir` y verificar que no existe ANTES de borrar el worktree.
- `render.yaml` no gobierna el servicio de Render (startCommand y env vars viven en el dashboard); los cambios van por API (`PATCH /v1/services/{id}`).
- Codex en background (`codex exec`) volvió a no producir nada en 30 min, igual que el 2026-08-29; el despacho paralelo fue por subagentes Claude en worktrees.

<details>
<summary>Estado detallado anterior (2026-08-11)</summary>

## Estado actual
_Última actualización: 2026-08-11_

**Qué se hizo:**
- **Cerrado el `/recommend` lento + siempre heurístico** que había quedado a medio diagnosticar en una sesión cloud anterior (nota en `D:\Descargas\butacarecommendslowheuristic20260811.md`). Con `RENDER_API_KEY` local pude leer logs reales de producción: no era rate-limit (429), eran timeouts genuinos de NVIDIA free-tier. `ATTEMPTS_PER_MODEL` 2→1 y `REQUEST_TIMEOUT` 20s→10s (`fa6bc48`), cortando el peor caso de 85s a ~20-28s.
- **Agregado Groq como cuarto fallback** (`1dfe9b9`) — probando la key real encontré que Groq devuelve 403 desde la IP de Render (aunque anda perfecto desde otro lado); Matías revisó su dashboard y no encontró restricción de su lado, así que es casi seguro un bloqueo de infraestructura (Cloudflare filtrando IPs de hosting). Queda como fallback silencioso: falla en ~30ms, no suma nada al tiempo de espera.
- **El hallazgo grande de la sesión:** medí los 102 modelos con endpoint de chat de todo el catálogo NIM (latencia real + el prompt real de refine, no un "decí OK") a pedido explícito de Matías tras notar que solo había probado los que ya conocía por el código/docs viejos. Los modelos "famosos" que se usaban (`nemotron-3-super-120b`, `llama-3.1-70b-instruct`) están consistentemente congestionados — son justo los más pedidos por todo el mundo. Reordenada la cadena a `nemotron-3.5-lightning-30b-a3b → nemotron-3-ultra-550b-a55b → llama-3.1-8b-instruct → Groq` (`2c82a70`), con mejor calidad Y mejor latencia medida.
- 490 tests en verde en todo momento, todo pusheado a `origin/main`, deploy manual disparado en Render para asegurar que `GROQ_API_KEY` se cargara al boot.

**Dónde retomar:** pedirle a Matías que pruebe `/recommend` de nuevo y confirme — con la cadena nueva debería responder en 1-3s con LLM real la mayoría de las veces. Si sigue lento o cae al heurístico, mirar logs de Render (`NVIDIA`/`Groq`/`LLM refine failed`): la congestión de NVIDIA free-tier varía con el tiempo, no es un estado fijo, así que puede hacer falta remedir el catálogo en vez de asumir que la elección de hoy sigue siendo la mejor.

**Bloqueos / decisiones pendientes:**
- Si NVIDIA free-tier vuelve a congestionar los modelos elegidos hoy, la solución de fondo (plata en vez de rotar modelos gratis) es una decisión de Matías, no tomada todavía.
- Groq sigue bloqueado desde Render sin acción posible de nuestro lado — solo queda esperar a que Groq cambie esa política, si es que lo hace.

**Contexto que no es obvio del código:**
- La razón completa del orden de modelos elegido (con los números medidos) vive en el comentario arriba de `NVIDIA_MODELS` en `backend/app/llm_client.py` — no repetirla de memoria, leerla de ahí antes de tocar la cadena.
- El script del barrido de 102 modelos (bash + `xargs -P 15`, ~1 min) no quedó guardado en el repo, solo corrió en este sandbox — si hay que remedir, rearmarlo es rápido: `GET /v1/models` de NVIDIA para la lista, un POST de chat completions trivial por modelo en paralelo.
- La API de Render devuelve el VALOR real de un env var (`GET /v1/services/{id}/env-vars/{key}`), no solo si existe — así confirmé que la key de Groq en Render coincidía byte a byte con la local antes de sospechar de otra cosa.
- `nemotron-3-ultra-550b-a55b` tuvo un outlier de 8.5s en frío contra 2.1-2.2s normal en las corridas siguientes — si aparece como timeout en logs, no asumir que es congestión, puede ser cold-start normal de un modelo poco pedido.
- `llama-3.3-nemotron-super-49b-v1.5` ignora `chat_template_kwargs.enable_thinking` (no es de la familia Nemotron 3.x que sí lo soporta) y siempre razona puertas adentro, 14-20s — descartado por eso, no por tamaño.

<details>
<summary>Estado detallado anterior (2026-08-10)</summary>

## Estado actual
_Última actualización: 2026-08-10_

**Qué se hizo:**
- **5 features nuevas, construidas en paralelo por 5 agentes en worktrees separados y mergeadas a `main`:** chat con tu perfil de gusto (`/chat`, misma voz que el resto del sitio), embeddings moviendo el match_score real de `/recommend` (antes solo alimentaban el picker de movimientos), "¿qué vemos juntos?" (`/recommend/together`, mergea el diario público de Letterboxd de un amigo sin que necesite cuenta de Butaca), mapa interactivo de los ~1023 embeddings en 2D (`/map`), y "Tu año en Butaca" (`/wrapped`, resumen anual compartible). Cuatro de los cinco agentes murieron a mitad de tarea por límite de sesión — se resumieron con contexto completo (no arrancaron de nuevo) y terminaron igual.
- **Reporte en vivo de Matías: "para poner estrellas es muy difícil... y así varias cosas mal" en el celular.** Diagnostiqué la causa antes de despachar (hit-targets de estrella de 14-22px, muy por debajo del mínimo táctil, y el tap commiteaba al toque sin confirmación) y separé en 2 agentes paralelos: uno arregló `StarRating.tsx` de raíz (targets reales de 44px + modelo "tocá para previsualizar, tocá de nuevo para confirmar" en touch), el otro auditó el resto del sitio en viewport mobile real y arregló 5 problemas (el más grave: overflow horizontal GLOBAL en toda página logueada, porque el username sin truncar en la navbar empujaba el layout fuera del viewport a 375px; también el radar de géneros cortando labels, el stepper del wizard muy bajo, y hit-targets chicos en el banner de verificación y el cierre del modal).
- **Primera corrida en este proyecto de la skill `code-review`** (Standards + Spec, dos agentes en paralelo) sobre el diff completo de la sesión — pedido explícito de Matías tras notar que no estaba usando las skills instaladas. Cero violaciones duras, cero scope creep, invariantes grandes verificados leyendo el código real (piso de 60 en match_score, "no contaminar la cuenta del usuario" en `/together`). Único hallazgo real: el código de Wrapped decía "ver TASKS.md" para la decisión de modo público, pero esa nota nunca se había escrito ahí — corregido (`wrapped-share-2026-08-10`).
- 487 tests en verde, `npm run build` limpio, todo pusheado a `origin/main` (`58fbaa5`). La skill `simplify` (segunda pasada de calidad, ponytail) quedó sin correr por límite de sesión.

**Dónde retomar:** correr la skill `simplify` sobre el mismo diff (`92fb9e6..58fbaa5`) — el eje Standards de `code-review` ya dejó candidatos concretos: un helper compartido entre `_chat_daily_limit()`/`_recommend_daily_limit()` (mismo patrón repetido letra por letra en `main.py`), el idiom `p-2 -m-2` para hit-targets repetido suelto 4 veces sin clase compartida, y `chr(10) * 2` en `llm_client._build_prompt` en vez de `"\n\n"` directo. Hallazgo menor aparte: en `VibesMap.tsx` un stat queda hardcodeado en formato español incluso con `lang="en"` (el vecino sí usa `.toLocaleString()`).

**Bloqueos / decisiones pendientes:**
- **Wrapped, modo público:** hoy `/wrapped` solo sirve el resumen del usuario logueado, no hay link que un tercero pueda abrir — anotado en `TASKS.md` (`wrapped-share-2026-08-10`) para que Matías decida si vale la pena abrirlo (y qué se oculta) antes de que la feature pueda cumplir su rol de motor de tráfico del plan de `monetizacion-2026-08-07`.
- **Together, criterio de merge de ratings:** cuando el usuario y el amigo puntuaron el mismo título, se usa el MÁS BAJO de los dos — interpretación del agente ("que sirva para los dos"), no especificada por Matías, a confirmar.
- **Embeddings:** el peso del bonus en el scoring quedó conservador a propósito, con el número medido comentado al lado — subirlo si algún día se ve plano.
- **Chat:** pide login, límite de 30 msj/día con contador EN MEMORIA (se resetea si Render reinicia el proceso).

**Contexto que no es obvio del código:**
- Todo el trabajo de esta sesión se hizo en worktrees separados (`C:\Users\matia\butaca-wt\{emb,together,map,wrapped,chat,mobile-stars,mobile-audit}`), cada uno con su `.env`/`butaca.db` copiados y `node_modules` como junction al principal. Quedan en disco, no se borraron — limpiar con `git worktree remove` cuando ya no hagan falta.
- **La `TMDB_API_KEY` del `.env` LOCAL del worktree principal ANDA de verdad** (200 real contra TMDb) — la nota vieja que decía 401 estaba desactualizada, se corrigió en memoria (`butaca-local-env-tmdb-stale.md`).
- Varios agentes reportaron que `TaskUpdate`/`TaskList` no estaba disponible en su entorno de subagente — el board de tareas se actualizó siempre desde el hilo principal, nunca desde los agentes mismos.
- El eje Spec del `code-review` no pudo re-verificar de forma independiente el "sin hallazgos" que reportó el agente de auditoría mobile para las páginas nuevas de esta misma sesión (Chat/Together/Wrapped) — confió en el commit message, no hizo su propia repro.

<details>
<summary>Estado detallado anterior (2026-08-07)</summary>

## Estado actual
_Última actualización: 2026-08-07_

**Qué se hizo (sesión larga, 15 commits `5157503`..`287dc0c`, 395 → 423 tests, todo pusheado y deployado):**

- **Cerrado lo de la sesión anterior** (piso de match + palabras pegadas), verificado contra la API real de NVIDIA antes de commitear.
- **Toda la página en ES/EN**, incluidos los "why" del agente: toggle en la navbar persistido en `localStorage`, variantes en inglés de `AGENT_VOICE`/`WRITING_RULES`/`SCORE_RULE`, el idioma dentro de las cache keys del `llm_client`, y el "why" heurístico traducido con su propio vocabulario de tags. Los errores del backend también siguen el idioma (`backend/app/errors.py`).
- **Cuatro bugs de fondo del motor**, todos reportados por Matías usando la página y todos con causa raíz distinta a la que parecía: la tanda quedaba en 4 picks (el filtro de piso descartaba sin reponer); el pool era **siempre las mismas 20 películas** (`page: 1` hardcodeado, y todas las consultas llevaban `with_people`, que se agota en 2-3 páginas); rechazar anime no filtraba nada (el género 16 mapeaba solo a `"stylized"`); y el LLM devolvía **títulos del propio historial** como picks, perdiendo tandas enteras de "why".
- **Feedback y datos:** "Me interesa" pasó a mover el motor (era un botón muerto), botón "La quiero ver" en `/rate` que va a la watchlist, y una **migración one-off ya corrida en producción** que rellenó el vocabulario de tags viejo (406 filas escaneadas, 85 actualizadas, idempotente).
- **El cambio más grande en calidad de recomendación, y el último del día:** el pool estaba sesgado a anime y cine nicho por el **piso de votos** (`vote_count.gte=200` con `sort_by=vote_average.desc` premia lo nicho-pero-adorado). Medido sobre 60 títulos: **26% animadas y 48% no-inglesas**. Subido a `MIN_VOTE_COUNT=3000` → 10% y 25%, con la cabeza del pool pasando de "Attack on Titan, Demon Slayer" a "The Dark Knight, Interstellar, Memento". Matías lo probó y confirmó mejora.
- **Se anotó el análisis de monetización y distribución** en `TASKS.md` (`monetizacion-2026-08-07`), sin implementar nada.

**Dónde retomar:** Nada a medio hacer, working tree limpio y todo deployado. Matías ya probó lo del pool y confirmó mejora ("noto unas mejorías", y las animadas dejaron de aparecerle). Las tres opciones que quedaron sobre la mesa, en sus palabras: **embeddings para el matching** (los 940 de la Fase 4 hoy alimentan SOLO el picker de movimientos, el scoring no los toca — es la pieza más grande que queda, y se justifica más como portfolio que por calidad de picks), **"¿qué vemos juntos?"** (mergear perfiles de gusto; la mejor feature de producto que salió de la charla, y Letterboxd no la tiene), y las **3 features "wow"** (`wow-features-2026-08-03`), que siguen esperando que defina qué sumarles. Además, decisión suya pendiente: el **relleno heurístico** puede poner cards flojas al final de la tanda, "6 con relleno" vs "4 buenas".

**Bloqueos / decisiones pendientes:** Ninguno técnico. Quedó sin hacer una **auditoría de frentes que no se revisaron** (deuda de código, ops, cobertura de tests): el workflow que la iba a correr murió por límite de sesión y después se priorizó lo que Matías iba reportando en vivo.

**Contexto que no es obvio del código:**
- **El `match_score` que se MUESTRA en `/recommend` es el del motor, no el del LLM** (`_finish_recommend`, `engine_scores`). El LLM conserva el **veto** (con su score decide qué pick se cae) pero no el número: puntúa de nuevo en cada llamada, así que el mismo título daba 71% en una tanda y 78% en la siguiente. **`/weekly` y el veredicto del buscador siguen mostrando el número del LLM a propósito** — ahí el set es fijo y cacheado, no hay dos llamadas que comparar, y el LLM aporta una estimación donde el motor no tiene evidencia (50 = "Match desconocido").
- **Matías propuso orden descendente global entre tandas y después lo descartó él mismo**, tras discutir que convertiría "Nuevos picks" en un botón de rendimientos decrecientes y enterraría la franja de exploración. **No re-proponerlo.** Tampoco quiso ordenar dentro de la tanda.
- **El orden de los picks es una mezcla y nunca hubo un sort en la respuesta final** (verificado en el historial de git): primero los que eligió el LLM en SU orden, después el relleno en orden del motor. Una tanda se ve perfectamente ordenada solo cuando el LLM no aportó nada.
- **La única fuente de idioma del backend es el header `Accept-Language`.** No hay query param ni campo de body: se unificó porque habían quedado dos mecanismos y el sitio respondía en idiomas distintos según el endpoint. El frontend lo manda envolviendo `fetch` una vez al arrancar (`frontend/src/lib/apiLang.ts`) en vez de tocar las ~40 llamadas sueltas.
- **Los tags se guardan CONGELADOS en `recommendations_served` al servir cada pick**, y `get_feedback_signals` los lee de ahí. Por eso agregar un tag al vocabulario no cuenta retroactivamente, y por eso existe `POST /admin/retag-served` (aditivo: suma los que faltan y **nunca pisa** los keyword tags ni los `vibe-l2:N`, que TMDb no devuelve al re-resolver).
- **El tope diario de recomendaciones quedó en 20**, el default del código: `BUTACA_RECOMMEND_DAILY_LIMIT` se subió a 200 un rato para que Matías pudiera probar y después **se borró la env var a pedido suyo** ("si no todo el mundo se puede poner a hacer requests y no termina más"). Verificado: corta en el intento 21. Ojo: el reintento nuevo del `llm_client` puede hacer **2 llamadas al LLM por recomendación**, así que el techo real es ~40 llamadas por usuario por día.
- **Un cambio de env var en Render NO dispara redeploy solo**, y las env vars se leen al arrancar el proceso — así que el valor queda guardado pero muerto hasta que corra un deploy. Costó un diagnóstico equivocado hoy: chequear que el backend responda 200 no prueba nada, porque contesta el proceso viejo.
- **Para cambiar env vars de Render usar el endpoint de UNA key** (`PUT /v1/services/{id}/env-vars/{key}`); el plural reemplaza TODAS y borraría el resto.
- **Los tests corren desde la raíz del repo**, `python -m pytest` (no `cd backend && pytest`). El typecheck real del frontend es `npm run build`.
- **Un chequeo mecánico que vale la pena repetir** al tocar i18n: comparar las claves definidas en `lib/translations/` contra las usadas con `t()`. Encontró 10 claves huérfanas que en realidad eran texto todavía hardcodeado en `MovieModal.tsx`.
<!-- SESSION_STATE:END -->

<details>
<summary>Estado detallado anterior</summary>

> <!-- SESSION_STATE_ARCHIVE:START -->
> **Last updated:** 2026-07-31 (deploy, estrellas y renovación de picks) — se
> reparó el build que impedía desplegar `DisagreePanel`, se agregó CI real,
> los ratings pasaron a estrellas de 0.5 a 5, y `Nuevos picks` dejó de
> repetir títulos ya vistos. Estado final de esa sesión: commit `aad2436`,
> 306 tests. Cerró detectando el bug de match_score mezclado que esta sesión
> (2026-08-02) resolvió — ver "Estado actual" arriba.
>
> **Last updated:** 2026-07-31 (sesión larga, 14 commits `c0d0931`..`5b65581`,
> 263→294 tests: cuatro rondas de bugs de `/weekly` reportados desde
> producción, tres features pedidas, y al final la unificación grande — una
> sola voz de LLM y una sola interacción para todo el sitio + buscador global
> + rediseño del flujo de "no estoy de acuerdo")
>
> ### ⚠️ Dónde retomar
>
> **Nada bloqueante y nada a medio hacer.** Todo está commiteado, pusheado y
> deployándose. Lo que sigue es **que Matías pruebe en producción** (Render
> tarda unos minutos en redeployar) y reporte. Tres cosas concretas para
> mirar primero, en orden, porque son las que NO se pudieron verificar de
> verdad en local:
> 1. **La calidad de los "similares"** del flujo de votación. Se cambió
>    `/similar` por `/recommendations` de TMDb justamente porque para "The
>    Gentlemen" traía "Stuart Little" y "Around the World in 80 Days" — pero
>    la mejora solo se puede juzgar con la key real. Si sigue trayendo
>    cualquier cosa, el siguiente paso sería filtrar por género/tags contra
>    el título original en `tmdb_client.fetch_similar_titles`.
> 2. **El buscador de la navbar** (`/titles/search` + `/titles/{id}/verdict`)
>    — probado solo con `fetch` mockeado.
> 3. **El mix de variedad de épocas** en `/weekly` (3 trending + 2 de una
>    década que rota por semana ISO).
>
> ### Decisiones que quedaron abiertas para Matías (no son bugs)
>
> - **El buscador no existe en mobile**: `SearchBox` es `hidden sm:block`
>   porque la navbar no tiene lugar en pantallas chicas. Decisión consciente
>   para no romper el layout, no un olvido — si lo quiere en mobile hay que
>   resolver el patrón (¿ícono que abre un overlay?).
> - **El "why" en la card**: quedó visible en la home y en el archivo, pero
>   oculto en `/recommend` (donde se revela con el typewriter al abrir el
>   póster, decisión del 2026-07-30). NO se unificó a propósito: la sección
>   semanal de la home está construida alrededor de mostrarlo y sacarlo la
>   vaciaría bastante. Si quiere que sea igual en los tres lados es un
>   cambio chico, pero es su llamada.
> - El ratio 3/2 y las décadas de la variedad de épocas
>   (`tmdb_client.WEEKLY_CLASSIC_DECADES`).
> - El desempate de match_score por `vote_average` (`_adjust_match_scores`
>   en `main.py`) es pragmático, no una reescritura del scoring — el
>   vocabulario de tags sigue siendo chico de fondo. Si vuelve a verse
>   plano, ese es el lugar para ajustar el multiplicador (`* 3`).
>
> **Qué se hizo el 2026-07-31, quinta ronda — rediseño del "no estoy de
> acuerdo"** (1 commit, `5b65581`, 293→294 tests):
> - Matías mandó captura del flujo viejo: una lista plana de 6 títulos con
>   tres botones cada uno, **sin opción de "no la vi"** (un título que no
>   viste te trababa) y sin avanzar sola. Pidió un cuadro chico que se abra
>   desde el botón, con el póster, que pregunte primero si la viste y recién
>   después qué te pareció, y **6 votos de 6 películas distintas** para
>   recalcular.
> - `DisagreePanel` (en `MovieModal.tsx`) hace exactamente eso: una peli por
>   vez con su póster, dos pasos, contador de progreso. "No la vi" saltea
>   **sin contar como voto**. Al sexto llama a `GET /titles/{id}/verdict` y
>   el resultado pisa lo que muestra el modal (estado local `recalculated`,
>   así no hay que tocar los 4 lugares que abren el modal).
> - **Problema de fondo del mismo flujo, arreglado de paso:** los similares
>   salían de `/similar` de TMDb, que matchea por keywords/géneros sueltos y
>   devuelve cualquier cosa — votar "Stuart Little" para calibrar "The
>   Gentlemen" no aporta nada, o sea que los 6 votos hubieran sido inútiles
>   aunque la UI fuera perfecta. Ahora usa `/recommendations` (sale del
>   comportamiento real de usuarios de TMDb), con `/similar` de fallback si
>   viene vacío. `SIMILAR_TITLES_LIMIT` 6→20 para tener margen para salteos.
> - Si se queda sin títulos antes de los 6, avisa y ofrece recalcular con
>   los que juntó en vez de trabarse.
>
> **Qué se hizo el 2026-07-31, cuarta ronda — la unificación** (2 commits,
> `81f589b`+`4c52f1e`, 285→293 tests). Pedido de Matías: *"TODA la página
> debería tener el mismo sistema de LLM, con los mismos prompts y los mismos
> tonos... la idea es que siempre sea lo mismo no importa dónde estés. Con la
> interacción también"* + un buscador global:
> - **Una sola voz de LLM**: `AGENT_VOICE` + `WRITING_RULES` + `SCORE_RULE`
>   son constantes compartidas que arman los dos prompts. Lo único que cambia
>   entre pantallas es la TAREA (elegir de un pool en `/recommend` vs opinar
>   sobre títulos ya elegidos en `/weekly` y el buscador). Hay un test que
>   falla si un prompt deja de compartir la voz. Renombrado todo lo que era
>   weekly-específico pero ya no lo es: `predict_weekly_fit`→`predict_fit`,
>   `_build_weekly_prompt`→`_build_verdict_prompt`, `_WEEKLY_PREDICTION_CACHE`
>   →`_VERDICT_CACHE`, `_differentiate_weekly_match_scores`→`_adjust_match_scores`.
> - **Una sola interacción**: el póster interactivo estaba copiado en tres
>   lugares y se había desincronizado — **History no tenía tilt, ni glare, ni
>   era clickeable** (no había forma de abrir el modal desde el archivo), y
>   **Home nunca pasaba `seenWhys`**, así que el typewriter no corría ahí.
>   Ahora todo sale de `PosterCard` (`frontend/src/components/PosterCard.tsx`);
>   cada pantalla pasa su bloque de texto como children.
> - **Buscador global** (`SearchBox` en la navbar, arriba a la derecha):
>   cualquier peli o serie, debounce 300ms. Backend nuevo:
>   `tmdb_client.search_any_titles()` contra `/search/multi` (el
>   `search_titles` viejo es movies-only, correcto para la lista semilla del
>   onboarding), `GET /titles/search` (degrada a lista vacía ante cualquier
>   error de TMDb: un 502 rompería la navbar en cada tecla) y
>   `GET /titles/{id}/verdict`, que corre **la misma tubería que `/weekly`**
>   paso por paso para que el número y el tono sean idénticos a los del resto
>   del sitio (incluye el mismo trato de "ya la viste").
>
> **Qué se hizo el 2026-07-31, tercera ronda** (1 commit, `10ddce2`,
> 282→284 tests) — el match_score seguía repitiéndose tras el fix de la
> segunda ronda:
> - Matías mandó una captura mostrando 4 de las 5 semanales con
>   exactamente el mismo 81% (el fix de keyword tags de la ronda anterior
>   no alcanzó). Antes de tocar nada más, se confirmó la causa real contra
>   **logs de producción vía la API de Render** (`RENDER_API_KEY`, service
>   `srv-d9cnhqu1a83c739eono0`): los logs de `_enrich_with_keyword_tags`
>   mostraban `KEYWORD_TAG_MAP` sin match para Spider-Man, Supergirl, The
>   Odyssey y Grave of the Fireflies esa semana puntual (solo Cinema
>   Paradiso tuvo "coming-of-age") — la allowlist de keywords es
>   demasiado angosta para diferenciar ese set en particular, el fix
>   anterior funciona pero no siempre alcanza.
> - Nuevo desempate en `weekly_picks()`: cuando ya hay evidencia real
>   (`match_score != 50`) se usa `vote_average` de TMDb —dato real, no
>   inventado, que sí varía por título— para separar candidatos que el
>   tag-matching no puede diferenciar. Acotado a `/weekly` en `main.py`
>   (`_differentiate_weekly_match_scores`), `recommend()` no se toca — lo
>   usa también `/recommend` y ahí el problema no se manifestó igual.
>
> **Qué se hizo el 2026-07-31, segunda ronda** (1 commit, `0c2b95b`,
> 278→282 tests) — 3 bugs más encontrados por Matías probando las features
> recién shippeadas en producción:
> - **Las 5 semanales daban el mismo match_score (81%)**, sin importar el
>   título. Causa: `fetch_weekly_trending` nunca enriquecía sus candidatos
>   con keyword tags de TMDb (`_enrich_with_keyword_tags`, que sí corre
>   para `/recommend` vía `fetch_personalized_candidates`) — con solo el
>   vocabulario chico de ~12 tags de género, un perfil de gusto diverso
>   satura `positive_tags` hasta cubrirlos todos, y cualquier candidato
>   matchea "completo" dando el mismo bonus. Ahora los candidatos
>   semanales también reciben keywords.
> - **El why de "The Odyssey" se comparaba consigo misma** ("es una
>   versión moderna de la misma mitología que ya amaste en tu The Odyssey
>   puntuado"). Causa: `exclude_seen=False` en `/weekly` (fix de la
>   primera ronda) permite que un candidato coincida con un título que el
>   usuario ya puntuó — `predict_weekly_fit` se lo mandaba al LLM como
>   candidato Y como historial al mismo tiempo, sin avisarle que eran la
>   misma película. Ahora esos títulos se sacan del pool que se le manda
>   al LLM y reciben directo un why honesto ("Ya la viste — te encantó.")
>   con el rating real.
> - **La bitácora (`/history`) mostraba estrellas 1-5 para todo rating**,
>   aunque los de "Ya la vi"/modo manual son sintéticos (un botón, no
>   estrellas puestas en Letterboxd) — mismo criterio que ya se había
>   aplicado al why del LLM, pero nunca se llevó a esta pantalla. Nueva
>   columna "Dónde" (Letterboxd/Butaca) + el rating se muestra como
>   estrellas solo si `source="import"`, si no como texto ("te
>   encantó"/"te gustó"/"no te gustó"). Sumado un toggle "Tu reseña" para
>   ver la reseña completa de Letterboxd sin recortar (antes se cortaba a
>   una línea siempre visible).
>
> **Qué se hizo el 2026-07-31, primera ronda** (4 commits, `c0d0931`..`3562bd5`, 263→278 tests):
> - **3 bugs de `/weekly` reportados con capturas** (feedback fresco de la
>   sesión anterior, en `NOTAS_DEL_PROYECTO.md`): solo 3 de 5 pelis
>   (`fetch_weekly_trending` solo pedía página 1 de TMDb, ahora pagina
>   hasta 3), why citando puntaje inventado en likes/favoritos de
>   Letterboxd (nuevo `source="like"`, el check de `llm_client` pasó a ser
>   positivo: solo `"import"` cita puntaje exacto).
> - Al probar en producción, Matías encontró que **el fix anterior no
>   alcanzaba**: seguían apareciendo 2/5 en vez de 5 (bug distinto:
>   `recommend()` excluye del catálogo cualquier título ya puntuado por el
>   usuario — correcto para `/recommend`, pero rompía la promesa de
>   `/weekly` de "las mismas 5 para todos"; nuevo `exclude_seen=False` solo
>   ahí), 50% match inconsistente con un why entusiasta (`/weekly` nunca
>   corría `_enrich_loved_ratings_with_genre_tags` antes de puntuar, a
>   diferencia de `/recommend` — ahora sí), y el why seguía en tercera
>   persona al citar el rating ("que ya puntuaste como 'le encantó'" —
>   `_rating_label` pasó a "te encantó"/"no te gustó"/"te gustó").
> - **3 features pedidas, en orden de prioridad:**
>   1. **Unknown match**: `match_score=50` es "sin evidencia" por diseño
>      del propio backend — el frontend ahora lo etiqueta "Match
>      desconocido"/"S/D" en vez de un número que parece preciso y no lo es
>      (Home, Recommend, History, MovieModal; helper en `frontend/src/lib/match.ts`).
>   2. **"Ya la vi" con mini-menú de rating** (me encantó/bien/no me
>      gustó) que persiste a `rated_items` vía nuevo `POST /profile/rate`
>      — sin depender de un `recommendation_id` real, así anda también
>      desde `/weekly` (id=-1). Compone con el nuevo botón **"¿No estás de
>      acuerdo?"**: pide similares de TMDb (`GET /movies/{id}/similar`,
>      nuevo `tmdb_client.fetch_similar_titles`) y reusa el mismo mini-menú
>      para votarlos.
>   3. **Variedad de épocas en `/weekly`**: 3 de las 5 siguen siendo
>      trending real, 2 se reservan para lo mejor puntuado de una década
>      que rota por semana ISO (TMDb discover, 100% real, sin curación a
>      mano) — best-effort, si discover falla se rellena con más trending.
>
> **Qué se hizo el 2026-07-30** (10 commits, `f7ef842`..`a889137`, 230→263 tests):
> - Exploration slice enriquecida con keyword tags (+ fix de un bug propio:
>   el cap se aplicaba mal y las series de exploration nunca se enriquecían).
> - `KEYWORD_TAG_MAP` ampliado con 9 keywords nuevos verificados a mano
>   contra TMDb.
> - **Rediseño del banner "Usar mi perfil"** (modo manual "Sin cuenta"): era
>   todo-o-nada, ahora `GET /onboarding/titles` precarga lo ya puntuado
>   (de cualquier fuente) y queda editable en el mismo lugar.
> - **Typewriter para el "why"** al abrir el poster (pedido de Matías) — de
>   paso, dos bugs reales encontrados y arreglados: el modal se quedaba con
>   el why viejo si el refine del LLM llegaba con el modal abierto, y
>   `StrictMode` mataba la animación real en dev.
> - **Dos bugs de fondo reportados por Matías con capturas, arreglados:**
>   (1) puntuar en "Sin cuenta" y después generar con Letterboxd recomendaba
>   de vuelta esas mismas películas — la exclusión solo miraba el request
>   puntual, nunca el historial completo persistido; (2) el why citaba
>   `(4.5/5)` para ratings sintéticos del modo manual — nueva columna
>   `rated_items.source` ('import'/'manual') que el prompt del LLM usa para
>   no inventar precisión.
> - Búsqueda en "Sin cuenta" pasó de un dropdown angosto a posters directo
>   en la grilla de abajo.
> - `tmdb:movieId` del RSS de username: se usa directo (`fetch_title_by_id`)
>   en vez de buscar por título — menos requests, sin riesgo de matchear un
>   remake homónimo.
> - `CREDITS_ENRICH_CAP` 20→30; investigado kimi-k2.6 (404 confirmado en
>   vivo, problema de cuenta del lado de NVIDIA — se queda en llama);
>   **onboarding swipe/Tinder como preferencia del usuario** (toggle
>   Grilla/Swipe, no reemplazo).
> - **Recomendaciones semanales en la home** (`GET /weekly`, público): 5
>   pelis de `/trending/movie/week` de TMDb, iguales para todos (cacheado
>   por semana ISO), personalizadas con match_score + predicción del LLM
>   para quien tiene sesión. Ver bugs 1-2 de arriba, encontrados apenas
>   deployado.
>
> **Pendientes reales** (detalle en `Pending` de `TASKS.md`):
> - Que Matías pruebe en producción todo lo del 2026-07-31 (ambas rondas)
>   y confirme si el diseño elegido para variedad de épocas y el
>   match_score le sirve tal cual.
> - Bauti reportó "Load failed" importando por username; **despriorizado por
>   Matías**, sin logs no se pudo confirmar la causa.
> - Borrar el proyecto viejo de Neon (São Paulo) — Matías lo tiene que
>   hacer él, es borrado permanente de datos.
> - Renombrar la carpeta local del proyecto y la lista del `CLAUDE.md` raíz
>   del vault (fuera de este repo, requiere permiso).
>
> **Descartado a propósito** (no volver a proponerlo sin que Matías lo pida):
> el fallback del LLM queda en `llama-3.1-70b` (kimi-k2.6 confirmado 404 en
> vivo contra la key real, problema de entitlement de cuenta del lado de
> NVIDIA — hay un thread sin resolver en su foro); las cuentas de prueba en
> producción quedan; el auto-renew de `butaca.xyz` queda apagado.
>
> **Contexto que no se ve leyendo el código:**
> - `NOTAS_DEL_PROYECTO.md` (raíz del repo) es donde Matías deja feedback
>   libre con capturas — no es un archivo `(C)`, no editarlo sin permiso,
>   pero SÍ leerlo siempre al retomar (ver arriba).
> - La TMDb key del `backend/.env` **local** sigue vieja (401) — mismo
>   hallazgo que sesiones anteriores, sin cambios. Todo lo de esta sesión
>   que necesitaba TMDb real se verificó con mocks de `fetch` en el browser
>   local o contra producción/la API real vía curl directo.
> - `RENDER_API_KEY` sigue en una env var de usuario de Windows para leer
>   logs de prod (service id: `srv-d9cnhqu1a83c739eono0`).
> - El feed RSS de Letterboxd trae `<tmdb:movieId>` bajo el namespace
>   `xmlns:tmdb="https://themoviedb.org"` — confirmado contra el feed real
>   de un perfil público (`scorsese`) vía curl directo antes de escribir
>   código, no adivinado.
> - `backend/requirements.txt` y `docs/architecture.md` siguen figurando
>   como modificados en `git status` — sigue siendo solo ruido de line
>   endings (CRLF/LF) de sesiones viejas, sin cambio real de contenido.
> - Verificación de la primera ronda (2026-07-31): 278 tests de backend +
>   typecheck de frontend limpio + probado a mano en el dev server local
>   (funciona porque `NVIDIA_API_KEY` sí anda local, aunque `TMDB_API_KEY`
>   siga vieja — el modo manual "Sin cuenta" degrada a catálogo mock y
>   generó recomendaciones reales con el LLM). Confirmado con captura de
>   red: `POST /profile/rate` → 201, badge "S/D" y "Match desconocido"
>   visibles en la grilla y el modal. El botón "¿No estás de acuerdo?" no
>   se vio en local porque el catálogo mock no trae `tmdb_id` — cubierto
>   solo por tests de backend, sin verificación visual.
> - Verificación de la segunda ronda (2026-07-31): 282 tests de backend +
>   typecheck limpio + probado a mano en el dev server local, esta vez
>   con un zip sintético real subido vía curl (`Whiplash`, rating 4.5,
>   reseña con texto) además del modo manual — confirmado visualmente
>   que `/history` muestra "Letterboxd" + estrellas + toggle "Tu reseña"
>   para el ítem del zip, y "Butaca" + "Te encantó" (texto, sin
>   estrellas) para los 11 ítems puntuados a mano en sesiones previas.
> - Verificación de la tercera ronda (2026-07-31): 284 tests de backend.
>   Esta vez, en vez de adivinar la causa, se leyeron logs reales de
>   producción vía la API de Render (`GET /v1/logs`, filtrando por
>   `text=<título>`) para confirmar qué keywords de TMDb llegaban de
>   verdad y por qué no matcheaban — diagnóstico basado en datos
>   reales, no en hipótesis sobre el catálogo mock local.
> - Verificación de la cuarta ronda (2026-07-31): 293 tests + typecheck
>   limpio + probado a mano en el dev server local. El buscador se probó
>   con `window.fetch` mockeado en el browser (la TMDb key local sigue
>   vieja): devolvió película y serie, y al clickear abrió el modal con
>   veredicto real. El typewriter se verificó **midiendo el largo del
>   texto en el tiempo** en vez de a ojo: History 6→12→17→23→28 chars y
>   Home 5→11→17→22→28, o sea que efectivamente anima en las dos
>   pantallas donde antes no lo hacía. Sin errores de consola.
> - **El prompt del LLM se probó contra la API real de NVIDIA** (que sí
>   anda local, a diferencia de TMDb), dos corridas seguidas, antes de
>   commitear el fix de los why calcados. Ese es el camino para validar
>   cambios de prompt en este proyecto: `_build_verdict_prompt` +
>   `_call_nvidia_with_fallback` con un perfil de prueba, y leer la
>   salida. Los tests no pueden atrapar "suena repetitivo".
> - Verificación de la quinta ronda (2026-07-31): 294 tests + typecheck
>   limpio. El flujo de votación se probó con `fetch` mockeado midiendo el
>   estado paso a paso: dos "No la vi" dejaron el contador en **0/6**
>   (confirmando que saltear no cuenta como voto), los seis votos
>   siguientes lo llevaron a 6/6 puntuando **seis títulos distintos**, y al
>   sexto el modal pasó de 60% a **91%** con el why recalculado — o sea que
>   el recálculo llega de verdad a la pantalla, no solo se dispara.
> - **Truco útil para probar el modal en local:** el botón "¿No estás de
>   acuerdo?" solo aparece si `rec.tmdb_id != null`, y el catálogo mock que
>   usa `/recommend` sin TMDb key **no trae `tmdb_id`** — así que desde
>   `/history` o `/recommend` nunca se ve. Para probarlo hay que entrar por
>   el buscador de la navbar, que sí devuelve `tmdb_id`.
> <!-- SESSION_STATE_ARCHIVE:END -->

</details>

</details>

</details>

</details>

</details>

## Historial de sesiones

### 2026-09-09 — auditoría completa, y el 403 de Groq que era un header
Matías pidió auditar todo el proyecto y anotar lo que anduviera y lo que no, con foco en `/recommend` lento y heurístico. Medí en prod con un guest descartable (28s frío / 9s cacheado, siempre heurístico) y en vez de aceptar el diagnóstico heredado ("Groq bloquea la IP de Render") lo reproduje desde local con el mismo cliente: el 403 era el `User-Agent` de `urllib`. Un mes de "sin solución de nuestro lado" era un header. De paso: el modelo configurado en Groq ya no existía, el de NVIDIA no respondía nunca, CI llevaba seis pushes en rojo sin que nadie lo viera, y el render progresivo del backend nunca se había cableado en el frontend. Todo anotado con severidad y confianza en la nota de auditoría.

Para las soluciones, Matías pidió pensar con varios agentes antes de tocar: tres planes en paralelo (uno midió cuotas y calidad de cada modelo de Groq con el prompt real; otro diseñó el render progresivo con sus carreras; otro el plan de perf/CI/headers), después ejecución en worktrees separados con subagentes Claude (el despacho a Codex no produjo nada en 30 minutos, otra vez). Cerró con todo deployado y verificado por logs de Render: `qwen3.8-27b respondió en 1.7s` desde la IP que supuestamente estaba bloqueada; picks en 1,1s y el why del LLM 2s después. Dos errores míos reportados en la nota: pasé el token de admin por query string (quedó en un access log, hay que rotarlo) y la limpieza de worktrees vació el `node_modules` del repo principal a través de un junction (regenerado, nada trackeado perdido).


### 2026-08-11 — /recommend lento y siempre heurístico, y por qué los modelos "famosos" del catálogo NVIDIA son los peores hoy
Retomé una sesión cloud anterior que había quedado a mitad de diagnóstico (nota en `D:\Descargas\butacarecommendslowheuristic20260811.md`): Matías reportaba `/recommend` lento y siempre con el "why" heurístico, nunca el del LLM. Con `RENDER_API_KEY` local pude leer logs reales de producción en vez de hipotetizar — no era rate-limit (429), eran timeouts genuinos: los 4 intentos de la cadena vieja (2 modelos × 2 reintentos) tardaban el timeout completo, ~82s, calzando exacto con los "1:25" que había reportado. Reduje `ATTEMPTS_PER_MODEL` a 1 y `REQUEST_TIMEOUT` a 10s, cortando el peor caso a ~20-28s — verificado con logs después del deploy.

Matías preguntó si convenía sumar otro proveedor. Agregué Groq como cuarto fallback, pero al probarlo en producción devolvía 403 Forbidden desde la IP de Render (con la misma key que andaba perfecto desde mi sandbox) — Matías revisó su dashboard de Groq y no encontró ninguna restricción configurada, así que es casi seguro un bloqueo de infraestructura tipo Cloudflare filtrando IPs de hosting providers, no algo que se pueda destrabar desde su lado. Queda como fallback silencioso: falla en ~30ms, no le suma nada al tiempo de espera, y si algún día Groq cambia esa política empieza a andar solo.

El hallazgo grande vino de una pregunta directa de Matías ("probaste usando otros modelos con la key de nvidia?"), y después de que insistiera dos veces más ("hay 130 modelos", con captura del catálogo) cuando mi primera pasada solo había probado los nombres que ya conocía. Terminé midiendo los 102 modelos con endpoint de chat de todo el catálogo NIM, en paralelo, con el prompt real de refine (no un "decí OK"): los modelos que se venían usando (`nemotron-3-super-120b`, `llama-3.1-70b-instruct`) están consistentemente congestionados — son justo los más pedidos por todo el mundo, mientras variantes más nuevas o menos conocidas responden en menos de 2s con calidad igual o mejor. Reordené la cadena a `nemotron-3.5-lightning-30b-a3b → nemotron-3-ultra-550b-a55b → llama-3.1-8b-instruct → Groq`, con mejora medida tanto en velocidad como en calidad. 490 tests en verde durante toda la sesión, todo pusheado, deploy manual disparado en Render para asegurar que `GROQ_API_KEY` se cargara al boot.

### 2026-08-10 — 5 features en paralelo, arreglo de mobile, y la primera pasada de code-review de la sesión
Despaché 5 agentes en paralelo, cada uno en su worktree: chat conversacional con el perfil de gusto, embeddings moviendo el match_score real de `/recommend` (hoy solo alimentaban el picker de movimientos), "¿qué vemos juntos?" (mergea el diario público de Letterboxd de un amigo sin que necesite cuenta), el mapa interactivo de los ~1023 embeddings en 2D, y "Tu año en Butaca". Los 4 agentes que no llegaron a cerrar en la primera pasada murieron por límite de sesión a mitad de tarea — se resumieron con contexto completo (no arrancaron de nuevo) y terminaron igual. Las 5 features mergeadas con conflictos menores (bloques de código nuevos e independientes cayendo cerca uno del otro en `main.py`/`App.tsx`/los índices de traducción), todos resueltos concatenando sin overlap real.

Matías reportó en vivo que las estrellas eran muy difíciles de tocar en el celular — diagnostiqué la causa antes de despachar (hit-targets de 14-22px, muy por debajo del mínimo táctil, y el tap commiteaba al toque sin confirmación) y separé el trabajo en dos agentes paralelos: uno arregló `StarRating.tsx` de raíz, el otro auditó el resto del sitio en viewport mobile real y encontró 5 problemas reales (el más grave: overflow horizontal GLOBAL en toda página logueada, porque el username sin truncar en la navbar empujaba el layout fuera del viewport a 375px).

Cerré corriendo por primera vez en este proyecto la skill `code-review` (dos ejes en paralelo, Standards y Spec) sobre el diff completo de la sesión — pedido explícito de Matías, que notó que no estaba usando las skills instaladas. Cero hallazgos bloqueantes; el único real fue una nota de decisión de Wrapped que el código decía haber dejado en `TASKS.md` pero nunca se había escrito ahí (corregido). Quedó pendiente la pasada de `simplify` por límite de sesión. 487 tests, todo pusheado (`58fbaa5`).

### 2026-08-07 — la página bilingüe, y cuatro bugs de fondo del motor que aparecieron usándola
Arrancó cerrando el fix del piso de match que había quedado sin commitear, y
siguió con la feature grande del día: **toda la página en español o inglés**,
incluidos los "why" que escribe el agente y los mensajes de error del backend.
Cuatro agentes en paralelo murieron por límite de sesión a mitad de la
migración de textos y hubo que completarla a mano; un chequeo mecánico
(claves definidas contra claves usadas) destapó que `MovieModal.tsx` había
quedado entero en español.

De ahí en adelante la sesión la manejó el feedback de Matías usando la página,
y cada reporte tuvo una causa distinta a la que parecía. La tanda de 4 picks
era el filtro de piso descartando sin reponer. El "¿en serio hay solo 4
películas en todo el mundo?" resultó ser que el pool pedía **siempre la misma
página 1** de TMDb — y paginar solo no alcanzaba, porque todas las consultas
llevaban `with_people` y esa query se agota en 2-3 páginas; faltaba una pasada
solo-por-género (medido: 292 títulos distintos en 4 tandas contra 103). El
"no para de recomendarme anime" era que el género Animación mapeaba solo a
`"stylized"`, así que el rechazo castigaba la estética de medio catálogo y no
filtraba nada. Y el "el why siempre se parece" eran dos cosas: el digest del
agente salía **solo del texto de las reseñas**, ignorando los puntajes sin
reseña, y el LLM devolvía títulos del propio historial como picks, perdiendo
tandas enteras de "why" (una vino 6 de 6 así) — eso último terminó necesitando
un reintento en código, porque la regla en el prompt ya existía y no alcanzaba.

Cerró con una discusión de diseño que vale releer: Matías propuso que las
tandas fueran estrictamente descendentes, y tras discutir los costos lo
descartó él mismo. El fix real era otro: el número lo volvió a dueñar el motor
y el descenso apareció solo. Y el último hallazgo fue el más grande: "son
pésimas recomendaciones" resultó ser el **piso de votos** del pool (200),
que con `sort_by=vote_average.desc` premiaba lo nicho-pero-adorado — 26% del
pool era anime sin importar el gusto. Subirlo a 3000 cambió la cabeza del
pool de "Attack on Titan" a "The Dark Knight", y Matías confirmó la mejora
probándolo. 15 commits, 423 tests, migración de tags corrida en producción.

### 2026-08-05 — piso de match roto en "Nuevos picks", y una palabra inventada por el LLM
Matías mandó capturas de `/recommend` con 35%/40%/55% mezclados con 78%/82% y un
"why" con una palabra inventada ("Zodiacomodoro"). Al principio asumí que las
capturas eran de `/weekly` (floor-free a propósito) — se equivocó mi lectura,
Matías corrigió que eran de `/recommend`, donde el piso de 60 sí es un
invariante. La causa real: cuando "Nuevos picks" agota el pool nuevo y cae a
`filled_with_old`, el código usa `predict_fit` (la función floor-free de
`/weekly`) en vez de `refine_recommendations`, y de paso `refine_recommendations`
tampoco reforzaba el piso real (solo descartaba `<=50`, dejando pasar 51-59).
Un filtro único después del LLM en `_finish_recommend` cierra los dos caminos.
La palabra inventada no era un bug de renderizado (sin highlighting en el
frontend, era el find-in-page del navegador) — se le agregó una regla al
prompt compartido contra palabras pegadas, mitigación probabilística, no
garantía. Test nuevo verificado a mano fallando sin el fix. 395 tests en
verde, **sin commitear todavía** — queda para la próxima sesión.

### 2026-08-03 — se vació el board, y después el feedback en vivo reescribió medio trabajo
Arranqué cerrando lo que quedaba anotado: el techo de 86% (la causa real era
que los parámetros de `discover` de TMDb se combinan con AND, así que pedir
género + persona juntos devolvía un pool sin las películas obvias del
director), el sesgo anime/coreano de la muestra de vibras, el recompute a
background, el badge de picks heurísticos. Después construí lo que estaba
propuesto hace tiempo y nunca hecho: la sección de "puntuar más" y dos juegos.

Ahí la sesión cambió de forma. Matías los probó y **no le gustaron**, y de
paso encontró un bug serio que yo no había pensado: el juego de comparar
películas te marcaba como **vista y gustada** cualquiera que votaras, aunque
nunca la hubieras visto. Lo llamó "grave error" y tenía razón — es fabricar
datos del usuario. No lo parcheé: lo rediseñé de raíz para que compare solo
cosas que ya viste y puntuaste igual, y que elegir un ganador no escriba
ningún rating. Lo mismo con la trivia (ahora pregunta sobre lo que viste) y
con "puntuar más", que se comió tres reportes más — salían casi solo series,
las tandas cortaban el flujo, y con historial grande se llegaba a un muro sin
salida ("esto no puede pasar"). Ese último era el más interesante: escaneaba
siempre desde la página 1 de TMDb confiando en la exclusión, así que al
agotar las primeras páginas no había forma de avanzar nunca más.

Cerró con `/weekly`: Matías notó que la home "se queda unos segundos y de la
nada aparece". Medí en vez de suponer — 7,3s reales contra la API de NVIDIA,
porque el veredicto del LLM corría sincrónico y bloqueaba la respuesta. Ahora
responde el heurístico al toque y refina en background con polling silencioso.
Verificado end-to-end contra NVIDIA real: ~12ms por request, el veredicto
personalizado entra a los ~8,5s.

Al final propuse tres features "para asombrarse" (mapa de embeddings, "Tu año
en Butaca", chat con tu perfil); le gustaron las tres pero quiere sumarles
cosas antes de arrancar. 17 commits `c60f70c`..`d09f734`, 345 → 376 tests.

### 2026-08-02 (sesión 3) — Fase 4 cerrada: vibes por clustering real, en producción
Retomé donde lo dejó Codex. El error que había quedado sin capturar era cuota
de Gemini, con una causa que no se veía a escala chica: el free tier cuenta
cada texto de un `batchEmbedContents` como un request, así que un batch de 100
gasta la ventana entera y la muestra no entra en un día. Matías preguntó si
NVIDIA no tenía algo que sirviera y resultó ser mejor — medí la calidad de los
dos sobre los mismos 650 títulos antes de cambiar (empate) y decidí por lo
operativo: 940 embeddings en una pasada contra una pared de 1.000 por día.
Verificar con datos reales encontró 6 bugs que los tests no podían ver, el más
serio sin relación con vibras: **el pool de Neon servía conexiones que el
servidor ya había cerrado**, algo que afecta producción entera y es el mejor
candidato para el "Load failed" de Bauti que estaba sin diagnosticar. Cerró
con 39 movimientos vivos en butaca.xyz ("Cine mudo romántico", "Cine negro
francés", "Cine de la Resistencia", "Romance con chaebol"), 345 tests, CI
verde y deploy live. Matías fue reportando cosas al final que quedaron
anotadas como tasks en vez de implementadas, por decisión suya: el techo de
86% del match_score, el why heurístico de relleno, el sesgo anime/coreano de
la muestra, y dos features nuevas (sección de "qué películas vi" con swipe, y
juegos dentro del sitio). Commits `fc3b2e3`..`0c71a9d`.

### 2026-08-02 — piso de match real en /recommend
Retomé el bug que Matías detectó al cerrar la sesión anterior (picks de 88%
mezclados con 45%, 55%, 60% y S/D). Causa raíz en `recommender.recommend()`:
no había piso de score a propósito, así que si el pool elegible no llegaba a
6, se rellenaba con lo que hubiera. Con Matías definimos el piso real en 60
(no solo descartar ≤50) y que, si eso deja el pool corto, primero se pide un
pool más grande a TMDb antes de resignarse a mostrar menos de 6 — nunca se
rellena con lo flojo. `/weekly` y el veredicto de un título buscado quedan
afuera del piso a propósito: ahí no hay pool del que elegir. 308 tests (33
nuevos/reescritos, sin cambios de frontend). Antes de esto, Codex había
dejado el bug diagnosticado y documentado en `TASKS.md` pero sin tocar
código — ver commit `3f5fac0`.

### 2026-08-02 (sesión 2) — picker "a tu elección" + vibras estilo Flick
Matías me contó de un video sobre Flick (app que categoriza pelis por
"vibes" con embeddings) y pidió meter esa idea en Butaca, arrancando por
ampliar el picker de género. Investigué el video a fondo (pidió el
transcript completo) antes de diseñar nada: Flick corre DOS sistemas
separados — metadata→embeddings→Leiden da categorías históricas/de
movimiento de cine, pero las vibes "de verdad" (MindBender, Feel-Good)
salen de clusterizar reseñas de usuarios, algo que Butaca no puede replicar
(68 títulos con reseña real en toda la base). Con Matías acordamos un mix:
Sistema 1 real (embeddings+Leiden, pieza grande, quedó documentada para
Codex en `docs/(C) plan-fase4-vibes-embeddings.md`) más vibras curadas a
mano con keywords de TMDb como proxy honesto (Fase 3, ya hecha). De paso
rediseñé el picker de género completo (`GENRE_OPTIONS` estático de 7 →
`PICK_OPTIONS` de 26 con fetch dirigido a TMDb por opción) porque la
arquitectura vieja post-filtraba un pool ajeno y nunca iba a servir para
opciones angostas — encontré 2 bugs reales de scoring en el camino (piso
de 60 que un solo tag nunca cruzaba, cobertura no determinística). Verifiqué
la `GEMINI_API_KEY` nueva de Matías con requests reales (embedding y
batchEmbedContents confirmados) antes de dejarlo documentado. 320 tests,
frontend probado a mano en el browser. Commit `5af2817`.

### 2026-07-31 — deploy, estrellas y renovación de picks
Se destrabó el deploy roto por TypeScript, se agregó CI y se verificó el nuevo `DisagreePanel`. Después se reemplazaron los tres ratings por estrellas de 0.5 a 5 y se corrigieron persistencia/edición, precedencia de Letterboxd y repetición de `Nuevos picks`. Todo terminó desplegado con 306 tests, build y CI verdes. Al cerrar, Matías detectó el siguiente bug prioritario: `/recommend` mezcla picks fuertes con 45%, 55%, 60% y S/D; la próxima sesión arranca diagnosticando el ranking para devolver solo recomendaciones realmente fuertes.
>
> **2026-07-31 (sesión 5) — 1 commit (`5b65581`), 293→294 tests:** Matías
> probó el buscador (anda bien) y mandó captura del flujo de "no estoy de
> acuerdo": no le gustaba la presentación ni que faltara "no la vi", y pidió
> un cuadro chico con el póster, dos pasos (¿la viste? → ¿qué te pareció?) y
> 6 votos de 6 películas distintas para recalcular. Hecho con
> `DisagreePanel`. De paso salió un problema de fondo: los similares venían
> de `/similar` de TMDb y eran basura ("Stuart Little" para "The
> Gentlemen"), así que los 6 votos no hubieran servido — se cambió a
> `/recommendations`. Verificado con mocks: 60% → 91% tras los 6 votos.
>
> **2026-07-31 (sesión 4) — 3 commits (`b16013b`, `81f589b`, `4c52f1e`),
> 284→293 tests:** Matías señaló que los why salían calcados entre sí y
> abusaban de "encantar" ("tenés chances de encantarte" ni siquiera es
> español) — la causa eran las frases de EJEMPLO del prompt, que el modelo
> copiaba como plantilla; se reemplazaron por reglas de escritura y se
> verificó contra la API real de NVIDIA. Después pidió la unificación
> grande: misma voz de LLM y misma interacción en todo el sitio, más un
> buscador global. Se extrajeron `AGENT_VOICE`/`WRITING_RULES`/`SCORE_RULE`
> compartidos, se unificó el póster en `PosterCard` (History no era ni
> clickeable, Home no tenía typewriter) y se sumó el buscador de la navbar
> con `GET /titles/search` + `GET /titles/{id}/verdict`, que corre la misma
> tubería que `/weekly`. Ver "Leer primero al retomar" por los dos puntos
> de diseño que quedaron deliberadamente sin unificar.
>
> **2026-07-31 (sesión 3) — 1 commit (`10ddce2`), 282→284 tests:** Matías
> mandó una captura mostrando 4 de las 5 semanales con el mismo 81% pese
> al fix de keywords de la sesión 2 — no alcanzó. Se confirmó la causa
> real contra logs de producción (API de Render) en vez de asumir: para
> ese set puntual de trending, `KEYWORD_TAG_MAP` no matcheaba nada para 4
> de los 5 títulos. Se agregó un desempate por `vote_average` de TMDb
> (dato real, varía por título) acotado a `/weekly`, sin tocar
> `recommend()` (compartido con `/recommend`).
>
> **2026-07-31 (sesión 2) — 1 commit (`0c2b95b`), 278→282 tests:** Matías
> probó en producción las features de la sesión anterior y encontró 3
> bugs más: las 5 semanales daban el mismo match_score (81%, causa:
> `/weekly` nunca enriquecía candidatos con keyword tags de TMDb, a
> diferencia de `/recommend`), el why de "The Odyssey" se comparaba
> consigo misma (causa: `exclude_seen=False` permite que un candidato
> semanal coincida con algo ya puntuado, y el prompt del LLM no le
> avisaba que eran la misma película — ahora esos casos ni pasan por el
> LLM, reciben un why directo con el rating real), y la bitácora
> (`/history`) mostraba estrellas 1-5 para ratings sintéticos del modo
> manual (nueva columna "Dónde" + texto en vez de estrellas cuando
> `source != "import"`, más un toggle "Tu reseña"). Los 3 arreglados y
> verificados a mano con un zip real subido por curl.
>
> **2026-07-31 (sesión 1) — 4 commits (`c0d0931`..`3562bd5`), 263→278
> tests:** retomé el feedback fresco de la sesión anterior. Arreglé los 3
> bugs de `/weekly` reportados con capturas (pelis incompletas, why con
> puntaje inventado en likes); Matías probó en producción y encontró que
> la corrección no alcanzaba del todo — 2 bugs más de fondo
> (`exclude_seen` silencioso, falta de enrichment en `/weekly`) y el why
> seguía en tercera persona en un caso puntual. Arreglados los 3,
> confirmado con curl contra producción. Después implementé las 3
> features pedidas en orden: Unknown match, "Ya la vi" con rate directo +
> botón de desacuerdo (vota similares de TMDb), variedad de épocas en las
> semanales. Ver "Qué se hizo" arriba para el detalle completo.
>
> **2026-07-30 — sesión larga, 10 commits (`f7ef842`..`a889137`), 230→263
> tests:** ver "Qué se hizo" arriba para el resumen; detalle completo
> commit por commit en `TASKS.md` (sección `Pending`, cada ítem tiene su
> propia entrada con lo que se probó y cómo). Apenas deployadas las
> recomendaciones semanales, Matías encontró 2 bugs reales probando en
> producción (ver "Leer primero al retomar") — quedan para la próxima
> sesión, no se investigaron todavía.
>
> **2026-07-29 — keyword tags de TMDb + feedback ronda 2, 11 commits
> (`e49a81a`..`8d82ce2`), 215 → 228 tests:** dos frentes. (1) **Feedback ronda
> 2 de amigos:** el modo manual guardaba el perfil pero no había forma de
> reusarlo, así que había que re-tildar las mismas ~10 pelis en cada sesión —
> resuelto con `POST /recommend/profile` (regenera con `_rebuild_ratings`,
> `persist=False` para no duplicar `rated_items`) + banner "Usar mi perfil" en
> el paso 1 del wizard; también se separó el aviso de que el import por
> username trae solo lo reciente. (2) **Keyword tags de TMDb**, salido de un
> video sobre Flick: en vez de replicar su pipeline de embeddings + Leiden
> (necesita un corpus de reviews que no tenemos), se explotó data que ya
> estaba a la vista — `/movie/{id}/keywords`, que el proyecto nunca consumía
> usando solo los 19 `genre_ids` gruesos. `KEYWORD_TAG_MAP` (19 strings
> verificados → 10 tags), `fetch_keywords` calcado de `fetch_taste_credits`,
> entradas de `TAG_PHRASES`/`POSITIVE_HINTS`, y enganche en el loop de
> enriquecimiento (movies **y series**, que antes no recibían ninguno). Tres
> detalles no obvios: tope de 2 tags por título porque el scoring divide el
> match positivo por `len(tags)` y un tag sin match **diluye** el score; el
> `except TmdbError: continue` de credits pasó a `pass`/`else` porque son
> enriquecimientos independientes; y nunca mutar `item["tags"]` in place
> (`_clone_items` es copia shallow → contaminaría `_PERSONALIZED_CACHE`). Los
> dos tests críticos se validaron reintroduciendo los bugs a propósito. Hizo
> falta un commit extra (`8445e9d`) porque el enriquecimiento **moría en
> silencio**: 18 candidatos sin un solo tag y sin logs no se distinguía "map
> angosto" de "roto" — con el log agregado, veredicto en producción: funciona,
> 0 fallos en 20 candidatos, hit rate ~30%. Detalle largo en
> `docs/build-log.md` (entrada 2026-07-29).
>
> **2026-07-23 (sesión 3) — bugs post-feedback + refine del LLM, 4 commits
> (`0feed46`..`eb393be`), 213 tests:** Matías siguió probando en producción y
> salieron cosas, todas resueltas y deployadas (detalle en `docs/build-log.md`):
> - **Poster equivocado en onboarding:** "Toy Story" (1995) mostraba Toy
>   Story 5 — `search_title(title, year)` ahora fija el año
>   (`primary_release_year`) porque `results[0]` de TMDb ordena por
>   popularidad y devolvía el estreno de franquicia.
> - **Tilt 3D + glare** en los posters de la grilla "Sin cuenta" (faltaban).
> - **Default del wizard a Películas** en vez de Ambas.
> - **El refine del LLM caía SIEMPRE al heurístico en prod** (los 6 "why"
>   calcados "tira para el foco..."): NVIDIA devolvía JSON casi-válido de
>   forma intermitente (comillas sin escapar, trailing commas). Fix de raíz:
>   `response_format: {"type":"json_object"}` (medido 8/8 vs 4/6).
>   Diagnosticado con los logs de Render + repro contra la API real.
> - **Reintento + fallback de modelo:** nemotron → reintento →
>   `llama-3.1-70b` → reintento → heurístico. Cubre modelo puntual caído/con
>   basura y red; NO caída total ni rate limit de cuenta (misma key/host).
>
> **2026-07-23 (sesión 2) — feedback de amigos, 19/20 resueltos en 6 commits
> (`7512cf3`..`58f0715`):** el feedback juntado en sesión 1 (Gaspi, Pedro,
> Simón, Gerardo + notas propias, 20 puntos en
> `03 Iteration Logs/(C) 2026-07-23 feedback-amigos-pre-lanzamiento.md`) se
> redujo a 4 problemas de fondo y se atacó casi todo:
> - **Lote rápido** (1,4,5,6,12,13,19): CTA del home abre registro directo
>   (`/login?register=1`), contraste del badge del hero, "Sync con
>   Letterboxd" solo sin sesión, tooltip del toggle de tema, navbar sin
>   "Home" y en español, instrucción de cómo exportar el zip en el dropzone.
> - **`/recommend` rediseñado como wizard de 3 pasos** (3,8,9,10,11,17):
>   Tu historial → Qué ver → Formato, cada decisión explicada en contexto,
>   paso 2 bloqueado sin fuente válida, modos con descripción, recap +
>   `<details>` "¿cómo se calculan tus picks?" antes de generar, aviso
>   honesto del límite del modo manual, stepper clickeable hacia atrás.
> - **Grilla de resultados** (2): `lg:grid-cols-3`, 6 picks en 2 filas.
> - **Navbar estilo YouTube** (14,15): pill terracota "Recomendar" + avatar
>   con dropdown (Perfil, Archivo, tema, Salir); `useTheme` extraído.
> - **Perfil real** (16,20): `GET /profile/summary` nuevo (cuenta +
>   actividad + still de la mejor puntuada como avatar), header de
>   `/profile` con identidad y 4 stats; el mapa de afinidad pasó a sección.
> Todo verificado en el preview local y deployado. Detalle en
> `docs/build-log.md` (entrada 2026-07-23 sesión 2).
>
> **Status (histórico, pre-dominio — los tests y URLs de acá abajo están superados por la cabecera de arriba):** Activo, MVP deployeado, rediseño visual completo ("Hybrid critic notebook", ver `DESIGN.md` y `docs/mvp-status.md`) — frontend [pelipick.vercel.app](https://pelipick.vercel.app/), backend [pelipick-backend.onrender.com](https://pelipick-backend.onrender.com). 160 tests de backend. Cerrados los 3 pendientes de MVP que quedaban: reporte de filas descartadas del CSV base (`discarded_rows` en `/recommend/zip`, aunque el cartel al usuario se sacó el 2026-07-20, ver abajo), observabilidad mínima (`logging.basicConfig` + log INFO por recomendación completada), y mail real de recuperación de contraseña vía Resend (`backend/app/mailer.py`, campo `email` en `users`, flujo completo en el frontend con `ResetPassword.tsx`) — falta que Matías cree la cuenta de Resend y setee `RESEND_API_KEY` para que funcione en producción. Migrado el agente de IA de Gemini a NVIDIA NIM (`nvidia/nemotron-3-super-120b-a12b`, `chat_template_kwargs.enable_thinking=false`): Gemini tenía un modo "thinking" que no se podía desactivar (~20s por call) y forzaba una cadena de 4 modelos de fallback por cuota diaria; NVIDIA da un solo endpoint compatible con OpenAI, +100 modelos gratis con una key, y este modelo (familia Nemotron 3, más nueva que la Llama-Nemotron original) permite apagar el razonamiento vía un parámetro real de la API sin perder calidad de instruction-following.
>
> **2026-07-18 (sesión 2):** comparación con el prototipo visual de Lovable → se integró "current picks" en el home (última sesión real del usuario) y "catalog statistics" reales en el footer (`GET /catalog/stats`, no los números inventados del mock). Se arregló el mapa de afinidad, roto en producción por `datetime()` de SQLite corriendo contra Postgres (Neon) — sumado un exception handler global para que futuros 500 no manejados no se disfracen de "Failed to fetch". Fix de performance grande a pedido de Matías: pool de conexiones a Postgres + schema/migraciones corriendo una sola vez por proceso en vez de por request (login de ~8s a ~2.85s en producción, medido con curl), y paralelización con `ThreadPoolExecutor` de las llamadas a TMDb en el perfil de gusto (un import de 45 títulos nuevos de ~100s+ a ~11.6s). Detalle completo en `docs/build-log.md` (entrada 2026-07-18).
>
> **2026-07-20:** rediseño de `/recommend` comparando línea por línea contra la página real de Lovable (no solo el home): 6 picks en vez de 5, grilla a 2 columnas, animación de tilt 3D + glare en los posters al hover (hook compartido `useTiltCard.ts`, reusado en "Current picks" del home), línea "Dir. X • género" cuando se conoce el director. Reescrito `match_score`: de aditivo-y-clampeado (varios picks fuertes quedaban indistinguibles en 99%) a `50 + 49*tanh(puntos/40)` con evidencia proporcional a los tags del candidato. "↻ Nuevos picks" pasó a regenerar in-place en vez de volver al menú, lo que expuso un bug real (reproducido en logs: `picks=0`) — la exclusión de "ya recomendado antes" agotaba el pool y el backend devolvía una lista vacía con 200 OK que el frontend mostraba como "no pude leer la fuente" (mensaje falso); fix con reintento sin esa exclusión. Sacado el cartel de "N filas no se pudieron importar" (tenía además un bug de gramática): esas filas son logs sin rating en Letterboxd, uso normal, no un error. Detalle completo en `docs/build-log.md` (entrada 2026-07-20).

Detalle completo en `docs/mvp-status.md`.
