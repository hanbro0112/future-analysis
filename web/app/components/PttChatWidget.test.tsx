import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import PttChatWidget from './PttChatWidget';
import { useAuth } from '../lib/AuthContext';
import {
  subscribeToPttPosts,
  getPttReadState,
  savePttReadState,
  getPttWindowSize,
  savePttWindowSize,
} from '../lib/firestoreApi';
import { getCurrentPttSession, getPttSessionDate } from '../lib/pttSession';
import type { PttPush } from '../types/pttChat';

jest.mock('../lib/AuthContext', () => ({
  useAuth: jest.fn(),
}));

jest.mock('../lib/firestoreApi', () => ({
  subscribeToPttPosts: jest.fn(),
  getPttReadState: jest.fn(),
  savePttReadState: jest.fn(),
  getPttWindowSize: jest.fn(),
  savePttWindowSize: jest.fn(),
}));

jest.mock('../lib/pttSession', () => ({
  getCurrentPttSession: jest.fn(),
  getPttSessionDate: jest.fn(),
}));

const mockUseAuth = useAuth as jest.Mock;
const mockSubscribeToPttPosts = subscribeToPttPosts as jest.Mock;
const mockGetPttReadState = getPttReadState as jest.Mock;
const mockGetCurrentPttSession = getCurrentPttSession as jest.Mock;
const mockGetPttSessionDate = getPttSessionDate as jest.Mock;
const mockGetPttWindowSize = getPttWindowSize as jest.Mock;

const samplePosts: PttPush[] = [
  { push_tag: '推', userid: 'ruwjo12', content: '大家早安！', time: '08/06 08:30' },
  { push_tag: '推', userid: 'davie11333', content: '早安大爆崩', time: '08/06 08:30' },
];

function expandWidget() {
  fireEvent.click(screen.getByRole('button', { name: '展開 PTT 閒聊' }));
}

