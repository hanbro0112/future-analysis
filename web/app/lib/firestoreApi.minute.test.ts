import {
  getMinuteData,
  getTodayMinuteData,
  getDaySessionClosePrice,
  mergeMinuteBars,
  sortMinuteBars,
} from './firestoreApi';
import type { MinuteBar } from '../types/minuteData';

const mockCollection = jest.fn((..._args: unknown[]) => 'fake-collection');
const mockQuery = jest.fn((...args: unknown[]) => ({ queryArgs: args }));
const mockWhere = jest.fn((...args: unknown[]) => ({ where: args }));
const mockOrderBy = jest.fn((...args: unknown[]) => ({ orderBy: args }));
const mockGetDocs = jest.fn();
const mockDoc = jest.fn((..._args: unknown[]) => 'fake-doc-ref');
const mockGetDoc = jest.fn();

jest.mock('firebase/firestore', () => ({
  collection: (...args: unknown[]) => mockCollection(...args),
  query: (...args: unknown[]) => mockQuery(...args),
  where: (...args: unknown[]) => mockWhere(...args),
  orderBy: (...args: unknown[]) => mockOrderBy(...args),
  limit: jest.fn(),
  getDocs: (...args: unknown[]) => mockGetDocs(...args),
  getDoc: (...args: unknown[]) => mockGetDoc(...args),
  setDoc: jest.fn(),
  doc: (...args: unknown[]) => mockDoc(...args),
  onSnapshot: jest.fn(),
}));

jest.mock('./firebase', () => ({
  db: {},
}));

const makeBar = (overrides: Partial<MinuteBar>): MinuteBar => ({
  code: 'MXF',
  timestamp: '',
  date: '2026-10-14',
  time: '0845',
  market_type: 'regular',
  open: 1,
  high: 1,
  low: 1,
  close: 1,
  volume: 1,
  buy_volume: 0,
  sell_volume: 0,
  avg_price: 1,
  tick_count: 1,
  bid_total: 0,
  ask_total: 0,
  ...overrides,
});

const makeSnapshot = (docs: Array<{ id: string; data: Record<string, unknown> }>) => ({
  forEach: (cb: (d: { id: string; data: () => Record<string, unknown> }) => void) =>
    docs.forEach((d) => cb({ id: d.id, data: () => d.data })),
});

/** 小時文件：`{ session, bars: { HHMM: {...} } }` */
const hourDoc = (
  id: string,
  session: 'D' | 'N',
  bars: Record<string, Record<string, unknown>>
) => ({ id, data: { session, bars } });

describe('sortMinuteBars / mergeMinuteBars', () => {
  it('夜盤凌晨（00:00-05:59）排在 15:00-23:59 之後，日盤在夜盤之前', () => {
    const sorted = sortMinuteBars([
      makeBar({ market_type: 'after_hours', time: '0030' }),
      makeBar({ market_type: 'after_hours', time: '1500' }),
      makeBar({ market_type: 'regular', time: '0846' }),
      makeBar({ market_type: 'after_hours', time: '2359' }),
      makeBar({ market_type: 'regular', time: '0845' }),
    ]);

    expect(sorted.map((b) => b.time)).toEqual(['0845', '0846', '1500', '2359', '0030']);
  });

  it('相同盤別與 time 的 K 棒以新資料覆蓋，新時間則附加', () => {
    const existing = [
      makeBar({ market_type: 'after_hours', time: '2358', close: 10 }),
      makeBar({ market_type: 'after_hours', time: '2359', close: 11 }),
    ];
    const incoming = [
      makeBar({ market_type: 'after_hours', time: '2359', close: 12 }),
      makeBar({ market_type: 'after_hours', time: '0000', close: 13 }),
    ];

    const merged = mergeMinuteBars(existing, incoming);

    expect(merged.map((b) => [b.time, b.close])).toEqual([
      ['2358', 10],
      ['2359', 12],
      ['0000', 13],
    ]);
  });
});

