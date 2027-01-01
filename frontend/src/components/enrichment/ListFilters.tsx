import type React from "react"
import { useTranslation } from "react-i18next"
import { PlusIcon } from "lucide-react"
import { Button } from "@/components/ui/Button/Button"
import { Input } from "@/components/ui/Input/Input"
import { Select } from "@/components/ui/Select/Select"

interface Props {
  query: string
  onQuery: (q: string) => void
  placeholder: string
  filter?: string
  onFilter?: (filter: string) => void
  filterOptions?: { value: string; label: string }[]
  createLabel?: string
  onCreate?: () => void
}

/** Busca, filtro e criação acima de uma lista do enriquecimento. */
export const ListFilters: React.FC<Props> = ({
  query,
  onQuery,
  placeholder,
  filter,
  onFilter,
  filterOptions,
  createLabel,
  onCreate,
}) => {
  const { t } = useTranslation("enrichment")
  return (
    <div className="flex flex-wrap items-end gap-3">
      <div className="w-full max-w-64">
        <Input
          type="search"
          label={t("sources.table.search")}
          value={query}
          onChange={(e) => onQuery(e.target.value)}
          placeholder={placeholder}
        />
      </div>
      {filterOptions && onFilter ? (
        <div className="w-full max-w-56">
          <Select
            label={t("sources.table.filter")}
            value={filter}
            onValueChange={(v) => onFilter(String(v))}
            options={filterOptions}
            size="sm"
          />
        </div>
      ) : null}
      {/* A ação primária do cabeçalho é estável ("Nova política"), então criar
          fonte ou tabela precisa de um botão AQUI, onde o contexto já é esse. */}
      {onCreate ? (
        <div className="sm:ml-auto">
          <Button variant="outline" size="sm" onClick={onCreate} leftIcon={<PlusIcon size={14} />}>
            {createLabel}
          </Button>
        </div>
      ) : null}
    </div>
  )
}

export default ListFilters
