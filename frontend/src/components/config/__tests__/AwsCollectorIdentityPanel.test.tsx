/**
 * AwsCollectorIdentityPanel — aba "Identidade AWS" da Configuração.
 *
 * Cobre o percurso do admin: estado inicial sem identidade (com o roteiro do
 * usuário IAM aberto), erro de formato apontado no campo sem ida à rede, erro
 * da AWS caindo no campo certo, a confirmação da troca de principal mostrando
 * antes/depois/afetadas, a secret que nunca volta para a tela e a remoção com
 * confirmação.
 */
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react"
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest"

import { AwsCollectorIdentityPanel } from "@/components/config/AwsCollectorIdentityPanel"
import i18n from "@/i18n"
import * as api from "@/services/api"
import type { AwsCollectorIdentity } from "@/types"

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api")
  return {
    ...actual,
    getAwsCollectorIdentity: vi.fn(),
    saveAwsCollectorIdentity: vi.fn(),
    testAwsCollectorIdentity: vi.fn(),
    deleteAwsCollectorIdentity: vi.fn(),
  }
})
const mockedApi = vi.mocked(api)

const KEY = "AKIAIOSFODNN7EXAMPLE"
const SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
const USER_ARN = "arn:aws:iam::444455556666:user/svc/centralops-collector"
const BROKER = "arn:aws:iam::111122223333:role/centralops-broker"

const POLICY = {
  Version: "2012-10-17",
  Statement: [{ Effect: "Allow", Action: "sts:AssumeRole", Resource: "arn:aws:iam::*:role/CentralOpsReadOnly" }],
}

const EMPTY: AwsCollectorIdentity = {
  source: "none",
  environment_source: null,
  is_persisted: false,
  access_key_id_masked: null,
  secret_configured: false,
  principal_arn_override: null,
  verified_arn: null,
  verified_account_id: null,
  verified_at: null,
  last_check_at: null,
  last_check_ok: null,
  last_check_detail: null,
  trust_principal_arn: null,
  trust_principal_error: "GetCallerIdentity: credenciais AWS ausentes (NoCredentialsError).",
  role_mode_integrations: 0,
  assume_role_policy: POLICY,
  updated_at: null,
}

const SAVED: AwsCollectorIdentity = {
  ...EMPTY,
  source: "database",
  is_persisted: true,
  access_key_id_masked: "AKIA…MPLE",
  secret_configured: true,
  verified_arn: USER_ARN,
  verified_account_id: "444455556666",
  verified_at: "2026-12-21T10:00:00",
  last_check_at: "2026-12-21T10:00:00",
  last_check_ok: true,
  trust_principal_arn: USER_ARN,
  trust_principal_error: null,
  role_mode_integrations: 3,
}

beforeAll(() => {
  void i18n.changeLanguage("pt")
})

beforeEach(() => {
  vi.clearAllMocks()
})

async function renderPanel(identity: AwsCollectorIdentity) {
  mockedApi.getAwsCollectorIdentity.mockResolvedValue(identity)
  render(<AwsCollectorIdentityPanel />)
  await screen.findByTestId("aws-identity-panel")
  await waitFor(() => expect(mockedApi.getAwsCollectorIdentity).toHaveBeenCalled())
}

function fill(key: string, secret: string) {
  fireEvent.change(screen.getByLabelText(/Access Key ID/), { target: { value: key } })
  fireEvent.change(screen.getByLabelText(/Secret Access Key/), { target: { value: secret } })
}

