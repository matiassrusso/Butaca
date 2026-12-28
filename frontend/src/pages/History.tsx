import { Loader2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";
import { useLocation } from "wouter";

import { MovieModal, type FeedbackStatus, type Recommendation } from "@/components/MovieModal";
import { PageTransition } from "@/components/PageTransition";
import { PosterCard } from "@/components/PosterCard";
import { API_BASE_URL, useAuth } from "@/hooks/useAuth";
import { useLang, type Lang } from "@/lib/i18n";
import { errDetail } from "@/lib/errDetail";
import { loginPath } from "@/lib/nextPath";

type RecommendationSession = {
  id: number;
  mood: string;
  taste_summary: string;
  created_at: string;
  recommendations: Recommendation[];
};

type WatchedItem = {
  title: string;
  rating: number;
  review: string;
  created_at: string;
  watched_date: string;
  source: "import" | "manual" | "like" | "star" | "game";
};

type WatchedSort = "rating" | "title" | "watched" | "source";
type SortDirection = "asc" | "desc";

function locale(lang: Lang): string {
  return lang === "en" ? "en-US" : "es-AR";
}

function formatSessionDate(value: string, lang: Lang): string {
  const date = new Date(`${value}Z`);
  return Number.isNaN(date.getTime())
    ? value
    : date.toLocaleString(locale(lang), { dateStyle: "medium", timeStyle: "short" });
}

// watched_date is a bare date (no time), unlike created_at — formatting it
// through formatSessionDate would read it as UTC midnight and shift it to
// the previous day in timezones behind UTC (e.g. Argentina), so this keeps
// the display in UTC to match the literal date the user picked
function formatWatchedDate(value: string, lang: Lang): string {
  if (!value) return "";
  const date = new Date(`${value}T00:00:00Z`);
  return Number.isNaN(date.getTime())
    ? value
    : date.toLocaleDateString(locale(lang), { dateStyle: "medium", timeZone: "UTC" });
}

function stars(rating: number): string {
  return "★".repeat(Math.floor(rating)) + (rating % 1 ? "½" : "");
}

// los ratings históricos "manual" y los "like" son sintéticos — mostrarlos
// como estrellas 1-5 sería un dato
// inventado, mismo criterio que ya se usa en el "why" del LLM (ver
// llm_client._rating_label en el backend)
function ratingLabelKey(rating: number): string {
  if (rating >= 4) return "history.ratingLoved";
  if (rating <= 2) return "history.ratingDisliked";
  return "history.ratingLiked";
}

function sourceLabel(source: WatchedItem["source"]): string {
  return source === "import" ? "Letterboxd" : "Butaca";
}

export default function History() {
  const { isAuthenticated, loading: authLoading, token } = useAuth();
  const { t, lang } = useLang();
  const [, navigate] = useLocation();
  const [tab, setTab] = useState<"recommended" | "watched">("watched");
  const [sessions, setSessions] = useState<RecommendationSession[]>([]);
  const [watchedItems, setWatchedItems] = useState<WatchedItem[]>([]);
  const [watchedSort, setWatchedSort] = useState<WatchedSort>("watched");
  const [sortDirection, setSortDirection] = useState<SortDirection>("desc");
  const [openSession, setOpenSession] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [openReview, setOpenReview] = useState<string | null>(null);
  // el archivo no tenía nada de esto: los pósters no se podían ni clickear
  // (pedido de Matías, 2026-07-31: la interacción tiene que ser la misma en
  // todo el sitio). Ahora abre el mismo modal que /recommend y la home, con
  // el mismo typewriter del why.
  const [selectedRec, setSelectedRec] = useState<Recommendation | null>(null);
  const [feedbackState, setFeedbackState] = useState<Record<number, FeedbackStatus>>({});
  const seenWhysRef = useRef<Map<number, string>>(new Map());

  async function submitFeedback(recommendationId: number, status: FeedbackStatus) {
    if (!token) return;
    try {
      const response = await fetch(`${API_BASE_URL}/feedback`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({ recommendation_id: recommendationId, status }),
      });
      if (!response.ok) throw new Error();
      setFeedbackState((prev) => ({ ...prev, [recommendationId]: status }));
    } catch {
      toast.error(t("history.feedbackError"));
    }
  }

  async function rateTitle(rec: Recommendation, rating: number, title?: string, tmdbId?: number | null, review?: string) {
    if (!token) return false;
    const finalTitle = title ?? rec.title;
    try {
      const response = await fetch(`${API_BASE_URL}/profile/rate`, {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
        body: JSON.stringify({
          title: finalTitle,
          rating,
          tmdb_id: title ? tmdbId ?? null : rec.tmdb_id,
          kind: rec.kind,
          review,
        }),
      });
      if (!response.ok) throw new Error();
      const body = await response.json();
      if (body.status === "preserved") {
        toast.info(t("history.ratePreserved", { rating: body.rating }));
        return true;
      }
      toast.success(t("history.rateSaved", { title: finalTitle }));
      return true;
    } catch {
      toast.error(t("history.rateError"));
      return false;
    }
  }

  useEffect(() => {
    if (!authLoading && !isAuthenticated) {
      navigate(loginPath());
    }
  }, [authLoading, isAuthenticated, navigate]);

  useEffect(() => {
    if (!token) {
      setLoading(false);
      return;
    }

    let cancelled = false;
    setLoading(true);
    setError("");

    fetch(`${API_BASE_URL}/history${tab === "watched" ? "/watched" : ""}`, {
      headers: { Authorization: `Bearer ${token}` },
    })
      .then(async (response) => {
        if (!response.ok) {
          const body = await response.json().catch(() => null);
          throw new Error(errDetail(body, t("history.loadError")));
        }
        return response.json();
      })
      .then((body) => {
        if (!cancelled) {
          if (tab === "watched") {
            setWatchedItems(body.items ?? []);
          } else {
            const list: RecommendationSession[] = body.sessions ?? [];
            setSessions(list);
            setOpenSession(list[0]?.id ?? null);
          }
        }
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : t("history.loadError"));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [token, tab]);

  if (authLoading || !isAuthenticated) {
    return (
      <div className="min-h-screen flex items-center justify-center">
        <Loader2 className="w-8 h-8 animate-spin text-accent" />
      </div>
    );
  }

  const tabCls = (active: boolean) =>
    `px-6 py-3 font-mono text-xs uppercase tracking-widest border-b-2 transition-colors ${
      active ? "border-foreground text-foreground" : "border-transparent text-muted-foreground hover:text-foreground"
    }`;

  const sortedWatchedItems = [...watchedItems].sort((a, b) => {
    let comparison: number;
    if (watchedSort === "rating") {
      comparison = a.rating - b.rating;
    } else if (watchedSort === "title") {
      comparison = a.title.localeCompare(b.title, locale(lang));
    } else if (watchedSort === "source") {
      comparison = sourceLabel(a.source).localeCompare(sourceLabel(b.source), locale(lang));
    } else {
      comparison = (a.watched_date || a.created_at).localeCompare(b.watched_date || b.created_at);
    }
    return sortDirection === "asc" ? comparison : -comparison;
  });

  return (
    <PageTransition>
      <main id="main-content" className="max-w-7xl mx-auto px-6 pt-16 pb-24">
        <header className="pb-8 border-b-2 border-foreground mb-8">
          <div className="font-mono text-[10px] uppercase tracking-widest text-muted-foreground mb-4">
            {t("history.kicker")}
          </div>
          <h1 className="text-6xl md:text-7xl font-black uppercase tracking-tighter leading-[0.9]">
            {t("history.titleLead")}{" "}
            <span className="text-accent italic font-serif normal-case tracking-normal">
              {t("history.titleAccent")}
            </span>
          </h1>
        </header>

        <div className="flex gap-0 border-b border-foreground/20 mb-12">
          <button onClick={() => setTab("watched")} className={tabCls(tab === "watched")}>
            {t("history.tabWatched")}
          </button>
          <button onClick={() => setTab("recommended")} className={tabCls(tab === "recommended")}>
            {t("history.tabRecommended")}
          </button>
        </div>

        {loading && (
          <div className="py-20 text-center">
            <Loader2 className="w-7 h-7 text-accent animate-spin mx-auto mb-4" />
            <p className="font-mono text-xs uppercase text-muted-foreground">{t("history.loading")}</p>
          </div>
        )}

        {!loading && error && (
          <div className="p-4 border-2 border-destructive/50 font-mono text-xs text-destructive">{error}</div>
        )}

        {!loading && !error && tab === "watched" && watchedItems.length === 0 && (
          <div className="p-10 border-2 border-dashed border-foreground/20 text-center">
            <h2 className="text-2xl font-black uppercase tracking-tighter mb-2">
              {t("history.emptyWatchedTitle")}
            </h2>
            <p className="font-mono text-xs uppercase text-muted-foreground">
              {t("history.emptyWatchedBody")}
            </p>
          </div>
        )}

        {!loading && !error && tab === "watched" && watchedItems.length > 0 && (
          <>
            <div className="mb-5 flex flex-wrap items-center gap-0 font-mono text-[10px] uppercase tracking-widest">
              <label htmlFor="history-sort" className="border-2 border-foreground border-r-0 px-3 py-2 text-muted-foreground">
                {t("history.sortBy")}
              </label>
              <select
                id="history-sort"
                value={watchedSort}
                onChange={(event) => setWatchedSort(event.target.value as WatchedSort)}
                className="border-2 border-foreground bg-background px-3 py-2 text-foreground outline-none"
              >
                <option value="rating">{t("history.sortRating")}</option>
                <option value="title">{t("history.sortTitle")}</option>
                <option value="watched">{t("history.sortWhen")}</option>
                <option value="source">{t("history.sortWhere")}</option>
              </select>
              <button
                type="button"
                onClick={() => setSortDirection((direction) => (direction === "asc" ? "desc" : "asc"))}
                className="border-2 border-foreground border-l-0 px-3 py-2 text-accent transition-colors hover:bg-foreground hover:text-background"
              >
                {sortDirection === "asc" ? `↑ ${t("history.sortAscending")}` : `↓ ${t("history.sortDescending")}`}
              </button>
            </div>
            <table className="w-full">
            <thead>
              <tr className="font-mono text-[10px] uppercase tracking-widest text-muted-foreground border-b border-foreground/20">
                <th className="text-left py-3 w-12">#</th>
                <th className="text-left py-3">{t("history.colTitle")}</th>
                <th className="text-left py-3 hidden sm:table-cell">{t("history.colWatched")}</th>
                <th className="text-left py-3 hidden md:table-cell">{t("history.colSource")}</th>
                <th className="text-right py-3">{t("history.colRating")}</th>
              </tr>
            </thead>
            <tbody>
              {sortedWatchedItems.map((item, i) => {
                const rowKey = `${item.title}-${item.created_at}`;
                const reviewOpen = openReview === rowKey;
                return (
                  <tr key={rowKey} className="border-b border-foreground/5 hover:bg-foreground/[0.03]">
                    <td className="py-4 font-mono text-xs text-muted-foreground">{String(i + 1).padStart(2, "0")}</td>
                    <td className="py-4">
                      <div className="font-medium">{item.title}</div>
                      {item.review && (
                        <>
                          <button
                            onClick={() => setOpenReview(reviewOpen ? null : rowKey)}
                            className="mt-1 font-mono text-[9px] uppercase tracking-widest text-accent underline decoration-dotted"
                          >
                            {reviewOpen ? t("history.hideReview") : t("history.showReview")}
                          </button>
                          {reviewOpen && (
                            <div className="text-xs text-muted-foreground mt-1 max-w-md">{item.review}</div>
                          )}
                        </>
                      )}
                    </td>
                    <td className="py-4 hidden sm:table-cell font-mono text-xs text-muted-foreground">
                      {item.watched_date
                        ? formatWatchedDate(item.watched_date, lang)
                        : formatSessionDate(item.created_at, lang)}
                    </td>
                    <td className="py-4 hidden md:table-cell font-mono text-xs text-muted-foreground">
                      {sourceLabel(item.source)}
                    </td>
                    <td className="py-4 text-right font-mono text-sm text-accent">
                      {item.source === "import" || item.source === "star"
                        ? stars(item.rating)
                        : t(ratingLabelKey(item.rating))}
                    </td>
                  </tr>
                );
              })}
            </tbody>
            </table>
          </>
        )}

        {!loading && !error && tab === "recommended" && sessions.length === 0 && (
          <div className="p-10 border-2 border-dashed border-foreground/20 text-center">
            <h2 className="text-2xl font-black uppercase tracking-tighter mb-2">
              {t("history.emptyPicksTitle")}
            </h2>
            <p className="font-mono text-xs uppercase text-muted-foreground mb-5">
              {t("history.emptyPicksBody")}
            </p>
            <button
              onClick={() => navigate("/recommend")}
              className="inline-flex items-center gap-2 px-6 py-3 bg-accent text-accent-foreground font-mono text-xs uppercase tracking-widest hover:bg-foreground hover:text-background transition-colors"
            >
              {t("history.goRecommend")}
            </button>
          </div>
        )}

        {!loading && !error && tab === "recommended" && sessions.length > 0 && (
          <div className="space-y-6">
            {sessions.map((session) => {
              const isOpen = openSession === session.id;
              return (
                <div key={session.id} className="border-2 border-foreground/10 hover:border-foreground/40 transition-colors">
                  <button
                    onClick={() => setOpenSession(isOpen ? null : session.id)}
                    className="w-full flex flex-wrap items-baseline justify-between gap-4 p-6 text-left"
                  >
                    <div className="flex items-baseline gap-6 flex-wrap">
                      <span className="font-mono text-xs text-accent">
                        {t("history.session", { id: session.id })}
                      </span>
                      <span className="font-mono text-xs text-muted-foreground uppercase tracking-widest">
                        {formatSessionDate(session.created_at, lang)}
                      </span>
                      <span className="text-lg font-medium">
                        {session.mood || t("history.noFilter")}
                      </span>
                    </div>
                    <div className="flex items-baseline gap-4">
                      <span className="font-mono text-xs text-muted-foreground">
                        {t("history.picksCount", { n: session.recommendations.length })}
                      </span>
                      <span className="font-mono text-xs">{isOpen ? "[−]" : "[+]"}</span>
                    </div>
                  </button>
                  {isOpen && (
                    <div className="border-t border-foreground/10 p-6 pt-6">
                      <p className="font-mono text-[10px] uppercase tracking-widest text-muted-foreground mb-6 max-w-3xl">
                        {session.taste_summary}
                      </p>
                      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-8 items-start">
                        {session.recommendations.map((rec, i) => (
                          <PosterCard
                            key={rec.id}
                            rec={rec}
                            index={i}
                            onSelect={() => setSelectedRec(rec)}
                          >
                            <h3 className="text-lg font-black uppercase tracking-tighter leading-none mb-1 group-hover:text-accent transition-colors">
                              {rec.title}
                            </h3>
                            <p className="font-mono text-[10px] text-muted-foreground">
                              {rec.year}
                              {rec.kind === "series" ? ` · ${t("common.show")}` : ""}
                            </p>
                          </PosterCard>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </main>

      {selectedRec && (
        <MovieModal
          rec={selectedRec}
          token={token}
          feedback={feedbackState[selectedRec.id]}
          seenWhys={seenWhysRef}
          onClose={() => setSelectedRec(null)}
          onFeedback={(status) => submitFeedback(selectedRec.id, status)}
          onRate={(rating, title, tmdbId, review) => rateTitle(selectedRec, rating, title, tmdbId, review)}
        />
      )}
    </PageTransition>
  );
}
