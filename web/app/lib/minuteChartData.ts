/**
 * 分鐘走勢圖的資料整理（純函式，不依賴 React／Recharts，方便測試）
 *
 * 主圖維持「一分鐘一個點」的類別 X 軸；每秒只有最後（正在成形）那一分鐘的數值會變，
 * 所以資料每次都從最新的 K 棒陣列整批重算即可（約 1000 點，不到 1 ms），
 * 不需要依「資料長度有沒有變」做快取，否則同一根 K 棒每秒的價量變動會被誤判為沒變而不重繪。
 */
import type { MinuteChartPoint } from '../types/minuteData';

/** 日盤 08:45-13:45 的每一分鐘 */
export const DAY_TIME_RANGE: string[] = buildTimeRange(8 * 60 + 45, 13 * 60 + 45);

/** 夜盤 15:00-05:00（跨日）的每一分鐘 */
export const NIGHT_TIME_RANGE: string[] = buildTimeRange(15 * 60, 29 * 60);

/** 產生 [startMinute, endMinute] 之間每分鐘的 'HH:mm'，超過 24 小時的部分回捲（夜盤跨日） */
function buildTimeRange(startMinute: number, endMinute: number): string[] {
  const times: string[] = [];
  for (let minute = startMinute; minute <= endMinute; minute++) {
    const wrapped = minute % (24 * 60);
    const hh = String(Math.floor(wrapped / 60)).padStart(2, '0');
    const mm = String(wrapped % 60).padStart(2, '0');
    times.push(`${hh}:${mm}`);
  }
  return times;
}

/** 'HHMM' / 'HMM' 轉成 'HH:mm'，已經是 'HH:mm' 則原樣回傳 */
export function normalizeTime(time: string): string {
  if (time.includes(':')) return time;
  if (time.length === 4) return `${time.slice(0, 2)}:${time.slice(2)}`;
  if (time.length === 3) return `0${time.slice(0, 1)}:${time.slice(1)}`;
  return time;
}

/**
 * 根據成交量比例（該分鐘成交量 / 平均成交量）決定線條顏色
 * 灰藍 → 藍 → 紫 → 橙 → 紅 → 深紅
 */
export function getVolumeColor(volumeRatio: number): string {
  // < 0.8: 淺灰藍（量縮）
  if (volumeRatio < 0.8) {
    return '#94a3b8'; // slate-400
  }
  // 0.8 - 1.2: 灰藍 → 藍色（正常）
  if (volumeRatio < 1.2) {
    const t = (volumeRatio - 0.8) / 0.4;
    return `rgb(${Math.floor(148 - t * 89)}, ${Math.floor(163 - t * 33)}, ${Math.floor(184 + t * 62)})`;
  }
  // 1.2 - 1.8: 藍色 → 紫藍色（小放量）
  if (volumeRatio < 1.8) {
    const t = (volumeRatio - 1.2) / 0.6;
    return `rgb(${Math.floor(59 + t * 80)}, ${Math.floor(130 - t * 38)}, 246)`;
  }
  // 1.8 - 2.5: 紫藍色 → 橙紅色（放量）
  if (volumeRatio < 2.5) {
    const t = (volumeRatio - 1.8) / 0.7;
    return `rgb(${Math.floor(139 + t * 110)}, ${Math.floor(92 + t * 23)}, ${Math.floor(246 - t * 224)})`;
  }
  // 2.5 - 3.5: 橙紅色 → 紅色（爆量）
  if (volumeRatio < 3.5) {
    const t = volumeRatio - 2.5;
    return `rgb(${Math.floor(249 - t * 10)}, ${Math.floor(115 - t * 47)}, ${Math.floor(22 + t * 46)})`;
  }
  // > 3.5: 深紅色（嚴重爆量）
  return '#991b1b'; // red-800
}

/** 圖表的一列：固定時間範圍內的每一分鐘，沒有資料的分鐘數值為 null */
export interface MinuteChartRow {
  time: string;
  avg_price: number | null;
  high: number | null;
  low: number | null;
  volume: number;
  buy_volume: number;
  sell_volume: number;
  taiex?: number;
  /** 該分鐘依成交量決定的線條顏色 */
  color: string;
}

