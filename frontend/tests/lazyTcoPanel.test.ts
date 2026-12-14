/**
 * Phase 1 Slice 4 regression suite:
 * - Verifies `TcoCalculatorPanel` is code-split via `React.lazy` + `Suspense` inside `OverviewPage.tsx`
 *   and gated on `showAdvanced` so collapsed `/` visitors never download the 10-row TCO matrix chunk.
 * - Verifies no other file in `frontend/src/` statically imports `TcoCalculatorPanel` (preventing Vite
 *   from folding it back into `index-*.js`).
 * - Red-team guardrail: verifies `routes.tsx` keeps `OverviewPage` eagerly imported (no 2-hop LCP waterfall on `/`).
 * - Verifies `ArchitectureWizard` renders cleanly for both `showAdvanced=false` (`advancedContent=null`)
 *   and `showAdvanced=true` (`Suspense`-wrapped `TcoCalculatorPanel`).
 */
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
import React, { Suspense } from "react";
import { renderToStaticMarkup } from "react-dom/server.browser";
import { MemoryRouter } from "react-router-dom";
import { SHORT_LEVEL_LABEL } from "../src/app/Shell";
import { ArchitectureWizard } from "../src/features/wizard/ArchitectureWizard";
import { TcoCalculatorPanel } from "../src/features/wizard/TcoCalculatorPanel";
import { DEFAULT_WORKLOAD, estimateEnterpriseTco } from "../src/features/wizard/tcoModel";
import { LEVEL_IDS, type LevelDescriptor } from "../src/types/arena";

const FRONTEND_ROOT = fs.existsSync(path.join(process.cwd(), "src"))
  ? process.cwd()
  : path.resolve(process.cwd(), "frontend");

const OVERVIEW_PAGE_PATH = path.join(FRONTEND_ROOT, "src/pages/OverviewPage.tsx");
const ROUTES_PATH = path.join(FRONTEND_ROOT, "src/app/routes.tsx");
const SRC_DIR = path.join(FRONTEND_ROOT, "src");

function collectTsFiles(dir: string): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...collectTsFiles(full));
    } else if (entry.isFile() && /\.(ts|tsx)$/.test(entry.name)) {
      out.push(full);
    }
  }
  return out;
}

function buildMockLevels(): LevelDescriptor[] {
  return LEVEL_IDS.map((id, idx) => ({
    level_id: id,
    label: `Level ${idx + 1}: ${SHORT_LEVEL_LABEL[id]}`,
    order: idx + 1,
    enabled: true,
    stages: ["query_prep", "retrieve", "synthesize", "evaluate"],
    architecture: { level_id: id, nodes: [], edges: [], ingest_nodes: [], ingest_edges: [] },
  }));
}

