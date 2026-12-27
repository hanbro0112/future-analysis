/**
 * Firestore 資料存取層
 * 讀取分鐘級期貨資料與每日分析
 */
import { collection, query, where, orderBy, limit, getDocs, doc, getDoc, setDoc, onSnapshot, Unsubscribe } from 'firebase/firestore';
import type { DocumentData } from 'firebase/firestore';
import { db } from './firebase';
import { getLastTradingDay } from './tradingCalendar';
import { getDaySessionDateKey, getNightSessionDateKey, toCompactDateKey } from './marketSession';
import type { MinuteBar } from '../types/minuteData';
import { parseVolumeProfile, type VolumeProfile } from './volumeProfile';
import type { PttPush, PttSession } from '../types/pttChat';

// 交易日判斷（含國定假日）集中在 tradingCalendar，這裡轉出以維持既有匯入路徑
export { getLastTradingDay };

type MarketType = 'regular' | 'after_hours';

/** 日盤最後一根 K 棒（13:44）所在的小時文件；結算日提早於 13:30 收盤時最後一根是 1329，同樣在這份文件裡 */
const DAY_SESSION_LAST_HOUR_DOC_ID = 'D04';

/** 日盤最後一根 K 棒的 time，結算日提早於 13:30 收盤時改取 1329 */
const DAY_SESSION_CLOSE_BAR_TIMES = ['1344', '1329'] as const;

/** 小時文件的 session 欄位：日盤 D、夜盤 N（文件 ID 為 D00-D04 / N00-N13，見 apps/price-analyzer 的 hourly_docs） */
const HOUR_DOC_SESSION: Record<MarketType, 'D' | 'N'> = {
  regular: 'D',
  after_hours: 'N',
};

/** 小時文件內單一分鐘 K 棒的欄位（`bars.{HHMM}`） */
type HourDocBar = Partial<Omit<MinuteBar, 'timestamp' | 'bid_total' | 'ask_total'>> & {
  bid_total_vol?: number;
  ask_total_vol?: number;
};

/** YYYYMMDD -> YYYY-MM-DD */
function toDashedDate(date: string): string {
  return `${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}`;
}

/**
 * 將小時文件內的單一分鐘 K 棒轉成 MinuteBar
 * @param time K 棒時間（HHMM），即 bars 的 key
 * @param date 集合日期 YYYYMMDD，K 棒沒有帶 date 時使用
 */
export function toMinuteBar(bar: HourDocBar, time: string, symbol: string, date: string): MinuteBar {
  return {
    code: symbol,
    timestamp: '',
    date: bar.date || toDashedDate(date),
    time: bar.time || time,
    market_type: bar.market_type || 'regular',
    open: bar.open || 0,
    high: bar.high || 0,
    low: bar.low || 0,
    close: bar.close || 0,
    volume: bar.volume || 0,
    buy_volume: bar.buy_volume || 0,
    sell_volume: bar.sell_volume || 0,
    avg_price: bar.avg_price || 0,
    tick_count: bar.tick_count || 0,
    bid_total: bar.bid_total_vol || 0,
    ask_total: bar.ask_total_vol || 0,
    analysis: bar.analysis
  };
}

/**
 * 展開小時文件：`{ session, bars: { "0845": {...}, "0846": {...} } }` -> MinuteBar[]
 * 沒有 bars 欄位（舊格式的每分鐘文件）的文件視為沒有資料。
 */
function parseHourDoc(docData: DocumentData, symbol: string, date: string): MinuteBar[] {
  const bars = docData.bars as Record<string, HourDocBar> | undefined;
  if (!bars || typeof bars !== 'object') {
    return [];
  }
  return Object.entries(bars).map(([time, bar]) => toMinuteBar(bar, time, symbol, date));
}

/**
 * 夜盤排序：15:00-23:59 在前，00:00-05:59（寫在同一天集合 time 最小處）排在後
 */