describe('getMinuteData', () => {
  beforeEach(() => {
    jest.clearAllMocks();
  });

  it('指定盤別時用 session 等值條件只讀該盤別的小時文件，不搭配 orderBy', async () => {
    mockGetDocs.mockResolvedValue(makeSnapshot([]));

    await getMinuteData('MXF', '20261014', 'regular');
    await getMinuteData('MXF', '20261014', 'after_hours');

    expect(mockCollection).toHaveBeenCalledWith({}, 'market/MXF/20261014');
    expect(mockWhere).toHaveBeenNthCalledWith(1, 'session', '==', 'D');
    expect(mockWhere).toHaveBeenNthCalledWith(2, 'session', '==', 'N');
    expect(mockOrderBy).not.toHaveBeenCalled();
  });

  it('未指定盤別時讀整個集合', async () => {
    mockGetDocs.mockResolvedValue(makeSnapshot([]));

    await getMinuteData('MXF', '20261014');

    expect(mockWhere).not.toHaveBeenCalled();
    expect(mockOrderBy).not.toHaveBeenCalled();
  });

  it('把每份小時文件內的 bars 展開成分鐘 K 棒並依時間排序', async () => {
    mockGetDocs.mockResolvedValue(
      makeSnapshot([
        // 文件順序故意打亂，結果仍要依時間排序
        hourDoc('D01', 'D', { '0945': { time: '0945', market_type: 'regular', close: 3 } }),
        hourDoc('D00', 'D', {
          '0845': { time: '0845', market_type: 'regular', close: 1 },
          '0846': { time: '0846', market_type: 'regular', close: 2 },
        }),
      ])
    );

    const result = await getMinuteData('MXF', '20261014', 'regular');

    expect(result.map((b) => [b.time, b.close])).toEqual([
      ['0845', 1],
      ['0846', 2],
      ['0945', 3],
    ]);
  });

  it('K 棒欄位缺漏時補預設值，date 取自集合日期，委買賣量對應 bid_total_vol / ask_total_vol', async () => {
    mockGetDocs.mockResolvedValue(
      makeSnapshot([
        hourDoc('D00', 'D', {
          '0845': { bid_total_vol: 10, ask_total_vol: 20, analysis: { signal: '偏多' } },
        }),
      ])
    );

    const [bar] = await getMinuteData('MXF', '20261014', 'regular');

    expect(bar).toMatchObject({
      code: 'MXF',
      date: '2026-10-14',
      time: '0845',
      market_type: 'regular',
      open: 0,
      volume: 0,
      bid_total: 10,
      ask_total: 20,
      analysis: { signal: '偏多' },
    });
  });

  it('夜盤跨午夜的 K 棒排在 15:00-23:59 之後', async () => {
    mockGetDocs.mockResolvedValue(
      makeSnapshot([
        hourDoc('N09', 'N', { '0000': { market_type: 'after_hours' } }),
        hourDoc('N08', 'N', { '2359': { market_type: 'after_hours' } }),
        hourDoc('N00', 'N', { '1500': { market_type: 'after_hours' } }),
      ])
    );

    const result = await getMinuteData('MXF', '20261014', 'after_hours');

    expect(result.map((b) => b.time)).toEqual(['1500', '2359', '0000']);
  });

  it('沒有 bars 欄位的文件（舊格式）不產生資料', async () => {
    mockGetDocs.mockResolvedValue(makeSnapshot([{ id: '0845', data: { time: '0845', close: 1 } }]));

    await expect(getMinuteData('MXF', '20261014')).resolves.toEqual([]);
  });

  it('讀取失敗時回傳空陣列', async () => {
    mockGetDocs.mockRejectedValue(new Error('network error'));

    await expect(getMinuteData('MXF', '20261014', 'regular')).resolves.toEqual([]);
  });
});

