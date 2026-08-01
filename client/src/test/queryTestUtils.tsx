/**
 * 共享测试 wrapper：提供 react-query QueryClientProvider。
 *
 * 每次渲染创建独立的 QueryClient，避免测试间缓存串扰。
 */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import React from 'react';

export function createTestQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        // 测试中不自动重试，避免超时/副作用。
        retry: false,
        gcTime: 0,
      },
    },
  });
}

export function withQueryClient(ui: React.ReactElement) {
  const client = createTestQueryClient();
  return (
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>
  );
}
