import { BranchesOutlined, CompressOutlined, NodeIndexOutlined } from '@ant-design/icons';
import { Button, Tag } from 'antd';
import { useMemo } from 'react';
import styles from './PiSessionTree.module.css';

/**
 * PiSessionTree 是纯展示组件（Task 15C）。
 *
 * 节点身份一律使用服务端稳定 ID；组件不从 tree UI 创建第二条事件流，
 * 不递归渲染无界深度（maxDepth 之外的层级被折叠标记），
 * branch 操作只通过回调 props 暴露给组合层（Task 15D）。
 */

export type PiSessionTreeNodeKind = 'session' | 'branch' | 'compaction' | 'unknown';

export interface PiSessionTreeNode {
  /** 服务端稳定 ID。 */
  readonly id: string;
  /** 服务端父节点 ID；未知或缺失时安全降级。 */
  readonly parentId: string | null;
  readonly label: string;
  readonly kind: PiSessionTreeNodeKind;
  /** branch/compaction 的公开摘要。 */
  readonly summary?: string | null;
  /** 不可导航节点不渲染 branch 操作。 */
  readonly navigable: boolean;
}

export interface PiSessionTreeProps {
  readonly nodes: readonly PiSessionTreeNode[];
  /** 恢复后重新选中的当前节点。 */
  readonly currentNodeId: string | null;
  /** 有界渲染深度，超出部分折叠为标记。 */
  readonly maxDepth?: number;
  readonly branchBusyId?: string | null;
  readonly branchDisabled?: boolean;
  readonly onBranch?: (targetId: string, options?: { summarize?: boolean }) => void;
  readonly className?: string;
}

const DEFAULT_MAX_DEPTH = 6;

interface FlatNode {
  node: PiSessionTreeNode;
  depth: number;
  depthClamped: boolean;
  orphan: boolean;
}

function nodeIcon(kind: PiSessionTreeNodeKind) {
  if (kind === 'branch') return <BranchesOutlined aria-hidden />;
  if (kind === 'compaction') return <CompressOutlined aria-hidden />;
  return <NodeIndexOutlined aria-hidden />;
}

export default function PiSessionTree({
  nodes,
  currentNodeId,
  maxDepth = DEFAULT_MAX_DEPTH,
  branchBusyId = null,
  branchDisabled = false,
  onBranch,
  className,
}: PiSessionTreeProps) {
  const boundedMaxDepth = Math.max(0, maxDepth);

  // 按给定顺序扁平化；深度沿父链查找已处理祖先（自带环/乱序保护），
  // 深度超出 maxDepth 时折叠为标记，不做无界递归渲染。
  const flat = useMemo<FlatNode[]>(() => {
    const seen = new Set<string>();
    const depths = new Map<string, number>();
    const result: FlatNode[] = [];
    for (const node of nodes) {
      if (seen.has(node.id)) continue;
      seen.add(node.id);
      let depth = 0;
      let orphan = false;
      if (node.parentId) {
        const parentDepth = depths.get(node.parentId);
        if (parentDepth === undefined) {
          orphan = true;
        } else {
          depth = parentDepth + 1;
        }
      }
      depths.set(node.id, depth);
      result.push({
        node,
        depth: Math.min(depth, boundedMaxDepth),
        depthClamped: depth > boundedMaxDepth,
        orphan,
      });
    }
    return result;
  }, [nodes, boundedMaxDepth]);

  return (
    <section
      className={`${styles.tree} ${className || ''}`.trim()}
      aria-label="Pi 会话分支"
    >
      {flat.length === 0 ? (
        <p className={styles.empty}>暂无会话节点</p>
      ) : (
        <ul className={styles.list} aria-label="会话分支树">
          {flat.map(({ node, depth, depthClamped, orphan }) => {
            const isCurrent = node.id === currentNodeId;
            const branchBusy = branchBusyId === node.id;
            return (
              <li
                key={node.id}
                className={`${styles.node} ${isCurrent ? styles.current : ''}`.trim()}
                data-node-id={node.id}
                data-depth={depth}
                aria-current={isCurrent ? 'true' : undefined}
                style={{ paddingLeft: `${depth * 16}px` }}
              >
                <span className={styles.icon}>{nodeIcon(node.kind)}</span>
                <span className={styles.label} title={node.label}>
                  {node.label.trim() || '未命名节点'}
                </span>
                {isCurrent ? <Tag color="processing">当前</Tag> : null}
                {orphan ? <Tag color="warning">父节点未知</Tag> : null}
                {depthClamped ? <Tag>深度受限</Tag> : null}
                {node.summary ? <span className={styles.summary}>{node.summary}</span> : null}
                {node.navigable && onBranch ? (
                  <Button
                    size="small"
                    type="link"
                    aria-label={`从 ${node.label} 创建分支`}
                    disabled={branchDisabled || branchBusy}
                    aria-busy={branchBusy || undefined}
                    onClick={() => {
                      if (branchDisabled || branchBusy) return;
                      onBranch(node.id, undefined);
                    }}
                  >
                    分支
                  </Button>
                ) : null}
                {!node.navigable ? <span className={styles.muted}>不可导航</span> : null}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
