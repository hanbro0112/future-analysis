import { computePriceAxis } from './priceAxis';

describe('computePriceAxis', () => {
  it('有基準價、資料在 ±1% 內：刻度為 ±1%、顯示範圍 ±1.5%', () => {
    expect(computePriceAxis([20050, 19950], 20000)).toEqual({
      domain: [19700, 20300],
      ticks: [19800, 20000, 20200],
    });
  });

  it('有基準價、資料超出 ±1%：單向擴增到整數百分比', () => {
    expect(computePriceAxis([20450, 19950], 20000)).toEqual({
      domain: [19700, 20700],
      ticks: [19800, 20000, 20200, 20400, 20600],
    });
    expect(computePriceAxis([19550, 20050], 20000)).toEqual({
      domain: [19300, 20300],
      ticks: [19400, 19600, 19800, 20000, 20200],
    });
  });

  it('有基準價、沒有分鐘資料（夜盤尚未開盤）：以基準價為中心', () => {
    expect(computePriceAxis([], 30000)).toEqual({
      domain: [29550, 30450],
      ticks: [29700, 30000, 30300],
    });
  });

  it('沒有基準價、有資料：依資料自動決定範圍', () => {
    const expected = { domain: [19980, 21021] };

    expect(computePriceAxis([20000, 21000])).toEqual(expected);
    expect(computePriceAxis([20000, 21000], null)).toEqual(expected);
    expect(computePriceAxis([20000, 21000], 0)).toEqual(expected);
  });

  it('沒有基準價也沒有資料：回傳 null，不使用固定值', () => {
    expect(computePriceAxis([])).toBeNull();
    expect(computePriceAxis([], 0)).toBeNull();
  });
});
