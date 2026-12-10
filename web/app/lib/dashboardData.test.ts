import { generateQuoteFromMinuteData, getBarUpdateTime, toChartPoints } from './dashboardData';
import type { AnalysisResult, MinuteBar } from '../types/minuteData';

const bar = (time: string, close: number, extra: Partial<MinuteBar> = {}): MinuteBar => ({
  code: 'MXF',
  timestamp: '',
  date: '2026-12-10',
  time,
  market_type: 'regular',
  open: close - 1,
  high: close + 2,
  low: close - 3,
  close,
  volume: 10,
  buy_volume: 6,
  sell_volume: 4,
  avg_price: close,
  tick_count: 1,
  bid_total: 0,
  ask_total: 0,
  ...extra,
});

const analysis = { basis: 15 } as AnalysisResult;

describe('toChartPoints', () => {
  it('日盤帶加權指數（均價 - 期現價差），沒有分析的不帶', () => {
    const points = toChartPoints([bar('0900', 100, { analysis }), bar('0901', 101)], true);

    expect(points[0].taiex).toBe(85);
    expect(points[1].taiex).toBeUndefined();
    expect(points[0]).toMatchObject({ time: '0900', avg_price: 100, volume: 10, buy_volume: 6 });
  });

  it('includeTaiex 為 false（夜盤）時不帶加權指數', () => {
    expect(toChartPoints([bar('0900', 100, { analysis })], false)[0].taiex).toBeUndefined();
  });
});

describe('generateQuoteFromMinuteData', () => {
  it('沒有資料回傳 null', () => {
    expect(generateQuoteFromMinuteData([], 100)).toBeNull();
  });

  it('以參考價計算漲跌，最高最低與成交量取整盤', () => {
    const quote = generateQuoteFromMinuteData([bar('0900', 100), bar('0901', 110)], 100);

    expect(quote).toMatchObject({
      lastPrice: 110,
      openPrice: 100,
      highPrice: 112,
      lowPrice: 97,
      volume: 20,
      change: 10,
      changePercent: 10,
    });
  });

  it.each([[0], [null]])('參考價為 %s 時退回第一根 K 棒的開盤價，不產生 NaN', (ref) => {
    const quote = generateQuoteFromMinuteData([bar('0900', 100)], ref);

    expect(quote?.openPrice).toBe(99);
    expect(quote?.changePercent).toBeCloseTo((1 / 99) * 100);
  });
});

describe('getBarUpdateTime', () => {
  const now = new Date(2030, 0, 1);

  it('日盤使用 K 棒日期與時間', () => {
    expect(getBarUpdateTime(bar('1117', 1), now)).toEqual(new Date(2026, 11, 10, 11, 17));
  });

  it('夜盤 00:00-05:59 屬於隔天', () => {
    const updated = getBarUpdateTime(bar('0030', 1, { market_type: 'after_hours' }), now);

    expect(updated).toEqual(new Date(2026, 11, 11, 0, 30));
  });

  it('夜盤 23:59 仍是當天', () => {
    expect(getBarUpdateTime(bar('2359', 1, { market_type: 'after_hours' }), now)).toEqual(new Date(2026, 11, 10, 23, 59));
  });

  it('日期無法解析時使用現在時間', () => {
    expect(getBarUpdateTime(bar('0900', 1, { date: 'bad-date' }), now)).toBe(now);
    expect(getBarUpdateTime(bar('0900', 1, { date: '' }), now)).toBe(now);
  });
});
