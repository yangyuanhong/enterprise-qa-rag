<!-- ECharts 图表卡片：传入 title 和 option 即可渲染，窗口缩放时自动调整大小 -->
<script lang="ts" setup name="ChartCard">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as echarts from 'echarts/core'
import { BarChart, LineChart, PieChart } from 'echarts/charts'
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import type { EChartsOption } from 'echarts'

// 只注册本项目用到的图表与组件，避免 echarts 全量打包。
echarts.use([
  LineChart,
  PieChart,
  BarChart,
  GridComponent,
  TooltipComponent,
  LegendComponent,
  CanvasRenderer,
])

const props = defineProps<{
  /** 卡片标题 */
  title: string
  /** ECharts 配置项 */
  option: EChartsOption
  /** 图表高度 */
  height?: string
}>()

const chartRef = ref<HTMLDivElement>()
let chart: ReturnType<typeof echarts.init> | null = null
let observer: ResizeObserver | null = null

onMounted(() => {
  chart = echarts.init(chartRef.value!)
  chart.setOption(props.option)
  // 监听容器尺寸变化（比窗口 resize 更准确，侧边栏折叠时也能触发）
  observer = new ResizeObserver(() => chart?.resize())
  observer.observe(chartRef.value!)
})

// 数据变化时重新渲染
watch(
  () => props.option,
  (opt) => chart?.setOption(opt, true),
  { deep: true },
)

// 组件销毁时释放图表实例，防止内存泄漏
onBeforeUnmount(() => {
  observer?.disconnect()
  chart?.dispose()
})
</script>
<template>
  <div class="chart-card">
    <div class="chart-title">{{ title }}</div>
    <div ref="chartRef" :style="{ height: height ?? '300px' }" role="img" :aria-label="title" />
  </div>
</template>
<style scoped>
.chart-card {
  padding: 20px 22px;
  border: 1px solid var(--app-border);
  border-radius: var(--app-radius-lg);
  background: var(--app-surface);
  box-shadow: var(--app-shadow-sm);
}

.chart-title {
  margin-bottom: 12px;
  color: var(--app-text);
  font-size: 14px;
  font-weight: 600;
  letter-spacing: 0.01em;
}

@media (max-width: 560px) {
  .chart-card {
    padding: 16px;
  }
}
</style>