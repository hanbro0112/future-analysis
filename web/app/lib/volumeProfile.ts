/**
 * 分價量：解析、合併與依價位級距分組
 *
 * 後端保存每個成交價位的累計量；級距只是前端的顯示分組，隨時可調整。
 */

/** 單一價位的累計口數：[總量, 外盤, 內盤] */
export type PriceVolume = [total: number, buy: number, sell: number];

/** 價位（字串）-> 累計口數 */
export type VolumeProfile = Record<string, PriceVolume>;

/** 一個價位級距（含下緣、不含上緣） */
export interface VolumeBucket {
  low: number;
  high: number;
  total: number;
  buy: number;
  sell: number;
}

/** 級距百分比（相對基準價）的可調範圍 */
export const BUCKET_PCT = { min: 0.05, max: 0.5, step: 0.05, default: 0.1 } as const;

/** 浮點誤差容許值，避免剛好落在級距下緣的價位被分到下一格 */
const EPSILON = 1e-9;

/** 一個交易時段的分價量識別鍵，date 為 YYYY-MM-DD */
export const profileKey = (date: string, marketType: 'regular' | 'after_hours'): string =>
  `${date}|${marketType}`;

const isPriceVolume = (value: unknown): value is PriceVolume =>
  Array.isArray(value) && value.length === 3 && value.every((v) => typeof v === 'number');

/** 驗證文件或訊息內的分價量，格式不符的價位略過 */
export function parseVolumeProfile(raw: unknown): VolumeProfile {
  if (typeof raw !== 'object' || raw === null) return {};
  return Object.fromEntries(
    Object.entries(raw).filter(
      (entry): entry is [string, PriceVolume] => Number.isFinite(Number(entry[0])) && isPriceVolume(entry[1])
    )
  );
}

/**
 * 合併兩份分價量。值是累計量、只會增加，同一價位取總量較大者即為較新的資料，
 * 因此 Firestore 與 WebSocket 不論到達順序都會得到一致結果。沒有任何更新時回傳原物件。
 */
export function mergeVolumeProfile(current: VolumeProfile, incoming: VolumeProfile): VolumeProfile {
  const updates = Object.entries(incoming).filter(([price, volume]) => volume[0] > (current[price]?.[0] ?? 0));
  return updates.length === 0 ? current : { ...current, ...Object.fromEntries(updates) };
}

/**
 * 以基準價為起點、基準價的 bucketPct% 為級距向上下展開分組（依價格由低到高）
 */
export function bucketVolumeProfile(
  profile: VolumeProfile,
  referencePrice: number,
  bucketPct: number
): VolumeBucket[] {
  const size = (referencePrice * bucketPct) / 100;
  if (!(size > 0)) return [];

  const buckets = new Map<number, VolumeBucket>();
  for (const [price, [total, buy, sell]] of Object.entries(profile)) {
    const index = Math.floor((Number(price) - referencePrice) / size + EPSILON);
    const previous = buckets.get(index) ?? {
      low: referencePrice + index * size,
      high: referencePrice + (index + 1) * size,
      total: 0,
      buy: 0,
      sell: 0,
    };
    buckets.set(index, {
      ...previous,
      total: previous.total + total,
      buy: previous.buy + buy,
      sell: previous.sell + sell,
    });
  }

  return [...buckets.values()].sort((a, b) => a.low - b.low);
}
