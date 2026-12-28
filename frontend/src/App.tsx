import { LazyMotion, MotionConfig } from "framer-motion";
import { lazy, Suspense, useEffect, useLayoutEffect, useRef } from "react";
import { Analytics } from "@vercel/analytics/react";
import { SpeedInsights } from "@vercel/speed-insights/react";
import { Toaster } from "sonner";
import { Route, Switch, useLocation } from "wouter";

import { AccountBanner } from "./components/AccountBanner";
import ErrorBoundary from "./components/ErrorBoundary";
import { Footer } from "./components/Footer";
import { Navbar } from "./components/Navbar";
import { useTheme } from "./components/ThemeToggle";
import { AuthProvider } from "./hooks/useAuth";
import { LanguageProvider, useLang } from "./lib/i18n";
import Home from "./pages/Home";
import NotFound from "./pages/NotFound";

const Chat = lazy(() => import("./pages/Chat"));
const Feedback = lazy(() => import("./pages/Feedback"));
const Games = lazy(() => import("./pages/Games"));
const History = lazy(() => import("./pages/History"));
const Login = lazy(() => import("./pages/Login"));
const PairwiseGame = lazy(() => import("./pages/PairwiseGame"));
const Profile = lazy(() => import("./pages/Profile"));
const Rate = lazy(() => import("./pages/Rate"));
const Recommend = lazy(() => import("./pages/Recommend"));
const ResetPassword = lazy(() => import("./pages/ResetPassword"));
const Together = lazy(() => import("./pages/Together"));
const Trivia = lazy(() => import("./pages/Trivia"));
const VerifyEmail = lazy(() => import("./pages/VerifyEmail"));
const VibesMap = lazy(() => import("./pages/VibesMap"));
const Wrapped = lazy(() => import("./pages/Wrapped"));

function Router() {
  return (
    <Switch>
      <Route path="/" component={Home} />
      <Route path="/login" component={Login} />
      <Route path="/reset-password" component={ResetPassword} />
      <Route path="/verify-email" component={VerifyEmail} />
      <Route path="/recommend" component={Recommend} />
      <Route path="/chat" component={Chat} />
      <Route path="/feedback" component={Feedback} />
      <Route path="/together" component={Together} />
      <Route path="/rate" component={Rate} />
      <Route path="/map" component={VibesMap} />
      <Route path="/games" component={Games} />
      <Route path="/games/pairwise" component={PairwiseGame} />
      <Route path="/games/trivia" component={Trivia} />
      <Route path="/history" component={History} />
      <Route path="/profile" component={Profile} />
      <Route path="/wrapped" component={Wrapped} />
      <Route component={NotFound} />
    </Switch>
  );
}

function SkipLink() {
  const { t } = useLang();
  return <a className="skip-link" href="#main-content">{t("common.skipToContent")}</a>;
}

// El router no toca el scroll: ir de la mitad de una página a otra abría la
// nueva también por la mitad. Atrás/adelante quedan como los maneja el browser.
function ScrollToTop() {
  const [location] = useLocation();
  const fromHistory = useRef(false);
  useEffect(() => {
    const onPop = () => {
      fromHistory.current = true;
    };
    window.addEventListener("popstate", onPop, true);
    return () => window.removeEventListener("popstate", onPop, true);
  }, []);
  useLayoutEffect(() => {
    if (fromHistory.current) {
      fromHistory.current = false;
      return;
    }
    window.scrollTo({ top: 0, behavior: "instant" });
  }, [location]);
  return null;
}

const PAGE_TITLE_KEYS: Record<string, string> = {
  "/login": "nav.login",
  "/recommend": "nav.recommend",
  "/chat": "chat.navLabel",
  "/together": "nav.together",
  "/profile": "nav.profile",
  "/rate": "nav.rate",
  "/games": "nav.games",
  "/history": "nav.history",
  "/wrapped": "wrapped.nav",
  "/feedback": "feedback.footerLink",
};

function PageTitle() {
  const [location] = useLocation();
  const { t } = useLang();
  useEffect(() => {
    const key = PAGE_TITLE_KEYS[location];
    document.title = key ? `${t(key)} — Butaca` : t("common.siteTitle");
  }, [location, t]);
  return null;
}

function Toasts() {
  const { theme } = useTheme();
  return (
    <Toaster
      theme={theme}
      toastOptions={{ style: { fontFamily: "var(--font-mono)", borderRadius: 0 } }}
    />
  );
}

export default function App() {
  return (
    <ErrorBoundary>
      {/* las animaciones de framer se cargan aparte, después del primer render */}
      <LazyMotion features={() => import("./feat").then((x) => x.default)} strict>
        <MotionConfig reducedMotion="user">
          <LanguageProvider>
            <SkipLink />
            <ScrollToTop />
            <PageTitle />
            <AuthProvider>
              <Toasts />
              <div className="min-h-screen flex flex-col bg-background text-foreground">
                <Navbar />
                <AccountBanner />
                <div className="flex-1">
                  <Suspense fallback={<div className="min-h-screen" />}>
                    <Router />
                  </Suspense>
                </div>
                <Footer />
              </div>
              <Analytics />
              <SpeedInsights />
            </AuthProvider>
          </LanguageProvider>
        </MotionConfig>
      </LazyMotion>
    </ErrorBoundary>
  );
}
