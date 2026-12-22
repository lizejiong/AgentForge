import { useEffect, useState } from "react";
import { api, setUnauthorizedHandler, type AuthState } from "./api/client";
import { BrandMark, IconArrowLeft, IconMoon, IconSun } from "./components/Icons";
import { LoginView } from "./components/LoginView";
import { RequirementsPage } from "./pages/RequirementsPage";
import { RequirementWorkspace } from "./pages/RequirementWorkspace";
import { RunWorkspace } from "./pages/RunWorkspace";

type Theme = "light" | "dark";

interface Selection {
  runId: string | null;
  requirementId: string | null;
}

function selectionFromUrl(): Selection {
  const params = new URLSearchParams(window.location.search);
  return { runId: params.get("run"), requirementId: params.get("requirement") };
}

function initialTheme(): Theme {
  try {
    const saved = window.localStorage.getItem("af-theme");
    if (saved === "light" || saved === "dark") return saved;
  } catch {
    // Ignore storage restriction.
  }
  return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function App() {
  const [selection, setSelection] = useState(selectionFromUrl);
  const { runId, requirementId } = selection;
  const [theme, setTheme] = useState<Theme>(initialTheme);
  const [auth, setAuth] = useState<AuthState | null>(null);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      window.localStorage.setItem("af-theme", theme);
    } catch {
      // Ignore storage restriction.
    }
  }, [theme]);

  useEffect(() => {
    const abort = new AbortController();
    api
      .getAuthMe(abort.signal)
      .then((state) => {
        if (!abort.signal.aborted) setAuth(state);
      })
      .catch(() => {
        if (!abort.signal.aborted) {
          setAuth({
            auth_enabled: false,
            authenticated: true,
            username: "web-user",
            csrf_token: null,
            deploy_mode: "local",
            instance_name: "AgentForge",
            enable_self_pr: true,
          });
        }
      });
    return () => abort.abort();
  }, []);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setAuth((prev) =>
        prev
          ? { ...prev, auth_enabled: true, authenticated: false, username: null, csrf_token: null }
          : prev,
      );
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  useEffect(() => {
    const update = () => setSelection(selectionFromUrl());
    window.addEventListener("popstate", update);
    return () => window.removeEventListener("popstate", update);
  }, []);

  const navigate = (next: Selection) => {
    const url = new URL(window.location.href);
    url.searchParams.delete("view");
    for (const [param, value] of [
      ["run", next.runId],
      ["requirement", next.requirementId],
    ] as const) {
      if (value) url.searchParams.set(param, value);
      else url.searchParams.delete(param);
    }
    url.hash = "";
    window.history.pushState(null, "", url);
    setSelection(next);
    window.scrollTo(0, 0);
  };

  const showHome = () => navigate({ runId: null, requirementId: null });
  const openRequirement = (id: string) => navigate({ runId: null, requirementId: id });

  const toggleTheme = () => {
    const root = document.documentElement;
    root.classList.add("theme-switching");
    setTheme((t) => (t === "dark" ? "light" : "dark"));
    window.requestAnimationFrame(() => {
      window.requestAnimationFrame(() => root.classList.remove("theme-switching"));
    });
  };

  const handleLogout = async () => {
    try {
      await api.logout();
    } finally {
      setAuth((prev) =>
        prev ? { ...prev, authenticated: false, username: null, csrf_token: null } : prev,
      );
    }
  };

  if (auth && auth.auth_enabled && !auth.authenticated) {
    return <LoginView auth={auth} onAuthenticated={setAuth} />;
  }

  const deployMode = auth?.deploy_mode ?? "local";
  const brandTag = deployMode === "server" ? "SERVER" : "LOCAL";

  return (
    <>
      <header className="app-bar">
        <div className="app-bar-inner">
          <div className="app-bar-left">
            <a
              className="brand"
              href="/"
              onClick={(event) => {
                event.preventDefault();
                showHome();
              }}
            >
              <BrandMark size={22} />
              <span>{auth?.instance_name || "AgentForge"}</span>
              <span className="brand-tag">{brandTag}</span>
            </a>
            {(runId || requirementId) && (
              <>
                <span className="crumb-sep" aria-hidden="true">/</span>
                <button
                  type="button"
                  className="back-link"
                  onClick={() => {
                    if (runId && requirementId) openRequirement(requirementId);
                    else showHome();
                  }}
                >
                  <IconArrowLeft size={14} />
                  <span>{runId && requirementId ? "返回需求" : "工作台"}</span>
                </button>
              </>
            )}
          </div>
          <div className="app-bar-right">
            {auth?.auth_enabled && auth.username && (
              <div className="app-user-chip">
                <span className="muted">{auth.username}</span>
                <button
                  type="button"
                  className="ghost compact"
                  onClick={() => void handleLogout()}
                >
                  退出
                </button>
              </div>
            )}
            <button
              type="button"
              className="ghost icon-btn"
              onClick={toggleTheme}
              title={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
              aria-label={theme === "dark" ? "切换到浅色主题" : "切换到深色主题"}
            >
              {theme === "dark" ? <IconSun size={17} /> : <IconMoon size={17} />}
            </button>
          </div>
        </div>
      </header>
      <main className="app-main">
        {!auth ? (
          <section className="panel">
            <p className="empty-state">正在连接控制台…</p>
          </section>
        ) : runId ? (
          <RunWorkspace key={runId} runId={runId} />
        ) : requirementId ? (
          <RequirementWorkspace
            key={requirementId}
            id={requirementId}
            openRequirement={openRequirement}
          />
        ) : (
          <RequirementsPage
            deployMode={deployMode}
            onSelectRequirement={openRequirement}
          />
        )}
      </main>
    </>
  );
}
