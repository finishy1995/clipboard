export const WEEKDAYS = ['一', '二', '三', '四', '五', '六', '日'];

export function moveDay(day, offset) {
  const date = new Date(`${day}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + offset);
  const result = date.toISOString().split('T')[0];
  return /^\d{4}-/.test(result) && result >= '0001-01-01' ? result : null;
}

export function shortDay(day) {
  return `${Number(day.slice(5, 7))}月${Number(day.slice(8, 10))}日`;
}

export function todayLabel(date = new Date()) {
  return `${date.getMonth() + 1}月${date.getDate()}日 周${'日一二三四五六'[date.getDay()]}`;
}

const DIARY_TEMPLATE = `# 日记｜{{date}} {{weekday}}
心情/能量：😊 /5｜⚡ /5

## 1. 今日事实
- #生活：{{cursor}}
- #工作：
- #其他：

## 2. 今日感受
-${" "}

## 3. 今日思考
-${" "}

## 4. 明日计划
- [ ] `;

export function diaryTemplate(date = new Date()) {
  const day = [date.getFullYear(), date.getMonth() + 1, date.getDate()].map(n => String(n).padStart(2, '0')).join('-');
  const text = DIARY_TEMPLATE.replace('{{date}}', day).replace('{{weekday}}', `周${'日一二三四五六'[date.getDay()]}`);
  return { text: text.replace('{{cursor}}', ''), cursor: text.indexOf('{{cursor}}') };
}
