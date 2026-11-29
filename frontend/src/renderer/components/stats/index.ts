/**
 * Statistics tab: deterministic aggregation ported from the DeepSeek harness
 * client-ui-stats package plus a read-only projection from the Atlas renderer's
 * existing session props.
 */

export type {
  LoadOlderResult, StatsCall, StatsCompactionMetrics, StatsCompactionState, StatsContribution,
  StatsEventKind, StatsEventMetrics, StatsImageRef, StatsLocation, StatsSnapshot, StatsStepMetrics,
  StatsStepState, StatsToolCount, StatsTurnMetrics, StatsUsage, StatsViewNode,
} from './stats-contract';
export {
  aggregateModelUsage, aggregateTotals, aggregateTurn, buildTurns, turnContext,
  type ContextMode, type StatsModelUsage, type StatsTotals,
} from './stats-aggregate';
export {
  compactionEventId, compactionMetrics, foldCompaction, newCompactionState,
  type StatsCompactionEvent, type StatsCompactionTextBlock,
} from './stats-compaction';
export {
  eventMetrics, locationTurnStep,
  type StatsEventContentBlock, type StatsEventInput, type StatsEventMessage,
} from './stats-event';
export {
  CALL_LIMIT, callArguments, clip, countLines, editDelta, fallbackState, foldEvent, isCodeMode,
  newState, promptOf, stepMetrics, toolSpanUnion, triggerSenderOf,
  type StatsAssistantMessage, type StatsAssistantStream, type StatsContentBlock,
  type StatsSessionEvent, type StatsStreamChunk, type StatsToolMessage, type StatsUserMessage,
} from './stats-fold';
export {
  DASH, barShare, formatChars, formatClock, formatDateTime, formatDateTimeShort, formatDateTimeMs,
  formatMs, formatPercent, formatStepClock, formatTokens, formatTokensDelta, formatTokensShort, formatTps,
} from './stats-format';
export {
  EMPTY_STATS_SNAPSHOT, StatsSnapshotBuilder, buildStatsSnapshot,
} from './stats-snapshot-builder';
export {
  totalsFromProjections, type StatsSessionProjection, type StatsTokenUsageProjection,
} from './stats-totals';
export { projectStats, type StatsProjectionInput } from './stats-projection';
export {
  COLUMNS, EMPTY_STEP_VIEW, StatsTable, TotalsRow, createViewState, defaultTurnOpen, isTimeRunning,
  totalSpan, turnRows,
  type StatsTableProps, type StepViewState, type ViewState,
} from './StatsTable';
export { StatsView, type StatsViewProps } from './StatsView';
export { default as UsageModelPie, MODEL_COLORS, type UsageModelPieProps } from './UsageModelPie';
export { default as UsageHeatmap, HEAT_LEVELS, type UsageHeatmapProps } from './UsageHeatmap';
export {
  appUsageRange, cacheHitRate, cacheReadTokens, cacheWriteTokens, contextTokens,
  heatmapCells, isNumber, outputTokens, usageRhythmFromHeatmap,
  type AppUsageHeatmap, type AppUsageHeatmapCell, type AppUsageModel, type AppUsageRange,
  type AppUsageSnapshot, type AppUsageSummary, type AppUsageTool, type AppUsageHeatmapWeek,
} from './stats-usage';