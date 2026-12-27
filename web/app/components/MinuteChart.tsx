'use client'

import { useState, useMemo, useId, memo } from 'react'
import { ComposedChart, Line, Bar, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer, ReferenceDot, Customized } from 'recharts'
import type { MinuteChartPoint } from '../types/minuteData'
import { computePriceAxis, getAxisPrices }from '../lib/priceAxis'
import {
  DAY_TIME_RANGE,
  NIGHT_TIME_RANGE,
  buildChartRows,
  buildGradientStops,
  isFlatLine,
  normalizeTime,
  type MinuteChartRow,
} from '../lib/minuteChartData'
import { BUCKET_PCT, bucketVolumeProfile, type VolumeProfile } from '../lib/volumeProfile'
import VolumeProfileLayer, { VOLUME_PROFILE_WIDTH } from './VolumeProfileLayer'

interface MinuteChartProps {
  data: MinuteChartPoint[] // 當前市場類型的資料
  title?: string
  marketType?: 'regular' | 'after_hours' // 市場類型：日盤或夜盤
  isLoading?: boolean // 是否載入中
  referencePrice?: number // 基準價格（用於漲跌幅計算，Y軸中心）
  volumeProfile?: VolumeProfile // 當前盤別的分價量
}

/** 圖例項目 */
interface LegendItem {
  value: string
  type: 'rect' | 'line'
  color: string
}

const LEGEND_WITH_TAIEX: LegendItem[] = [
  { value: '成交量', type: 'rect', color: '#3b82f6' },
  { value: '加權指數', type: 'line', color: '#eab308' },
  { value: '區間高低價', type: 'line', color: '#374151' }
]

const LEGEND_WITHOUT_TAIEX: LegendItem[] = [
  { value: '成交量', type: 'rect', color: '#3b82f6' },
  { value: '區間高低價', type: 'line', color: '#374151' }
]

interface CustomTooltipProps {
  active?: boolean
  payload?: Array<{ payload: MinuteChartRow }>
}

/**
 * 自訂 Tooltip 組件（專業淺色主題）
 */
const CustomTooltip = ({ active, payload }: CustomTooltipProps) => {
  if (active && payload && payload.length) {
    const data = payload[0].payload

    // 如果該時段沒有資料，不顯示 tooltip
    if (data.avg_price === null || data.high === null || data.low === null) {
      return null;
    }

    // 格式化時間：顯示完整時間
    const displayTime = data.time;

    return (
      <div className="bg-white/95 backdrop-blur-sm border border-gray-300 rounded-lg p-3 shadow-lg">
        <p className="font-semibold text-gray-800 dark:text-gray-100 mb-2 text-xs">{displayTime}</p>
        <div className="space-y-1 text-xs">
          <p className="text-gray-700 dark:text-gray-300">
            平均價: <span className="font-semibold text-blue-600">{data.avg_price.toFixed(0)}</span>
          </p>
          {data.taiex != null && (
            <p className="text-gray-700 dark:text-gray-300">
              加權指數: <span className="font-semibold text-yellow-600">{data.taiex.toFixed(2)}</span>
            </p>
          )}
          <p className="text-gray-700 dark:text-gray-300">
            最高價: <span className="font-semibold text-red-600">{data.high.toFixed(0)}</span>
          </p>
          <p className="text-gray-700 dark:text-gray-300">
            最低價: <span className="font-semibold text-green-600">{data.low.toFixed(0)}</span>
          </p>
          <p className="text-gray-700 dark:text-gray-300">
            成交量: <span className="font-semibold">{data.volume.toLocaleString()}</span>
          </p>
          <div className="flex gap-3 pt-1 border-t border-gray-200 dark:border-gray-700 mt-2">
            <p className="text-red-600 text-xs">
              買: {data.buy_volume.toLocaleString()}
            </p>
            <p className="text-green-600 text-xs">
              賣: {data.sell_volume.toLocaleString()}
            </p>
          </div>
        </div>
      </div>
    )
  }
  return null
}

/**
 * 分鐘級線路圖組件
 * - 平均價格折線圖（單一 Line，顏色依各分鐘成交量以漸層呈現）
 * - 高低價格淡色線
 * - 成交量柱狀圖背景
 *
 * 每秒收到即時 K 棒時只有最後一根分鐘線的數值會變（資料點數量不變）。
 */
