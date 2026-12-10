/**
 * 09-a11y-telas.spec.ts — Acessibilidade automática (axe) das telas operacionais
 * revistas na auditoria de UI/UX de 2026-12.
 *
 * O que este arquivo valida:
 *   - nenhuma violação WCAG 2.x A/AA de impacto "serious" ou "critical" nas telas
 *     Detecções, Queries salvas, Agendamentos, Mappings (lista e editor),
 *     Governança OCSF e Saúde do pipeline, já carregadas com dados do seed;
 *   - o mesmo depois de abrir o principal drawer/modal de cada tela, quando existe.
 *
 * O que este arquivo NÃO valida:
 *   - Busca federada e Correlação (overlay Enterprise; não sobe no stack E2E do core);
 *   - ordem de foco, anúncios de leitor de tela e alvos de toque — cobertos pelos
 *     testes Vitest de cada tela e pela revisão manual;
 *   - contraste em tema escuro (o axe roda no tema padrão).
 */

import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

test.use({ storageState: ".auth/admin.json" });

const TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];

async function expectNoSeriousViolations(page: Page, label: string): Promise<void> {
  // Drawer/overlay entram com animação de opacidade: auditar no meio dela mede
  // o contraste de cores misturadas com o fundo (falso positivo de contraste).
  await page.evaluate(() =>
    Promise.all(document.getAnimations().map((a) => a.finished.catch(() => undefined))),
  );
  const results = await new AxeBuilder({ page }).withTags(TAGS).analyze();
  const serious = results.violations.filter(
    (v) => v.impact === "serious" || v.impact === "critical",
  );
  const report = serious
    .map(
      (v) =>
        `${v.id} (${v.impact}): ${v.help}\n` +
        v.nodes
          .slice(0, 5)
          .map((n) => `    ${n.target.join(" ")}`)
          .join("\n"),
    )
    .join("\n");
  expect(serious, `${label}\n${report}`).toEqual([]);
}

async function openAndSettle(page: Page, path: string): Promise<void> {
  await page.goto(path);
  await page.getByRole("heading", { level: 1 }).first().waitFor({ timeout: 15_000 });
  // Espera as cargas iniciais (skeletons somem) antes de auditar.
  await page.waitForLoadState("networkidle").catch(() => undefined);
}

const SCREENS: Array<{ name: string; path: string }> = [
  { name: "Detecções", path: "/detections" },
  { name: "Queries salvas", path: "/queries" },
  { name: "Agendamentos", path: "/schedules" },
  { name: "Mappings", path: "/mappings" },
  { name: "Governança OCSF", path: "/admin/ocsf" },
  { name: "Saúde do pipeline", path: "/pipeline-health" },
];

test.describe("Acessibilidade das telas operacionais (axe)", () => {
  for (const screen of SCREENS) {
    test(`${screen.name} sem violações sérias`, async ({ page }) => {
      await openAndSettle(page, screen.path);
      await expectNoSeriousViolations(page, screen.name);
    });
  }

  test("Editor de mapping sem violações sérias", async ({ page, request }) => {
    const response = await request.get("/api/mappings/");
    test.skip(!response.ok(), "API de mappings indisponível");
    const body = (await response.json()) as
      | Array<{ id: number }>
      | { items?: Array<{ id: number }> };
    const items = Array.isArray(body) ? body : (body.items ?? []);
    test.skip(items.length === 0, "seed sem mappings");
    await openAndSettle(page, `/mappings/${items[0].id}`);
    await expectNoSeriousViolations(page, "Editor de mapping");
  });

  test("Agendamentos com o formulário de criação aberto", async ({ page }) => {
    await openAndSettle(page, "/schedules");
    const create = page.getByRole("button", { name: /novo agendamento/i });
    test.skip((await create.count()) === 0, "sem permissão ou botão ausente");
    await create.first().click();
    await page.getByRole("dialog").first().waitFor();
    await expectNoSeriousViolations(page, "Agendamentos — novo agendamento");
  });
});