test("OverviewPage.tsx lazy-loads TcoCalculatorPanel behind React.lazy + Suspense gated on showAdvanced", () => {
  const src = fs.readFileSync(OVERVIEW_PAGE_PATH, "utf8");

  // Must NOT statically import TcoCalculatorPanel
  assert.doesNotMatch(
    src,
    /^\s*import\s+[\s\S]*?from\s+["'][^"']*TcoCalculatorPanel["']/m,
    "OverviewPage.tsx must not statically import TcoCalculatorPanel",
  );

  // Must declare React.lazy(() => import(".../TcoCalculatorPanel").then((m) => ({ default: m.TcoCalculatorPanel })))
  assert.match(
    src,
    /React\.lazy\(\s*\(\)\s*=>\s*import\(\s*["']\.\.\/features\/wizard\/TcoCalculatorPanel["']\s*\)\.then\(\s*\(m\)\s*=>\s*\(\{\s*default:\s*m\.TcoCalculatorPanel\s*\}\)\s*\)\s*\)/,
    "OverviewPage.tsx must define LazyTcoCalculatorPanel via React.lazy dynamic import",
  );

  // Must gate Suspense + LazyTcoCalculatorPanel behind showAdvanced
  assert.match(
    src,
    /advancedContent=\{\s*showAdvanced\s*\?\s*\(\s*<Suspense\s+fallback=\{<p className="text-xs text-ink-3">Loading TCO cost matrix…<\/p>\}>\s*<LazyTcoCalculatorPanel/,
    "OverviewPage.tsx must gate <Suspense><LazyTcoCalculatorPanel .../></Suspense> behind showAdvanced",
  );
  assert.match(
    src,
    /<\/Suspense>\s*\)\s*:\s*null\s*\}/,
    "OverviewPage.tsx must pass null for advancedContent when showAdvanced is false",
  );
});

test("no file in frontend/src/ statically imports TcoCalculatorPanel so Vite emits a dedicated lazy chunk", () => {
  const staticImportRe = /^\s*import\s+(?!type\b)[\s\S]*?from\s+["'][^"']*TcoCalculatorPanel["']/m;
  const offenders: string[] = [];

  for (const filePath of collectTsFiles(SRC_DIR)) {
    const text = fs.readFileSync(filePath, "utf8");
    if (staticImportRe.test(text)) {
      offenders.push(path.relative(FRONTEND_ROOT, filePath));
    }
  }

  assert.deepEqual(
    offenders,
    [],
    `Found static runtime imports of TcoCalculatorPanel that defeat code-splitting: ${offenders.join(", ")}`,
  );
});

test("routes.tsx keeps OverviewPage eagerly imported to avoid a 2-hop LCP waterfall on /", () => {
  const routesSrc = fs.readFileSync(ROUTES_PATH, "utf8");

  assert.match(
    routesSrc,
    /^\s*import\s+\{\s*OverviewPage\s*\}\s+from\s+["']\.\.\/pages\/OverviewPage["'];/m,
    "routes.tsx must keep OverviewPage statically/eagerly imported",
  );
  assert.doesNotMatch(
    routesSrc,
    /(?:React\.)?lazy\(\s*\(\)\s*=>\s*import\([^)]*OverviewPage/,
    "routes.tsx must NOT lazy-load OverviewPage (would cause 2-hop LCP waterfall on /)",
  );
  assert.match(
    routesSrc,
    /\{\s*path:\s*["']\/["'],\s*element:\s*<OverviewPage\s*\/>\s*\}/,
    "routes.tsx must mount OverviewPage directly on / without a Suspense wrapper",
  );
});

test("ArchitectureWizard renders cleanly with showAdvanced=false (null advancedContent) and showAdvanced=true (Suspense + TcoCalculatorPanel)", () => {
  const levels = buildMockLevels();
  const estimate = estimateEnterpriseTco(DEFAULT_WORKLOAD, { levels });

  // Collapsed state mirrors OverviewPage's `showAdvanced ? (<Suspense>...</Suspense>) : null`
  const collapsedHtml = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      null,
      React.createElement(ArchitectureWizard, {
        workload: DEFAULT_WORKLOAD,
        onChange: () => {},
        estimate,
        levels,
        leaderboardLoading: false,
        onCompareCandidates: () => {},
        showAdvanced: false,
        onToggleAdvanced: () => {},
        advancedContent: null,
      }),
    ),
  );
  assert.match(collapsedHtml, /data-testid="wizard-primary-card"/);
  assert.match(collapsedHtml, /data-testid="wizard-runner-up-card"/);
  assert.match(collapsedHtml, /data-testid="toggle-advanced-tco"/);
  assert.match(collapsedHtml, /aria-expanded="false"/);
  assert.doesNotMatch(collapsedHtml, /data-testid="overview-advanced-tco"/);
  assert.doesNotMatch(collapsedHtml, /data-testid="tco-calculator-panel"/);
  assert.doesNotMatch(collapsedHtml, /Loading TCO cost matrix/);

  // Expanded state renders Suspense boundary + TcoCalculatorPanel cleanly
  const expandedHtml = renderToStaticMarkup(
    React.createElement(
      MemoryRouter,
      null,
      React.createElement(ArchitectureWizard, {
        workload: DEFAULT_WORKLOAD,
        onChange: () => {},
        estimate,
        levels,
        leaderboardLoading: false,
        onCompareCandidates: () => {},
        showAdvanced: true,
        onToggleAdvanced: () => {},
        advancedContent: React.createElement(
          Suspense,
          { fallback: React.createElement("p", { className: "text-xs text-ink-3" }, "Loading TCO cost matrix…") },
          React.createElement(TcoCalculatorPanel, {
            estimate,
            levels,
            leaderboardLoading: false,
            onCompareCandidates: () => {},
          }),
        ),
      }),
    ),
  );
  assert.match(expandedHtml, /aria-expanded="true"/);
  assert.match(expandedHtml, /data-testid="overview-advanced-tco"/);
  assert.match(expandedHtml, /data-testid="wizard-crossover-banner"/);
  assert.match(expandedHtml, /data-testid="tco-calculator-panel"/);
  for (const levelId of LEVEL_IDS) {
    assert.match(expandedHtml, new RegExp(`data-testid="tco-row-${levelId}"`));
  }
});
