import { getPttDateCandidates, subscribeToLatestPttPosts } from './pttLatestPosts';
import { subscribeToPttPosts } from './firestoreApi';
import type { PttPush } from '../types/pttChat';

jest.mock('./firestoreApi', () => ({ subscribeToPttPosts: jest.fn() }));

const mockSubscribe = subscribeToPttPosts as jest.Mock;
const push: PttPush = { push_tag: '推', userid: 'a', content: 'hi', time: '08/06 14:00' };

describe('getPttDateCandidates', () => {
  it('往前列出平日、跳過週末，最早到今天往前 5 天', () => {
    // 2026-08-10 是週一
    const now = new Date('2026-08-10T10:00:00+08:00');

    expect(getPttDateCandidates('20260810', now)).toEqual(['20260810', '20260807', '20260806', '20260805']);
  });

  it('起始日期本身一定保留', () => {
    expect(getPttDateCandidates('20260101', new Date('2026-08-10T10:00:00+08:00'))).toEqual(['20260101']);
  });
});

describe('subscribeToLatestPttPosts', () => {
  const dates = ['20260810', '20260807', '20260806'];
  let handlers: Map<string, (posts: PttPush[]) => void>;
  let unsubscribers: Map<string, jest.Mock>;

  beforeEach(() => {
    handlers = new Map();
    unsubscribers = new Map();
    mockSubscribe.mockReset().mockImplementation((_session, date: string, handler) => {
      handlers.set(date, handler);
      const unsubscribe = jest.fn();
      unsubscribers.set(date, unsubscribe);
      return unsubscribe;
    });
  });

  it('當天有資料時不訂閱其他日期', () => {
    const callback = jest.fn();
    subscribeToLatestPttPosts('intraday', dates, callback);

    handlers.get('20260810')!([push]);

    expect(callback).toHaveBeenCalledWith([push], '20260810');
    expect([...handlers.keys()]).toEqual(['20260810']);
  });

  it('當天沒資料時退回上一篇，當天有推文後切回並取消舊訂閱', () => {
    const callback = jest.fn();
    subscribeToLatestPttPosts('intraday', dates, callback);

    handlers.get('20260810')!([]);
    handlers.get('20260807')!([push]);
    expect(callback).toHaveBeenLastCalledWith([push], '20260807');

    handlers.get('20260810')!([push]);
    expect(callback).toHaveBeenLastCalledWith([push], '20260810');
    expect(unsubscribers.get('20260807')).toHaveBeenCalled();
    expect(unsubscribers.get('20260810')).not.toHaveBeenCalled();
  });

  it('全部日期都沒資料時回呼空陣列與第一個日期', () => {
    const callback = jest.fn();
    subscribeToLatestPttPosts('afterhours', dates, callback);

    dates.forEach((date) => handlers.get(date)!([]));

    expect(callback).toHaveBeenCalledTimes(1);
    expect(callback).toHaveBeenCalledWith([], '20260810');
  });

  it('取消監聽時取消所有訂閱', () => {
    const stop = subscribeToLatestPttPosts('intraday', dates, jest.fn());
    handlers.get('20260810')!([]);

    stop();

    expect(unsubscribers.get('20260810')).toHaveBeenCalled();
    expect(unsubscribers.get('20260807')).toHaveBeenCalled();
  });
});