function compareNightTime(a: MinuteBar, b: MinuteBar): number {
  const timeA = parseInt(a.time);
  const timeB = parseInt(b.time);
  const isEarlyA = timeA < 600;  // 00:00-05:59
  const isEarlyB = timeB < 600;

  if (isEarlyA && !isEarlyB) return 1;   // A 是凌晨，B 不是 -> A 排後面
  if (!isEarlyA && isEarlyB) return -1;  // A 不是凌晨，B 是 -> A 排前面
  return timeA - timeB;  // 同區段，按時間升序
}

/**
 * 依盤別排序：日盤依 time 升序、夜盤依跨日規則；混合資料則日盤在前、夜盤在後
 */
export function sortMinuteBars(data: MinuteBar[]): MinuteBar[] {
  const dayBars = data
    .filter((bar) => bar.market_type === 'regular')
    .sort((a, b) => parseInt(a.time) - parseInt(b.time));
  const nightBars = data
    .filter((bar) => bar.market_type === 'after_hours')
    .sort(compareNightTime);
  return [...dayBars, ...nightBars];
}

/**
 * 將新資料合併進既有資料（同盤別 + time 相同者以新資料覆蓋），並重新排序
 */
export function mergeMinuteBars(existing: MinuteBar[], incoming: MinuteBar[]): MinuteBar[] {
  const merged = new Map<string, MinuteBar>();
  for (const bar of existing) {
    merged.set(`${bar.market_type}|${bar.time}`, bar);
  }
  for (const bar of incoming) {
    merged.set(`${bar.market_type}|${bar.time}`, bar);
  }
  return sortMinuteBars([...merged.values()]);
}

/**
 * 取得指定日期的所有分鐘資料
 *
 * 每份小時文件收一個小時的分鐘 K 棒（日盤 D00-D04、夜盤 N00-N13），一個交易日最多讀 19 份。
 * 指定盤別時用 `session` 等值條件只讀該盤別的文件（單一欄位等值條件，不需要 composite index）。
 *
 * @param symbol 商品代碼 (例如: MXF)
 * @param date 日期 (格式: YYYYMMDD)
 * @param marketType 盤別過濾 ('regular' = 日盤, 'after_hours' = 夜盤, undefined = 全部)
 * @returns 分鐘資料陣列（已排序）
 */
export async function getMinuteData(
  symbol: string,
  date: string,
  marketType?: MarketType
): Promise<MinuteBar[]> {
  try {
    const collectionPath = `market/${symbol}/${date}`;

    const q = marketType
      ? query(collection(db, collectionPath), where('session', '==', HOUR_DOC_SESSION[marketType]))
      : query(collection(db, collectionPath));

    const querySnapshot = await getDocs(q);
    const data: MinuteBar[] = [];

    querySnapshot.forEach((docSnap) => {
      data.push(...parseHourDoc(docSnap.data(), symbol, date));
    });

    return sortMinuteBars(data);
  } catch (error) {
    console.error('❌ 讀取分鐘資料失敗:', error);
    if (error instanceof Error) {
      console.error('錯誤詳情:', error.message);
    }
    return [];
  }
}

/**
 * 取得日盤的查詢日期 (YYYYMMDD)：以台北時區判斷，08:30 前使用前一天，並排除週末與國定假日
 */
export function getDaySessionDate(now: Date = new Date()): string {
  return toCompactDateKey(getDaySessionDateKey(now));
}

/**
 * 取得夜盤的查詢日期 (YYYYMMDD)：以台北時區判斷
 * - 00:00-14:50 使用前一個交易日的夜盤資料
 * - 14:51-23:59 使用當天的夜盤資料
 * 並排除週末與國定假日
 */
export function getNightSessionDate(now: Date = new Date()): string {
  return toCompactDateKey(getNightSessionDateKey(now));
}

/**
 * 取得今日日盤資料
 * 邏輯：08:30 前查詢前一個交易日的日盤
 * @param symbol 商品代碼 (例如: MXF)
 * @returns 日盤分鐘資料陣列
 */
export async function getTodayDaySession(symbol: string): Promise<MinuteBar[]> {
  return getMinuteData(symbol, getDaySessionDate(), 'regular');
}

/**
 * 取得今日夜盤資料
 * 夜盤跨日邏輯：
 * - 00:00-14:50 使用前一個交易日的夜盤資料
 * - 14:51-23:59 使用當天的夜盤資料
 * @param symbol 商品代碼 (例如: MXF)
 * @returns 夜盤分鐘資料陣列
 */
