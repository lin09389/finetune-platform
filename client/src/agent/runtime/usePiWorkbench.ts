import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from 'react';
import type { PiClientCommandKind } from '../protocol/piClientProtocol';
import type { PiClientCommandIdentity } from '../transport/piClientTransport';
import {
  PiWorkbenchController,
  type PiWorkbenchCommandOptions,
  type PiWorkbenchControllerOptions,
  type PiWorkbenchControllerState,
  type PiWorkbenchScope,
} from './piWorkbenchController';

export interface UsePiWorkbenchOptions extends PiWorkbenchControllerOptions {
  controller?: PiWorkbenchController;
  scope?: PiWorkbenchScope;
  autoConnect?: boolean;
}

export interface UsePiWorkbenchActions {
  connect: (scope?: PiWorkbenchScope) => Promise<void>;
  setScope: (scope: PiWorkbenchScope) => Promise<void>;
  stop: () => void;
  sendCommand: (
    kind: PiClientCommandKind,
    data: Record<string, unknown>,
    options?: PiWorkbenchCommandOptions,
  ) => PiClientCommandIdentity;
  prompt: (content: string, commandKey?: string) => PiClientCommandIdentity;
  approval: (partId: string, approved: boolean, commandKey?: string) => PiClientCommandIdentity;
  steering: (text: string, commandKey?: string) => PiClientCommandIdentity;
  followUp: (text: string, commandKey?: string) => PiClientCommandIdentity;
  cancel: (reason?: 'user', commandKey?: string) => PiClientCommandIdentity;
  branch: (
    targetId: string,
    options?: { summarize?: boolean; customInstructions?: string; commandKey?: string },
  ) => PiClientCommandIdentity;
  compaction: (customInstructions?: string, commandKey?: string) => PiClientCommandIdentity;
  diagnostics: (
    reports: Array<Record<string, unknown>>,
    commandKey?: string,
  ) => PiClientCommandIdentity;
}

export interface UsePiWorkbenchResult {
  state: PiWorkbenchControllerState;
  controller: PiWorkbenchController;
  actions: UsePiWorkbenchActions;
}

export function usePiWorkbench(options: UsePiWorkbenchOptions = {}): UsePiWorkbenchResult {
  const controllerRef = useRef<PiWorkbenchController | null>(null);
  if (!controllerRef.current) {
    controllerRef.current = options.controller ?? new PiWorkbenchController(options);
  }
  const controller = controllerRef.current;
  const scopeWorkspaceId = options.scope?.workspaceId;
  const scopeSessionId = options.scope?.sessionId ?? null;

  const subscribe = useCallback(
    (listener: () => void) => controller.subscribe(listener),
    [controller],
  );
  const getSnapshot = useCallback(() => controller.getState(), [controller]);
  const state = useSyncExternalStore(subscribe, getSnapshot, getSnapshot);

  useEffect(() => {
    if (!options.autoConnect && options.autoConnect !== undefined) return undefined;
    if (!scopeWorkspaceId) return undefined;
    void controller.setScope({ workspaceId: scopeWorkspaceId, sessionId: scopeSessionId });
    return undefined;
  }, [controller, options.autoConnect, scopeSessionId, scopeWorkspaceId]);

  useEffect(() => () => controller.stop(), [controller]);

  const connect = useCallback((scope?: PiWorkbenchScope) => controller.connect(scope), [controller]);
  const setScope = useCallback((scope: PiWorkbenchScope) => controller.setScope(scope), [controller]);
  const stop = useCallback(() => controller.stop(), [controller]);
  const sendCommand = useCallback(
    (kind: PiClientCommandKind, data: Record<string, unknown>, commandOptions?: PiWorkbenchCommandOptions) =>
      controller.sendCommand(kind, data, commandOptions),
    [controller],
  );
  const prompt = useCallback((content: string, commandKey?: string) => controller.prompt(content, commandKey), [controller]);
  const approval = useCallback(
    (partId: string, approved: boolean, commandKey?: string) => controller.approval(partId, approved, commandKey),
    [controller],
  );
  const steering = useCallback((text: string, commandKey?: string) => controller.steering(text, commandKey), [controller]);
  const followUp = useCallback((text: string, commandKey?: string) => controller.followUp(text, commandKey), [controller]);
  const cancel = useCallback((reason: 'user' = 'user', commandKey?: string) => controller.cancel(reason, commandKey), [controller]);
  const branch = useCallback(
    (targetId: string, commandOptions?: { summarize?: boolean; customInstructions?: string; commandKey?: string }) =>
      controller.branch(targetId, commandOptions),
    [controller],
  );
  const compaction = useCallback(
    (customInstructions?: string, commandKey?: string) => controller.compaction(customInstructions, commandKey),
    [controller],
  );
  const diagnostics = useCallback(
    (reports: Array<Record<string, unknown>>, commandKey?: string) => controller.diagnostics(reports, commandKey),
    [controller],
  );

  const actions = useMemo<UsePiWorkbenchActions>(() => ({
    connect,
    setScope,
    stop,
    sendCommand,
    prompt,
    approval,
    steering,
    followUp,
    cancel,
    branch,
    compaction,
    diagnostics,
  }), [
    connect,
    setScope,
    stop,
    sendCommand,
    prompt,
    approval,
    steering,
    followUp,
    cancel,
    branch,
    compaction,
    diagnostics,
  ]);

  return {
    state,
    controller,
    actions,
  };
}
