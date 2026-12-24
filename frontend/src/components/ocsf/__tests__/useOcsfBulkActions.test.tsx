/**
 * useOcsfBulkActions — `POST /ocsf/policies/bulk` em blocos de 500 (o backend
 * recusa o pedido INTEIRO acima disso); falha de um bloco vira falha por item.
 */
import { useMemo } from "react"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import { MemoryRouter } from "react-router-dom"
import i18n from "@/i18n"
import * as api from "@/services/api"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import { useOcsfBulkActions } from "@/components/ocsf/useOcsfBulkActions"
import type { OcsfOrgRow } from "@/components/ocsf/ocsfModel"

vi.mock("@/services/api")
const mockedApi = vi.mocked(api)

const rows: OcsfOrgRow[] = Array.from({ length: 501 }, (_, i) => ({
  id: i + 1,
  name: `Org ${i + 1}`,
  mode: "tag_and_pass",
  isDefault: true,
  measured: false,
  integrations: 1,
  invalid: 0,
  rate: { checked: 0, invalid: 0, reasons: [] },
  integrationItems: [],
  updatedAt: null,
  updatedBy: null,
}))

function Harness({ keepSelected }: { keepSelected: (ids: number[]) => void }) {
  const rowsById = useMemo(() => new Map(rows.map((r) => [r.id, r])), [])
  const { actions, dialog, notice } = useOcsfBulkActions({
    selectedRows: rows,
    rowsById,
    validationEnabled: true,
    globalDefault: "tag_and_pass",
    windowHours: 24,
    canOpenQuarantine: true,
    keepSelected,
    onDone: () => {},
  })
  return (
    <>
      <BulkActionBar count={rows.length} onClear={() => {}} actions={actions} />
      {dialog}
      {notice}
    </>
  )
}

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

it("Aplicar modo a 501 organizações: dois pedidos (500 + 1); bloco que falha vira falha por item", async () => {
  mockedApi.bulkSetOcsfPolicies.mockImplementation(async (orgIds) => {
    if (orgIds.length > 500) throw new Error("422 acima do teto")
    if (orgIds[0] === 501) throw new Error("Sem permissão")
    return { processed: orgIds.length, updated: orgIds.length, unchanged: 0, errors: [], items: [] }
  })
  const keepSelected = vi.fn()
  render(
    <MemoryRouter>
      <Harness keepSelected={keepSelected} />
    </MemoryRouter>,
  )
  fireEvent.click(screen.getByTestId("ocsf-bulk-apply"))
  fireEvent.click(await screen.findByTestId("ocsf-bulk-dialog-confirm"))
  await waitFor(() => expect(mockedApi.bulkSetOcsfPolicies).toHaveBeenCalledTimes(2))
  expect(mockedApi.bulkSetOcsfPolicies.mock.calls.map(([orgIds, mode]) => [orgIds.length, mode])).toEqual([
    [500, "quarantine"],
    [1, "quarantine"],
  ])
  await waitFor(() => expect(keepSelected).toHaveBeenCalledWith([501]))
  expect(await screen.findByTestId("ocsf-bulk-outcome")).not.toHaveTextContent("422")
})
