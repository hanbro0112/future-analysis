/**
 * 分鐘走勢圖的價格 Y 軸計算
 */

export interface PriceAxis {
  /** Y 軸顯示範圍 */
  domain: [number, number];
  /** Y 軸刻度；undefined 表示由圖表依顯示範圍自動產生 */
  ticks?: number[];
}

/** 以基準價為中心，1% 為刻度間隔；刻度至少 ±1%，超出時單向擴增到整數百分比 */
const getReferenceAxis = (prices: number[], referencePrice: number): PriceAxis => {
  const onePercent = referencePrice * 0.01;
  // 沒有資料時 Math.max()/Math.min() 為無限值，因此一併帶入基準價
  const stepsAbove = Math.max(1, Math.ceil((Math.max(referencePrice, ...prices) - referencePrice) / onePercent));
  const stepsBelow = Math.max(1, Math.ceil((referencePrice - Math.min(referencePrice, ...prices)) / onePercent));

  return {
    // 顯示範圍比刻度多 0.5%
    domain: [
      referencePrice - (stepsBelow + 0.5) * onePercent,
      referencePrice + (stepsAbove + 0.5) * onePercent,
    ],
    ticks: Array.from(
      { length: stepsBelow + stepsAbove + 1 },
      (_, index) => referencePrice + (index - stepsBelow) * onePercent
    ),
  };
};

/**
 * 計算價格 Y 軸
 * - 有基準價：以基準價為中心（沒有分鐘資料時也一樣）
 * - 沒有基準價但有資料：依資料自動決定範圍
 * - 兩者皆無：回傳 null，圖表不顯示價格刻度
 * @param prices 目前盤面的所有價格
 * @param referencePrice 基準價（收盤參考價）
 */
export const computePriceAxis = (prices: number[], referencePrice?: number | null): PriceAxis | null => {
  if (referencePrice && referencePrice > 0) {
    return getReferenceAxis(prices, referencePrice);
  }

  if (prices.length === 0) {
    return null;
  }

  return {
    domain: [Math.floor(Math.min(...prices) * 0.999), Math.ceil(Math.max(...prices) * 1.001)],
  };
};