describe('PttChatWidget', () => {
  beforeEach(() => {
    jest.clearAllMocks();
    mockGetCurrentPttSession.mockReturnValue('intraday');
    mockGetPttSessionDate.mockReturnValue('20260806');
    mockGetPttReadState.mockResolvedValue(-1);
    mockGetPttWindowSize.mockResolvedValue(null);
    mockSubscribeToPttPosts.mockImplementation((_session, _date, callback) => {
      callback(samplePosts);
      return jest.fn();
    });
  });

  it('未登入時不渲染任何內容', () => {
    mockUseAuth.mockReturnValue({ user: null });

    const { container } = render(<PttChatWidget />);

    expect(container).toBeEmptyDOMElement();
  });

  it('登入後預設收合，點擊展開按鈕才顯示訊息列表', async () => {
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);

    expect(screen.getByRole('button', { name: '展開 PTT 閒聊' })).toBeInTheDocument();
    expect(screen.queryByText('大家早安！')).not.toBeInTheDocument();

    expandWidget();

    expect(await screen.findByText('大家早安！')).toBeInTheDocument();
    expect(screen.getByText('早安大爆崩')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '盤中閒聊' })).toBeInTheDocument();
  });

  it('登入後會讀取並套用使用者上次儲存的視窗大小', async () => {
    mockGetPttWindowSize.mockResolvedValue({ width: 500, height: 450 });
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);
    expandWidget();
    await screen.findByText('大家早安！');

    const panel = screen.getByTestId('ptt-widget-panel');
    await waitFor(() => {
      expect(panel).toHaveStyle({ width: '500px', height: '450px' });
    });
  });

  it('儲存的視窗大小會 clamp 在螢幕可視範圍內', async () => {
    mockGetPttWindowSize.mockResolvedValue({ width: 99999, height: 99999 });
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);
    expandWidget();
    await screen.findByText('大家早安！');

    const panel = screen.getByTestId('ptt-widget-panel');
    await waitFor(() => {
      expect(panel.style.width).toBe(`${window.innerWidth * 0.9}px`);
      expect(panel.style.height).toBe(`${window.innerHeight * 0.85}px`);
    });
  });

  it('拖曳調整大小後，停止調整 10 秒才會寫入視窗大小', async () => {
    jest.useFakeTimers({ doNotFake: ['queueMicrotask'] });
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    try {
      render(<PttChatWidget />);
      expandWidget();
      await screen.findByText('大家早安！');

      const handle = screen.getByTestId('ptt-resize-handle');
      const maxWidth = window.innerWidth * 0.9;
      const maxHeight = window.innerHeight * 0.85;
      const expectedWidth = Math.min(maxWidth, 640 + 100);
      const expectedHeight = Math.min(maxHeight, 600 + 100);

      act(() => {
        fireEvent.mouseDown(handle, { clientX: 500, clientY: 500 });
        fireEvent.mouseMove(window, { clientX: 400, clientY: 400 });
        fireEvent.mouseUp(window);
      });

      expect(savePttWindowSize).not.toHaveBeenCalled();

      act(() => {
        jest.advanceTimersByTime(10000);
      });

      await waitFor(() => {
        expect(savePttWindowSize).toHaveBeenCalledWith('uid-1', expectedWidth, expectedHeight);
      });
    } finally {
      jest.useRealTimers();
    }
  });

  it('訊息內容有圖片連結時會顯示圖片預覽並附上可點連結', async () => {
    mockSubscribeToPttPosts.mockImplementation((_session: unknown, _date: unknown, callback: (posts: PttPush[]) => void) => {
      callback([{ push_tag: '推', userid: 'imgfan', content: '笑死 https://i.imgur.com/abc123.jpg', time: '08/06 08:30' }]);
      return jest.fn();
    });
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);
    expandWidget();

    const link = await screen.findByRole('link', { name: 'https://i.imgur.com/abc123.jpg' });
    expect(link).toHaveAttribute('href', 'https://i.imgur.com/abc123.jpg');

    const image = screen.getByRole('img', { name: '推文圖片' });
    expect(image).toHaveAttribute('src', 'https://i.imgur.com/abc123.jpg');
  });

  it('展開時若已讀到中間（後面還有未讀訊息），用 scrollIntoView 捲到已讀訊息', async () => {
    mockGetPttReadState.mockResolvedValue(0); // 已讀到第 0 則，第 1 則是未讀
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });
    const scrollIntoViewSpy = jest.spyOn(Element.prototype, 'scrollIntoView');

    render(<PttChatWidget />);
    expandWidget();
    await screen.findByText('大家早安！');
    await waitFor(() => expect(mockGetPttReadState).toHaveBeenCalled());

    expect(scrollIntoViewSpy).toHaveBeenCalled();

    scrollIntoViewSpy.mockRestore();
  });

  it('展開當下已讀狀態尚未載入完成時不會誤判成無紀錄，載入完成後仍會用 scrollIntoView 捲到正確位置', async () => {
    let resolveReadState: (index: number) => void = () => {};
    mockGetPttReadState.mockReturnValue(
      new Promise<number>((resolve) => {
        resolveReadState = resolve;
      })
    );
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });
    const scrollIntoViewSpy = jest.spyOn(Element.prototype, 'scrollIntoView');

    render(<PttChatWidget />);
    expandWidget();
    await screen.findByText('大家早安！');

    // 已讀狀態還沒從 Firestore 載入完成，不該預先判定成「無紀錄」而捲到頂端
    expect(scrollIntoViewSpy).not.toHaveBeenCalled();

    resolveReadState(0); // 已讀到第 0 則，第 1 則是未讀

    await waitFor(() => {
      expect(scrollIntoViewSpy).toHaveBeenCalled();
    });

    scrollIntoViewSpy.mockRestore();
  });

  it('無已讀紀錄時，展開後捲到頂端從第一則訊息開始，不使用 scrollIntoView', async () => {
    mockGetPttReadState.mockResolvedValue(-1);
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });
    const scrollIntoViewSpy = jest.spyOn(Element.prototype, 'scrollIntoView');

    render(<PttChatWidget />);
    expandWidget();
    await screen.findByText('大家早安！');
    await waitFor(() => expect(mockGetPttReadState).toHaveBeenCalled());

    const list = screen.getByTestId('ptt-message-list');
    expect(list.scrollTop).toBe(0);
    expect(scrollIntoViewSpy).not.toHaveBeenCalled();

    scrollIntoViewSpy.mockRestore();
  });

  it('展開時若已讀到最新訊息（沒有未讀訊息），用 scrollIntoView 捲到該則', async () => {
    mockGetPttReadState.mockResolvedValue(samplePosts.length - 1);
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });
    const scrollIntoViewSpy = jest.spyOn(Element.prototype, 'scrollIntoView');

    render(<PttChatWidget />);
    expandWidget();
    await screen.findByText('大家早安！');

    await waitFor(() => {
      expect(scrollIntoViewSpy).toHaveBeenCalled();
    });

    scrollIntoViewSpy.mockRestore();
  });

  it('點擊收合按鈕後變回浮動圖示按鈕', async () => {
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);
    expandWidget();
    await screen.findByText('大家早安！');

    fireEvent.click(screen.getByRole('button', { name: '收合 PTT 閒聊' }));

    expect(screen.getByRole('button', { name: '展開 PTT 閒聊' })).toBeInTheDocument();
    expect(screen.queryByText('大家早安！')).not.toBeInTheDocument();
  });

  it('有未讀訊息時，收合按鈕會顯示提醒圖示', async () => {
    mockGetPttReadState.mockResolvedValue(-1);
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);

    await waitFor(() => expect(mockGetPttReadState).toHaveBeenCalled());

    expect(screen.getByTestId('unread-indicator')).toBeInTheDocument();
  });

  it('已讀到最新訊息時，收合按鈕不顯示提醒圖示', async () => {
    mockGetPttReadState.mockResolvedValue(samplePosts.length - 1);
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);

    await waitFor(() => expect(mockGetPttReadState).toHaveBeenCalled());

    expect(screen.queryByTestId('unread-indicator')).not.toBeInTheDocument();
  });

  it('用 IntersectionObserver 偵測到訊息捲入可視範圍時會標記為已讀並寫入', async () => {
    jest.useFakeTimers({ doNotFake: ['queueMicrotask'] });

    let capturedCallback: IntersectionObserverCallback = () => {};
    class MockObserver implements IntersectionObserver {
      readonly root: Element | Document | null = null;
      readonly rootMargin = '';
      readonly thresholds: ReadonlyArray<number> = [];
      constructor(callback: IntersectionObserverCallback) {
        capturedCallback = callback;
      }
      observe = jest.fn();
      unobserve = jest.fn();
      disconnect = jest.fn();
      takeRecords = jest.fn(() => []);
    }
    const originalIntersectionObserver = global.IntersectionObserver;
    global.IntersectionObserver = MockObserver;

    try {
      mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });
      render(<PttChatWidget />);
      expandWidget();
      await screen.findByText('大家早安！');

      const secondPushEl = document.querySelector('[data-push-index="1"]') as HTMLElement;
      const fakeEntry = { isIntersecting: true, target: secondPushEl } as unknown as IntersectionObserverEntry;
      act(() => {
        capturedCallback([fakeEntry], {} as IntersectionObserver);
      });

      act(() => {
        jest.advanceTimersByTime(10000);
      });

      await waitFor(() => {
        expect(savePttReadState).toHaveBeenCalledWith('uid-1', 'intraday', '20260806', 1);
      });
    } finally {
      global.IntersectionObserver = originalIntersectionObserver;
      jest.useRealTimers();
    }
  });

  it('切換分頁時，前一個分頁尚未觸發的已讀位置寫入不會被取消', async () => {
    jest.useFakeTimers({ doNotFake: ['queueMicrotask'] });

    const capturedCallbacks: IntersectionObserverCallback[] = [];
    class MockObserver implements IntersectionObserver {
      readonly root: Element | Document | null = null;
      readonly rootMargin = '';
      readonly thresholds: ReadonlyArray<number> = [];
      constructor(callback: IntersectionObserverCallback) {
        capturedCallbacks.push(callback);
      }
      observe = jest.fn();
      unobserve = jest.fn();
      disconnect = jest.fn();
      takeRecords = jest.fn(() => []);
    }
    const originalIntersectionObserver = global.IntersectionObserver;
    global.IntersectionObserver = MockObserver;

    const afterhoursPosts: PttPush[] = [
      { push_tag: '推', userid: 'nightowl', content: '收盤閒聊', time: '08/06 14:00' },
      { push_tag: '推', userid: 'nightowl2', content: '再聊一句', time: '08/06 14:01' },
    ];
    mockSubscribeToPttPosts.mockImplementation(
      (requestedSession: string, _date: unknown, callback: (posts: PttPush[]) => void) => {
        callback(requestedSession === 'afterhours' ? afterhoursPosts : samplePosts);
        return jest.fn();
      }
    );

    try {
      mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });
      render(<PttChatWidget />);
      expandWidget();
      await screen.findByText('大家早安！');

      // 在盤中閒聊捲到第 2 則，排一個 10 秒後要寫入的 debounce
      const intradayCallback = capturedCallbacks[capturedCallbacks.length - 1];
      const intradayTargetEl = document.querySelector('[data-push-index="1"]') as HTMLElement;
      act(() => {
        intradayCallback(
          [{ isIntersecting: true, target: intradayTargetEl } as unknown as IntersectionObserverEntry],
          {} as IntersectionObserver
        );
      });

      // 還沒到 10 秒就切到盤後閒聊
      act(() => {
        jest.advanceTimersByTime(5000);
      });
      fireEvent.click(screen.getByRole('button', { name: '盤後閒聊' }));
      await screen.findByText('收盤閒聊');

      // 在盤後閒聊也捲到第 2 則，排另一個 10 秒 debounce
      const afterhoursCallback = capturedCallbacks[capturedCallbacks.length - 1];
      const afterhoursTargetEl = document.querySelector('[data-push-index="1"]') as HTMLElement;
      act(() => {
        afterhoursCallback(
          [{ isIntersecting: true, target: afterhoursTargetEl } as unknown as IntersectionObserverEntry],
          {} as IntersectionObserver
        );
      });

      act(() => {
        jest.advanceTimersByTime(10000);
      });

      await waitFor(() => {
        expect(savePttReadState).toHaveBeenCalledWith('uid-1', 'intraday', '20260806', 1);
      });
      expect(savePttReadState).toHaveBeenCalledWith('uid-1', 'afterhours', '20260806', 1);
    } finally {
      global.IntersectionObserver = originalIntersectionObserver;
      jest.useRealTimers();
    }
  });

  describe('大量推文的渲染範圍限制', () => {
    const makeManyPosts = (count: number): PttPush[] =>
      Array.from({ length: count }, (_, i) => ({
        push_tag: '推',
        userid: `user${i}`,
        content: `訊息${i}`,
        time: '08/06 10:00',
      }));

    /** jsdom 沒有版面，手動指定捲動容器尺寸後觸發 scroll 事件 */
    function scrollList(list: HTMLElement, metrics: { scrollTop: number; scrollHeight: number; clientHeight: number }) {
      Object.defineProperty(list, 'scrollHeight', { configurable: true, value: metrics.scrollHeight });
      Object.defineProperty(list, 'clientHeight', { configurable: true, value: metrics.clientHeight });
      list.scrollTop = metrics.scrollTop;
      fireEvent.scroll(list);
    }

    it('推文超過 1200 則時只渲染最新 1200 則', async () => {
      mockSubscribeToPttPosts.mockImplementation((_s: unknown, _d: unknown, callback: (posts: PttPush[]) => void) => {
        callback(makeManyPosts(2500));
        return jest.fn();
      });
      mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

      render(<PttChatWidget />);
      expandWidget();

      expect(await screen.findByText('訊息2499', {}, { timeout: 5000 })).toBeInTheDocument();
      expect(screen.getByText('訊息1300')).toBeInTheDocument();
      expect(screen.queryByText('訊息1299')).not.toBeInTheDocument();
      expect(document.querySelectorAll('[data-push-index]')).toHaveLength(1200);
    });

    it('捲到頂時自動多渲染 1200 則更早的訊息，索引維持絕對位置', async () => {
      mockSubscribeToPttPosts.mockImplementation((_s: unknown, _d: unknown, callback: (posts: PttPush[]) => void) => {
        callback(makeManyPosts(2500));
        return jest.fn();
      });
      mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

      render(<PttChatWidget />);
      expandWidget();
      await screen.findByText('訊息2499', {}, { timeout: 5000 });

      scrollList(screen.getByTestId('ptt-message-list'), { scrollTop: 0, scrollHeight: 20000, clientHeight: 600 });

      expect(await screen.findByText('訊息100', {}, { timeout: 5000 })).toBeInTheDocument();
      expect(document.querySelectorAll('[data-push-index]')).toHaveLength(2400);
      expect(document.querySelector('[data-push-index="100"]')).toBeInTheDocument();
    });

    it('捲動到中間（未到頂/底）時不會載入更多', async () => {
      mockSubscribeToPttPosts.mockImplementation((_s: unknown, _d: unknown, callback: (posts: PttPush[]) => void) => {
        callback(makeManyPosts(2500));
        return jest.fn();
      });
      mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

      render(<PttChatWidget />);
      expandWidget();
      await screen.findByText('訊息2499', {}, { timeout: 5000 });

      scrollList(screen.getByTestId('ptt-message-list'), { scrollTop: 5000, scrollHeight: 20000, clientHeight: 600 });

      expect(document.querySelectorAll('[data-push-index]')).toHaveLength(1200);
    });

    it('渲染範圍尚未到最新時，捲到底會自動往後多渲染 1200 則', async () => {
      mockGetPttReadState.mockResolvedValue(100);
      mockSubscribeToPttPosts.mockImplementation((_s: unknown, _d: unknown, callback: (posts: PttPush[]) => void) => {
        callback(makeManyPosts(2500));
        return jest.fn();
      });
      mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

      render(<PttChatWidget />);
      expandWidget();
      // 已讀位置 100 → 渲染範圍重設為 [50, 550)，最新推文尚未渲染
      await screen.findByText('訊息100', {}, { timeout: 5000 });
      expect(screen.queryByText('訊息2499')).not.toBeInTheDocument();
      expect(document.querySelectorAll('[data-push-index]')).toHaveLength(500);

      scrollList(screen.getByTestId('ptt-message-list'), { scrollTop: 19400, scrollHeight: 20000, clientHeight: 600 });

      expect(await screen.findByText('訊息1749', {}, { timeout: 5000 })).toBeInTheDocument();
      expect(document.querySelectorAll('[data-push-index]')).toHaveLength(1700);
    });

    it('已讀位置在渲染範圍之前時，會自動往前展開並捲到該則', async () => {
      mockGetPttReadState.mockResolvedValue(100);
      mockSubscribeToPttPosts.mockImplementation((_s: unknown, _d: unknown, callback: (posts: PttPush[]) => void) => {
        callback(makeManyPosts(2500));
        return jest.fn();
      });
      mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });
      const scrollIntoViewSpy = jest.spyOn(Element.prototype, 'scrollIntoView');

      render(<PttChatWidget />);
      expandWidget();

      expect(await screen.findByText('訊息100', {}, { timeout: 5000 })).toBeInTheDocument();
      await waitFor(() => expect(scrollIntoViewSpy).toHaveBeenCalled());
      expect(screen.queryByText('訊息49')).not.toBeInTheDocument();

      scrollIntoViewSpy.mockRestore();
    });

    it('推文不超過 1200 則時，捲到頂/底都不會改變渲染範圍', async () => {
      mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

      render(<PttChatWidget />);
      expandWidget();
      await screen.findByText('大家早安！');

      const list = screen.getByTestId('ptt-message-list');
      scrollList(list, { scrollTop: 0, scrollHeight: 1000, clientHeight: 600 });
      scrollList(list, { scrollTop: 400, scrollHeight: 1000, clientHeight: 600 });

      expect(document.querySelectorAll('[data-push-index]')).toHaveLength(samplePosts.length);
    });
  });

  it('頁面開著跨過換日時間點時，每分鐘重新計算日期並用新日期重新訂閱', async () => {
    jest.useFakeTimers({ doNotFake: ['queueMicrotask'] });
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    try {
      render(<PttChatWidget />);
      await waitFor(() => {
        expect(mockSubscribeToPttPosts).toHaveBeenCalledWith('intraday', '20260806', expect.any(Function));
      });

      // 模擬時間走到換日點：之後 getPttSessionDate 回傳新的日期
      mockGetPttSessionDate.mockReturnValue('20260807');
      act(() => {
        jest.advanceTimersByTime(60000);
      });

      await waitFor(() => {
        expect(mockSubscribeToPttPosts).toHaveBeenCalledWith('intraday', '20260807', expect.any(Function));
      });
      expect(mockGetPttReadState).toHaveBeenCalledWith('uid-1', 'intraday', '20260807');
    } finally {
      jest.useRealTimers();
    }
  });

  it('當天沒有推文時顯示上一篇，已讀位置記在該篇的日期', async () => {
    // 起始日期用台北今天，候選日期才會包含往前的平日
    const today = new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Taipei' }).format(new Date()).replace(/-/g, '');
    mockGetPttSessionDate.mockReturnValue(today);
    mockSubscribeToPttPosts.mockImplementation((_s: unknown, date: string, callback: (posts: PttPush[]) => void) => {
      callback(date === today ? [] : samplePosts);
      return jest.fn();
    });
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);
    expandWidget();

    expect(await screen.findByText('大家早安！')).toBeInTheDocument();
    const [, fallbackDate] = mockSubscribeToPttPosts.mock.calls[1];
    expect(fallbackDate < today).toBe(true);
    expect(mockGetPttReadState).toHaveBeenCalledWith('uid-1', 'intraday', fallbackDate);
  });

  it('切換分頁會用新的 session 重新訂閱', async () => {
    mockUseAuth.mockReturnValue({ user: { uid: 'uid-1' } });

    render(<PttChatWidget />);
    expandWidget();
    await screen.findByText('大家早安！');

    fireEvent.click(screen.getByRole('button', { name: '盤後閒聊' }));

    await waitFor(() => {
      expect(mockSubscribeToPttPosts).toHaveBeenCalledWith('afterhours', '20260806', expect.any(Function));
    });
  });
});
