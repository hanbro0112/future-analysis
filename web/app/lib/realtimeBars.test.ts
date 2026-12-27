import { applyRealtimeBars, parseRealtimeBarMessage, type RealtimeBarPayload } from './realtimeBars';
import type { AnalysisResult, MinuteBar } from '../types/minuteData';

jest.mock('firebase/firestore', () => ({
  collection: jest.fn(),
  query: jest.fn(),
  where: jest.fn(),
  orderBy: jest.fn(),
  limit: jest.fn(),
  getDocs: jest.fn(),
  getDoc: jest.fn(),
  setDoc: jest.fn(),
  doc: jest.fn(),
  onSnapshot: jest.fn(),
}));

jest.mock('./firebase', () => ({
  db: {},
}));

const analysis = (basis: number): AnalysisResult => ({
  signal: '中性',
  long_ratio: 50,
  short_ratio: 50,
  confidence: 80,
  volume_explosion_level: '正常',
  sentiment_label: '一般',
  sentiment_score: 50,
  basis,
  basis_pct: 0.1,
  volatility: 10,
});

const payload = (time: string, close: number, overrides: Partial<RealtimeBarPayload> = {}): RealtimeBarPayload => ({
  date: '2026-12-10',
  time,
  market_type: 'regular',
  open: close,
  high: close,
  low: close,
  close,
  volume: 1,
  buy_volume: 0,
  sell_volume: 0,
  avg_price: close,
  tick_count: 1,
  ...overrides,
});

const bar = (time: string, close: number, extra: Partial<MinuteBar> = {}): MinuteBar => ({
  code: 'MXFF6',
  timestamp: '',
  date: '2026-12-10',
  time,
  market_type: 'regular',
  open: close,
  high: close,
  low: close,
  close,
  volume: 1,
  buy_volume: 0,
  sell_volume: 0,
  avg_price: close,
  tick_count: 1,
  bid_total: 0,
  ask_total: 0,
  ...extra,
});

const rawMessage = (overrides: Record<string, unknown> = {}) => ({
  type: 'bar',
  ts: 1000,
  code: 'MXFF6',
  price: 23450,
  underlying_price: 23440,
  volume: 3,
  current: payload('0900', 23450),
  prev: payload('0859', 23449),
  analysis: analysis(10),
  ...overrides,
});

describe('parseRealtimeBarMessage', () => {
  it('合法訊息轉成 RealtimeBarMessage', () => {
    const message = parseRealtimeBarMessage(rawMessage());

    expect(message).toMatchObject({ ts: 1000, code: 'MXFF6', price: 23450, underlying_price: 23440, volume: 3 });
    expect(message?.current.time).toBe('0900');
    expect(message?.prev?.time).toBe('0859');
    expect(message?.analysis?.basis).toBe(10);
  });

  it('prev、analysis 為 null 時照樣可用', () => {
    const message = parseRealtimeBarMessage(rawMessage({ prev: null, analysis: null }));

    expect(message?.prev).toBeNull();
    expect(message?.analysis).toBeNull();
  });

  it.each([
    ['type 不是 bar', rawMessage({ type: 'price' })],
    ['缺 ts', rawMessage({ ts: undefined })],
    ['缺 code', rawMessage({ code: undefined })],
    ['current 缺漏', rawMessage({ current: null })],
    ['current 的 market_type 不合法', rawMessage({ current: payload('0900', 1, { market_type: 'x' as never }) })],
    ['prev 格式錯誤', rawMessage({ prev: { time: '0859' } })],
    ['不是物件', 'bar'],
  ])('%s 時回傳 null', (_name, raw) => {
    expect(parseRealtimeBarMessage(raw)).toBeNull();
  });
});

describe('applyRealtimeBars', () => {
  it('目前分鐘附加到最後，帶上訊息內的分析', () => {
    const existing = [bar('0858', 1), bar('0859', 2)];
    const message = parseRealtimeBarMessage(rawMessage())!;

    const result = applyRealtimeBars(existing, message);

    expect(result.map((b) => b.time)).toEqual(['0858', '0859', '0900']);
    expect(result[2].close).toBe(23450);
    expect(result[2].analysis?.basis).toBe(10);
  });

  it('每秒更新只覆蓋最後一根，不增加 K 棒數量', () => {
    let data = [bar('0859', 2)];
    for (const [ts, close] of [[1, 100], [2, 101], [3, 102]]) {
      data = applyRealtimeBars(data, parseRealtimeBarMessage(rawMessage({ ts, current: payload('0900', close), prev: null }))!);
    }

    expect(data.map((b) => b.time)).toEqual(['0859', '0900']);
    expect(data[1].close).toBe(102);
  });

  it('上一分鐘以訊息修正價量，但保留既有的分析', () => {
    const existing = [bar('0859', 2, { analysis: analysis(5) })];
    const message = parseRealtimeBarMessage(
      rawMessage({ prev: payload('0859', 9, { volume: 7 }), analysis: analysis(99) })
    )!;

    const result = applyRealtimeBars(existing, message);
    const prev = result.find((b) => b.time === '0859')!;

    expect(prev.close).toBe(9);
    expect(prev.volume).toBe(7);
    expect(prev.analysis?.basis).toBe(5);
  });

  it('訊息沒有分析時保留目前分鐘既有的分析', () => {
    const existing = [bar('0900', 1, { analysis: analysis(5) })];
    const message = parseRealtimeBarMessage(rawMessage({ prev: null, analysis: null }))!;

    expect(applyRealtimeBars(existing, message)[0].analysis?.basis).toBe(5);
  });

  it('夜盤跨午夜的 K 棒排在 15:00-23:59 之後，且不動到日盤', () => {
    const existing = [
      bar('0845', 1),
      bar('2359', 2, { market_type: 'after_hours' }),
    ];
    const message = parseRealtimeBarMessage(
      rawMessage({
        current: payload('0000', 3, { market_type: 'after_hours' }),
        prev: payload('2359', 2, { market_type: 'after_hours' }),
      })
    )!;

    const result = applyRealtimeBars(existing, message);

    expect(result.map((b) => `${b.market_type}:${b.time}`)).toEqual([
      'regular:0845',
      'after_hours:2359',
      'after_hours:0000',
    ]);
  });

  it('不修改傳入的既有資料', () => {
    const existing = [bar('0859', 2)];
    applyRealtimeBars(existing, parseRealtimeBarMessage(rawMessage())!);

    expect(existing).toHaveLength(1);
  });
});

describe('parseRealtimeBarMessage 分價量', () => {
  it('解析 profile，缺少時為空物件', () => {
    expect(parseRealtimeBarMessage(rawMessage({ profile: { '100': [2, 1, 1] } }))?.profile).toEqual({ '100': [2, 1, 1] });
    expect(parseRealtimeBarMessage(rawMessage())?.profile).toEqual({});
  });
});