describe("AwsCollectorIdentityPanel", () => {
  it("sem identidade: estado 'Não configurada', motivo da AWS e roteiro do usuário IAM com a política", async () => {
    await renderPanel(EMPTY)
    expect(await screen.findByTestId("aws-identity-status")).toHaveTextContent("Não configurada")
    expect(screen.getByText(/NoCredentialsError/)).toBeInTheDocument()
    expect(screen.getByRole("heading", { name: /Informar a chave do usuário IAM/ })).toBeInTheDocument()
    const policy = JSON.parse(screen.getByTestId("aws-identity-policy").textContent ?? "{}")
    expect(policy.Statement[0].Action).toBe("sts:AssumeRole")
    expect(screen.queryByRole("button", { name: /Remover identidade/ })).not.toBeInTheDocument()
  })

  it("formato inválido aparece no campo e não chama a API", async () => {
    await renderPanel(EMPTY)
    fill("ASIAIOSFODNN7EXAMPLE", "curta")
    fireEvent.click(screen.getByRole("button", { name: /Verificar e salvar/ }))
    expect(await screen.findByText(/Chave temporária/)).toBeInTheDocument()
    expect(screen.getByText(/Secret Access Key inválida/)).toBeInTheDocument()
    expect(screen.getByLabelText(/Access Key ID/)).toHaveAttribute("aria-invalid", "true")
    expect(screen.getByLabelText(/Access Key ID/)).toHaveFocus()
    expect(mockedApi.saveAwsCollectorIdentity).not.toHaveBeenCalled()
  })

  it("salva, limpa a secret da tela e mostra o principal verificado", async () => {
    await renderPanel(EMPTY)
    mockedApi.saveAwsCollectorIdentity.mockResolvedValue(SAVED)
    fill(KEY, SECRET)
    fireEvent.click(screen.getByRole("button", { name: /Verificar e salvar/ }))
    await waitFor(() =>
      expect(mockedApi.saveAwsCollectorIdentity).toHaveBeenCalledWith({
        access_key_id: KEY,
        secret_access_key: SECRET,
      }),
    )
    expect(await screen.findByText(/Identidade verificada na AWS e salva/)).toBeInTheDocument()
    expect(screen.getByTestId("aws-identity-status")).toHaveTextContent("Verificada")
    expect(screen.getByTestId("aws-identity-principal")).toHaveTextContent(USER_ARN)
    expect(screen.getByTestId("aws-identity-source")).toHaveTextContent("AKIA…MPLE")
    expect(screen.getByLabelText(/Secret Access Key/)).toHaveValue("")
    expect(document.body.textContent).not.toContain(SECRET)
  })

  it("erro da AWS cai no campo que a pessoa deve corrigir", async () => {
    await renderPanel(EMPTY)
    mockedApi.saveAwsCollectorIdentity.mockRejectedValue(
      new api.ApiRequestError("A AWS recusou a credencial: SignatureDoesNotMatch.", 422, "aws_identity.verification_failed", {
        field: "secret_access_key",
        detail: "SignatureDoesNotMatch",
      }),
    )
    fill(KEY, SECRET)
    fireEvent.click(screen.getByRole("button", { name: /Verificar e salvar/ }))
    expect(await screen.findByText(/SignatureDoesNotMatch/)).toBeInTheDocument()
    expect(screen.getByLabelText(/Secret Access Key/)).toHaveAttribute("aria-invalid", "true")
    // Os valores digitados ficam, para corrigir só o que falhou.
    expect(screen.getByLabelText(/Access Key ID/)).toHaveValue(KEY)
  })

  it("troca de principal pede confirmação com antes, depois e integrações afetadas", async () => {
    await renderPanel({ ...EMPTY, source: "environment", environment_source: "env", trust_principal_arn: BROKER, trust_principal_error: null })
    mockedApi.saveAwsCollectorIdentity
      .mockRejectedValueOnce(
        new api.ApiRequestError("muda", 409, "aws_identity.principal_change_requires_confirmation", {
          current: BROKER,
          new: USER_ARN,
          affected: 2,
        }),
      )
      .mockResolvedValueOnce(SAVED)
    fill(KEY, SECRET)
    fireEvent.click(screen.getByRole("button", { name: /Verificar e salvar/ }))

    const dialog = await screen.findByTestId("aws-identity-confirm-change")
    expect(within(dialog).getByText(BROKER)).toBeInTheDocument()
    expect(within(dialog).getByText(USER_ARN)).toBeInTheDocument()
    expect(within(dialog).getByText(/2 integrações em modo papel/)).toBeInTheDocument()

    fireEvent.click(screen.getByRole("button", { name: /Trocar o principal/ }))
    await waitFor(() =>
      expect(mockedApi.saveAwsCollectorIdentity).toHaveBeenLastCalledWith({
        access_key_id: KEY,
        secret_access_key: SECRET,
        confirm_principal_change: true,
      }),
    )
    expect(await screen.findByText(/Identidade verificada na AWS e salva/)).toBeInTheDocument()
  })

  it("testar sem salvar mostra o ARN reconhecido e não salva", async () => {
    await renderPanel(EMPTY)
    mockedApi.testAwsCollectorIdentity.mockResolvedValue({
      ok: true,
      detail: "ok",
      arn: USER_ARN,
      account_id: "444455556666",
      field: null,
      latency_ms: 12,
    })
    fill(KEY, SECRET)
    fireEvent.click(screen.getByRole("button", { name: /Testar sem salvar/ }))
    const result = screen.getByTestId("aws-identity-test-result")
    expect(await within(result).findByText(new RegExp(USER_ARN.replace(/[/]/g, "\\/")))).toBeInTheDocument()
    expect(mockedApi.testAwsCollectorIdentity).toHaveBeenCalledWith({ access_key_id: KEY, secret_access_key: SECRET })
    expect(mockedApi.saveAwsCollectorIdentity).not.toHaveBeenCalled()
  })

  it("identidade salva: só a máscara aparece, campos em branco mantêm a chave e o Salvar fica desligado", async () => {
    await renderPanel(SAVED)
    expect(await screen.findByTestId("aws-identity-status")).toHaveTextContent("Verificada")
    expect(screen.getByText(/3 integrações em modo papel dependem dele/)).toBeInTheDocument()
    expect(screen.getByLabelText(/Access Key ID/)).toHaveValue("")
    expect(screen.getByLabelText(/Access Key ID/)).toHaveAttribute("placeholder", expect.stringContaining("AKIA…MPLE"))
    expect(screen.getByRole("button", { name: /Verificar e salvar/ })).toBeDisabled()
  })

  it("trocar só a chave exige a secret da chave nova", async () => {
    await renderPanel(SAVED)
    fireEvent.change(screen.getByLabelText(/Access Key ID/), { target: { value: "AKIAI44QH8DHBEXAMPL2" } })
    fireEvent.click(screen.getByRole("button", { name: /Verificar e salvar/ }))
    expect(await screen.findByText(/Informe a Secret Access Key desta chave/)).toBeInTheDocument()
    expect(mockedApi.saveAwsCollectorIdentity).not.toHaveBeenCalled()
  })

  it("última verificação com falha mostra o motivo da AWS", async () => {
    await renderPanel({ ...SAVED, last_check_ok: false, last_check_detail: "GetCallerIdentity: InvalidClientTokenId — Access Key ID inválido ou desativado." })
    expect(await screen.findByTestId("aws-identity-status")).toHaveTextContent("Falhou na última verificação")
    expect(screen.getByText(/InvalidClientTokenId/)).toBeInTheDocument()
  })

  it("remover pede confirmação dizendo o efeito e a quantidade afetada", async () => {
    await renderPanel(SAVED)
    mockedApi.deleteAwsCollectorIdentity.mockResolvedValue(EMPTY)
    fireEvent.click(screen.getByRole("button", { name: /Remover identidade/ }))
    const dialog = await screen.findByTestId("aws-identity-confirm-remove")
    expect(within(dialog).getByText(/param com erro de credencial/)).toBeInTheDocument()
    expect(within(dialog).getByText(/3 integrações em modo papel são afetadas/)).toBeInTheDocument()
    fireEvent.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: /Remover identidade/ }))
    await waitFor(() => expect(mockedApi.deleteAwsCollectorIdentity).toHaveBeenCalledTimes(1))
    expect(await screen.findByText(/Identidade removida/)).toBeInTheDocument()
    expect(screen.getByTestId("aws-identity-status")).toHaveTextContent("Não configurada")
  })
})