describe('getTodayMinuteData', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    jest.useFakeTimers();
  });

  afterEach(() => {
    jest.useRealTimers();
  });

  it('14:50 之後日盤與夜盤同一天，只讀一次集合再切分', async () => {
    jest.setSystemTime(new Date(2026, 9, 14, 16, 0, 0)); // 2026-10-14（週三）16:00
    mockGetDocs.mockResolvedValue(
      makeSnapshot([
        hourDoc('N00', 'N', { '1500': { time: '1500', market_type: 'after_hours' } }),
        hourDoc('D00', 'D', { '0845': { time: '0845', market_type: 'regular' } }),
      ])
    );

    const result = await getTodayMinuteData('MXF');

    expect(mockGetDocs).toHaveBeenCalledTimes(1);
    expect(mockCollection).toHaveBeenCalledWith({}, 'market/MXF/20261014');
    expect(result.map((b) => b.time)).toEqual(['0845', '1500']);
  });

  it('14:50 之前日盤用今天、夜盤用前一天，各自只讀對應盤別', async () => {
    jest.setSystemTime(new Date(2026, 9, 14, 10, 0, 0)); // 2026-10-14（週三）10:00
    mockGetDocs.mockResolvedValue(makeSnapshot([]));

    await getTodayMinuteData('MXF');

    expect(mockGetDocs).toHaveBeenCalledTimes(2);
    expect(mockCollection).toHaveBeenCalledWith({}, 'market/MXF/20261014');
    expect(mockCollection).toHaveBeenCalledWith({}, 'market/MXF/20261013');
    expect(mockWhere).toHaveBeenCalledWith('session', '==', 'D');
    expect(mockWhere).toHaveBeenCalledWith('session', '==', 'N');
  });
});

describe('getDaySessionClosePrice', () => {
  beforeEach(() => {
    jest.clearAllMocks();
  });

  const d04 = (bars: Record<string, { close: number }>) => ({
    exists: () => true,
    data: () => ({ session: 'D', bars }),
  });

  it('只讀 D04 一份文件，回傳 1344 這根的 close', async () => {
    mockGetDoc.mockResolvedValue(d04({ '1343': { close: 23400 }, '1344': { close: 23456 } }));

    await expect(getDaySessionClosePrice('MXF', '20261013')).resolves.toBe(23456);

    expect(mockDoc).toHaveBeenCalledWith({}, 'market/MXF/20261013/D04');
    expect(mockGetDoc).toHaveBeenCalledTimes(1);
  });

  it('沒有 1344（結算日 13:30 收盤）時取同一份文件的 1329', async () => {
    mockGetDoc.mockResolvedValue(d04({ '1328': { close: 23300 }, '1329': { close: 23400 } }));

    await expect(getDaySessionClosePrice('MXF', '20261013')).resolves.toBe(23400);

    expect(mockGetDoc).toHaveBeenCalledTimes(1);
  });

  it('D04 不存在（小時文件上線前的日期）時改讀舊格式的 1344', async () => {
    mockGetDoc
      .mockResolvedValueOnce({ exists: () => false })
      .mockResolvedValueOnce({ exists: () => true, data: () => ({ close: 23456 }) });

    await expect(getDaySessionClosePrice('MXF', '20261013')).resolves.toBe(23456);

    expect(mockDoc).toHaveBeenNthCalledWith(1, {}, 'market/MXF/20261013/D04');
    expect(mockDoc).toHaveBeenNthCalledWith(2, {}, 'market/MXF/20261013/1344');
  });

  it('舊格式 1344 不存在（結算日）時改取 1329', async () => {
    mockGetDoc
      .mockResolvedValueOnce({ exists: () => false })
      .mockResolvedValueOnce({ exists: () => false })
      .mockResolvedValueOnce({ exists: () => true, data: () => ({ close: 23400 }) });

    await expect(getDaySessionClosePrice('MXF', '20261013')).resolves.toBe(23400);

    expect(mockDoc).toHaveBeenNthCalledWith(3, {}, 'market/MXF/20261013/1329');
  });

  it('D04 讀取失敗時退回舊格式', async () => {
    mockGetDoc
      .mockRejectedValueOnce(new Error('network error'))
      .mockResolvedValueOnce({ exists: () => true, data: () => ({ close: 23456 }) });

    await expect(getDaySessionClosePrice('MXF', '20261013')).resolves.toBe(23456);
  });

  it('都讀不到時回傳 null', async () => {
    mockGetDoc.mockResolvedValue({ exists: () => false });

    await expect(getDaySessionClosePrice('MXF', '20261013')).resolves.toBeNull();
    expect(mockGetDoc).toHaveBeenCalledTimes(3); // D04 + 舊格式 1344 + 1329
  });
});
