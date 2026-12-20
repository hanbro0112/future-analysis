import {
  DAY_TIME_RANGE,
  NIGHT_TIME_RANGE,
  buildChartRows,
  buildGradientStops,
  getAverageVolume,
  getVolumeColor,
  isFlatLine,
  normalizeTime,
} from './minuteChartData';
import type { MinuteChartPoint } from '../types/minuteData';

const point = (time: string, avg: number, volume = 100, extra: Partial<MinuteChartPoint> = {}): MinuteChartPoint => ({
  time,
  avg_price: avg,
  high: avg + 1,
  low: avg - 1,
  volume,
  buy_volume: 0,
  sell_volume: 0,
  ...extra,
});

describe('時間範圍', () => {
  it('日盤 08:45-13:45 共 301 分鐘', () => {
    expect(DAY_TIME_RANGE).toHaveLength(301);
    expect(DAY_TIME_RANGE[0]).toBe('08:45');
    expect(DAY_TIME_RANGE[DAY_TIME_RANGE.length - 1]).toBe('13:45');
  });

  it('夜盤 15:00-05:00 共 841 分鐘，23:59 之後接 00:00', () => {
    expect(NIGHT_TIME_RANGE).toHaveLength(841);
    expect(NIGHT_TIME_RANGE[0]).toBe('15:00');
    expect(NIGHT_TIME_RANGE[NIGHT_TIME_RANGE.indexOf('23:59') + 1]).toBe('00:00');
    expect(NIGHT_TIME_RANGE[NIGHT_TIME_RANGE.length - 1]).toBe('05:00');
  });
});

describe('normalizeTime', () => {
  it.each([
    ['0845', '08:45'],
    ['845', '08:45'],
    ['08:45', '08:45'],
    ['2359', '23:59'],
  ])('%s -> %s', (input, expected) => {
    expect(normalizeTime(input)).toBe(expected);
  });
});

describe('getVolumeColor', () => {
  it('量縮為灰藍、爆量為深紅，區間內為 rgb 漸變', () => {
    expect(getVolumeColor(0.5)).toBe('#94a3b8');
    expect(getVolumeColor(5)).toBe('#991b1b');
    expect(getVolumeColor(1)).toMatch(/^rgb\(\d+, \d+, \d+\)$/);
    expect(getVolumeColor(2)).toMatch(/^rgb\(\d+, \d+, \d+\)$/);
    expect(getVolumeColor(3)).toMatch(/^rgb\(\d+, \d+, \d+\)$/);
  });
});

describe('buildChartRows', () => {
  it('對齊固定時間範圍，沒資料的分鐘為 null', () => {
    const rows = buildChartRows([point('0845', 100), point('0847', 102)], DAY_TIME_RANGE);

    expect(rows).toHaveLength(DAY_TIME_RANGE.length);
    expect(rows[0].avg_price).toBe(100);
    expect(rows[1].avg_price).toBeNull();
    expect(rows[2].avg_price).toBe(102);
  });

  it('盤前 08:45-08:59 不顯示加權指數', () => {
    const rows = buildChartRows(
      [point('08:50', 100, 100, { taiex: 99 }), point('09:00', 101, 100, { taiex: 100 })],
      DAY_TIME_RANGE
    );

    expect(rows.find(r => r.time === '08:50')?.taiex).toBeUndefined();
    expect(rows.find(r => r.time === '09:00')?.taiex).toBe(100);
  });

  it('同樣長度的資料，最後一根 K 棒變動後重算結果會跟著變（每秒更新最後一根）', () => {
    const before = buildChartRows([point('0845', 100), point('0846', 101, 50)], DAY_TIME_RANGE);
    const after = buildChartRows([point('0845', 100), point('0846', 105, 400)], DAY_TIME_RANGE);

    expect(before[1].avg_price).toBe(101);
    expect(after[1].avg_price).toBe(105);
    expect(after[1].volume).toBe(400);
    expect(after[1].color).not.toBe(before[1].color);
  });

  it('getAverageVolume 沒資料時回傳 1000', () => {
    expect(getAverageVolume([])).toBe(1000);
    expect(getAverageVolume([point('0845', 1, 10), point('0846', 1, 30)])).toBe(20);
  });
});

describe('buildGradientStops', () => {
  it('offset 以第一個到最後一個有資料的點為 0-1，且頭尾都有色標', () => {
    const rows = buildChartRows(
      [point('0850', 100, 10), point('0851', 101, 100), point('0852', 102, 400)],
      DAY_TIME_RANGE
    );

    const stops = buildGradientStops(rows);

    expect(stops[0].offset).toBe(0);
    expect(stops[stops.length - 1].offset).toBe(1);
    expect(stops).toHaveLength(3);
    stops.forEach(stop => expect(stop.offset).toBeGreaterThanOrEqual(0));
  });

  it('中間有空檔時以列索引換算 offset', () => {
    const rows = buildChartRows([point('0845', 100), point('0849', 101)], DAY_TIME_RANGE);

    const stops = buildGradientStops(rows);

    expect(stops.map(s => s.offset)).toEqual([0, 1]);
  });

  it('連續同色只保留頭尾，數百個點的色標數量遠小於點數', () => {
    const points = Array.from({ length: 200 }, (_, i) => {
      const minute = 8 * 60 + 45 + i;
      const time = `${String(Math.floor(minute / 60)).padStart(2, '0')}:${String(minute % 60).padStart(2, '0')}`;
      return point(time, 100 + i, 100); // 成交量全部相同 -> 顏色全部相同
    });

    const stops = buildGradientStops(buildChartRows(points, DAY_TIME_RANGE));

    expect(stops).toHaveLength(2);
    expect(stops[0].offset).toBe(0);
    expect(stops[1].offset).toBe(1);
  });

  it('少於兩個點回傳空陣列', () => {
    expect(buildGradientStops(buildChartRows([], DAY_TIME_RANGE))).toEqual([]);
    expect(buildGradientStops(buildChartRows([point('0845', 100)], DAY_TIME_RANGE))).toEqual([]);
  });
});

describe('isFlatLine', () => {
  it('所有點價格相同為水平線', () => {
    expect(isFlatLine(buildChartRows([point('0845', 100), point('0846', 100)], DAY_TIME_RANGE))).toBe(true);
    expect(isFlatLine(buildChartRows([point('0845', 100), point('0846', 101)], DAY_TIME_RANGE))).toBe(false);
  });
});
