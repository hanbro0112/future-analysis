'use client';

/**
 * 期貨資訊分析首頁
 * 顯示台指期即時走勢圖與報價資訊
 *
 * 資料流：
 * - 初始化：讀一次 Firestore 小時文件（日盤 D00-D04、夜盤 N00-N13，最多 19 份）。
 * - 之後：price-analyzer 每秒透過 WebSocket 推送「目前分鐘 + 上一分鐘」的最新 K 棒，只更新走勢圖最後一根，不再輪詢 Firestore。
 * - 補讀：WebSocket 斷線後重連、收盤被 4403 關閉、或盤別／交易日換日（見 getSessionSyncKey）時，重新讀一次 Firestore。
 */

import { useState, useEffect, useRef, useMemo, useCallback } from 'react';
import QuoteCard from './components/QuoteCard';
import MinuteChart from './components/MinuteChart';
import DailyAnalysisCard from './components/DailyAnalysisCard';
import ChipReportCard from './components/ChipReportCard';
import ThemeToggle from './components/ThemeToggle';
import LoginScreen from './components/LoginScreen';
import { useWebSocket } from './lib/useWebSocket';
import { useAuth } from './lib/AuthContext';
import { auth } from './lib/firebase';
import { onIdTokenChanged } from 'firebase/auth';
import { resolveWsUrl } from './lib/wsUrl';

import {
  getTodayMinuteData,
  getDaySessionClosePrice,
  getTodayDailyReport,
  getVolumeProfile,
  type DailyReport
} from './lib/firestoreApi';
import {
  getDaySessionDateKey,
  getDefaultMarketType,
  getNightSessionDateKey,
  getReferencePriceDates,
  getSessionSyncKey,
  toCompactDateKey,
  type MarketType,
  type ReferencePriceDates
} from './lib/marketSession';
import { applyRealtimeBars } from './lib/realtimeBars';
import { mergeVolumeProfile, profileKey, type VolumeProfile } from './lib/volumeProfile';
import { generateQuoteFromMinuteData, toChartPoints } from './lib/dashboardData';
import type { MinuteBar } from './types/minuteData';

// Price Broadcaster WebSocket 網址（本地開發預設連 localhost，正式環境由環境變數指定）
// resolveWsUrl 會自動修正 http(s) 開頭、缺少 /ws/price 路徑等常見設定失誤
const WS_URL = resolveWsUrl(process.env.NEXT_PUBLIC_WS_URL);

/** 檢查盤別／交易日是否換日（需要重新讀取 Firestore）的間隔 */
const SYNC_CHECK_INTERVAL_MS = 15000;

/**
 * 將 YYYY-MM-DD 格式化為 MM/DD
 */
const formatDateKey = (dateKey: string): string => dateKey.slice(5).replace('-', '/');

/**
 * 獲取日盤顯示文字
 */
const getDaySessionLabel = (): string => {
  return `日盤 ${formatDateKey(getDaySessionDateKey())} (08:45-13:45)`;
};

/**
 * 獲取夜盤顯示文字
 */
const getNightSessionLabel = (): string => {
  return `夜盤 ${formatDateKey(getNightSessionDateKey())} (15:00-05:00)`;
};

/**
 * 取得日盤與夜盤的參考價（用於漲跌幅計算），只靠日期推算，不需等分鐘資料載入
 * - 夜盤：使用夜盤所屬交易日當天的日盤收盤價
 * - 日盤：使用前一交易日日盤收盤價
 * 兩個收盤價各讀一份小時文件並行取得，讀不到時回傳 null（由呼叫端退回開盤價）
 */
const fetchReferencePrices = async (
  dates: ReferencePriceDates
): Promise<{ day: number | null; night: number | null }> => {
  const [day, night] = await Promise.all([
    getDaySessionClosePrice('MXF', dates.day),
    getDaySessionClosePrice('MXF', dates.night)
  ]);
  return { day, night };
};

export default function Home() {
  const { user, loading: authLoading, signOut } = useAuth();

  if (authLoading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-gray-50 dark:bg-gray-900">
        <p className="text-sm text-gray-500 dark:text-gray-400">載入中...</p>
      </div>
    );
  }

  if (!user) {
    return <LoginScreen />;
  }

  return <Dashboard onSignOut={signOut} />;
}

