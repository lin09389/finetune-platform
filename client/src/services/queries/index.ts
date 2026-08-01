/**
 * TanStack Query hooks -- 服务端状态缓存层（3 页范式）。
 *
 * 设计约定：
 * - 这些 hook 只负责"拉取 + 缓存 + 失效"，内部仍调用现有 service 函数
 *  （apiClient 拦截器/去重/重试保持不变）。
 * - 页面渲染直接读 hook 返回的 data/isLoading/error，不再手写
 *   useEffect + useCallback + setState 三段式。
 * - 页面在 query.data 变化时同步到 Zustand appStore，让 Dashboard /
 *   Evaluation / Training 等仍从 store 读取的页面不受影响。
 * - 手动刷新统一走 invalidateQueries；mutation 成功后也 invalidate。
 * - SSE/轮询等实时推送不在本层；react-query 负责一次性/缓存查询，
 *   实时通道负责增量推送，二者分层不冲突。
 */
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useCallback } from 'react';
import { getDatasetList, getPerformanceRecommendations } from '../api';
import { getTrainingHistory } from '../trainingApi';
import { useAppStore } from '../../store/appStore';
import type { DatasetInfo, TrainingRecord } from '../../types';

/** Query key 工厂：集中管理 key，避免字符串散落导致失效不命中。 */
export const queryKeys = {
  datasets: ['datasets'] as const,
  trainingHistory: ['training-history'] as const,
  performanceRecommendations: ['performance-recommendations'] as const,
};

/**
 * 数据集列表查询。
 * enabled 仅在后端已连接时发起（与原 fetchDatasets 守卫一致）。
 */
export function useDatasets() {
  const backendStatus = useAppStore((s) => s.backendStatus);

  return useQuery<DatasetInfo[]>({
    queryKey: queryKeys.datasets,
    queryFn: getDatasetList,
    enabled: backendStatus === 'connected',
  });
}

/**
 * 训练历史查询。
 */
export function useTrainingHistory() {
  return useQuery<TrainingRecord[]>({
    queryKey: queryKeys.trainingHistory,
    queryFn: getTrainingHistory,
  });
}

/** 失效数据集列表（mutation 成功或手动刷新后调用）。 */
export function useInvalidateDatasets() {
  const queryClient = useQueryClient();
  return useCallback(
    () => queryClient.invalidateQueries({ queryKey: queryKeys.datasets }),
    [queryClient],
  );
}

/** 失效训练历史（mutation 成功或手动刷新后调用）。 */
export function useInvalidateTrainingHistory() {
  const queryClient = useQueryClient();
  return useCallback(
    () => queryClient.invalidateQueries({ queryKey: queryKeys.trainingHistory }),
    [queryClient],
  );
}

/**
 * 推理性能建议查询。
 * 失败时返回 null（与原 loadPerformance 的 .catch(() => null) 语义一致）。
 */
export function usePerformanceRecommendations() {
  return useQuery({
    queryKey: queryKeys.performanceRecommendations,
    queryFn: async () => {
      try {
        return await getPerformanceRecommendations();
      } catch {
        return null;
      }
    },
  });
}
