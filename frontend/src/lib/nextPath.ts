// A dónde volver después de entrar. Sin esto, abrir un link a /wrapped sin
// sesión terminaba siempre en /recommend.
export function loginPath(): string {
  const here = window.location.pathname + window.location.search;
  return here === "/" || here.startsWith("/login") ? "/login" : `/login?next=${encodeURIComponent(here)}`;
}

export function nextPath(): string {
  const next = new URLSearchParams(window.location.search).get("next");
  // solo rutas propias: "//otro.sitio" también empieza con "/"
  return next && /^\/(?![/\\])/.test(next) ? next : "/recommend";
}