function Dashboard({ onSignOut }: { onSignOut: () => Promise<void> }) {
  // 單一資料來源：日盤與夜盤全部的分鐘 K 棒；走勢圖、報價、分析都由它推導
  const [allMinuteData, setAllMinuteData] = useState<MinuteBar[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [marketType, setMarketType] = useState<MarketType>(getDefaultMarketType()); // 根據當前時間判斷預設盤面
  // 供 interval／非同步函式讀取最新的手動選擇狀態（閉包只建立一次）
  const isManualRef = useRef(false);
  const [dayReferencePrice, setDayReferencePrice] = useState<number | null>(null); // 日盤漲跌幅參考價
  const [nightReferencePrice, setNightReferencePrice] = useState<number | null>(null); // 夜盤漲跌幅參考價
  const [dailyReport, setDailyReport] = useState<DailyReport | null>(null); // 每日分析報告
  const [isDailyReportLoading, setIsDailyReportLoading] = useState(true); // 每日分析載入狀態

  // 分價量，key 為「交易日|盤別」
  const [volumeProfiles, setVolumeProfiles] = useState<Record<string, VolumeProfile>>({});

  // 目前已載入資料對應的盤別／交易日同步鍵，與最新的不同時代表換日或換盤，需重新讀取
  const loadedSyncKeyRef = useRef<string | null>(null);
  const isSyncingRef = useRef(false);
  const syncQueuedRef = useRef(false);

  // 是否已登入，用來決定是否開始建立 WebSocket 連線
  const [isSignedIn, setIsSignedIn] = useState(false);

  useEffect(() => {
    const unsubscribe = onIdTokenChanged(auth, (firebaseUser) => {
      setIsSignedIn(!!firebaseUser);
    });
    return unsubscribe;
  }, []);

  // 每次連線（含重連）都即時取得最新 Firebase ID Token，避免使用已過期的 Token 重連；
  // forceRefresh 為 true 時（上次連線因驗證失敗而關閉）強制向 Firebase 換發新 Token
  const getWsUrl = useCallback(async (forceRefresh: boolean): Promise<string | null> => {
    const firebaseUser = auth.currentUser;
    if (!firebaseUser) return null;

    try {
      const token = await firebaseUser.getIdToken(forceRefresh);
      return `${WS_URL}?token=${encodeURIComponent(token)}`;
    } catch {
      return null;
    }
  }, []);

  // WebSocket 即時 K 棒（尚未登入前不建立連線）
  const { prices: realtimePrices, bars: realtimeBars, isConnected: wsConnected, resyncCount } = useWebSocket(
    isSignedIn ? getWsUrl : null
  );

  const realtimePrice = useMemo(() => Object.values(realtimePrices)[0] || null, [realtimePrices]);
  const latestRealtimeBar = useMemo(() => Object.values(realtimeBars)[0] ?? null, [realtimeBars]);

  // 累計量只會增加，Firestore 與 WebSocket 的資料一律合併
  const mergeProfile = useCallback((key: string, incoming: VolumeProfile): void => {
    setVolumeProfiles((prev) => {
      const current = prev[key] ?? {};
      const merged = mergeVolumeProfile(current, incoming);
      return merged === current ? prev : { ...prev, [key]: merged };
    });
  }, []);

  /**
   * 從 Firestore 讀取今天的分鐘資料與參考價並套用到畫面
   * 讀取失敗（或讀到空資料）時，若仍是同一個盤面就保留畫面上由 WebSocket 累積的資料
   */
  const loadSnapshot = useCallback(async (): Promise<void> => {
    const syncKey = getSessionSyncKey();
    const referenceDates = getReferencePriceDates();
    const isSameSession = loadedSyncKeyRef.current === syncKey;

    try {
      const dayDate = getDaySessionDateKey();
      const nightDate = getNightSessionDateKey();
      const [data, referencePrices, dayProfile, nightProfile] = await Promise.all([
        getTodayMinuteData('MXF'), // 台指期商品代碼
        fetchReferencePrices(referenceDates),
        getVolumeProfile('MXF', toCompactDateKey(dayDate), 'regular'),
        getVolumeProfile('MXF', toCompactDateKey(nightDate), 'after_hours')
      ]);
      mergeProfile(profileKey(dayDate, 'regular'), dayProfile);
      mergeProfile(profileKey(nightDate, 'after_hours'), nightProfile);
      loadedSyncKeyRef.current = syncKey;

      setAllMinuteData((prev) => (data.length === 0 && isSameSession ? prev : data));

      // 參考價讀不到時：同一個盤面沿用原值，否則退回該盤第一筆開盤價
      const firstOpen = (type: MarketType): number =>
        data.find((bar) => bar.market_type === type)?.open ?? 0;
      setDayReferencePrice((prev) =>
        referencePrices.day ?? (isSameSession && prev ? prev : firstOpen('regular')));
      setNightReferencePrice((prev) =>
        referencePrices.night ?? (isSameSession && prev ? prev : firstOpen('after_hours')));

      // 依時間規則決定盤面；使用者手動選過就維持，該盤沒有資料就顯示空盤
      if (!isManualRef.current) {
        setMarketType(getDefaultMarketType());
      }
    } catch (error) {
      console.error('❌ 載入分鐘資料失敗:', error);
    }
  }, [mergeProfile]);

  // 同一時間只跑一個讀取；執行中又被要求時，結束後再補跑一次，不會漏掉
  const syncFromFirestore = useCallback(async (): Promise<void> => {
    if (isSyncingRef.current) {
      syncQueuedRef.current = true;
      return;
    }
    isSyncingRef.current = true;
    try {
      do {
        syncQueuedRef.current = false;
        await loadSnapshot();
      } while (syncQueuedRef.current);
    } finally {
      isSyncingRef.current = false;
    }
  }, [loadSnapshot]);

  // 初始化：讀一次 Firestore
  useEffect(() => {
    void syncFromFirestore().finally(() => setIsLoading(false));
  }, [syncFromFirestore]);

  // WebSocket 重連或收盤被關閉後補讀 Firestore（斷線期間漏掉的 K 棒、最後一根收盤 K 棒）
  const handledResyncCountRef = useRef(0);
  useEffect(() => {
    if (resyncCount === handledResyncCountRef.current) return;
    handledResyncCountRef.current = resyncCount;
    void syncFromFirestore();
  }, [resyncCount, syncFromFirestore]);

  // 盤別／交易日換日時重新讀取（08:30 日盤換日、08:45 切日盤、14:51 切夜盤…），取代過去每分鐘輪詢
  useEffect(() => {
    if (isLoading) return;

    const timer = setInterval(() => {
      if (getSessionSyncKey() !== loadedSyncKeyRef.current) {
        void syncFromFirestore();
      }
    }, SYNC_CHECK_INTERVAL_MS);
    return () => clearInterval(timer);
  }, [isLoading, syncFromFirestore]);

  // 每秒收到的即時 K 棒：覆蓋「目前分鐘」與「上一分鐘」，走勢圖只有最後一根在變
  useEffect(() => {
    if (!latestRealtimeBar || isLoading) return;
    setAllMinuteData((prev) => applyRealtimeBars(prev, latestRealtimeBar));
  }, [latestRealtimeBar, isLoading]);

  // 即時分價量：併入目前分鐘所屬的交易日與盤別
  useEffect(() => {
    if (!latestRealtimeBar) return;
    const { date, market_type } = latestRealtimeBar.current;
    mergeProfile(profileKey(date, market_type), latestRealtimeBar.profile);
  }, [latestRealtimeBar, mergeProfile]);

  // 讀取每日分析報告（僅首次載入，之後由使用者點擊更新圖示手動觸發）
  const loadDailyReport = useCallback(async () => {
    try {
      setIsDailyReportLoading(true);
      const report = await getTodayDailyReport();
      setDailyReport(report);
    } catch (error) {
      console.error('❌ 載入每日分析失敗:', error);
      setDailyReport(null);
    } finally {
      setIsDailyReportLoading(false);
    }
  }, []);

  useEffect(() => {
    loadDailyReport();
  }, [loadDailyReport]);

  // 以下全部由 allMinuteData 與目前盤別推導，不另外存狀態
  const currentReferencePrice = marketType === 'regular' ? dayReferencePrice : nightReferencePrice;

  const minuteData = useMemo(
    () => allMinuteData.filter((bar) => bar.market_type === marketType),
    [allMinuteData, marketType]
  );
  const chartData = useMemo(
    () => toChartPoints(minuteData, marketType === 'regular'),
    [minuteData, marketType]
  );
  const quote = useMemo(
    () => generateQuoteFromMinuteData(minuteData, currentReferencePrice),
    [minuteData, currentReferencePrice]
  );
  const sessionDate = marketType === 'regular' ? getDaySessionDateKey() : getNightSessionDateKey();
  const volumeProfile = volumeProfiles[profileKey(sessionDate, marketType)];
  const latestBar = minuteData[minuteData.length - 1];
  const latestAnalysis = latestBar?.analysis ?? null;
  // 目前顯示的盤別是否就是當前時段（即時報價只對當前時段有意義）
  const isCurrentSession = marketType === getDefaultMarketType();

  // 切換市場類型（日盤/夜盤）：手動選擇後不再自動切換盤面
  const handleMarketTypeChange = (newMarketType: MarketType) => {
    isManualRef.current = true;
    setMarketType(newMarketType);
  };

  return (
    <div className="min-h-screen bg-gray-50 dark:bg-gray-900">
      {/* 頁面標題 */}
      <header className="bg-white dark:bg-gray-800 border-b border-gray-200 dark:border-gray-700 shadow-sm">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-4">
          <div className="flex items-center justify-between">
            <div>
              <h1 className="text-xl font-bold text-gray-800 dark:text-gray-100">
                期貨資訊分析
              </h1>
              <p className="text-xs text-gray-500 dark:text-gray-400 mt-1">
                台指期即時走勢與多空分析
              </p>
            </div>
            <div className="flex items-center gap-2">
              {/* 主題切換按鈕 */}
              <ThemeToggle />
              {/* 登出按鈕 */}
              <button
                onClick={onSignOut}
                className="p-2 rounded-lg border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 hover:bg-gray-100 dark:hover:bg-gray-700 text-sm text-gray-700 dark:text-gray-200 transition-colors"
              >
                登出
              </button>
            </div>
          </div>
        </div>
      </header>

      {/* 主要內容 */}
      <main className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-8">
        {isLoading ? (
          <div className="text-center py-12">
            <div className="inline-block animate-spin rounded-full h-12 w-12 border-b-2 border-blue-600 dark:border-blue-400"></div>
            <p className="mt-4 text-gray-600 dark:text-gray-300">載入資料中...</p>
          </div>
        ) : (
          <>
            {/* 市場類型切換按鈕 */}
            <div className="mb-6 flex gap-2">
              <button
                onClick={() => handleMarketTypeChange('regular')}
                className={`px-5 py-2 rounded-lg text-sm font-medium transition-all ${
                  marketType === 'regular'
                    ? 'bg-blue-600 text-white shadow-md'
                    : 'bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700 border border-gray-300 dark:border-gray-600'
                }`}
              >
                {getDaySessionLabel()}
              </button>
              <button
                onClick={() => handleMarketTypeChange('after_hours')}
                className={`px-5 py-2 rounded-lg text-sm font-medium transition-all ${
                  marketType === 'after_hours'
                    ? 'bg-blue-600 text-white shadow-md'
                    : 'bg-white dark:bg-gray-800 text-gray-700 dark:text-gray-300 hover:bg-gray-50 dark:hover:bg-gray-700 border border-gray-300 dark:border-gray-600'
                }`}
              >
                {getNightSessionLabel()}
              </button>
            </div>

            {/* 台指期即時走勢 */}
            <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
              {/* 左側：報價卡片 */}
              <div className="lg:col-span-1">
                <QuoteCard 
                  quote={quote} 
                  realtimePrice={isCurrentSession && wsConnected ? realtimePrice : null}
                  referencePrice={currentReferencePrice}
                  analysis={latestAnalysis}
                  isConnected={wsConnected}
                  isCurrentSession={isCurrentSession}
                />
              </div>

              {/* 右側：分鐘級走勢圖 */}
              <div className="lg:col-span-2">
                <MinuteChart 
                  data={chartData}
                  title="台指期即時走勢"
                  marketType={marketType}
                  isLoading={isLoading}
                  referencePrice={currentReferencePrice}
                  volumeProfile={volumeProfile}
                />
              </div>
            </div>

            {/* 分隔線 */}
            <div className="my-8 border-t border-gray-200"></div>

            {/* 每日分析報告 */}
            <DailyAnalysisCard
              report={dailyReport}
              isLoading={isDailyReportLoading}
              onRefresh={loadDailyReport}
            />
            
            {/* 分隔線 */}
            <div className="my-8 border-t border-gray-200"></div>
            
            {/* 籌碼報告 */}
            <ChipReportCard />
          </>
        )}
      </main>
    </div>
  );
}

