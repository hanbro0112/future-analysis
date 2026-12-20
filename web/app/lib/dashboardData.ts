/**
 * 首頁資料轉換（純函式）：K 棒 -> 走勢圖資料點、報價摘要、最新分析時間
 */
import type { MinuteBar, MinuteChartPoint } from '../types/minuteData';
import type { TaifexQuote } from '../types/futures';
import { normalizeTime } from './minuteChartData';

/**
 * K 棒轉成走勢圖資料點
 * @param includeTaiex 是否帶上加權指數（由期現價差推算，僅日盤有意義）
 */
export function toChartPoints(bars: MinuteBar[], includeTaiex: boolean): MinuteChartPoint[] {
  return bars.map((bar) => ({
    time: bar.time,
    avg_price: bar.avg_price,
    high: bar.high,
    low: bar.low,
    volume: bar.volume,
    buy_volume: bar.buy_volume,
    sell_volume: bar.sell_volume,
    taiex: includeTaiex && bar.analysis?.basis != null ? bar.avg_price - bar.analysis.basis : undefined,
  }));
}

/**
 * K 棒對應的實際時間：夜盤 00:00-05:59 的 K 棒屬於隔天；日期或時間無法解析時用現在時間
 */
export function getBarUpdateTime(bar: MinuteBar, now: Date = new Date()): Date {
  if (!bar.date || !bar.time) return now;

  const [year, month, day] = bar.date.split('-').map(Number);
  const [hour, minute] = normalizeTime(bar.time).split(':').map(Number);
  const updateTime = new Date(year, month - 1, day, hour, minute);
  if (Number.isNaN(updateTime.getTime())) return now;

  if (bar.market_type === 'after_hours' && hour >= 0 && hour < 6) {
    updateTime.setDate(updateTime.getDate() + 1);
  }
  return updateTime;
}

/**
 * 從當前盤別的分鐘資料產生報價摘要
 * @param refPrice 漲跌基準價；沒有（0 或 null）時退回第一根 K 棒的開盤價
 * @returns 沒有資料時回傳 null
 */
export function generateQuoteFromMinuteData(
  data: MinuteBar[],
  refPrice: number | null,
  now: Date = new Date()
): TaifexQuote | null {
  if (data.length === 0) return null;

  const basePrice = refPrice && refPrice > 0 ? refPrice : data[0].open;
  const lastBar = data[data.length - 1];
  const lastPrice = lastBar.close;
  const change = lastPrice - basePrice;

  return {
    symbol: 'MXF',
    name: '台指期',
    lastPrice,
    openPrice: basePrice,
    highPrice: Math.max(...data.map((bar) => bar.high)),
    lowPrice: Math.min(...data.map((bar) => bar.low)),
    volume: data.reduce((sum, bar) => sum + bar.volume, 0),
    change,
    changePercent: basePrice > 0 ? (change / basePrice) * 100 : 0,
    updateTime: getBarUpdateTime(lastBar, now),
  };
}
