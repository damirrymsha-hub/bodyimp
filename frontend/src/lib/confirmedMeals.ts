import { readStored, writeStored } from './storage'
import type { FinalNutrition } from '../components/AnalysisResultCard'

interface Entry { description: string; meal: FinalNutrition }

function validMeal(value: unknown): value is FinalNutrition {
  if (!value || typeof value !== 'object') return false
  const data = value as Record<string, unknown>
  return typeof data.name === 'string' && data.name.trim().length > 0 &&
    [data.calories, data.protein_g, data.fat_g, data.carbs_g]
      .every(n => typeof n === 'number' && Number.isFinite(n) && n >= 0)
}

// Сохраняем на устройстве только подтверждённые значения, отдельно для каждого аккаунта.
function storageKey(telegramId: number) {
  return `bodyimp:confirmed-text:v1:${telegramId}`
}

function read(telegramId: number): Entry[] {
  try {
    const stored = JSON.parse(readStored(storageKey(telegramId)) || '[]')
    return Array.isArray(stored)
      ? stored.filter(entry => typeof entry?.description === 'string' && validMeal(entry.meal))
      : []
  } catch {
    return []
  }
}

function normalize(description: string) {
  return description.trim().toLowerCase().replace(/\s+/g, ' ')
}

export function confirmedMeal(telegramId: number, description: string) {
  const found = read(telegramId).find(entry => entry.description === normalize(description))
  return found ? { ...found.meal, method: 'history' } : undefined
}

export function rememberMeal(telegramId: number, text: string, value: FinalNutrition) {
  const description = normalize(text)
  if (!validMeal(value) || !description) return
  const previous = read(telegramId).filter(entry => entry.description !== description)
  writeStored(storageKey(telegramId), JSON.stringify([{ description, meal: value }, ...previous].slice(0, 40)))
}
