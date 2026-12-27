import type { VolumeBucket } from '../lib/volumeProfile'

/** 分價量圖佔用的右側寬度（px） */
export const VOLUME_PROFILE_WIDTH = 110

interface ChartGeometry {
  offset?: { left: number; top: number; width: number; height: number }
  yAxisMap?: Record<string, { scale: (value: number) => number }>
}

interface VolumeProfileLayerProps extends ChartGeometry {
  buckets: VolumeBucket[]
}

/**
 * 走勢圖右側的分價量橫條。由 Recharts 的 Customized 注入繪圖區與價格軸比例尺，
 * 因此與左側價格刻度完全對齊；紅色為外盤、綠色為內盤、灰色為無法判定。
 */
const VolumeProfileLayer = ({ buckets, offset, yAxisMap }: VolumeProfileLayerProps) => {
  const scale = yAxisMap?.price?.scale
  if (!offset || !scale || buckets.length === 0) return null

  const x = offset.left + offset.width + 8
  const maxWidth = VOLUME_PROFILE_WIDTH - 10
  const maxTotal = Math.max(...buckets.map((bucket) => bucket.total))
  const bottom = offset.top + offset.height

  return (
    <g>
      {buckets.map((bucket) => {
        const top = Math.max(offset.top, scale(bucket.high))
        const height = Math.min(bottom, scale(bucket.low)) - top
        if (height <= 0) return null

        const unit = maxWidth / maxTotal
        const segments = [
          { width: bucket.buy * unit, fill: '#ef4444' },
          { width: bucket.sell * unit, fill: '#22c55e' },
          { width: (bucket.total - bucket.buy - bucket.sell) * unit, fill: '#9ca3af' },
        ]
        let cursor = x

        return (
          <g key={bucket.low}>
            <title>
              {`${Math.ceil(bucket.low)} - ${Math.ceil(bucket.high) - 1}\n成交 ${bucket.total.toLocaleString()}（外 ${bucket.buy.toLocaleString()} / 內 ${bucket.sell.toLocaleString()}）`}
            </title>
            {segments.map((segment) => {
              const start = cursor
              cursor += segment.width
              return (
                <rect
                  key={segment.fill}
                  x={start}
                  y={top}
                  width={segment.width}
                  height={Math.max(1, height - 1)}
                  fill={segment.fill}
                  opacity={0.75}
                />
              )
            })}
          </g>
        )
      })}
    </g>
  )
}

export default VolumeProfileLayer
