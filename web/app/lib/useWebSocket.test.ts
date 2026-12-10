import { renderHook, waitFor, act } from '@testing-library/react';
import { useWebSocket } from './useWebSocket';

jest.mock('./tradingHours', () => ({
  isInTradingHours: () => true,
}));

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  url: string;
  onopen: (() => void) | null = null;
  onclose: ((event: { code: number }) => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(url: string) {
    this.url = url;
    FakeWebSocket.instances.push(this);
  }

  close() {
    this.onclose?.({ code: 1000 });
  }
}

describe('useWebSocket', () => {
  const originalWebSocket = global.WebSocket;

  beforeEach(() => {
    FakeWebSocket.instances = [];
    // @ts-expect-error 測試用假的 WebSocket 實作，型別不需完全對齊瀏覽器原生 WebSocket
    global.WebSocket = FakeWebSocket;
  });

  afterEach(() => {
    global.WebSocket = originalWebSocket;
  });

  it('getUrl 為 null 時不建立連線', async () => {
    renderHook(() => useWebSocket(null));
    await Promise.resolve();
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('建立連線時會以 forceRefresh=false 呼叫 getUrl', async () => {
    const getUrl = jest.fn().mockResolvedValue('ws://example.com/ws/price?token=abc');

    const { unmount } = renderHook(() => useWebSocket(getUrl));

    await waitFor(() => {
      expect(getUrl).toHaveBeenCalledTimes(1);
    });
    expect(getUrl).toHaveBeenCalledWith(false);

    unmount();
  });

  it('連線因驗證失敗 (close code 4401) 關閉後，重連時會以 forceRefresh=true 要求換發新 Token', async () => {
    const getUrl = jest.fn().mockResolvedValue('ws://example.com/ws/price?token=abc');

    const { unmount } = renderHook(() => useWebSocket(getUrl, true, 10));

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    act(() => {
      FakeWebSocket.instances[0].onclose?.({ code: 4401 });
    });

    await waitFor(() => {
      expect(getUrl).toHaveBeenCalledTimes(2);
    });
    expect(getUrl).toHaveBeenNthCalledWith(2, true);

    unmount();
  });

  it('連線因一般原因關閉後，重連不會強制刷新 Token', async () => {
    const getUrl = jest.fn().mockResolvedValue('ws://example.com/ws/price?token=abc');

    const { unmount } = renderHook(() => useWebSocket(getUrl, true, 10));

    await waitFor(() => {
      expect(FakeWebSocket.instances).toHaveLength(1);
    });

    act(() => {
      FakeWebSocket.instances[0].onclose?.({ code: 1000 });
    });

    await waitFor(() => {
      expect(getUrl).toHaveBeenCalledTimes(2);
    });
    expect(getUrl).toHaveBeenNthCalledWith(2, false);

    unmount();
  });

  describe('即時 K 棒訊息', () => {
    const makeBar = (time: string, close: number) => ({
      date: '2026-12-10',
      time,
      market_type: 'regular',
      open: close,
      high: close,
      low: close,
      close,
      volume: 1,
      buy_volume: 0,
      sell_volume: 0,
      avg_price: close,
      tick_count: 1,
    });

    const makeMessage = (ts: number, close: number) =>
      JSON.stringify({
        type: 'bar',
        ts,
        code: 'MXFF6',
        price: close,
        underlying_price: close - 10,
        volume: 3,
        current: makeBar('0900', close),
        prev: makeBar('0859', close - 1),
        analysis: null,
      });

    const openSocket = async () => {
      const getUrl = jest.fn().mockResolvedValue('ws://example.com/ws/price?token=abc');
      const hook = renderHook(() => useWebSocket(getUrl, true, 10));
      await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));
      act(() => {
        FakeWebSocket.instances[0].onopen?.();
      });
      return hook;
    };

    it('收到 bar 訊息後更新 bars 與 prices', async () => {
      const { result, unmount } = await openSocket();

      act(() => {
        FakeWebSocket.instances[0].onmessage?.({ data: makeMessage(1000, 23450) });
      });

      expect(result.current.bars.MXFF6.current.close).toBe(23450);
      expect(result.current.bars.MXFF6.prev?.time).toBe('0859');
      expect(result.current.prices.MXFF6).toEqual({
        code: 'MXFF6',
        price: 23450,
        underlying_price: 23440,
        volume: 3,
      });
      unmount();
    });

    it('ts 不比已收到的新時丟棄（亂序或重複）', async () => {
      const { result, unmount } = await openSocket();

      act(() => {
        FakeWebSocket.instances[0].onmessage?.({ data: makeMessage(2000, 23460) });
        FakeWebSocket.instances[0].onmessage?.({ data: makeMessage(1000, 23450) });
        FakeWebSocket.instances[0].onmessage?.({ data: makeMessage(2000, 23470) });
      });

      expect(result.current.bars.MXFF6.current.close).toBe(23460);
      unmount();
    });

    it('格式不符與舊的 price 訊息會被忽略', async () => {
      const { result, unmount } = await openSocket();

      act(() => {
        FakeWebSocket.instances[0].onmessage?.({ data: 'not json' });
        FakeWebSocket.instances[0].onmessage?.({
          data: JSON.stringify({ type: 'price', data: { MXFF6: { price: 1 } } }),
        });
        FakeWebSocket.instances[0].onmessage?.({
          data: JSON.stringify({ type: 'bar', ts: 1, code: 'MXFF6', price: 1 }),
        });
      });

      expect(result.current.bars).toEqual({});
      expect(result.current.prices).toEqual({});
      unmount();
    });

    it('首次連線不算 resync，斷線後重新連上與 4403 關閉才各加一次', async () => {
      const { result, unmount } = await openSocket();
      expect(result.current.resyncCount).toBe(0);

      // 一般斷線後立即重連，新連線開啟時需補讀 Firestore
      act(() => {
        FakeWebSocket.instances[0].onclose?.({ code: 1006 });
      });
      await waitFor(() => expect(FakeWebSocket.instances).toHaveLength(2));
      act(() => {
        FakeWebSocket.instances[1].onopen?.();
      });
      expect(result.current.resyncCount).toBe(1);

      // 收盤被後端以 4403 關閉
      act(() => {
        FakeWebSocket.instances[1].onclose?.({ code: 4403 });
      });
      expect(result.current.resyncCount).toBe(2);
      unmount();
    });
  });
});