/** 沒有資料的分鐘使用的預設顏色 */
const EMPTY_ROW_COLOR = '#3b82f6';

/** 平均成交量；沒有資料時回傳 1000 避免除以 0 */
export function getAverageVolume(points: MinuteChartPoint[]): number {
  if (points.length === 0) return 1000;
  return points.reduce((sum, point) => sum + point.volume, 0) / points.length;
}

/**
 * 把 K 棒資料對齊到固定的時間範圍，每個時間一列。
 * 盤前 08:45-08:59 不顯示加權指數。
 */
export function buildChartRows(points: MinuteChartPoint[], timeRange: string[]): MinuteChartRow[] {
  const byTime = new Map<string, MinuteChartPoint>();
  for (const point of points) {
    byTime.set(normalizeTime(point.time), point);
  }
  const avgVolume = getAverageVolume(points);

  return timeRange.map((time) => {
    const point = byTime.get(time);
    if (!point) {
      return {
        time,
        avg_price: null,
        high: null,
        low: null,
        volume: 0,
        buy_volume: 0,
        sell_volume: 0,
        color: EMPTY_ROW_COLOR,
      };
    }

    const isPreMarket = time.startsWith('08:');
    return {
      time,
      avg_price: point.avg_price,
      high: point.high,
      low: point.low,
      volume: point.volume,
      buy_volume: point.buy_volume,
      sell_volume: point.sell_volume,
      taiex: isPreMarket ? undefined : point.taiex,
      color: getVolumeColor(point.volume / avgVolume),
    };
  });
}

/** 漸層的一個色標：offset 為 0-1，相對於平均價線第一個點到最後一個點 */
export interface GradientStop {
  offset: number;
  color: string;
}

/**
 * 平均價線的漸層色標：每個有資料的分鐘一個色標，線條顏色在相鄰分鐘之間平滑過渡，
 * 整條線只需要一個 `<Line>`（取代過去每段顏色一條 `<Line>`、數百個 SVG path 的做法）。
 *
 * 漸層以線條本身的範圍（第一個到最後一個有資料的點）為基準，所以 offset 以「列的索引」換算；
 * 連續相同顏色的色標會合併。少於兩個點時線條畫不出來，回傳空陣列。
 */
export function buildGradientStops(rows: MinuteChartRow[]): GradientStop[] {
  const indexes: number[] = [];
  rows.forEach((row, index) => {
    if (row.avg_price !== null) indexes.push(index);
  });
  if (indexes.length < 2) return [];

  const first = indexes[0];
  const span = indexes[indexes.length - 1] - first;
  const stops: GradientStop[] = [];

  indexes.forEach((rowIndex, position) => {
    const color = rows[rowIndex].color;
    const previousColor = position > 0 ? rows[indexes[position - 1]].color : null;
    const nextColor = position < indexes.length - 1 ? rows[indexes[position + 1]].color : null;
    // 同色連續區段只保留頭尾：中間的色標拿掉不影響漸層（顏色在頭尾之間本來就不變），
    // 但頭尾都要留，否則顏色會從更早的色標就開始過渡，看起來與實際成交量對不上
    const isMiddleOfRun = previousColor === color && nextColor === color;
    if (isMiddleOfRun) return;
    stops.push({ offset: (rowIndex - first) / span, color });
  });

  return stops;
}

/**
 * 平均價線是否完全水平（所有有資料的點價格相同）。
 * SVG 漸層預設以線條的外框為基準，外框高度為 0 的水平線不會被畫出來，這種情況要改用單色。
 */
export function isFlatLine(rows: MinuteChartRow[]): boolean {
  let min = Infinity;
  let max = -Infinity;
  for (const row of rows) {
    if (row.avg_price === null) continue;
    min = Math.min(min, row.avg_price);
    max = Math.max(max, row.avg_price);
  }
  return min === max;
}
