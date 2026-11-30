// 资产信息缺口:后端按数据实时推导(backend/app/modules/assets/completeness.py),
// 不能手动打/消,数据补齐后自动消失。这里只管文案。
export type AssetIssue = 'owner_unbound' | 'type_missing'

export const ISSUE_META: Record<AssetIssue, { label: string; hint: string }> = {
  owner_unbound: {
    label: '使用人未绑定',
    hint: '在用,但没绑定飞书账号的使用人。用「转移」指给对应员工即可消除。',
  },
  type_missing: {
    label: '类型未设置',
    hint: '还没有资产类型。编辑资产选好类型即可消除。',
  },
}

export const ISSUE_FILTER_OPTIONS: { value: 'any' | AssetIssue; label: string }[] = [
  { value: 'any', label: '信息不全(全部)' },
  { value: 'owner_unbound', label: ISSUE_META.owner_unbound.label },
  { value: 'type_missing', label: ISSUE_META.type_missing.label },
]

export interface ImportWarning {
  asset_code: string
  brand_model: string | null
  messages: string[]
}

export interface ImportSummary {
  total: number
  created: number
  updated: number
  incomplete: number
  warnings: ImportWarning[]
}
