import {
  createContext,
  ReactNode,
  useCallback,
  useContext,
  useEffect,
  useState,
} from "react";

import { errDetail } from "../lib/errDetail";
import { useLang } from "../lib/i18n";

export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://127.0.0.1:8001";
export const TOKEN_KEY = "butaca_token";
export const UNAUTHORIZED_EVENT = "butaca:unauthorized";

type User = {
  username: string;
  email: string | null;
  emailVerified: boolean;
  // tu cuenta de Letterboxd: la reclama el primer import por username y decide
  // si un import escribe en tu perfil o no (ver /profile/letterboxd)
  letterboxdUsername: string | null;
  // sesión de invitado: cuenta real pero sin usuario ni mail, y sin forma de
  // volver a entrar si se pierde el token. La convierte claimAccount().
  isGuest: boolean;
  // off por default: deja que tu username de Butaca se use como amigo en
  // "¿Qué vemos juntos?" sin que tengas Letterboxd (ver /profile/allow-together)
  allowTogether: boolean;
  // puede confirmar borrar la cuenta con Google en vez de contraseña
  hasGoogle: boolean;
};

type AuthState = {
  user: User | null;
  token: string | null;
  loading: boolean;
  // el servidor no contesta: la sesión se conserva y se sigue reintentando
  offline: boolean;
  error: Error | null;
  isAuthenticated: boolean;
  login: (username: string, password: string) => Promise<void>;
  register: (username: string, password: string, email: string) => Promise<void>;
  guestLogin: () => Promise<void>;
  claimAccount: (username: string, password: string, email: string) => Promise<void>;
  googleLogin: (accessToken: string) => Promise<void>;
  saveLetterboxdUsername: (letterboxdUsername: string) => Promise<void>;
  setAllowTogether: (allowed: boolean) => Promise<void>;
  logout: () => Promise<void>;
  deleteAccount: (confirm: { password?: string; googleAccessToken?: string }) => Promise<void>;
};

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  // AuthProvider va SIEMPRE adentro de LanguageProvider (ver App.tsx): los
  // Error que lanza acá son los que la UI muestra literal (err.message), así
  // que sin esto la pantalla en inglés seguía mostrando el error en español.
  const { t } = useLang();
  const [token, setToken] = useState<string | null>(() => localStorage.getItem(TOKEN_KEY));
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);
  const [offline, setOffline] = useState(false);
  const [error, setError] = useState<Error | null>(null);

  useEffect(() => {
    // warm up the Render free-tier backend on first load so its ~1min cold
    // start overlaps with the user reading the landing / typing credentials,
    // instead of stalling their first real request. Fire-and-forget; a logged-
    // in user's /auth/me below already does this, but a fresh visitor doesn't.
    fetch(`${API_BASE_URL}/health`).catch(() => undefined);
  }, []);

  const clearSession = useCallback(() => {
    localStorage.removeItem(TOKEN_KEY);
    setToken(null);
    setUser(null);
  }, []);

  useEffect(() => {
    // un 401 en cualquier pantalla (ver lib/apiLang.ts), o salir en otra pestaña
    function onStorage(event: StorageEvent) {
      if (event.key !== TOKEN_KEY) return;
      setToken(event.newValue);
      if (!event.newValue) setUser(null);
    }
    window.addEventListener(UNAUTHORIZED_EVENT, clearSession);
    window.addEventListener("storage", onStorage);
    return () => {
      window.removeEventListener(UNAUTHORIZED_EVENT, clearSession);
      window.removeEventListener("storage", onStorage);
    };
  }, [clearSession]);

  useEffect(() => {
    if (!token) {
      setUser(null);
      setOffline(false);
      setLoading(false);
      return;
    }

    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    setLoading(true);

    // Solo un 401 quiere decir "esta sesión no va más". Antes cualquier falla
    // (el servidor despertándose, un corte de wifi) borraba el token, y un
    // invitado no tiene otra forma de volver a su cuenta: perdía todo.
    function check() {
      fetch(`${API_BASE_URL}/auth/me`, { headers: { Authorization: `Bearer ${token}` } })
        .then(async (response) => {
          if (cancelled) return;
          if (response.status === 401) {
            clearSession();
            setOffline(false);
            setLoading(false);
            return;
          }
          if (!response.ok) throw new Error("unavailable");
          const data = await response.json();
          if (cancelled) return;
          setUser({
            username: data.username,
            email: data.email ?? null,
            emailVerified: Boolean(data.email_verified),
            letterboxdUsername: data.letterboxd_username ?? null,
            isGuest: Boolean(data.is_guest),
            allowTogether: Boolean(data.allow_together),
            hasGoogle: Boolean(data.has_google),
          });
          setOffline(false);
          setLoading(false);
        })
        .catch(() => {
          if (cancelled) return;
          attempt += 1;
          if (attempt >= 2) setOffline(true);
          timer = setTimeout(check, Math.min(2000 * attempt, 15000));
        });
    }
    check();

    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [token, clearSession]);

  // minimal until the /auth/me effect (fired by setToken) fills in email +
  // verification status
  const applySession = useCallback((body: { token: string; username: string }) => {
    localStorage.setItem(TOKEN_KEY, body.token);
    setUser({
      username: body.username,
      email: null,
      emailVerified: false,
      letterboxdUsername: null,
      isGuest: false,
      allowTogether: false,
      hasGoogle: false,
    });
    setToken(body.token);
  }, []);

  const authenticate = useCallback(
    async (endpoint: "login" | "register", username: string, password: string, email?: string) => {
      setError(null);
      const response = await fetch(`${API_BASE_URL}/auth/${endpoint}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(email ? { username, password, email } : { username, password }),
      });

      const body = await response.json().catch(() => null);
      if (!response.ok) {
        const message = errDetail(body, t("auth.errLogin"));
        const err = new Error(message);
        setError(err);
        throw err;
      }

      applySession(body);
    },
    [applySession, t],
  );

  const login = useCallback(
    (username: string, password: string) => authenticate("login", username, password),
    [authenticate],
  );

  const register = useCallback(
    (username: string, password: string, email: string) =>
      authenticate("register", username, password, email),
    [authenticate],
  );

  const guestLogin = useCallback(async () => {
    setError(null);
    const response = await fetch(`${API_BASE_URL}/auth/guest`, { method: "POST" });
    const body = await response.json().catch(() => null);
    if (!response.ok) {
      const message = errDetail(body, t("auth.errGuest"));
      const err = new Error(message);
      setError(err);
      throw err;
    }
    applySession(body);
  }, [applySession, t]);

  const googleLogin = useCallback(
    async (accessToken: string) => {
      setError(null);
      const response = await fetch(`${API_BASE_URL}/auth/google`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          // si hay sesión de invitado, el backend le ata la cuenta de Google
          // a ESA cuenta en vez de crear una nueva y perderle el historial
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
        body: JSON.stringify({ access_token: accessToken }),
      });
      const body = await response.json().catch(() => null);
      if (!response.ok) {
        const err = new Error(errDetail(body, t("auth.errGoogle")));
        setError(err);
        throw err;
      }
      applySession(body);
    },
    [token, applySession, t],
  );

  const claimAccount = useCallback(
    async (username: string, password: string, email: string) => {
      setError(null);
      const response = await fetch(`${API_BASE_URL}/auth/claim`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({ username, password, email }),
      });
      const body = await response.json().catch(() => null);
      if (!response.ok) {
        const err = new Error(errDetail(body, t("auth.errClaim")));
        setError(err);
        throw err;
      }
      // el backend rota el token al ponerle contraseña a la cuenta
      applySession(body);
    },
    [token, applySession, t],
  );

  const logout = useCallback(async () => {
    const closing = token;
    // primero acá: con el servidor dormido, "Salir" parecía no hacer nada
    clearSession();
    if (closing) {
      await fetch(`${API_BASE_URL}/auth/logout`, {
        method: "POST",
        headers: { Authorization: `Bearer ${closing}` },
      }).catch(() => undefined);
    }
  }, [token, clearSession]);

  const deleteAccount = useCallback(
    async (confirm: { password?: string; googleAccessToken?: string }) => {
      if (!token) return;
      const response = await fetch(`${API_BASE_URL}/auth/account`, {
        method: "DELETE",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({
          password: confirm.password ?? "",
          google_access_token: confirm.googleAccessToken ?? "",
        }),
      });
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        throw new Error(errDetail(body, t("auth.errDelete")));
      }
      // account (and its session) are gone server-side; clear locally too
      clearSession();
    },
    [token, t, clearSession],
  );

  const saveLetterboxdUsername = useCallback(
    async (letterboxdUsername: string) => {
      if (!token) return;
      const response = await fetch(`${API_BASE_URL}/profile/letterboxd`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({ letterboxd_username: letterboxdUsername }),
      });
      if (!response.ok) throw new Error(t("auth.errLetterboxd"));
      const body = await response.json();
      setUser((prev) =>
        prev ? { ...prev, letterboxdUsername: body.letterboxd_username ?? null } : prev,
      );
    },
    [token, t],
  );

  const setAllowTogether = useCallback(
    async (allowed: boolean) => {
      if (!token) return;
      const response = await fetch(`${API_BASE_URL}/profile/allow-together`, {
        method: "PUT",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({ allowed }),
      });
      if (!response.ok) throw new Error(t("auth.errAllowTogether"));
      const body = await response.json();
      setUser((prev) => (prev ? { ...prev, allowTogether: Boolean(body.allow_together) } : prev));
    },
    [token, t],
  );

  return (
    <AuthContext.Provider
      value={{
        user,
        token,
        loading,
        offline,
        error,
        isAuthenticated: Boolean(user),
        login,
        register,
        guestLogin,
        claimAccount,
        googleLogin,
        logout,
        deleteAccount,
        saveLetterboxdUsername,
        setAllowTogether,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth debe usarse dentro de AuthProvider.");
  }
  return ctx;
}
