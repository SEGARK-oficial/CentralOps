/**
 * Recusa da API como as telas a enxergam.
 *
 * Com `vi.mock("@/services/api")` a classe `ApiRequestError` também é mockada,
 * então os testes montam o erro pelo formato, que é o que as telas leem.
 */
export function apiError(
  statusCode: number,
  code: string,
  message: string,
  details: Record<string, unknown> = {},
): Error {
  return Object.assign(new Error(message), { statusCode, code, details })
}
