import { useSyncExternalStore } from "react";

import { useLang } from "../lib/i18n";

const STORAGE_KEY = "butaca-theme";
type Theme = "light" | "dark";

// La clase .dark la pone el script de index.html antes del primer render (acá
// llegaba tarde y se veía un destello claro). El estado ES esa clase: con un
// useState por componente, la navbar y el menú se desincronizaban.
const listeners = new Set<() => void>();
const getTheme = (): Theme => (document.documentElement.classList.contains("dark") ? "dark" : "light");

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function toggle() {
  const next: Theme = getTheme() === "dark" ? "light" : "dark";
  document.documentElement.classList.toggle("dark", next === "dark");
  document
    .querySelector('meta[name="theme-color"]')
    ?.setAttribute("content", next === "dark" ? "#211c19" : "#faf6ed");
  window.localStorage.setItem(STORAGE_KEY, next);
  listeners.forEach((listener) => listener());
}

// lógica compartida entre el botón suelto (navbar deslogueado) y el item del
// dropdown de usuario (navbar logueado)
export function useTheme() {
  return { theme: useSyncExternalStore(subscribe, getTheme), toggle };
}

export function ThemeToggle() {
  const { theme, toggle } = useTheme();
  const { t } = useLang();
  const label = theme === "dark" ? t("theme.toLight") : t("theme.toDark");

  return (
    <button
      onClick={toggle}
      aria-label={label}
      title={label}
      className="group relative size-8 grid place-items-center border border-foreground/20 hover:border-accent hover:text-accent transition-colors overflow-hidden"
    >
      <span className="font-mono text-[10px] tracking-widest">{theme === "dark" ? "☾" : "☀"}</span>
    </button>
  );
}
