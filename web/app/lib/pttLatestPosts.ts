/**
 * PTT 閒聊「當天沒資料就退回同盤別上一篇」的訂閱邏輯
 * 後端在找不到當天文章時（國定假日、晚發文）會繼續爬上一篇，推文寫在它原本日期的文件
 */
import type { Unsubscribe } from 'firebase/firestore';
import { subscribeToPttPosts } from './firestoreApi';
import type { PttPush, PttSession } from '../types/pttChat';

// 與 firestore.rules 的 isRecentDate 一致：超過 5 天的 pttPosts 讀不到
const MAX_FALLBACK_DAYS = 5;
const DAY_MS = 24 * 60 * 60 * 1000;

const TAIPEI_DATE_FORMATTER = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'Asia/Taipei',
  year: 'numeric',
  month: '2-digit',
  day: '2-digit',
});

const toUtcMs = (date: string): number =>
  Date.UTC(Number(date.slice(0, 4)), Number(date.slice(4, 6)) - 1, Number(date.slice(6, 8)));

const toYYYYMMDD = (ms: number): string => new Date(ms).toISOString().slice(0, 10).replace(/-/g, '');

const isWeekend = (ms: number): boolean => [0, 6].includes(new Date(ms).getUTCDay());

/**
 * 列出要依序嘗試的日期：指定日期，接著是往前的平日（最早到台北今天往前 5 天）
 * @param date 起始日期 (YYYYMMDD)
 * @param now 目前時間
 */
export const getPttDateCandidates = (date: string, now: Date = new Date()): string[] => {
  const today = toUtcMs(TAIPEI_DATE_FORMATTER.format(now).replace(/-/g, ''));
  const earliest = today - MAX_FALLBACK_DAYS * DAY_MS;
  const candidates = [date];

  for (let ms = toUtcMs(date) - DAY_MS; ms >= earliest; ms -= DAY_MS) {
    if (!isWeekend(ms)) candidates.push(toYYYYMMDD(ms));
  }
  return candidates;
};

/**
 * 依序訂閱候選日期，回呼第一個有推文的那天
 * 較新日期的訂閱會保留，一有推文就切過去並取消較舊的訂閱；全部都沒資料時回呼空陣列與第一個日期
 * @param session 'intraday' | 'afterhours'
 * @param dates 由新到舊的候選日期，至少一個
 * @param callback 推文與其所屬日期
 * @returns 取消監聽函數
 */
export const subscribeToLatestPttPosts = (
  session: PttSession,
  dates: string[],
  callback: (posts: PttPush[], date: string) => void
): Unsubscribe => {
  const unsubscribers: Unsubscribe[] = [];
  const results: PttPush[][] = [];
  let listeningCount = 0;
  let isClosed = false;

  const stopFrom = (start: number) => {
    for (let index = start; index < listeningCount; index += 1) {
      unsubscribers[index]?.();
      delete unsubscribers[index];
      delete results[index];
    }
    listeningCount = Math.min(listeningCount, start);
  };

  const emit = () => {
    for (let index = 0; index < listeningCount; index += 1) {
      const posts = results[index];
      if (posts === undefined) return; // 較新的日期還沒回報，先等
      if (posts.length > 0) {
        stopFrom(index + 1);
        callback(posts, dates[index]);
        return;
      }
    }

    if (listeningCount < dates.length) {
      listen(listeningCount);
    } else {
      callback([], dates[0]);
    }
  };

  const listen = (index: number) => {
    listeningCount = index + 1;
    const unsubscribe = subscribeToPttPosts(session, dates[index], (posts) => {
      if (isClosed || index >= listeningCount) return;
      results[index] = posts;
      emit();
    });

    // 回呼可能在訂閱函數回傳前就同步觸發，並已決定不需要這個日期
    if (isClosed || index >= listeningCount) {
      unsubscribe();
    } else {
      unsubscribers[index] = unsubscribe;
    }
  };

  listen(0);

  return () => {
    isClosed = true;
    stopFrom(0);
  };
};
