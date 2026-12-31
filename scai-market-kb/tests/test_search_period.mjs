import test from 'node:test'
import assert from 'node:assert/strict'
import { toSearchPeriod } from '../app/web/search-period.mjs'

test('same day maps to Shanghai midnight and exclusive next-day boundary', () => {
  const period = toSearchPeriod('2026-12-16', '2026-12-16')
  assert.deepEqual(period, {
    from: '2026-12-16T00:00:00+08:00',
    to: '2026-12-17T00:00:00+08:00',
  })
  const from = Date.parse(period.from)
  const to = Date.parse(period.to)
  assert.equal(to - from, 24 * 60 * 60 * 1000)
  // 当天第一刻与最后一刻包含，次日零点排除。
  assert.ok(Date.parse('2026-12-16T00:00:00+08:00') >= from)
  assert.ok(Date.parse('2026-12-16T23:59:59.999+08:00') < to)
  assert.ok(!(Date.parse('2026-12-17T00:00:00+08:00') < to))
  assert.ok(Date.parse('2026-12-15T23:59:59.999+08:00') < from)
})

test('handles cross-month, cross-year and leap-day calendars deterministically', () => {
  assert.deepEqual(toSearchPeriod('2026-01-31', '2026-01-31'), {
    from: '2026-01-31T00:00:00+08:00', to: '2026-02-01T00:00:00+08:00',
  })
  assert.deepEqual(toSearchPeriod('2026-01-31', '2026-02-02'), {
    from: '2026-01-31T00:00:00+08:00', to: '2026-02-03T00:00:00+08:00',
  })
  assert.deepEqual(toSearchPeriod('2026-12-31', '2026-12-31'), {
    from: '2026-12-31T00:00:00+08:00', to: '2027-01-01T00:00:00+08:00',
  })
  assert.deepEqual(toSearchPeriod('2028-02-28', '2028-02-29'), {
    from: '2028-02-28T00:00:00+08:00', to: '2028-03-01T00:00:00+08:00',
  })
  assert.deepEqual(toSearchPeriod('2028-02-29', '2028-02-29'), {
    from: '2028-02-29T00:00:00+08:00', to: '2028-03-01T00:00:00+08:00',
  })
})

test('omits empty endpoints and validates ranges and calendar dates', () => {
  assert.deepEqual(toSearchPeriod('', ''), {})
  assert.deepEqual(toSearchPeriod('  ', undefined), {})
  assert.deepEqual(toSearchPeriod('2026-12-16', ''), { from: '2026-12-16T00:00:00+08:00' })
  assert.deepEqual(toSearchPeriod('', '2026-12-16'), { to: '2026-12-17T00:00:00+08:00' })
  assert.throws(() => toSearchPeriod('2026-12-17', '2026-12-16'), /开始日期不能晚于结束日期/)
  assert.throws(() => toSearchPeriod('2026-02-29', ''), /有效的日历日期/)
  assert.throws(() => toSearchPeriod('2026-02-30', ''), /有效的日历日期/)
  assert.throws(() => toSearchPeriod('2026-13-01', ''), /有效的日历日期/)
  assert.throws(() => toSearchPeriod('2026/12/16', ''), /YYYY-MM-DD/)
  assert.throws(() => toSearchPeriod('2026-12-16T00:00:00+08:00', ''), /YYYY-MM-DD/)
})
