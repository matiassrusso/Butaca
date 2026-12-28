import { Film, Loader2 } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { useLocation } from "wouter";

import { PageTransition } from "@/components/PageTransition";
import { API_BASE_URL, useAuth } from "@/hooks/useAuth";
import { useLang } from "@/lib/i18n";
import { loginPath } from "@/lib/nextPath";

// Trivia de cine (idea de Matías, 2026-08-02, rediseñada 2026-08-03: la
// película preguntada ahora sale de tu propio historial visto, no de
// cualquiera -- reconocer algo que viste es lo que la hace entretenida) --
// puro entretenimiento igual, no
// toca el perfil de gusto (a diferencia del juego pairwise): el puntaje
// vive solo en este componente, se pierde al salir de la página a propósito.
type Question = {
  title: string;
  poster_path: string | null;
  question: string;
  options: string[];
  correct_answer: string;
};

export default function Trivia() {
  const { isAuthenticated, loading: authLoading, token } = useAuth();
  const [, navigate] = useLocation();
  const { t } = useLang();

  const [question, setQuestion] = useState<Question | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [score, setScore] = useState({ correct: 0, total: 0 });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const loadQuestion = useCallback(() => {
    if (!token) return;
    setLoading(true);
    setError("");
    setPicked(null);
    fetch(`${API_BASE_URL}/games/trivia`, { headers: { Authorization: `Bearer ${token}` } })
      .then((response) => (response.ok ? response.json() : Promise.reject()))
      .then((body: Question | null) => setQuestion(body))
      // se guarda la CLAVE, no el texto: el cartel sigue el toggle de idioma
      .catch(() => setError("games.trivia.error"))
      .finally(() => setLoading(false));
  }, [token]);

  useEffect(() => {
    if (!authLoading && !isAuthenticated) navigate(loginPath());
  }, [authLoading, isAuthenticated, navigate]);

  useEffect(() => {
    loadQuestion();
  }, [loadQuestion]);

  function answer(option: string) {
    if (!question || picked) return;
    setPicked(option);
    setScore((s) => ({
      correct: s.correct + (option === question.correct_answer ? 1 : 0),
      total: s.total + 1,
    }));
  }

  if (authLoading || !isAuthenticated) {
    return (
      <div className="min-h-screen flex items-center justify-center">
        <Loader2 className="w-8 h-8 animate-spin text-accent" />
      </div>
    );
  }

  return (
    <PageTransition>
      <main id="main-content" className="max-w-2xl mx-auto px-6 pt-16 pb-24">
        <header className="pb-8 border-b-2 border-foreground mb-8">
          <div className="font-mono text-[10px] uppercase tracking-widest text-muted-foreground mb-4">
            {t("games.tagSingle")}
          </div>
          <h1 className="text-6xl md:text-7xl font-black uppercase tracking-tighter leading-[0.9]">
            {t("games.trivia.titlePrefix")}
            <span className="text-accent italic font-serif normal-case tracking-normal">
              {t("games.trivia.titleAccent")}
            </span>
          </h1>
          <p className="font-mono text-xs text-muted-foreground mt-4">{t("games.trivia.intro")}</p>
        </header>

        {loading && (
          <div className="py-20 text-center">
            <Loader2 className="w-7 h-7 text-accent animate-spin mx-auto mb-4" />
            <p className="font-mono text-xs uppercase text-muted-foreground">{t("games.trivia.loading")}</p>
          </div>
        )}

        {!loading && error && (
          <div className="p-4 border-2 border-destructive/50 font-mono text-xs text-destructive">{t(error)}</div>
        )}

        {!loading && !error && !question && (
          <div className="p-10 border-2 border-dashed border-foreground/20 text-center">
            <h2 className="text-2xl font-black uppercase tracking-tighter mb-2">
              {t("games.trivia.empty")}
            </h2>
            <button
              onClick={loadQuestion}
              className="mt-4 px-5 py-3 font-mono text-[10px] uppercase tracking-widest bg-accent text-accent-foreground hover:bg-foreground hover:text-background transition-colors"
            >
              {t("common.retry")}
            </button>
          </div>
        )}

        {!loading && !error && question && (
          <div>
            <div className="font-mono text-[10px] uppercase tracking-widest text-muted-foreground text-center mb-6">
              {t("games.trivia.score", { correct: score.correct, total: score.total })}
            </div>

            <div className="flex gap-4 items-start mb-6">
              {question.poster_path ? (
                <img
                  src={question.poster_path}
                  alt={question.title}
                  width={96}
                  height={144}
                  className="w-24 aspect-[2/3] object-cover shrink-0 outline outline-1 -outline-offset-1 outline-black/10"
                />
              ) : (
                <div className="w-24 aspect-[2/3] bg-secondary flex items-center justify-center shrink-0">
                  <Film className="w-6 h-6 text-muted-foreground/40" />
                </div>
              )}
              <p className="text-xl font-black uppercase tracking-tighter leading-tight pt-2">
                {question.question}
              </p>
            </div>

            <div className="grid grid-cols-2 gap-3">
              {question.options.map((option) => {
                const isCorrect = option === question.correct_answer;
                const isPicked = option === picked;
                const revealed = picked !== null;
                return (
                  <button
                    key={option}
                    onClick={() => answer(option)}
                    disabled={revealed}
                    className={`py-3 px-4 font-mono text-xs uppercase tracking-widest border-2 transition-colors text-left ${
                      revealed && isCorrect
                        ? "border-accent bg-accent/10 text-accent"
                        : revealed && isPicked
                          ? "border-destructive bg-destructive/10 text-destructive"
                          : "border-foreground/20 hover:border-foreground disabled:pointer-events-none"
                    }`}
                  >
                    {option}
                  </button>
                );
              })}
            </div>

            {picked && (
              <button
                onClick={loadQuestion}
                className="mt-6 w-full py-3 font-mono text-[10px] uppercase tracking-widest bg-accent text-accent-foreground hover:bg-foreground hover:text-background transition-colors"
              >
                {t("common.next")}
              </button>
            )}
          </div>
        )}
      </main>
    </PageTransition>
  );
}
