/**
 * usePipelineBulkActions — pausar/retomar/reexecutar em blocos de 500 (o
 * backend recusa o pedido INTEIRO acima disso) e falha de um bloco vira
 * falha por item com o motivo.
 */
import { useMemo } from "react"
import { fireEvent, render, screen, waitFor } from "@testing-library/react"
import i18n from "@/i18n"
import * as api from "@/services/api"
import { BulkActionBar } from "@/components/ui/BulkActionBar/BulkActionBar"
import { usePipelineBulkActions } from "@/components/health/usePipelineBulkActions"
import type { IntegrationRow } from "@/components/health/pipelineHealthModel"

vi.mock("@/services/api")
const mockedApi = vi.mocked(api)

const ids = Array.from({ length: 501 }, (_, i) => i + 1)

function Harness({ keepSelected = () => {} }: { keepSelected?: (ids: number[]) => void }) {
  const rowsById = useMemo(
    () =>
      new Map(
        ids.map((id) => [id, { kind: "integration", id, name: `Integração ${id}`, state: "healthy", platform: "sophos" } as unknown as IntegrationRow]),
      ),
    [],
  )
  const { actions, dialogs, notice } = usePipelineBulkActions({
    selectedIds: ids,
    rowsById,
    canTest: true,
    canPause: true,
    keepSelected,
    onDone: () => {},
  })
  return (
    <>
      <BulkActionBar count={ids.length} onClear={() => {}} actions={actions} />
      {dialogs}
      {notice}
    </>
  )
}

beforeAll(async () => {
  await i18n.changeLanguage("pt")
})

beforeEach(() => {
  vi.clearAllMocks()
  mockedApi.listPlatformsStreams.mockResolvedValue({ platforms: { sophos: ["alerts"] } } as never)
})

describe("usePipelineBulkActions — blocos de 500", () => {
  it("Pausar 501: dois pedidos (500 + 1); falha do 2º bloco vira falha por item com o motivo", async () => {
    mockedApi.bulkPauseIntegrations.mockImplementation(async (chunk) => {
      if (chunk.length > 500) throw new Error("422 acima do teto")
      if (chunk[0] === 501) throw new Error("Sem permissão")
      return { processed: chunk.length, updated: chunk.length, unchanged: 0, errors: [], items: [] }
    })
    const keepSelected = vi.fn()
    render(<Harness keepSelected={keepSelected} />)
    fireEvent.click(screen.getByTestId("pipeline-bulk-pause"))
    fireEvent.click(await screen.findByTestId("pipeline-bulk-confirm-confirm"))
    await waitFor(() => expect(mockedApi.bulkPauseIntegrations).toHaveBeenCalledTimes(2))
    expect(mockedApi.bulkPauseIntegrations.mock.calls.map(([chunk]) => chunk.length)).toEqual([500, 1])
    await waitFor(() => expect(keepSelected).toHaveBeenCalledWith([501]))
    const outcome = await screen.findByTestId("pipeline-bulk-outcome")
    expect(outcome).toHaveTextContent("500")
    expect(outcome).not.toHaveTextContent("422")
  })

  it("Reexecutar 501: soma streams enfileirados dos blocos", async () => {
    mockedApi.bulkRunCollection.mockImplementation(async (chunk) => {
      if (chunk.length > 500) throw new Error("422 acima do teto")
      return {
        processed: chunk.length,
        enqueued_integrations: chunk.length,
        enqueued_streams: chunk.length,
        errors: [],
        items: chunk.map((id) => ({ integration_id: id, enqueued: [{ stream: "alerts", task_id: `t${id}`, queue: "q" }], refused: [] })),
      }
    })
    render(<Harness />)
    fireEvent.click(screen.getByTestId("pipeline-bulk-run"))
    fireEvent.click(await screen.findByTestId("pipeline-bulk-confirm-confirm"))
    await waitFor(() => expect(mockedApi.bulkRunCollection).toHaveBeenCalledTimes(2))
    expect(mockedApi.bulkRunCollection.mock.calls.map(([chunk]) => chunk.length)).toEqual([500, 1])
    expect(await screen.findByTestId("pipeline-bulk-outcome")).toHaveTextContent("501")
  })
})