export async function getTodayNightSession(symbol: string): Promise<MinuteBar[]> {
  return getMinuteData(symbol, getNightSessionDate(), 'after_hours');
}

/**
 * 取得今日資料（日盤 + 夜盤）
 * 日盤與夜盤落在同一天集合時（14:51 之後）只讀一次再切分，避免同一集合重複讀取
 * @param symbol 商品代碼 (例如: MXF)
 * @returns 分鐘資料陣列（日盤在前，夜盤在後）
 */
export async function getTodayMinuteData(symbol: string): Promise<MinuteBar[]> {
  const now = new Date();
  const dayDate = getDaySessionDate(now);
  const nightDate = getNightSessionDate(now);

  if (dayDate === nightDate) {
    const allData = await getMinuteData(symbol, dayDate);
    const sorted = sortMinuteBars(allData);
    console.log(`📈 日盤: ${sorted.filter((bar) => bar.market_type === 'regular').length} 筆, 夜盤: ${sorted.filter((bar) => bar.market_type === 'after_hours').length} 筆`);
    return sorted;
  }

  const [dayData, nightData] = await Promise.all([
    getMinuteData(symbol, dayDate, 'regular'),
    getMinuteData(symbol, nightDate, 'after_hours')
  ]);

  console.log(`📈 日盤: ${dayData.length} 筆, 夜盤: ${nightData.length} 筆`);

  // 日盤在前，夜盤在後
  return [...dayData, ...nightData];
}

/**
 * 取得指定交易日、盤別的分價量（日盤 VPD、夜盤 VPN，只讀 1 份文件）
 * @param date 日期 (格式: YYYYMMDD)
 * @returns 分價量；沒有文件或讀取失敗時回傳空物件
 */
export async function getVolumeProfile(
  symbol: string,
  date: string,
  marketType: MarketType
): Promise<VolumeProfile> {
  const docId = marketType === 'regular' ? 'VPD' : 'VPN';
  try {
    const docSnap = await getDoc(doc(db, `market/${symbol}/${date}/${docId}`));
    return docSnap.exists() ? parseVolumeProfile(docSnap.data()?.prices) : {};
  } catch (error) {
    console.error(`❌ 讀取分價量失敗 (${date}/${docId}):`, error);
    return {};
  }
}

/**
 * 取得指定日期日盤的收盤價（用於漲跌幅參考價）
 * 讀日盤最後一份小時文件（D04）裡最後一根 K 棒（1344）；結算日 13:30 收盤則取 1329。只讀 1 份文件。
 *
 * 小時文件格式上線前的日期沒有 D04，改讀舊格式的每分鐘文件（`{date}/1344`、`{date}/1329`，最多 2 筆）；
 * 舊資料超過 3 個月後被清除，這段相容讀取之後即可移除。
 *
 * @param symbol 商品代碼 (例如: MXF)
 * @param date 日期 (格式: YYYYMMDD)
 * @returns 收盤價，讀不到（或讀取失敗）則回傳 null
 */
export async function getDaySessionClosePrice(symbol: string, date: string): Promise<number | null> {
  try {
    const docSnap = await getDoc(doc(db, `market/${symbol}/${date}/${DAY_SESSION_LAST_HOUR_DOC_ID}`));
    if (docSnap.exists()) {
      const bars = docSnap.data()?.bars as Record<string, { close?: number }> | undefined;
      for (const time of DAY_SESSION_CLOSE_BAR_TIMES) {
        const close = bars?.[time]?.close;
        if (typeof close === 'number' && close > 0) {
          return close;
        }
      }
    }
  } catch (error) {
    console.error(`❌ 讀取日盤收盤價失敗 (${date}/${DAY_SESSION_LAST_HOUR_DOC_ID}):`, error);
  }

  for (const time of DAY_SESSION_CLOSE_BAR_TIMES) {
    try {
      const docSnap = await getDoc(doc(db, `market/${symbol}/${date}/${time}`));
      if (docSnap.exists()) {
        const close = docSnap.data()?.close;
        if (typeof close === 'number' && close > 0) {
          return close;
        }
      }
    } catch (error) {
      console.error(`❌ 讀取日盤收盤價失敗 (${date}/${time}):`, error);
    }
  }
  return null;
}

