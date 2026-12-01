export const prompts = [
  ['details', 'Tell me about this medicine'],
  ['ingredients', 'What are its active ingredients?'],
  ['warnings', 'What are the important warnings?'],
  ['cheaper', 'Show me cheaper alternatives'],
  ['alternatives', 'Find comparable products'],
  ['available', 'Which comparable product is available in my pharmacy?'],
  ['compare', 'Compare the prices of these medicines'],
]

export function assistantIntent(text) {
  if (/\b(compare|comparison)\b/i.test(text) && /\bprices?\b/i.test(text)) return 'compare'
  if (/\b(available|availability|stock(?:ed)?)\b/i.test(text)) return 'available'
  if (/\b(cheaper|lower[- ]cost|savings?)\b/i.test(text)) return 'cheaper'
  if (/\b(substitutes?|alternatives?|comparable products)\b/i.test(text)) return 'alternatives'
  if (/\b(warnings?|side effects?|risks?)\b/i.test(text)) return 'warnings'
  if (/\bingredients?\b/i.test(text)) return 'ingredients'
  if (/\b(about|information|details|uses?|prescription)\b/i.test(text)) return 'details'
  return null
}

export function assistantProductPath(key, action, other) {
  const params = new URLSearchParams({ action: ['ingredients', 'warnings'].includes(action) ? 'details' : action })
  if (other) params.set('other', other)
  return `/api/assistant/catalog/${encodeURIComponent(key)}/?${params}`
}

export function resultMessage(action, result) {
  if (result.results?.length) return ''
  if (!result.has_comparison_data) return 'This package is missing one or more attributes required for comparison.'
  if (action === 'available') return result.product.kind === 'demo'
    ? 'No matching product has simulated availability.'
    : 'No matching product has sellable stock linked in your pharmacy.'
  return 'No lower-priced match was found in the same pricing snapshot and currency.'
}

const LOCAL_REASONS = {
  missing_key: 'Gemini is off (no API key)',
  provider_rate_limit: 'Gemini is busy',
  application_rate_limit: 'Gemini limit reached for now',
  provider_timeout: 'Gemini took too long',
  provider_error: 'Gemini is unavailable',
  tool_plan_invalid: "Gemini's plan was rejected",
  tool_budget_exhausted: 'Gemini ran out of steps',
  privacy_guard: 'kept private, not sent to Gemini',
}

// Plain words for who answered a chat turn, so a pharmacist never sees internal codes.
export function engineLabel(engine, reason) {
  if (engine === 'gemini') return 'Answered with Gemini · facts checked by PharmaLink'
  const why = LOCAL_REASONS[reason]
  return why ? `Answered by PharmaLink · ${why}` : 'Answered by PharmaLink'
}
