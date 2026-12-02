<!-- 管理后台首页：统计卡片 + 提问趋势折线图 + 文档分布饼图 + 活跃用户柱状图 -->
<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import type { EChartsOption } from 'echarts'
import { statsApi } from '@/api'
import ChartCard from '@/components/ChartCard.vue'

/** 主色，与全局 --app-accent 保持一致 */
const PRIMARY = '#245bd6'
const CHART_FONT = "'Inter', 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif"

const overview = ref({ user_count: 0, kb_count: 0, doc_count: 0, question_count: 0, today_question_count: 0 })
const trend = ref<{ dates: string[]; counts: number[] }>({ dates: [], counts: [] })
const distribution = ref<{ name: string; value: number }[]>([])
const activeUsers = ref<{ names: string[]; counts: number[] }>({ names: [], counts: [] })

/** 顶部统计卡片 */
const cards = computed(() => [
  { label: '用户总数', value: overview.value.user_count, icon: 'User' },
  { label: '知识库', value: overview.value.kb_count, icon: 'Collection' },
  { label: '文档数量', value: overview.value.doc_count, icon: 'Document' },
  {
    label: '累计提问',
    value: overview.value.question_count,
    icon: 'ChatDotRound',
    extra: `今日 ${overview.value.today_question_count}`,
  },
])

/** 近 7 天提问趋势折线图 */
const trendOption = computed<EChartsOption>(() => ({
  tooltip: {
    trigger: 'axis',
    backgroundColor: '#1c2430',
    borderWidth: 0,
    padding: [8, 10],
    textStyle: { color: '#fff', fontSize: 12, fontFamily: CHART_FONT },
  },
  grid: {
    left: 8,
    right: 16,
    top: 24,
    bottom: 8,
    outerBoundsMode: 'same',
    outerBoundsContain: 'axisLabel',
  },
  xAxis: {
    type: 'category',
    data: trend.value.dates,
    boundaryGap: false,
    axisTick: { show: false },
    axisLine: { lineStyle: { color: '#e3e6eb' } },
    axisLabel: { color: '#6b7686', fontSize: 12, fontFamily: CHART_FONT },
  },
  yAxis: {
    type: 'value',
    minInterval: 1,
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: '#6b7686', fontSize: 12, fontFamily: CHART_FONT },
    splitLine: { lineStyle: { color: '#eef0f3', type: 'dashed' } },
  },
  series: [
    {
      name: '提问数',
      type: 'line',
      smooth: true,
      showSymbol: false,
      symbol: 'circle',
      symbolSize: 5,
      data: trend.value.counts,
      lineStyle: { color: PRIMARY, width: 2 },
      itemStyle: { color: PRIMARY },
      areaStyle: {
        color: {
          type: 'linear',
          x: 0,
          y: 0,
          x2: 0,
          y2: 1,
          colorStops: [
            { offset: 0, color: 'rgba(36, 91, 214, 0.16)' },
            { offset: 1, color: 'rgba(36, 91, 214, 0)' },
          ],
        },
      },
    },
  ],
}))

/** 知识库文档分布饼图：用蓝色深浅 + 中性灰表达分组，不引入第二种强调色 */
const pieOption = computed<EChartsOption>(() => ({
  tooltip: {
    trigger: 'item',
    formatter: '{b}：{c} 篇（{d}%）',
    backgroundColor: '#1c2430',
    borderWidth: 0,
    padding: [8, 10],
    textStyle: { color: '#fff', fontSize: 12, fontFamily: CHART_FONT },
  },
  legend: {
    bottom: 0,
    type: 'scroll',
    icon: 'circle',
    itemWidth: 8,
    itemHeight: 8,
    itemGap: 16,
    textStyle: { color: '#4e5a6a', fontSize: 12, fontFamily: CHART_FONT },
  },
  color: ['#245bd6', '#5f86e3', '#92abec', '#c4d3f6', '#99a2b0', '#d3d8e0'],
  series: [
    {
      type: 'pie',
      radius: ['46%', '68%'],
      center: ['50%', '43%'],
      avoidLabelOverlap: true,
      itemStyle: { borderColor: '#fff', borderWidth: 2 },
      label: { show: false },
      labelLine: { show: false },
      emphasis: {
        label: {
          show: true,
          fontSize: 12,
          fontWeight: 600,
          color: '#4e5a6a',
          formatter: '{b} {c} 篇',
        },
      },
      data: distribution.value,
    },
  ],
}))

