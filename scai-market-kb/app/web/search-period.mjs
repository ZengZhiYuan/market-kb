// 搜索日期筛选统一按中国标准时间（UTC+8）的日历日计算，不受浏览器本地时区影响。
const DATE = /^(\d{4})-(\d{2})-(\d{2})$/
const OFFSET = '+08:00'

function parseDate(value, label) {
  const text = String(value ?? '').trim()
  if (!text) return null
  const match = DATE.exec(text)
  if (!match) throw new Error(`${label}格式无效，请使用 YYYY-MM-DD。`)
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  const date = new Date(Date.UTC(year, month - 1, day))
  if (date.getUTCFullYear() !== year || date.getUTCMonth() !== month - 1 || date.getUTCDate() !== day) {
    throw new Error(`${label}不是有效的日历日期。`)
  }
  return date
}

function formatShanghaiCalendar(date) {
  const year = String(date.getUTCFullYear()).padStart(4, '0')
  const month = String(date.getUTCMonth() + 1).padStart(2, '0')
  const day = String(date.getUTCDate()).padStart(2, '0')
  return `${year}-${month}-${day}T00:00:00${OFFSET}`
}

function nextCalendarDay(date) {
  return new Date(date.getTime() + 24 * 60 * 60 * 1000)
}

export function toSearchPeriod(startDate, endDate) {
  const start = parseDate(startDate, '开始日期')
  const end = parseDate(endDate, '结束日期')
  if (start && end && start.getTime() > end.getTime()) throw new Error('开始日期不能晚于结束日期。')
  const period = {}
  if (start) period.from = formatShanghaiCalendar(start)
  if (end) period.to = formatShanghaiCalendar(nextCalendarDay(end))
  return period
}
