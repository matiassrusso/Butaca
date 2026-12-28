// FastAPI manda `detail` como texto en los errores propios, pero como LISTA de
// objetos cuando falla la validación (422): pasarla directo a new Error()
// mostraba "[object Object]" en pantalla.
export function errDetail(body: unknown, fallback: string): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  return typeof detail === "string" ? detail : fallback;
}