/**
 * 取得最新 N 筆分鐘資料
 * @param symbol 商品代碼
 * @param date 日期
 * @param count 資料筆數
 * @returns 分鐘資料陣列
 */
export async function getLatestMinuteData(symbol: string, date: string, count: number): Promise<MinuteBar[]> {
  try {
    const collectionPath = `market/${symbol}/${date}`;
    const q = query(
      collection(db, collectionPath),
      orderBy('time', 'desc'),
      limit(count)
    );
    
    const querySnapshot = await getDocs(q);
    const data: MinuteBar[] = [];
    
    querySnapshot.forEach((doc) => {
      data.push({
        ...doc.data() as MinuteBar,
        time: doc.id
      });
    });
    
    // 反轉順序（從舊到新）
    return data.reverse();
  } catch (error) {
    console.error('讀取最新分鐘資料失敗:', error);
    return [];
  }
}

/**
 * 監聽指定日期的分鐘資料變化
 * @param symbol 商品代碼
 * @param date 日期
 * @param callback 資料更新回調函數
 * @returns 取消監聽函數
 */
export function subscribeToMinuteData(
  symbol: string,
  date: string,
  callback: (data: MinuteBar[]) => void
): Unsubscribe {
  const collectionPath = `market/${symbol}/${date}`;
  const q = query(
    collection(db, collectionPath),
    orderBy('time', 'asc')
  );
  
  return onSnapshot(q, (querySnapshot) => {
    const data: MinuteBar[] = [];
    querySnapshot.forEach((doc) => {
      data.push({
        ...doc.data() as MinuteBar,
        time: doc.id
      });
    });
    callback(data);
  }, (error) => {
    console.error('監聽分鐘資料失敗:', error);
  });
}

/**
 * 監聽今日資料變化
 * @param symbol 商品代碼
 * @param callback 資料更新回調函數
 * @returns 取消監聽函數
 */
export function subscribeToTodayData(
  symbol: string,
  callback: (data: MinuteBar[]) => void
): Unsubscribe {
  const today = new Date();
  const dateStr = formatDateToYYYYMMDD(today);
  return subscribeToMinuteData(symbol, dateStr, callback);
}

/**
 * 格式化日期為 YYYYMMDD
 */
