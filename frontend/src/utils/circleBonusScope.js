function code(value) {
  return String(value || '').trim().toUpperCase()
}

export function bonusDownloadChoices(item, variantRjcode) {
  const bonuses = item?.bonus_download_options || item?.bonus_works || []
  const selected = code(variantRjcode)
  if (!selected) return { items: [], alternate: false }
  const variants = [...(item?.edition_variants || []), item?.owned_variant, item?.bundle_covered_variant]
  const language = code(variants.find(variant => code(variant?.rjcode) === selected && variant.lang)?.lang)
  const current = bonuses.filter(bonus => code(bonus.bonus_parent_rjcode) === selected
    || (language && code(bonus.bonus_parent_language) === language)
    || bonus.shared_original_bonus === true)
  if (current.length) return { items: current, alternate: false }
  const linked = bonuses.filter(bonus => code(bonus.bonus_parent_rjcode))
  return { items: linked, alternate: true }
}