/** 活跃用户 Top5 柱状图（横向，名字较长时更易读） */
const barOption = computed<EChartsOption>(() => ({
  tooltip: {
    trigger: 'axis',
    axisPointer: { type: 'shadow' },
    backgroundColor: '#1c2430',
    borderWidth: 0,
    padding: [8, 10],
    textStyle: { color: '#fff', fontSize: 12, fontFamily: CHART_FONT },
  },
  grid: {
    left: 8,
    right: 28,
    top: 8,
    bottom: 8,
    outerBoundsMode: 'same',
    outerBoundsContain: 'axisLabel',
  },
  xAxis: {
    type: 'value',
    minInterval: 1,
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: '#6b7686', fontSize: 12, fontFamily: CHART_FONT },
    splitLine: { lineStyle: { color: '#eef0f3', type: 'dashed' } },
  },
  // 倒序让第一名显示在最上方
  yAxis: {
    type: 'category',
    data: [...activeUsers.value.names].reverse(),
    axisLine: { show: false },
    axisTick: { show: false },
    axisLabel: { color: '#4e5a6a', fontSize: 12, fontFamily: CHART_FONT },
  },
  series: [
    {
      name: '提问数',
      type: 'bar',
      barWidth: 16,
      data: [...activeUsers.value.counts].reverse(),
      itemStyle: { color: PRIMARY, borderRadius: [0, 4, 4, 0] },
      label: { show: true, position: 'right', color: '#6b7686', fontSize: 12 },
    },
  ],
}))

/** 并行加载全部统计数据 */
async function loadData() {
  const [o, t, d, a] = await Promise.all([
    statsApi.overview(),
    statsApi.trend(),
    statsApi.docDistribution(),
    statsApi.activeUsers(),
  ])
  overview.value = o
  trend.value = t
  distribution.value = d
  activeUsers.value = a
}

onMounted(loadData)
</script>
<template>
  <div class="dashboard">
    <div class="stat-grid">
      <div v-for="c in cards" :key="c.label" class="stat-card">
        <div class="stat-top">
          <span class="stat-label">{{ c.label }}</span>
          <span class="stat-icon">
            <el-icon :size="17"><component :is="c.icon" /></el-icon>
          </span>
        </div>
        <div class="stat-value">{{ c.value }}</div>
        <div v-if="c.extra" class="stat-extra">{{ c.extra }}</div>
      </div>
    </div>

    <div class="chart-grid">
      <ChartCard class="chart-trend" title="近 7 天提问趋势" :option="trendOption" height="clamp(260px, 20vh, 340px)" />
      <ChartCard class="chart-pie" title="知识库文档分布" :option="pieOption" height="clamp(260px, 20vh, 340px)" />
      <ChartCard class="chart-bar" title="活跃用户 Top5" :option="barOption" height="clamp(200px, 14vh, 260px)" />
    </div>
  </div>
</template>
<style scoped>
.dashboard {
  display: flex;
  flex-direction: column;
}

.stat-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
  gap: 16px;
}

.stat-card {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 18px 20px;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-lg);
  background: var(--app-surface);
  box-shadow: var(--app-shadow-sm);
}

.stat-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.stat-label {
  color: var(--app-text-muted);
  font-size: 12.5px;
  letter-spacing: 0.02em;
}

.stat-icon {
  display: grid;
  place-items: center;
  width: 32px;
  height: 32px;
  border: 1px solid var(--app-border);
  border-radius: 8px;
  background: var(--app-surface-muted);
  color: var(--app-text-secondary);
}

.stat-value {
  font-size: 28px;
  font-weight: 600;
  line-height: 1.15;
  letter-spacing: -0.02em;
  color: var(--app-text);
  font-variant-numeric: tabular-nums;
}

.stat-extra {
  align-self: flex-start;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--app-accent-soft);
  color: var(--app-accent);
  font-size: 11.5px;
  line-height: 1.6;
}

.chart-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.9fr) minmax(0, 1fr);
  gap: 16px;
  margin-top: 16px;
}

.chart-bar {
  grid-column: 1 / -1;
}

@media (max-width: 1080px) {
  .chart-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 560px) {
  .stat-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 12px;
  }

  .stat-card {
    gap: 8px;
    padding: 14px;
  }

  .stat-value {
    font-size: 24px;
  }

  .stat-label {
    font-size: 12px;
  }

  .stat-icon {
    width: 28px;
    height: 28px;
  }

  .chart-grid {
    gap: 12px;
    margin-top: 12px;
  }
}
</style>
