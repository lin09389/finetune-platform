import { useEffect, useState } from 'react';
import type { ApiInfoCapabilityPayload } from '../capability/tiers';
import { apiClient } from '../services/api';
import { useAppStore } from '../store/appStore';

// 模块级在途请求去重：Sidebar 与 ExperimentalRouteGuard 同时挂载时只发一次 /api/info。
let inflight: Promise<ApiInfoCapabilityPayload | null> | null = null;

function fetchApiInfo(): Promise<ApiInfoCapabilityPayload | null> {
  if (!inflight) {
    inflight = apiClient
      .get('/api/info')
      .then((res) => res.data as ApiInfoCapabilityPayload)
      .catch(() => null)
      .finally(() => {
        inflight = null;
      });
  }
  return inflight;
}

/**
 * 获取后端 /api/info 能力元数据（capability_tiers / experimental_enabled）。
 * 后端未连接或 enabled=false 时返回 info=null 且 loaded=true。
 */
export function useApiInfo(enabled = true): {
  info: ApiInfoCapabilityPayload | null;
  loaded: boolean;
} {
  const backendStatus = useAppStore((s) => s.backendStatus);
  const [state, setState] = useState<{
    info: ApiInfoCapabilityPayload | null;
    loaded: boolean;
  }>({ info: null, loaded: false });

  useEffect(() => {
    if (!enabled || backendStatus !== 'connected') {
      setState({ info: null, loaded: true });
      return undefined;
    }
    let cancelled = false;
    setState((prev) => ({ ...prev, loaded: false }));
    void fetchApiInfo().then((info) => {
      if (!cancelled) setState({ info, loaded: true });
    });
    return () => {
      cancelled = true;
    };
  }, [enabled, backendStatus]);

  return state;
}