export function formatDateToYYYYMMDD(date: Date): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}${month}${day}`;
}

/**
 * 每日分析報告類型
 */
export interface DailyReport {
  date: string;          // YYYYMMDD 格式
  raw_content: string;   // Gemini 生成的分析內容
  created_at?: string;   // 創建時間
  model_used?: string;   // 使用的 AI 模型
}

/**
 * 取得指定日期的每日分析報告
 * @param date 日期 (格式: YYYYMMDD)
 * @returns 每日分析報告，若無資料則返回 null
 */
export async function getDailyReport(date: string): Promise<DailyReport | null> {
  try {
    const docPath = `daily_reports/${date}`;
    console.log(`📄 讀取每日分析: ${docPath}`);
    
    const docRef = doc(db, docPath);
    const docSnap = await getDoc(docRef);
    
    if (docSnap.exists()) {
      const data = docSnap.data();
      console.log(`✅ 讀取成功: ${date}`);
      return {
        date: date,
        raw_content: data.raw_content || '',
        created_at: data.created_at || '',
        model_used: data.model_used || ''
      };
    } else {
      console.log(`⚠️ 無資料: ${date}`);
      return null;
    }
  } catch (error) {
    console.error('❌ 讀取每日分析失敗:', error);
    return null;
  }
}

/**
 * 取得今日的每日分析報告
 * 邏輯：08:00 前查詢前一個交易日的分析，08:01 後查詢當天的分析
 * @returns 每日分析報告，若無資料則返回 null
 */
export async function getTodayDailyReport(): Promise<DailyReport | null> {
  const now = new Date();
  const hour = now.getHours();
  const minute = now.getMinutes();
  const timeInMinutes = hour * 60 + minute;
  
  // 08:00 前使用前一個交易日的日期
  let dateForQuery = now;
  if (timeInMinutes <= 8 * 60) {  // 小於等於 08:00
    dateForQuery = new Date(now);
    dateForQuery.setDate(dateForQuery.getDate() - 1);
  }
  
  // 確保日期是交易日（排除週末與國定假日）
  dateForQuery = getLastTradingDay(dateForQuery);
  
  const dateStr = formatDateToYYYYMMDD(dateForQuery);

  return getDailyReport(dateStr);
}

/** PTT 分片文件 ID：第 1 片為 `{date}_{session}`，之後為 `{date}_{session}_p{n}` */
function getPttPartDocId(baseDocId: string, part: number): string {
  return part <= 1 ? baseDocId : `${baseDocId}_p${part}`;
}

/**
 * 監聽指定日期與盤別的 PTT Stock 板閒聊訊息
 *
 * 單一文件有 1 MiB 上限，後端會把推文分成多片（見 getPttPartDocId），換片時在寫滿的那一片標記
 * `is_full: true`。這裡逐片以單一文件訂閱（不用集合查詢，security rules 只需評估 get），
 * 看到 `is_full` 就接著訂閱下一片；已寫滿的分片不再變動，每分鐘只會推送最新那一片。
 * 所有已訂閱分片的第一次快照都到齊後才回呼，避免只有前幾片時讓已讀位置還原誤判。
 *
 * @param session 'intraday' (盤中閒聊) | 'afterhours' (盤後閒聊)
 * @param date 日期 (格式: YYYYMMDD)
 * @param callback 訊息更新回調函數
 * @returns 取消監聽函數
 */
export function subscribeToPttPosts(
  session: PttSession,
  date: string,
  callback: (posts: PttPush[]) => void
): Unsubscribe {
  const baseDocId = `${date}_${session}`;
  const unsubscribers = new Map<number, Unsubscribe>();
  const partPosts = new Map<number, PttPush[]>();
  let isClosed = false;

  const emit = () => {
    if (isClosed || partPosts.size < unsubscribers.size) return;

    const merged: PttPush[] = [];
    for (let part = 1; partPosts.has(part); part += 1) {
      merged.push(...(partPosts.get(part) as PttPush[]));
    }
    callback(merged);
  };

  const listenToPart = (part: number) => {
    if (unsubscribers.has(part)) return;

    const docId = getPttPartDocId(baseDocId, part);
    unsubscribers.set(part, onSnapshot(doc(db, 'pttPosts', docId), (docSnap) => {
      const data = docSnap.data();
      partPosts.set(part, (data?.posts as PttPush[] | undefined) || []);

      if (data?.is_full === true) {
        listenToPart(part + 1);
      }
      emit();
    }, (error) => {
      console.error(`❌ 監聽 PTT 閒聊訊息失敗 (pttPosts/${docId}):`, error);
      // 單一分片失敗時視為沒有資料（已收到過則保留），避免其他分片永遠等不到回呼
      if (!partPosts.has(part)) partPosts.set(part, []);
      emit();
    }));
  };

  listenToPart(1);

  return () => {
    isClosed = true;
    unsubscribers.forEach((unsubscribe) => unsubscribe());
    unsubscribers.clear();
  };
}

/**
 * PTT 閒聊個人設定文件路徑：users/{uid}/setting/pttReadState
 * 盤中/盤後的已讀位置與視窗大小都合併存在同一份文件裡，
 * 已讀位置用 intraday/afterhours 各自的巢狀欄位分開、寫入時傳巢狀物件搭配 setDoc merge，
 * 不會互相覆蓋、也不會動到 width/height
 * （注意：setDoc 的 key 不會像 updateDoc 一樣解析 dot-notation 字串路徑，
 * 必須傳實際的巢狀物件，否則會寫成一個帶點的字面欄位名稱）
 */
function getPttSettingDocRef(uid: string) {
  return doc(db, 'users', uid, 'setting', 'pttReadState');
}

/** 進行中的設定文件讀取（以 uid 為 key），讓同一時間的多個讀取共用同一次請求 */
const inflightPttSettingReads = new Map<string, Promise<DocumentData | undefined>>();

/**
 * 讀取 PTT 個人設定文件，回傳文件資料（文件不存在回傳 undefined）
 *
 * 已讀位置與視窗大小存在同一份文件，登入時兩者會同時讀取：
 * 同一個 uid 還在讀取中時，後來的呼叫直接共用同一次請求，讀取完成後不保留快取，
 * 之後（例如切換盤別）再讀取仍會取得最新內容，維持跨裝置同步
 */
function readPttSetting(uid: string): Promise<DocumentData | undefined> {
  const inflight = inflightPttSettingReads.get(uid);
  if (inflight) {
    return inflight;
  }

  const request = getDoc(getPttSettingDocRef(uid))
    .then((docSnap) => (docSnap.exists() ? docSnap.data() : undefined))
    .finally(() => {
      inflightPttSettingReads.delete(uid);
    });
  inflightPttSettingReads.set(uid, request);
  return request;
}

/**
 * 取得使用者在指定日期與盤別的已讀位置（posts 陣列的索引）
 *
 * intraday/afterhours 共用同一份文件，各自的巢狀欄位內用 date 記錄該已讀位置屬於哪一天；
 * 若存的 date 跟查詢的 date 不同，代表是前一天殘留的舊資料，對今天全新的訊息列表沒有意義，
 * 視為未讀（回傳 -1）
 *
 * @param uid 使用者 ID
 * @param session 'intraday' | 'afterhours'
 * @param date 日期 (格式: YYYYMMDD)
 * @returns 已讀到的索引，無記錄或記錄屬於別天則回傳 -1
 */
export async function getPttReadState(uid: string, session: PttSession, date: string): Promise<number> {
  try {
    const data = await readPttSetting(uid);
    if (!data) {
      return -1;
    }
    const sessionData = data[session];
    if (!sessionData || sessionData.date !== date) {
      return -1;
    }
    const lastReadIndex = sessionData.last_read_index;
    return typeof lastReadIndex === 'number' ? lastReadIndex : -1;
  } catch (error) {
    console.error('❌ 讀取 PTT 已讀位置失敗:', error);
    return -1;
  }
}

/**
 * 儲存使用者在指定日期與盤別的已讀位置（隔天會覆蓋掉前一天的值，不影響另一個 session 或視窗大小）
 * @param uid 使用者 ID
 * @param session 'intraday' | 'afterhours'
 * @param date 日期 (格式: YYYYMMDD)
 * @param lastReadIndex 已讀到的索引
 */
export async function savePttReadState(
  uid: string,
  session: PttSession,
  date: string,
  lastReadIndex: number
): Promise<void> {
  try {
    await setDoc(
      getPttSettingDocRef(uid),
      { [session]: { date, last_read_index: lastReadIndex } },
      { merge: true }
    );
  } catch (error) {
    console.error('❌ 儲存 PTT 已讀位置失敗:', error);
  }
}

/**
 * 取得使用者上次調整過的 PTT 閒聊視窗大小
 * @param uid 使用者 ID
 * @returns 寬高（px），無記錄則回傳 null
 */
export async function getPttWindowSize(uid: string): Promise<{ width: number; height: number } | null> {
  try {
    const data = await readPttSetting(uid);
    if (!data) {
      return null;
    }
    if (typeof data.width === 'number' && typeof data.height === 'number') {
      return { width: data.width, height: data.height };
    }
    return null;
  } catch (error) {
    console.error('❌ 讀取 PTT 視窗大小失敗:', error);
    return null;
  }
}

/**
 * 儲存使用者調整過的 PTT 閒聊視窗大小（不影響已讀位置）
 * @param uid 使用者 ID
 * @param width 寬度 (px)
 * @param height 高度 (px)
 */
export async function savePttWindowSize(uid: string, width: number, height: number): Promise<void> {
  try {
    await setDoc(getPttSettingDocRef(uid), { width, height }, { merge: true });
  } catch (error) {
    console.error('❌ 儲存 PTT 視窗大小失敗:', error);
  }
}
