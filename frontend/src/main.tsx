import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
import { installApiLangHeader } from "./lib/apiLang";
import "./index.css";

// antes del primer render: el warm-up de /health de useAuth sale apenas monta
installApiLangHeader();

// Después de un deploy, una pestaña vieja pide un pedazo que ya no existe:
// recargar una vez trae la versión nueva en vez de dejar la página rota.
window.addEventListener("vite:preloadError", () => {
  if (sessionStorage.getItem("butaca-reloaded")) return;
  sessionStorage.setItem("butaca-reloaded", "1");
  window.location.reload();
});

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
);
