import { describe, expect, it } from 'vitest'
import { confirmedMeal, rememberMeal } from './confirmedMeals'

const meal = { name: 'Каша', calories: 205, protein_g: 5, fat_g: 4, carbs_g: 37 }

describe('Повтор подтверждённого описания', () => {
  it('учитывает правку и сохраняет порцию и принадлежность аккаунту', () => {
    rememberMeal(10, 'Каша 200 г', meal)
    rememberMeal(10, 'Каша 200 г', { ...meal, calories: 230 })
    expect(confirmedMeal(10, ' каша   200 г ')).toEqual({ ...meal, calories: 230, method: 'history' })
    expect(confirmedMeal(10, 'каша 300 г')).toBeUndefined()
    expect(confirmedMeal(11, 'каша 200 г')).toBeUndefined()
  })

  it('пропускает повреждённые записи', () => {
    window.localStorage.setItem('bodyimp:confirmed-text:v1:12', '[null,{"description":"test","meal":{}}]')
    expect(confirmedMeal(12, 'test')).toBeUndefined()
  })
})
