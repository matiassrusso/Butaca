# Setup de Groq (proveedor LLM primario desde 2026-09-09)

Ya está conectado en código. Esta doc es cómo se configuró, por qué, y qué
se creyó mal durante un mes.

## Por qué Groq va primero

Medido el 2026-09-09 con el prompt real de refine (perfil de ~40 títulos +
12 candidatos, ~2.500 tokens), 3 corridas por modelo:

| Modelo | Latencia | Picks válidos | Español |
|---|---|---|---|
| Groq `qwen/qwen3.8-27b` | 2-3s | 6/6 | el mejor rioplatense por lejos |
| Groq `openai/gpt-oss-120b` (`reasoning_effort: low`) | 1,6-1,8s | 6/6 | bueno; a veces cita candidatos como "ya vistos" |
| Groq `openai/gpt-oss-20b` (low) | 1,1s | 6/6 | tutea, repite plantillas |
| NVIDIA `nemotron-3-super-120b` | 18-20s (1 timeout) | 6/6 | Spanglish |
| NVIDIA `nemotron-3.5-lightning-30b` (el de prod hasta ese día) | timeout 3/3 | — | — |

Groq corre en hardware propio (LPU) pensado para latencia baja; NVIDIA NIM
free-tier es GPU compartida y los modelos conocidos viven congestionados. La
cadena real es `GROQ_MODELS` en `llm_client.py` (qwen → gpt-oss-120b →
gpt-oss-20b). Desde el 2026-12-28 `NVIDIA_MODELS` tiene un solo modelo,
`nemotron-3.5-super-vl-120b`, como última red si Groq falla entero.

### Revalidado el 2026-12-28

Mismos tres modelos de Groq (son los únicos de chat general que ofrece hoy), con
el prompt real de producción (`_build_verdict_prompt`, ~1.750 tokens de entrada):

| Modelo | Latencia | Nota |
|---|---|---|
| Groq `qwen3.8-27b` | 1,4-2,9s | sigue siendo el mejor en español; queda primero |
| Groq `gpt-oss-120b` low | 1,1-1,5s | más plano, correcto |
| Groq `gpt-oss-120b` medium | 3,0-3,4s | sin mejora visible |
| Groq `gpt-oss-20b` low | 0,8-1,6s | se le escapa la tercera persona |
| Groq `gpt-oss-20b` medium | — | JSON inválido 3 de 3 |
| NVIDIA `nemotron-3.5-super-vl-120b` | 7,7-13,8s | 6 de 6 corridas, buen rioplatense |
| NVIDIA `qwen4-35b-a3b` | 14-21s | un timeout de 40s en 5 |
| NVIDIA `nemotron-3.5-lightning-30b` | 9-15s | |
| NVIDIA kimi-k3.1, glm-5.3, minimax-m3.1, inkling-2, step-5 | timeout 40s | |
| NVIDIA ultra-550b, gemma-3-12b | 404 | no habilitados para la cuenta |

## El 403 que costó un mes: era el User-Agent

Desde el 2026-08-11 Groq devolvía `403 Forbidden` desde producción y se lo
atribuyó a un bloqueo de IPs de hosting (Cloudflare filtrando Render). Era
mentira: `urllib.request` sin header `User-Agent` manda `Python-urllib/3.x`, y
Cloudflare de Groq lo bloquea desde **cualquier** IP. Verificado con la misma
key y el mismo request: `curl` con UA default → 200, `curl -A
"Python-urllib/3.14"` → 403. Nadie lo vio porque en los sandboxes se probaba
con curl/requests, que mandan un UA aceptable. `_call_nvidia` ahora manda
`User-Agent: butaca/1.0`. Regla: cualquier cliente HTTP nuevo con urllib en
este proyecto setea `User-Agent`, y antes de decir "X bloquea a Render" hay
que reproducir desde local con el MISMO cliente.

Aparte, `llama-3.3-70b-versatile` (el modelo que estaba configurado) ya no
existe en Groq (404 `model_not_found`). Catálogo vigente:
https://console.groq.com/docs/models.

## Cuotas del free tier (medidas en headers, 2026-12-28)

Por modelo, y cada modelo es un bucket **independiente**: **100 requests por
día** (eran 1.000 hasta mediados de diciembre), 8K tokens por minuto. O sea ~300
llamadas por día entre los tres, **para todo el sitio**. La cuota es de la
organización, no de la key: otra key de la misma cuenta gasta del mismo cupo.
`qwen3.8-27b` tiene además un límite de tokens de salida por minuto → un refine
por minuto; el segundo da 429 y la cadena pasa a gpt-oss-120b en 0,1s.

Qué se hace para que alcance:

- Refine y veredicto se cachean 24h (la clave incluye el perfil, así que puntuar
  algo la invalida). Antes eran 15 minutos y cada visita a la home gastaba una.
- El chat saca el título del mensaje con `EXTRACTION_MODELS`, no con el bueno.
- Tope de 40 llamadas por persona por día fuera del chat (`LLM_DAILY_LIMIT`).
- Agotado Groq, responde NVIDIA en ~10s; agotado todo, el texto del motor.

Si aprieta, el paso siguiente es el Dev Tier de Groq (pago por uso): mismo código
y misma calidad ya medida.

## Detalles de request que importan

- `response_format: {"type": "json_object"}` anda en los tres modelos.
- gpt-oss son modelos con razonamiento: `reasoning_effort: "low"` (lo manda
  `_call_nvidia` por prefijo de nombre) y **sin `max_tokens` chico** — el
  razonamiento consume el presupuesto y json_object falla con 400
  `json_validate_failed`.
- Un 429 vuelve en 0,1s: no se duerme ni se reintenta el mismo modelo, se
  pasa al siguiente bucket.
- Timeout 6s (`REQUEST_TIMEOUT`): Groq responde en 1-3s o falla rápido. Para la
  red de NVIDIA son 20s (`NVIDIA_REQUEST_TIMEOUT`).

## Cómo sacar la API key

1. Entrá a https://console.groq.com/keys con una cuenta (Google/GitHub, sin
   tarjeta para el free tier).
2. Generá una key (empieza con `gsk_`).

## Dónde va

`backend/.env` (gitignored, nunca se commitea):

```
GROQ_API_KEY=tu-key-acá
```

Y en Render: env var del servicio, mismo criterio que `NVIDIA_API_KEY`
(cambiarla no dispara redeploy solo, hace falta uno manual). Sin
`GROQ_API_KEY` responde NVIDIA (lento); sin ninguna de las dos, `/recommend`
sigue andando con el why heurístico.
