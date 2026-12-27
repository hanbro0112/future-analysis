/**
 * 即時 K 棒訊息（WebSocket `bar`）的解析與合併
 *
 * price-analyzer 每秒推送「目前這一分鐘」與「上一分鐘」的最新 K 棒，每則都是完整的最新狀態，
 * 前端只要把這兩根覆蓋進既有資料，主圖就會每秒更新最後一根分鐘線（不產生秒級資料點）。
 */
import type { AnalysisResult, MinuteBar } from '../types/minuteData';
import { mergeMinuteBars } from './firestoreApi';
import { parseVolumeProfile, type VolumeProfile } from './volumeProfile';

/** 訊息內單一分鐘 K 棒（與 Firestore 小時文件的 `bars.{HHMM}` 同欄位） */
export interface RealtimeBarPayload {
  date: string;
  time: string;
  market_type: 'regular' | 'after_hours';
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  buy_volume: number;
  sell_volume: number;
  avg_price: number;
  tick_count: number;
  bid_total_vol?: number;
  ask_total_vol?: number;
}

/** 單一商品的即時 K 棒訊息 */
export interface RealtimeBarMessage {
  /** 發布時間（epoch 毫秒），嚴格遞增，用來丟棄亂序的舊訊息 */
  ts: number;
  code: string;
  price: number;
  underlying_price?: number;
  volume?: number;
  /** 目前這一分鐘 */
  current: RealtimeBarPayload;
  /** 上一分鐘（帶著遲到 tick 的修正），沒有時為 null */
  prev: RealtimeBarPayload | null;
  /** 最新多空分析 */
  analysis: AnalysisResult | null;
  /** 最近有成交價位的累計量（目前分鐘所屬盤別） */
  profile: VolumeProfile;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null;

const isBarPayload = (value: unknown): value is RealtimeBarPayload =>
  isRecord(value) &&
  typeof value.time === 'string' &&
  typeof value.close === 'number' &&
  (value.market_type === 'regular' || value.market_type === 'after_hours');

/**
 * 驗證並轉成 RealtimeBarMessage，格式不符回傳 null（呼叫端直接忽略該則訊息）
 */
export function parseRealtimeBarMessage(raw: unknown): RealtimeBarMessage | null {
  if (!isRecord(raw) || raw.type !== 'bar') return null;
  if (typeof raw.code !== 'string' || typeof raw.ts !== 'number') return null;
  const { current, prev } = raw;
  if (typeof raw.price !== 'number' || !isBarPayload(current)) return null;
  if (prev != null && !isBarPayload(prev)) return null;
  const prevBar: RealtimeBarPayload | null = isBarPayload(prev) ? prev : null;

  return {
    ts: raw.ts,
    code: raw.code,
    price: raw.price,
    underlying_price: typeof raw.underlying_price === 'number' ? raw.underlying_price : undefined,
    volume: typeof raw.volume === 'number' ? raw.volume : undefined,
    current,
    prev: prevBar,
    analysis: isRecord(raw.analysis) ? (raw.analysis as unknown as AnalysisResult) : null,
    profile: parseVolumeProfile(raw.profile),
  };
}

/** 訊息內的 K 棒轉成 MinuteBar */
function payloadToMinuteBar(payload: RealtimeBarPayload, code: string, analysis?: AnalysisResult): MinuteBar {
  return {
    code,
    timestamp: '',
    date: payload.date,
    time: payload.time,
    market_type: payload.market_type,
    open: payload.open,
    high: payload.high,
    low: payload.low,
    close: payload.close,
    volume: payload.volume,
    buy_volume: payload.buy_volume,
    sell_volume: payload.sell_volume,
    avg_price: payload.avg_price,
    tick_count: payload.tick_count,
    bid_total: payload.bid_total_vol ?? 0,
    ask_total: payload.ask_total_vol ?? 0,
    analysis,
  };
}

/**
 * 把即時訊息的「目前分鐘」與「上一分鐘」覆蓋進既有資料（同盤別 + time 相同者取代，新的附加）。
 *
 * - 目前分鐘帶上訊息內的最新分析；訊息沒有分析時保留既有的。
 * - 上一分鐘保留既有的分析（它在自己那一分鐘結束時已經定案），只更新價量欄位（遲到 tick 修正）。
 */
export function applyRealtimeBars(existing: MinuteBar[], message: RealtimeBarMessage): MinuteBar[] {
  const findAnalysis = (payload: RealtimeBarPayload): AnalysisResult | undefined =>
    existing.find((bar) => bar.market_type === payload.market_type && bar.time === payload.time)?.analysis;

  const incoming: MinuteBar[] = [];
  if (message.prev) {
    incoming.push(payloadToMinuteBar(message.prev, message.code, findAnalysis(message.prev)));
  }
  incoming.push(
    payloadToMinuteBar(message.current, message.code, message.analysis ?? findAnalysis(message.current))
  );

  return mergeMinuteBars(existing, incoming);
}
