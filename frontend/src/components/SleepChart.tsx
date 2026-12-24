import { useMemo } from 'react'
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import type { SleepPoint } from '@/api/client'
import { barEndLabel } from '@/components/ChartEndLabels'
import { ChartStateWrapper } from '@/components/ChartStateWrapper'
import { ChartTooltip } from '@/components/ChartTooltip'
import { ExpandableChartCard } from '@/components/ExpandableChartCard'
import { useSleep } from '@/hooks/queries'
import { DATE_COLUMN, useBucketedChart } from '@/hooks/useBucketedChart'
import { useChartDialog } from '@/hooks/useChartDialog'
import { axisScale } from '@/lib/axisScale'
import {
  CHART_ANIMATION_DURATION,
  CHART_BAR_RADIUS,
  CHART_GRID_PROPS,
  CHART_MAX_BAR_SIZE,
  CHART_X_AXIS_PROPS,
  CHART_Y_AXIS_PROPS,
} from '@/lib/chartStyle'
import { formatAxisNumber } from '@/lib/formatNumber'
import {
  excludedNightsNote,
  labelIndex,
  partialBarShape,
  withPartialSuffix,
} from '@/lib/partialBuckets'
import { seriesStats, statEntries } from '@/lib/seriesStats'
import type { Bucket, DateRange } from '@/lib/timeRange'

function sleepCells(point: SleepPoint) {
  const hours = withPartialSuffix(formatAxisNumber(point.hours), point.partial)
  const excluded = excludedNightsNote(point.excluded_nights)
  return { hours: excluded ? `${hours} (${excluded})` : hours }
}

export function SleepChart({
  range: dashboardRange,
  bucket: dashboardBucket,
  color = 'var(--chart-2)',
}: {
  range: DateRange
  bucket: Bucket
  /** The metric group's hue (see MetricGroup.color). Defaults to the generic chart
   * color for a chart rendered outside a group. */
  color?: string
}) {
  const dialog = useChartDialog(dashboardRange, dashboardBucket)
  const { range, bucket } = dialog
  const { data, isLoading, error } = useSleep(range, { bucket })
  const { points, tickFormatter, labelFormatter, tableRows } = useBucketedChart(
    data?.points,
    bucket,
    sleepCells,
  )
  // Nights that weren't fully recorded are faded, unlabelled and left out of the stats, as
  // partial buckets are on every other bar chart (see lib/partialBuckets).
  const values = useMemo(
    () => points.map((p) => ({ date: p.date, value: p.hours, partial: p.partial })),
    [points],
  )
  const endIndex = useMemo(() => labelIndex(values), [values])
  const endLabel = useMemo(() => barEndLabel(endIndex), [endIndex])
  const scale = useMemo(
    () => axisScale(points.map((p) => p.hours), { zeroBaseline: true }),
    [points],
  )

  const stats = useMemo(() => {
    const entries = statEntries(seriesStats(values), formatAxisNumber)
    const partial = points.filter((p) => p.partial).length
    // When every bucket is partial the stats fall back to using them all (see seriesStats).
    const left = partial < points.length ? partial : 0
    const excluded = points.reduce((sum, p) => sum + p.excluded_nights, bucket === 'day' ? left : 0)
    if (excluded > 0) entries.push({ label: 'Incomplete nights excluded', value: String(excluded) })
    return entries
  }, [values, points, bucket])

  return (
    <ExpandableChartCard
      title="Sleep"
      dialog={dialog}
      stats={stats}
      // Week/month buckets are the average night in that bucket, not the bucket's total --
      // so this one spells its own unit rather than going through lib/units.ts, which would
      // read a bucketed total and suffix it "/wk".
      unit={bucket === 'day' ? 'hours' : 'avg hours/night'}
      tableColumns={[
        DATE_COLUMN,
        { key: 'hours', header: bucket === 'day' ? 'Hours' : 'Avg hours/night', numeric: true },
      ]}
      tableRows={tableRows}
      renderChart={(height) => (
        <ChartStateWrapper
          isLoading={isLoading}
          error={error}
          isEmpty={points.length === 0}
          height={height}
          errorMessage="Failed to load sleep data."
        >
          <ResponsiveContainer width="100%" height={height}>
            <BarChart data={points}>
              <CartesianGrid {...CHART_GRID_PROPS} />
              <XAxis {...CHART_X_AXIS_PROPS} tickFormatter={tickFormatter} />
              <YAxis
                {...CHART_Y_AXIS_PROPS}
                width={32}
                domain={scale?.domain}
                ticks={scale?.ticks}
                tickFormatter={scale?.format ?? formatAxisNumber}
              />
              <Tooltip content={ChartTooltip} labelFormatter={labelFormatter} />
              <Bar
                dataKey="hours"
                fill={color}
                radius={CHART_BAR_RADIUS}
                maxBarSize={CHART_MAX_BAR_SIZE}
                shape={partialBarShape}
                label={endLabel}
                animationDuration={CHART_ANIMATION_DURATION}
              />
            </BarChart>
          </ResponsiveContainer>
        </ChartStateWrapper>
      )}
    />
  )
}
