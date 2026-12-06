import { useEffect, useState } from "react";
import { BrandMark, IconArrowLeft, IconMoon, IconSun } from "./components/Icons";
import { OverviewPage } from "./pages/OverviewPage";
import { RunWorkspace } from "./pages/RunWorkspace";

type Theme = "light" | "dark";

function selectedRun(): string | null {
  return new URLSearchParams(window.location.search).get("run") || null;
}

function initialTheme(): Theme {
  try {
    const stored = window.localStorage.getItem("af-theme");
    if (stored === "light" || stored === "dark") return stored;
  } catch {
    // Ignore storage access errors.
  }
  return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function App() {
  const [runId, setRunId] = useState(selectedRun);
  const [theme, setTheme] = useState<Theme>(initialTheme);

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      window.localStorage.setItem("af-theme", theme);
    } catch {
      // Ignore storage access errors.
    }
  }, [theme]);

  useEffect(() => {
    const update = () => setRunId(selectedRun());
    window.addEventListener("popstate", update);
    return () => window.removeEventListener("popstate", update);
  }, []);

  const navigate = (id: string | null) => {
    if (id === runId) return;
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("run", id);
    else url.searchParams.delete("run");
    url.hash = "";
    window.history.pushState(null, "", url);
    setRunId(id);
    window.scrollTo(0, 0);
  };

  const toggleTheme = () => {
    const root = document.documentElement;
    root.classList.add("theme-switching");
    setTheme((current) => (current === "light" ? "dark" : "light"));
    window.requestAnimationFrame(() => {
      window.requestAnimationFrame(() => {
        root.classList.remove("theme-switching");
      });
    });
  };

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
                navigate(null);
              }}
            >
              <BrandMark size={22} />
              <span>AgentForge</span>
              <span className="brand-tag">LOCAL</span>
            </a>
            {runId && (
              <>
                <span className="crumb-sep" aria-hidden="true">/</span>
                <button type="button" className="back-link" onClick={() => navigate(null)}>
                  <IconArrowLeft size={14} />
                  <span>运行列表</span>
                </button>
              </>
            )}
          </div>
          <div className="app-bar-right">
            <button
              type="button"
              className="ghost icon-btn"
              onClick={toggleTheme}
              title={theme === "light" ? "切换到深色主题" : "切换到浅色主题"}
              aria-label={theme === "light" ? "切换到深色主题" : "切换到浅色主题"}
            >
              {theme === "light" ? <IconMoon size={16} /> : <IconSun size={16} />}
            </button>
          </div>
        </div>
      </header>
      <main className="app-main">
        {runId ? <RunWorkspace key={runId} runId={runId} /> : <OverviewPage onSelectRun={navigate} />}
      </main>
    </>
  );
}
