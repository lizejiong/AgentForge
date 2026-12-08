import { useEffect, useState } from "react";
import { BrandMark, IconArrowLeft, IconMoon, IconSun } from "./components/Icons";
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

  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    try {
      window.localStorage.setItem("af-theme", theme);
    } catch {
      // Ignore storage restriction.
    }
  }, [theme]);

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
              <span>AgentForge</span>
              <span className="brand-tag">LOCAL</span>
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
        {runId ? (
          <RunWorkspace key={runId} runId={runId} />
        ) : requirementId ? (
          <RequirementWorkspace
            key={requirementId}
            id={requirementId}
            openRequirement={openRequirement}
          />
        ) : (
          <RequirementsPage onSelectRequirement={openRequirement} />
        )}
      </main>
    </>
  );
}
