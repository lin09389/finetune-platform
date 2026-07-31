/**
 * Soft-block experimental SPA routes when /api/info reports experimental disabled.
 */
import { Result, Button } from 'antd';
import { Link } from 'react-router-dom';
import { useApiInfo } from '../hooks/useApiInfo';
import { isExperimentalEnabled, isExperimentalRoute } from './tiers';

export default function ExperimentalRouteGuard({
  path,
  children,
}: {
  path: string;
  children: React.ReactNode;
}) {
  // 仅 experimental 路由需要请求 /api/info；与 Sidebar 共享同一在途请求
  const { info, loaded } = useApiInfo(isExperimentalRoute(path));

  if (!isExperimentalRoute(path)) {
    return <>{children}</>;
  }

  if (!loaded) {
    return null;
  }

  if (!isExperimentalEnabled(info)) {
    return (
      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          minHeight: '50vh',
        }}
        data-testid="experimental-disabled-guard"
      >
        <Result
          status="403"
          title="实验能力未启用"
          subTitle="当前后端已关闭 ENABLE_EXPERIMENTAL_CAPABILITIES。核心 GA 功能不受影响。"
          extra={
            <Link to="/dashboard">
              <Button type="primary">返回仪表盘</Button>
            </Link>
          }
        />
      </div>
    );
  }

  return <>{children}</>;
}