const MinuteChart = ({ data, title = '分鐘級走勢', marketType = 'regular', isLoading = false, referencePrice, volumeProfile }: MinuteChartProps) => {
  // 控制是否顯示高低價線（預設關閉）
  const [showHighLow, setShowHighLow] = useState(false);
  // 控制是否顯示加權指數線（預設開啟）
  const [showTaiex, setShowTaiex] = useState(true);
  // 分價量級距（基準價的百分比）
  const [bucketPct, setBucketPct] = useState<number>(BUCKET_PCT.default);
  // 漸層 id 需唯一；useId 產生的冒號在 url(#...) 中不合法，先移除
  const gradientId = `avgGradient${useId().replace(/[^a-zA-Z0-9]/g, '')}`;

  // 時間標準化為 'HH:mm'
  const normalizedData = useMemo(
    () => data.map(item => ({ ...item, time: normalizeTime(item.time) })),
    [data]
  );

  // 對齊固定時間範圍；資料每秒都會換新，直接整批重算（見 minuteChartData.ts）
  const timeRange = marketType === 'regular' ? DAY_TIME_RANGE : NIGHT_TIME_RANGE;
  const chartData = useMemo(() => buildChartRows(normalizedData, timeRange), [normalizedData, timeRange]);
  const gradientStops = useMemo(() => buildGradientStops(chartData), [chartData]);

  // 平均價線：至少兩個點且不是水平線才使用漸層，否則用最後一個點的顏色
  const lineStroke = useMemo(() => {
    if (gradientStops.length >= 2 && !isFlatLine(chartData)) return `url(#${gradientId})`;
    const lastRow = [...chartData].reverse().find(row => row.avg_price !== null);
    return lastRow?.color ?? '#3b82f6';
  }, [gradientStops, chartData, gradientId]);

  const hasData = normalizedData.length > 0;

  // 檢查是否有加權指數資料（僅日盤）
  const hasTaiex = hasData && normalizedData.some(d => d.taiex != null);
  const legendPayload = hasTaiex ? LEGEND_WITH_TAIEX : LEGEND_WITHOUT_TAIEX;

  // 生成整點刻度（用於橫軸標籤）
  const hourTicks = useMemo(() => {
    if (marketType === 'regular') {
      // 日盤：08-13（整點）
      return ['08:00', '09:00', '10:00', '11:00', '12:00', '13:00'];
    } else {
      // 夜盤：15-05（整點，跨日）
      return ['15:00', '16:00', '17:00', '18:00', '19:00', '20:00', '21:00', '22:00', '23:00', '00:00', '01:00', '02:00', '03:00', '04:00', '05:00'];
    }
  }, [marketType]);

  // 計算價格資料
  // 含加權指數；盤前指數已在 buildChartRows 排除
  const prices = getAxisPrices(chartData);

  // 計算 Y 軸範圍和刻度：有基準價時以基準價為中心（尚無分鐘資料也一樣）
  const priceAxis = computePriceAxis(prices, referencePrice);

  // 分價量依級距分組；沒有基準價時無法決定級距，不顯示
  const buckets = useMemo(
    () => bucketVolumeProfile(volumeProfile ?? {}, referencePrice ?? 0, bucketPct),
    [volumeProfile, referencePrice, bucketPct]
  );

  // 計算成交量最大值
  const maxVolume = hasData ? Math.max(...normalizedData.map(d => d.volume)) : 1000;

  // 找出當前盤面的最高價和最低價的位置（標記在平均價線上）
  let highestPoint: { time: string; price: number } | null = null;
  let lowestPoint: { time: string; price: number } | null = null;
  if (hasData && normalizedData.length > 0) {
    const highestPrice = Math.max(...normalizedData.map(d => d.high));
    const lowestPrice = Math.min(...normalizedData.map(d => d.low));
    const highPoint = normalizedData.find(d => d.high === highestPrice);
    const lowPoint = normalizedData.find(d => d.low === lowestPrice);
    
    if (highPoint) {
      highestPoint = { time: highPoint.time, price: highestPrice };
    }
    if (lowPoint) {
      lowestPoint = { time: lowPoint.time, price: lowestPrice };
    }
  }

  return (
    <div className="bg-white dark:bg-gray-800 rounded-lg shadow-sm border border-gray-200 dark:border-gray-700 p-6">
      <div className="flex items-center justify-between mb-4">
        <h3 className="text-base font-semibold text-gray-800 dark:text-gray-100">{title}</h3>
        <div className="flex items-center gap-3">
          {!isLoading && hasTaiex && (
            <label className="flex items-center gap-1.5 text-xs text-gray-600 dark:text-gray-400 cursor-pointer hover:text-gray-800 dark:hover:text-gray-100 transition-colors">
              <input
                type="checkbox"
                checked={showTaiex}
                onChange={(e) => setShowTaiex(e.target.checked)}
                className="w-3.5 h-3.5 text-blue-600 rounded border-gray-300 focus:ring-2 focus:ring-blue-500 focus:ring-offset-0 cursor-pointer"
              />
              <span>加權指數</span>
            </label>
          )}
          {!isLoading && (
            <label className="flex items-center gap-1.5 text-xs text-gray-600 dark:text-gray-400 cursor-pointer hover:text-gray-800 dark:hover:text-gray-100 transition-colors">
              <input
                type="checkbox"
                checked={showHighLow}
                onChange={(e) => setShowHighLow(e.target.checked)}
                className="w-3.5 h-3.5 text-blue-600 rounded border-gray-300 focus:ring-2 focus:ring-blue-500 focus:ring-offset-0 cursor-pointer"
              />
              <span>區間高低價</span>
            </label>
          )}
          {isLoading && (
            <span className="text-sm text-gray-400 animate-pulse">載入中...</span>
          )}
        </div>
      </div>
      
      {!isLoading && !!referencePrice && (
        <label className="flex items-center justify-end gap-2 mb-2 text-xs text-gray-600 dark:text-gray-400">
          <span>分價量級距</span>
          <input
            type="range"
            min={BUCKET_PCT.min}
            max={BUCKET_PCT.max}
            step={BUCKET_PCT.step}
            value={bucketPct}
            onChange={(e) => setBucketPct(Number(e.target.value))}
            className="w-32 cursor-pointer accent-blue-600"
          />
          <span className="w-24 tabular-nums">
            {bucketPct.toFixed(2)}%（{Math.round((referencePrice * bucketPct) / 100)} 點）
          </span>
        </label>
      )}

      <ResponsiveContainer width="100%" height={400}>
        <ComposedChart data={chartData} margin={{ top: 10, right: VOLUME_PROFILE_WIDTH, left: 0, bottom: 30 }}>
          <defs>
            <linearGradient id={gradientId} x1="0" y1="0" x2="1" y2="0">
              {gradientStops.map((stop, index) => (
                <stop key={index} offset={stop.offset} stopColor={stop.color} />
              ))}
            </linearGradient>
          </defs>

          <CartesianGrid strokeDasharray="3 3" stroke="#e5e7eb" vertical={false} />
          
          {/* X 軸：時間（只在整點顯示標籤） */}
          <XAxis 
            dataKey="time"
            type="category"
            tick={{ fontSize: 11, fill: '#6b7280' }}
            tickLine={false}
            axisLine={{ stroke: '#e5e7eb' }}
            angle={0}
            textAnchor="middle"
            height={50}
            ticks={hourTicks}
            tickFormatter={(value: string) => {
              // 顯示小時部分
              if (value.includes(':')) {
                return value.split(':')[0];
              }
              return value;
            }}
          />
          
          {/* 左側 Y 軸：價格（以基準價為中心，1% 為間隔，基準以上紅色，以下綠色） */}
          <YAxis 
            yAxisId="price"
            type="number"
            domain={priceAxis?.domain ?? [0, 1]}
            ticks={priceAxis?.ticks}
            tick={priceAxis !== null && ((props) => {
              const { x, y, payload } = props;
              const value = payload.value;
              // 基準以上顯示紅色，基準以下顯示綠色，基準本身顯示黑色
              let color = '#6b7280'; // 預設灰色
              if (referencePrice && referencePrice > 0) {
                if (value > referencePrice) {
                  color = '#ef4444'; // 紅色
                } else if (value < referencePrice) {
                  color = '#22c55e'; // 綠色
                } else {
                  color = '#1f2937'; // 黑色（基準價）
                }
              }
              return (
                <text 
                  x={x} 
                  y={y} 
                  dx={-5} 
                  dy={4} 
                  textAnchor="end" 
                  fontSize={11} 
                  fill={color}
                >
                  {value.toFixed(0)}
                </text>
              );
            })}
            tickLine={false}
            axisLine={{ stroke: '#e5e7eb' }}
            width={60}
            allowDataOverflow={false}
          />
          
          {/* 右側 Y 軸：成交量（隱藏） */}
          <YAxis 
            yAxisId="volume"
            orientation="right"
            domain={[0, maxVolume * 5]}
            hide={true}
          />
          
          <Tooltip content={<CustomTooltip />} />
          
          <Legend 
            wrapperStyle={{ fontSize: '11px', color: '#374151' }}
            iconType="line"
            iconSize={10}
            payload={legendPayload}
          />
          
          {/* 成交量柱狀圖（背景，淡藍色） */}
          <Bar 
            yAxisId="volume"
            dataKey="volume" 
            fill="#3b82f6" 
            opacity={0.7}
            name="成交量"
            radius={[2, 2, 0, 0]}
            isAnimationActive={false}
          />
          
          {/* 最低價線（黑色細虛線）- 根據選項顯示 */}
          {showHighLow && (
            <Line 
              yAxisId="price"
              type="monotone" 
              dataKey="low" 
              stroke="#374151" 
              strokeWidth={1}
              dot={false}
              strokeDasharray="3 3"
              name="區間高低價"
              opacity={0.6}
              connectNulls={false}
            />
          )}
          
          {/* 最高價線（黑色細虛線）- 根據選項顯示 */}
          {showHighLow && (
            <Line 
              yAxisId="price"
              type="monotone" 
              dataKey="high" 
              stroke="#374151" 
              strokeWidth={1}
              dot={false}
              strokeDasharray="3 3"
              name="區間高低價"
              opacity={0.6}
              connectNulls={false}
            />
          )}
          
          {/* 平均價線：單一 Line，顏色依各分鐘成交量以漸層呈現 */}
          <Line
            yAxisId="price"
            type="monotone"
            dataKey="avg_price"
            stroke={lineStroke}
            strokeWidth={2}
            dot={false}
            activeDot={false}
            connectNulls={false}
            isAnimationActive={false}
          />
          
          {/* 加權指數線（淺黃色細線，僅日盤有資料時顯示，盤前不顯示） */}
          {hasTaiex && showTaiex && (
            <Line 
              yAxisId="price"
              type="monotone" 
              dataKey="taiex"
              stroke="#fde68a"
              strokeWidth={1.5}
              dot={false}
              activeDot={{ r: 4 }}
              name="加權指數"
              connectNulls={false}
              isAnimationActive={false}
            />
          )}
          
          {/* 右側分價量 */}
          <Customized component={<VolumeProfileLayer buckets={buckets} />} />

          {/* 標記最高價位置 */}
          {highestPoint && referencePrice && (
            <ReferenceDot
              x={highestPoint.time}
              y={highestPoint.price}
              yAxisId="price"
              r={0}
              fill="transparent"
              stroke="transparent"
              strokeWidth={0}
              label={{
                value: highestPoint.price.toFixed(0),
                position: 'top',
                fill: '#374151',
                fontSize: 11,
                fontWeight: 400,
                offset: 5
              }}
            />
          )}
          
          {/* 標記最低價位置 */}
          {lowestPoint && referencePrice && (
            <ReferenceDot
              x={lowestPoint.time}
              y={lowestPoint.price}
              yAxisId="price"
              r={0}
              fill="transparent"
              stroke="transparent"
              strokeWidth={0}
              label={{
                value: lowestPoint.price.toFixed(0),
                position: 'bottom',
                fill: '#374151',
                fontSize: 11,
                fontWeight: 400,
                offset: 5
              }}
            />
          )}
        </ComposedChart>
      </ResponsiveContainer>
    </div>
  )
}

export default memo(MinuteChart);
