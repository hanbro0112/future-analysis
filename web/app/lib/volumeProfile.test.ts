import { bucketVolumeProfile, mergeVolumeProfile, parseVolumeProfile, type VolumeProfile } from './volumeProfile';

describe('parseVolumeProfile', () => {
  it('略過格式不符的價位', () => {
    expect(parseVolumeProfile({ '100': [3, 2, 1], '101': [1], abc: [1, 1, 0] })).toEqual({ '100': [3, 2, 1] });
    expect(parseVolumeProfile(undefined)).toEqual({});
  });
});

describe('mergeVolumeProfile', () => {
  const current: VolumeProfile = { '100': [5, 3, 2] };

  it('同一價位取累計量較大者，新價位附加', () => {
    expect(mergeVolumeProfile(current, { '100': [8, 6, 2], '101': [1, 1, 0] })).toEqual({
      '100': [8, 6, 2],
      '101': [1, 1, 0],
    });
  });

  it('沒有更新（舊資料晚到）時回傳原物件', () => {
    expect(mergeVolumeProfile(current, { '100': [4, 2, 2] })).toBe(current);
  });
});

describe('bucketVolumeProfile', () => {
  it('以基準價為起點向上下分組', () => {
    // 基準 20000、0.1% = 20 點
    const buckets = bucketVolumeProfile(
      { '19999': [1, 0, 1], '20000': [2, 2, 0], '20019': [3, 1, 2], '20020': [4, 4, 0] },
      20000,
      0.1
    );

    expect(buckets).toEqual([
      { low: 19980, high: 20000, total: 1, buy: 0, sell: 1 },
      { low: 20000, high: 20020, total: 5, buy: 3, sell: 2 },
      { low: 20020, high: 20040, total: 4, buy: 4, sell: 0 },
    ]);
  });

  it('沒有基準價時不分組', () => {
    expect(bucketVolumeProfile({ '100': [1, 1, 0] }, 0, 0.1)).toEqual([]);
  });
});
