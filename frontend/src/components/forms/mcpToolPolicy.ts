import type { AgentMcpToolPolicy } from '../../services/api';

/** Modes an editor can choose for a linked MCP connection; every one of them grants tools. */
export const MCP_TOOL_POLICY_MODES = ['all', 'custom', 'profiles'] as const;
export type McpToolPolicyMode = typeof MCP_TOOL_POLICY_MODES[number];

/** Why a linked MCP connection cannot be saved yet, or null when its policy grants tools. */
export type McpToolPolicyIssue = 'modeRequired' | 'toolsRequired' | 'profilesRequired';

export function isMcpToolPolicyMode(value: string | undefined): value is McpToolPolicyMode {
  return MCP_TOOL_POLICY_MODES.some(mode => mode === value);
}

/**
 * Mirrors the backend rule: a link must grant at least one tool. A missing policy, or a legacy
 * `none` read back from the server, needs an explicit mode before the agent can be saved.
 */
export function mcpToolPolicyIssue(policy: AgentMcpToolPolicy | undefined): McpToolPolicyIssue | null {
  if (!policy || !isMcpToolPolicyMode(policy.mode)) return 'modeRequired';
  if (policy.mode === 'custom' && !policy.tools.length) return 'toolsRequired';
  if (policy.mode === 'profiles' && !policy.profile_ids.length) return 'profilesRequired';
  return null;
}
